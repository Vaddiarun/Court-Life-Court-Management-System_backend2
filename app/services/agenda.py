"""What a person has on today, tomorrow and this week - shared by the Today screen and the
daily morning summary so they always agree."""

from datetime import date, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import visible_cases_query
from app.core.timeutil import today_local
from app.models import Case, CaseAssignment, Hearing, User
from app.models.enums import Role
from app.services.deadlines import upcoming_for_cases

DEADLINE_WINDOW = 30  # days ahead shown on Today (overdue ones too)


def _item(case: Case, h: Hearing | None = None) -> dict:
    out = {
        "case_id": case.id,
        "case_title": case.title,
        "cnr": case.cnr,
        "case_number": case.case_number,
        "court_name": case.court_name,
        "judge": case.judge,
        "stage": case.stage,
        "hearing_id": None,
        "hearing_date": case.next_hearing_date,
        "start_time": None,
        "purpose": None,
        "court_room": None,
        "source": None,
    }
    if h is not None:
        out.update(
            hearing_id=h.id,
            hearing_date=h.hearing_date,
            start_time=h.start_time,
            purpose=h.purpose,
            court_room=h.court_room or None,
            source=h.source,
        )
    return out


async def build_agenda(db: AsyncSession, user: User, *, mine: bool = False, today: date | None = None) -> dict:
    today = today or today_local()
    visible = visible_cases_query(user)
    if mine and user.role != Role.CLIENT:
        assigned = select(CaseAssignment.case_id).where(CaseAssignment.user_id == user.id)
        visible = visible.where(or_(Case.lead_lawyer_id == user.id, Case.id.in_(assigned)))
    case_ids = visible.with_only_columns(Case.id)
    rows = (
        await db.execute(
            select(Hearing, Case)
            .join(Case, Case.id == Hearing.case_id)
            .where(
                Hearing.case_id.in_(case_ids),
                Hearing.hearing_date >= today,
                Hearing.hearing_date <= today + timedelta(days=7),
            )
            .order_by(Hearing.hearing_date, Hearing.start_time.nulls_last(), Case.title)
        )
    ).all()
    seen: set[tuple] = set()  # one entry per case per day (official + manual for the same date show once)
    buckets: dict[str, list[dict]] = {"today": [], "tomorrow": [], "week": []}
    for h, case in rows:
        key = (case.id, h.hearing_date)
        if key in seen:
            continue
        seen.add(key)
        b = "today" if h.hearing_date == today else "tomorrow" if h.hearing_date == today + timedelta(days=1) else "week"
        buckets[b].append(_item(case, h))
    stale = []
    if user.role != Role.CLIENT:
        stale = (
            (
                await db.execute(
                    visible.where(Case.is_disposed.is_(False), Case.next_hearing_date < today)
                    .order_by(Case.next_hearing_date.desc())
                    .limit(100)
                )
            )
            .scalars()
            .all()
        )
    deadlines = []
    if user.role != Role.CLIENT:
        for d, c in await upcoming_for_cases(db, case_ids, today + timedelta(days=DEADLINE_WINDOW)):
            deadlines.append(
                {
                    "deadline_id": d.id,
                    "case_id": c.id,
                    "case_title": c.title,
                    "title": d.title,
                    "due_date": d.due_date,
                    "days_left": (d.due_date - today).days,
                    "legal_basis": d.legal_basis,
                    "auto_created": d.auto_created,
                }
            )
    return {
        "today": today,
        "deadlines": deadlines,
        "today_items": buckets["today"],
        "tomorrow": buckets["tomorrow"],
        "this_week": buckets["week"],
        "needs_update": [_item(c) for c in stale],
    }
