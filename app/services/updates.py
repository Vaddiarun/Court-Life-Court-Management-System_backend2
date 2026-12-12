"""Plain-language case updates for clients ("what happened today"), in each client's language.

Sent when the team records a hearing outcome, and automatically when court sync shows that a
listed date has passed and a new date was given (unless the team already sent one for it).
"""

import logging
import re
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.i18n import t
from app.models import Case, ClientCaseAccess, Hearing, Notification, Tenant, User
from app.providers.messaging import ChannelError, get_email
from app.services.usage import record_usage

log = logging.getLogger("courtlife.updates")

OUTCOMES = ["adjourned", "heard", "evidence", "reserved", "order_passed", "disposed", "not_reached", "other"]

# court wording -> glossary key (first match wins)
_PURPOSE = [
    (r"judg|order|pronounc|verdict", "judgment"),
    (r"evid|chief|cross|witness|examin|\bpw\b|\bdw\b|deposition", "evidence"),
    (r"argu", "arguments"),
    (r"written statement|\bw\.?s\b|counter|reply|objection|rejoinder", "reply"),
    (r"issue", "issues"),
    (r"bail", "bail"),
    (r"admission|\badmit", "admission"),
    (r"appear|summons|notice|\bservice", "appearance"),
    (r"step", "steps"),
    (r"mediat|lok adalat|compromise|settle", "settlement"),
    (r"hear", "hearing"),
]


def plain_purpose(raw: str | None, lang: str) -> str | None:
    if not raw:
        return None
    low = raw.lower()
    for pattern, key in _PURPOSE:
        if re.search(pattern, low):
            return t(f"purpose.{key}", lang)
    return raw.strip()


def _d(x: date | None) -> str:
    return x.strftime("%d-%m-%Y") if x else ""


def compose(
    lang: str,
    *,
    case_title: str,
    firm: str,
    hearing_date: date | None,
    outcome: str | None,
    next_date: date | None,
    next_purpose: str | None,
    note: str | None = None,
) -> tuple[str, str]:
    """(title, body) of the client message in `lang`."""
    what = t(f"outcome.{outcome}" if outcome in OUTCOMES else "outcome.listed", lang)
    lines = [t("update.body", lang, case_title=case_title, date=_d(hearing_date), what=what)]
    if outcome == "disposed":
        lines.append(t("update.disposed_note", lang))
    elif next_date:
        purpose = plain_purpose(next_purpose, lang)
        lines.append(
            t(
                "update.next",
                lang,
                next_date=_d(next_date),
                purpose=t("update.next_purpose", lang, purpose=purpose) if purpose else "",
            )
        )
    else:
        lines.append(t("update.no_next", lang))
    if note and note.strip():
        lines.append(note.strip())
    lines.append(t("update.sign", lang, firm=firm))
    return t("update.title", lang, case_title=case_title), "\n".join(lines)


async def case_clients(db: AsyncSession, case_id) -> list[User]:
    ids = select(ClientCaseAccess.client_id).where(ClientCaseAccess.case_id == case_id)
    return list((await db.execute(select(User).where(User.id.in_(ids), User.is_active.is_(True)))).scalars().all())


async def send_client_update(
    db: AsyncSession,
    case: Case,
    *,
    hearing_date: date | None,
    outcome: str | None,
    next_date: date | None,
    next_purpose: str | None,
    note: str | None = None,
    dry_run: bool = False,
) -> list[dict]:
    """Message every client of the case in their language (in-app + phone push, and email).
    Returns what each client gets; with dry_run nothing is sent (used for the preview)."""
    tenant = await db.get(Tenant, case.tenant_id)
    firm = tenant.name if tenant else "Court Life"
    out = []
    for u in await case_clients(db, case.id):
        title, body = compose(
            u.language or "en",
            case_title=case.title,
            firm=firm,
            hearing_date=hearing_date,
            outcome=outcome,
            next_date=next_date,
            next_purpose=next_purpose,
            note=note,
        )
        channels = []
        if u.notify_in_app:
            channels.append("app")
        if u.notify_email and u.email:
            channels.append("email")
        out.append(
            {"client_id": str(u.id), "name": u.full_name, "language": u.language, "title": title, "body": body, "channels": channels}
        )
        if dry_run:
            continue
        if u.notify_in_app:
            db.add(Notification(tenant_id=case.tenant_id, user_id=u.id, kind="client_update", title=title, body=body, case_id=case.id))
        if u.notify_email and u.email:
            try:
                await get_email().send(u.email, title, body)
                record_usage(db, case.tenant_id, get_email().name, "email")
            except ChannelError as e:
                log.warning("client update email to %s failed: %s", u.id, e)
    if not dry_run:
        await db.flush()
    return out


async def auto_update_after_sync(db: AsyncSession, case: Case, old_next: date | None, record, today: date) -> int:
    """Court sync found that a listed date passed and a new one was given (or the case was
    decided): tell the clients, unless the team already sent an update for that hearing."""
    tenant = await db.get(Tenant, case.tenant_id)
    if not ((tenant.settings or {}) if tenant else {}).get("client_auto_updates", True):
        return 0
    if not old_next or old_next > today:
        return 0
    decided = bool(record.is_disposed) and not case.is_disposed
    new_next = record.next_hearing_date
    if not decided and not (new_next and new_next > old_next):
        return 0
    hearing = (await db.execute(select(Hearing).where(Hearing.case_id == case.id, Hearing.hearing_date == old_next))).scalars().all()
    if any(h.client_notified_at for h in hearing):
        return 0
    sent = await send_client_update(
        db,
        case,
        hearing_date=old_next,
        outcome="disposed" if decided else None,
        next_date=None if decided else new_next,
        next_purpose=None if decided else record.stage,
    )
    for h in hearing:
        h.client_notified_at = datetime.now(UTC)
    return len(sent)


async def notify_new_orders(db: AsyncSession, case: Case, new_orders: list, recipients: list) -> None:
    """Tell the team a new order / judgment was uploaded, naming the latest one."""
    if not new_orders or not recipients:
        return
    latest = max(new_orders, key=lambda o: o.order_date or date.min)
    users = (await db.execute(select(User).where(User.id.in_(recipients), User.is_active.is_(True)))).scalars().all()
    for u in users:
        if not u.notify_in_app:
            continue
        lang = u.language or "en"
        db.add(
            Notification(
                tenant_id=case.tenant_id,
                user_id=u.id,
                kind="new_order",
                title=t("order.new.title", lang, case_title=case.title),
                body=t("order.new.body", lang, order=latest.title or "Order", date=_d(latest.order_date)),
                case_id=case.id,
            )
        )
