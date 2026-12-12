"""Deadline / limitation tracker for the firm's cases (staff only)."""

import uuid
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import select

from app.api.deps import DB, Staff, audit, get_staff_case, visible_cases_query
from app.core.timeutil import today_local
from app.models import Case, Deadline
from app.schemas import DeadlineIn, DeadlineOut, DeadlineUpdate
from app.services.deadlines import RULE_BY_KEY, close_deadline, compute_due, create_deadline, reschedule, rules_payload

router = APIRouter(prefix="/deadlines", tags=["deadlines"])


def _out(d: Deadline, case: Case | None = None) -> DeadlineOut:
    o = DeadlineOut.model_validate(d)
    o.days_left = (d.due_date - today_local()).days
    if case is not None:
        o.case_title = case.title
    return o


@router.get("/rules")
async def rules(user: Staff):
    """Common limitation periods (Limitation Act 1963, CPC, SC Rules). The lawyer confirms each date."""
    return rules_payload()


@router.get("", response_model=list[DeadlineOut])
async def list_deadlines(
    user: Staff,
    db: DB,
    case_id: uuid.UUID | None = None,
    status: str = Query("open", pattern=r"^(open|done|dismissed|all)$"),
    within_days: int | None = Query(None, ge=0, le=3650, description="Only those due within N days (overdue included)"),
):
    q = select(Deadline, Case).join(Case, Case.id == Deadline.case_id)
    if case_id:
        await get_staff_case(db, user, case_id)
        q = q.where(Deadline.case_id == case_id)
    else:
        q = q.where(Deadline.case_id.in_(visible_cases_query(user).with_only_columns(Case.id)))
    if status != "all":
        q = q.where(Deadline.status == status)
    if within_days is not None:
        q = q.where(Deadline.due_date <= today_local() + timedelta(days=within_days))
    rows = (await db.execute(q.order_by(Deadline.status, Deadline.due_date).limit(300))).all()
    return [_out(d, c) for d, c in rows]


@router.post("", response_model=DeadlineOut, status_code=201)
async def add_deadline(body: DeadlineIn, user: Staff, db: DB, request: Request):
    case = await get_staff_case(db, user, body.case_id)
    if body.rule_key not in RULE_BY_KEY:
        raise HTTPException(422, "Unknown rule")
    try:
        d = await create_deadline(
            db,
            case,
            rule_key=body.rule_key,
            title=body.title,
            from_date=body.from_date,
            days=body.days,
            excluded_days=body.excluded_days,
            due_date=body.due_date,
            notes=body.notes,
            actor_id=user.id,
        )
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    await audit(db, user, "deadline.created", "deadline", d.id, {"case_id": str(case.id), "due": str(d.due_date)}, request)
    return _out(d, case)


async def _get(db, user, deadline_id) -> tuple[Deadline, Case]:
    d = await db.get(Deadline, deadline_id)
    if d is None or d.tenant_id != user.tenant_id:
        raise HTTPException(404, "Deadline not found")
    return d, await get_staff_case(db, user, d.case_id)


@router.patch("/{deadline_id}", response_model=DeadlineOut)
async def update_deadline(deadline_id: uuid.UUID, body: DeadlineUpdate, user: Staff, db: DB, request: Request):
    d, case = await _get(db, user, deadline_id)
    changes = body.model_dump(exclude_unset=True)
    status = changes.pop("status", None)
    if "rule_key" in changes:
        rule = RULE_BY_KEY.get(changes["rule_key"])
        if rule is None:
            raise HTTPException(422, "Unknown rule")
        d.legal_basis = rule.basis or None
        if "days" not in changes and rule.days:
            changes["days"] = rule.days
        if "title" not in changes and (d.title == RULE_BY_KEY.get(d.rule_key, rule).label):
            changes["title"] = rule.label
    for k, v in changes.items():
        setattr(d, k, v)
    recompute = {"from_date", "days", "excluded_days", "rule_key"} & changes.keys() and "due_date" not in changes
    if recompute and d.from_date and d.days:
        d.due_date = compute_due(d.from_date, d.days, d.excluded_days)
    if {"from_date", "days", "excluded_days", "rule_key", "due_date", "title"} & changes.keys() and d.status == "open":
        await reschedule(db, d, case, user.id)
    if status and status != d.status:
        await close_deadline(db, d, status)
    await audit(db, user, "deadline.updated", "deadline", d.id, {"status": d.status}, request)
    await db.flush()
    return _out(d, case)


@router.delete("/{deadline_id}", status_code=204)
async def delete_deadline(deadline_id: uuid.UUID, user: Staff, db: DB, request: Request):
    d, _case = await _get(db, user, deadline_id)
    await close_deadline(db, d, "dismissed")
    await db.delete(d)
    await audit(db, user, "deadline.deleted", "deadline", deadline_id, None, request)
