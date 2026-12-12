"""Deadline / limitation tracker.

Periods below are the common ones under the Limitation Act, 1963 (Schedule articles), the CPC and
the Supreme Court Rules, 2013. They are a *starting point*: Court Life shows the basis for each
date and the lawyer confirms it. Time spent getting a certified copy can be excluded (Sec. 12),
and if the last day is a court holiday the filing can be made on the next working day (Sec. 4).
"""

import re
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.timeutil import LOCAL_TZ, today_local
from app.models import Case, Deadline, Reminder, Tenant
from app.models.enums import Channel, ReminderType
from app.services.notify import case_team_ids
from app.services.reminders import build_jobs, cancel_pending_jobs

DEADLINE_OFFSETS = [7, 3, 1, 0]


@dataclass(frozen=True)
class Rule:
    key: str
    label: str
    days: int | None
    basis: str
    hint: str = ""
    group: str = "civil"


RULES: list[Rule] = [
    Rule(
        "appeal_civil_district",
        "Civil appeal to District Court (from decree/order)",
        30,
        "Limitation Act, Art. 116(b)",
        "From the date of the decree or order.",
        "civil",
    ),
    Rule(
        "appeal_civil_hc",
        "Civil appeal to High Court (from decree/order)",
        90,
        "Limitation Act, Art. 116(a)",
        "From the date of the decree or order.",
        "civil",
    ),
    Rule(
        "intra_court_appeal",
        "Appeal within the High Court (LPA / writ appeal)",
        30,
        "Limitation Act, Art. 117",
        "From the date of the judgment of the single judge. Some High Courts' rules differ - check.",
        "civil",
    ),
    Rule("review", "Review petition (same court)", 30, "Limitation Act, Art. 124", "From the date of the decree or order.", "civil"),
    Rule("revision", "Revision (CPC s.115 / CrPC)", 90, "Limitation Act, Art. 131", "From the date of the order.", "civil"),
    Rule("restoration", "Restore a suit dismissed for default", 30, "Limitation Act, Art. 122", "From the date of dismissal.", "civil"),
    Rule(
        "set_aside_ex_parte",
        "Set aside an ex parte decree",
        30,
        "Limitation Act, Art. 123",
        "From the decree, or from when you learned of it if summons was not duly served.",
        "civil",
    ),
    Rule(
        "written_statement",
        "File written statement",
        30,
        "CPC Order VIII Rule 1",
        "From service of summons. Court may allow up to 90 days; commercial suits at most 120 days.",
        "civil",
    ),
    Rule(
        "crl_appeal_sessions",
        "Criminal appeal to Sessions Court (from conviction)",
        30,
        "Limitation Act, Art. 115(b)(ii)",
        "From the date of the sentence or order.",
        "criminal",
    ),
    Rule(
        "crl_appeal_hc",
        "Criminal appeal to High Court (from conviction)",
        60,
        "Limitation Act, Art. 115(b)(i)",
        "From the date of the sentence or order.",
        "criminal",
    ),
    Rule(
        "slp",
        "Special Leave Petition to Supreme Court",
        90,
        "Supreme Court Rules, 2013, Order XXII Rule 2",
        "From the date of the High Court judgment or order.",
        "supreme_court",
    ),
    Rule("compliance", "Comply with court's order", None, "As directed by the court", "Enter the date the court gave.", "other"),
    Rule("custom", "Other deadline", None, "", "Enter your own date.", "other"),
]
RULE_BY_KEY = {r.key: r for r in RULES}

_CRIMINAL = re.compile(r"\b(CRL|CRIMINAL|CRI|SESSIONS?|S\.?C\.?|C\.?C\.?|STC|BAIL|NDPS|POCSO|CR\.?A|CR\.?P|CRLP|CRLA)\b", re.IGNORECASE)


def rules_payload() -> list[dict]:
    return [asdict(r) for r in RULES]


def looks_criminal(case: Case) -> bool:
    text = " ".join(filter(None, [case.case_type, case.case_number, case.stage]))
    return bool(_CRIMINAL.search(text))


def suggest_appeal_rule(case: Case) -> Rule:
    """The rule to start from when a case is decided. Picks the shortest common period for the
    court, so the reminder is never late; the lawyer can switch to the exact rule."""
    level = (case.court_level or "").lower().replace(" ", "_")
    if "supreme" in level or level == "sc":
        return RULE_BY_KEY["review"]
    if "high" in level or level == "hc" or (case.cnr or "")[2:4] == "HC":
        return RULE_BY_KEY["intra_court_appeal"] if not looks_criminal(case) else RULE_BY_KEY["slp"]
    return RULE_BY_KEY["crl_appeal_sessions"] if looks_criminal(case) else RULE_BY_KEY["appeal_civil_district"]


def compute_due(from_date: date, days: int, excluded_days: int = 0) -> date:
    return from_date + timedelta(days=days + max(0, excluded_days or 0))


async def _firm_channels(db: AsyncSession, tenant_id) -> list[str]:
    tenant = await db.get(Tenant, tenant_id)
    cfg = (tenant.settings or {}) if tenant else {}
    chans = cfg.get("auto_reminder_channels", settings.AUTO_REMINDER_CHANNELS)
    return [c for c in chans if c in {x.value for x in Channel}] or [Channel.IN_APP.value]


async def _attach_reminder(db: AsyncSession, d: Deadline, case: Case, actor_id=None) -> None:
    if d.reminder_id:
        old = await db.get(Reminder, d.reminder_id)
        if old is not None:
            old.is_active = False
            await cancel_pending_jobs(db, old.id)
    event_at = datetime.combine(d.due_date, time(10, 0), LOCAL_TZ).astimezone(UTC)
    r = Reminder(
        tenant_id=d.tenant_id,
        case_id=d.case_id,
        reminder_type=ReminderType.FILING.value,
        title=f"Deadline: {d.title} - {case.title}"[:300],
        message=d.notes,
        event_at=event_at,
        offsets_days=DEADLINE_OFFSETS,
        custom_times=[],
        channels=await _firm_channels(db, d.tenant_id),
        recipient_ids=[str(x) for x in await case_team_ids(db, case, include_clients=False)],
        created_by_id=actor_id,
    )
    db.add(r)
    await db.flush()
    await build_jobs(db, r)
    d.reminder_id = r.id


async def create_deadline(
    db: AsyncSession,
    case: Case,
    *,
    rule_key: str = "custom",
    title: str | None = None,
    from_date: date | None = None,
    days: int | None = None,
    excluded_days: int = 0,
    due_date: date | None = None,
    notes: str | None = None,
    actor_id=None,
    auto: bool = False,
) -> Deadline:
    rule = RULE_BY_KEY.get(rule_key, RULE_BY_KEY["custom"])
    days = days if days is not None else rule.days
    if due_date is None:
        if from_date is None or days is None:
            raise ValueError("Give a due date, or a start date for a rule with a fixed period")
        due_date = compute_due(from_date, days, excluded_days)
    d = Deadline(
        tenant_id=case.tenant_id,
        case_id=case.id,
        rule_key=rule.key,
        title=(title or rule.label)[:300],
        from_date=from_date,
        days=days,
        excluded_days=max(0, excluded_days or 0),
        due_date=due_date,
        legal_basis=rule.basis or None,
        notes=notes,
        auto_created=auto,
        created_by_id=actor_id,
    )
    db.add(d)
    await db.flush()
    await _attach_reminder(db, d, case, actor_id)
    return d


async def reschedule(db: AsyncSession, d: Deadline, case: Case, actor_id=None) -> None:
    await _attach_reminder(db, d, case, actor_id)


async def close_deadline(db: AsyncSession, d: Deadline, status: str) -> None:
    d.status = status
    d.closed_at = datetime.now(UTC) if status != "open" else None
    if d.reminder_id:
        r = await db.get(Reminder, d.reminder_id)
        if r is not None:
            r.is_active = status == "open"
            if status != "open":
                await cancel_pending_jobs(db, r.id)
            else:
                await build_jobs(db, r)


async def auto_deadline_on_disposal(db: AsyncSession, case: Case, decided_on: date | None) -> Deadline | None:
    """When the court decides a case, start the appeal clock (once per case)."""
    tenant = await db.get(Tenant, case.tenant_id)
    if not ((tenant.settings or {}) if tenant else {}).get("auto_deadlines", True):
        return None
    exists = (await db.execute(select(Deadline.id).where(Deadline.case_id == case.id, Deadline.auto_created.is_(True)).limit(1))).first()
    if exists:
        return None
    rule = suggest_appeal_rule(case)
    start = decided_on or today_local()
    due = compute_due(start, rule.days or 0)
    if due < today_local():
        return None  # already expired (e.g. an old disposed case imported now)
    return await create_deadline(
        db,
        case,
        rule_key=rule.key,
        from_date=start,
        auto=True,
        notes="Calculated automatically when the court record showed the case as decided. "
        "Check the right remedy and add certified-copy time if needed.",
    )


async def upcoming_for_cases(db: AsyncSession, case_ids, until: date, limit: int = 100) -> list[tuple[Deadline, Case]]:
    rows = await db.execute(
        select(Deadline, Case)
        .join(Case, Case.id == Deadline.case_id)
        .where(Deadline.case_id.in_(case_ids), Deadline.status == "open", Deadline.due_date <= until)
        .order_by(Deadline.due_date)
        .limit(limit)
    )
    return list(rows.all())


def as_uuid(x) -> uuid.UUID:
    return x if isinstance(x, uuid.UUID) else uuid.UUID(str(x))
