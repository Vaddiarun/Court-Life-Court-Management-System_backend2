"""Hearing calendar: day / week / month views (PRD 3.4). Official vs manual entries are flagged."""

import uuid
from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import or_, select

from app.api.deps import DB, Staff, TenantUser, audit, get_staff_case, get_visible_case, visible_cases_query
from app.core.timeutil import today_local
from app.models import Case, CaseAssignment, Hearing
from app.models.enums import HearingSource, Role
from app.schemas import HearingIn, HearingOut, HearingOutcomeIn, HearingUpdate
from app.services.agenda import build_agenda
from app.services.deadlines import RULE_BY_KEY, create_deadline
from app.services.reminders import create_auto_hearing_reminder, retire_auto_reminders
from app.services.updates import send_client_update

router = APIRouter(prefix="/hearings", tags=["calendar"])


def view_range(view: str, anchor: date) -> tuple[date, date]:
    if view == "day":
        return anchor, anchor
    if view == "week":
        start = anchor - timedelta(days=anchor.weekday())
        return start, start + timedelta(days=6)
    start = anchor.replace(day=1)
    nxt = (start + timedelta(days=32)).replace(day=1)
    return start, nxt - timedelta(days=1)


@router.get("", response_model=list[HearingOut])
async def calendar(
    user: TenantUser,
    db: DB,
    view: str = Query("month", pattern="^(day|week|month)$"),
    on: date | None = Query(None, description="Anchor date for the view (default today)"),
    date_from: date | None = Query(None, alias="from"),
    date_to: date | None = Query(None, alias="to"),
    case_id: uuid.UUID | None = None,
    lawyer_id: uuid.UUID | None = None,
    source: HearingSource | None = None,
):
    if date_from or date_to:
        start, end = date_from or date.min, date_to or date.max
    else:
        start, end = view_range(view, on or today_local())
    visible = visible_cases_query(user).with_only_columns(Case.id)
    stmt = (
        select(Hearing, Case.title)
        .join(Case, Case.id == Hearing.case_id)
        .where(Hearing.case_id.in_(visible), Hearing.hearing_date >= start, Hearing.hearing_date <= end)
    )
    if case_id:
        stmt = stmt.where(Hearing.case_id == case_id)
    if lawyer_id:
        assigned = select(CaseAssignment.case_id).where(CaseAssignment.user_id == lawyer_id)
        stmt = stmt.where(or_(Case.lead_lawyer_id == lawyer_id, Case.id.in_(assigned)))
    if source:
        stmt = stmt.where(Hearing.source == source)
    rows = (await db.execute(stmt.order_by(Hearing.hearing_date, Hearing.start_time.nulls_last()))).all()
    out = []
    for h, title in rows:
        item = HearingOut.model_validate(h)
        item.case_title = title
        out.append(item)
    return out


class AgendaItem(BaseModel):
    case_id: uuid.UUID
    case_title: str
    cnr: str | None
    case_number: str | None
    court_name: str | None
    judge: str | None
    stage: str | None
    hearing_id: uuid.UUID | None = None
    hearing_date: date | None = None
    start_time: str | None = None
    purpose: str | None = None
    court_room: str | None = None
    source: str | None = None


class AgendaDeadline(BaseModel):
    deadline_id: uuid.UUID
    case_id: uuid.UUID
    case_title: str
    title: str
    due_date: date
    days_left: int
    legal_basis: str | None = None
    auto_created: bool = False


class AgendaOut(BaseModel):
    today: date
    deadlines: list[AgendaDeadline] = []
    today_items: list[AgendaItem]
    tomorrow: list[AgendaItem]
    this_week: list[AgendaItem]
    needs_update: list[AgendaItem]


@router.get("/agenda", response_model=AgendaOut)
async def agenda(user: TenantUser, db: DB, mine: bool = Query(False, description="Only cases I lead or am assigned to")):
    """The 'Today' screen: hearings today, tomorrow and in the next 7 days, plus cases whose
    hearing date has passed without a new date (the court may not have updated it yet)."""
    return AgendaOut(**await build_agenda(db, user, mine=mine))


@router.post("", response_model=HearingOut, status_code=201)
async def add_manual_hearing(body: HearingIn, user: Staff, db: DB, request: Request):
    case = await get_staff_case(db, user, body.case_id)
    h = Hearing(tenant_id=case.tenant_id, source=HearingSource.MANUAL, created_by_id=user.id, **body.model_dump())
    db.add(h)
    await db.flush()
    await _sync_auto_reminder(db, case, h)
    await audit(db, user, "hearing.created", "hearing", h.id, {"case_id": str(case.id)}, request)
    out = HearingOut.model_validate(h)
    out.case_title = case.title
    return out


async def _sync_auto_reminder(db, case: Case, h: Hearing) -> None:
    """Give a manual hearing its automatic reminder (firm's channels and days), or retire it
    when the date has moved into the past. Deleting the hearing removes it (FK cascade)."""
    if h.hearing_date >= today_local():
        await create_auto_hearing_reminder(db, case, h.hearing_date, hearing=h)
    else:
        await retire_auto_reminders(db, case.id, h.id)


async def _manual_hearing(db, user, hearing_id) -> Hearing:
    h = await db.get(Hearing, hearing_id)
    if h is None or h.tenant_id != user.tenant_id:
        raise HTTPException(404, "Hearing not found")
    await get_staff_case(db, user, h.case_id)
    if h.source == HearingSource.OFFICIAL:
        raise HTTPException(403, "Officially sourced hearings cannot be edited; add a manual entry instead")
    return h


@router.patch("/{hearing_id}", response_model=HearingOut)
async def update_hearing(hearing_id: uuid.UUID, body: HearingUpdate, user: Staff, db: DB, request: Request):
    h = await _manual_hearing(db, user, hearing_id)
    changes = body.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(h, k, v)
    await audit(db, user, "hearing.updated", "hearing", h.id, request=request)
    await db.flush()
    if {"hearing_date", "start_time"} & changes.keys():
        await _sync_auto_reminder(db, await db.get(Case, h.case_id), h)
    return h


@router.delete("/{hearing_id}", status_code=204)
async def delete_hearing(hearing_id: uuid.UUID, user: Staff, db: DB, request: Request):
    h = await _manual_hearing(db, user, hearing_id)
    await audit(db, user, "hearing.deleted", "hearing", h.id, request=request)
    await db.delete(h)


@router.get("/case/{case_id}", response_model=list[HearingOut])
async def case_hearings(case_id: uuid.UUID, user: TenantUser, db: DB):
    case = await get_visible_case(db, user, case_id)
    rows = (await db.execute(select(Hearing).where(Hearing.case_id == case.id).order_by(Hearing.hearing_date.desc()))).scalars().all()
    out = [HearingOut.model_validate(h) for h in rows]
    if user.role == Role.CLIENT:  # internal notes stay with the team
        for o in out:
            o.outcome_note = None
            o.notes = None
    return out


@router.post("/{hearing_id}/outcome")
async def record_outcome(hearing_id: uuid.UUID, body: HearingOutcomeIn, user: Staff, db: DB, request: Request):
    """After a hearing: record what happened, the next date, optionally start a deadline, and send
    the clients a plain-language update in their language. dry_run=true only previews the messages."""
    h = await db.get(Hearing, hearing_id)
    if h is None or h.tenant_id != user.tenant_id:
        raise HTTPException(404, "Hearing not found")
    case = await get_staff_case(db, user, h.case_id)
    if body.deadline_rule and body.deadline_rule not in RULE_BY_KEY:
        raise HTTPException(422, "Unknown deadline rule")
    if body.next_date and body.next_date <= h.hearing_date:
        raise HTTPException(422, "The next date must be after this hearing")

    preview_args = {
        "hearing_date": h.hearing_date,
        "outcome": body.outcome,
        "next_date": body.next_date,
        "next_purpose": body.next_purpose,
        "note": body.client_note,
    }
    if body.dry_run:
        return {"clients": await send_client_update(db, case, dry_run=True, **preview_args)}

    now = datetime.now(UTC)
    h.outcome, h.outcome_note, h.outcome_at, h.outcome_by_id = body.outcome, body.note, now, user.id

    next_hearing = None
    if body.next_date:
        next_hearing = (
            (await db.execute(select(Hearing).where(Hearing.case_id == case.id, Hearing.hearing_date == body.next_date))).scalars().first()
        )
        if next_hearing is None:
            next_hearing = Hearing(
                tenant_id=case.tenant_id,
                case_id=case.id,
                hearing_date=body.next_date,
                start_time=body.next_time,
                purpose=body.next_purpose,
                source=HearingSource.MANUAL,
                created_by_id=user.id,
            )
            db.add(next_hearing)
            await db.flush()
            await _sync_auto_reminder(db, case, next_hearing)
        if not case.next_hearing_date or case.next_hearing_date <= h.hearing_date or case.next_hearing_date < today_local():
            case.next_hearing_date = body.next_date

    deadline = None
    if body.deadline_rule:
        try:
            deadline = await create_deadline(
                db,
                case,
                rule_key=body.deadline_rule,
                from_date=h.hearing_date,
                due_date=body.deadline_due,
                notes=body.note,
                actor_id=user.id,
            )
        except ValueError as e:
            raise HTTPException(422, str(e)) from None

    sent = []
    if body.notify_clients:
        sent = await send_client_update(db, case, **preview_args)
        if sent:
            h.client_message = sent[0]["body"]
            h.client_notified_at = now
    await audit(
        db, user, "hearing.outcome", "hearing", h.id, {"outcome": body.outcome, "next": str(body.next_date), "clients": len(sent)}, request
    )
    await db.flush()
    return {
        "hearing": HearingOut.model_validate(h),
        "next_hearing": HearingOut.model_validate(next_hearing) if next_hearing else None,
        "deadline_id": str(deadline.id) if deadline else None,
        "clients": sent,
    }
