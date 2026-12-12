"""Daily morning summary: once a day from DIGEST_HOUR (08:00 local), each person gets one
message listing today's hearings, plus how many are tomorrow and which cases need a next date.

Delivered as an in-app notification (which is also pushed to their phone) and by email when
they have email on. Nobody gets a message on a day with nothing to report.
"""

import logging
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.timeutil import LOCAL_TZ
from app.models import Notification, User
from app.models.enums import Role
from app.providers.messaging import ChannelError, get_email
from app.services.agenda import build_agenda
from app.services.usage import record_usage

log = logging.getLogger("courtlife.digest")

MAX_LINES = 6


def _line(it: dict) -> str:
    bits = [it["start_time"] or "", it["case_title"]]
    where = it["court_name"] or ""
    if it.get("court_room"):
        where = f"{where} · Hall {it['court_room']}" if where else f"Hall {it['court_room']}"
    if where:
        bits.append(where)
    if it.get("purpose"):
        bits.append(it["purpose"])
    return " · ".join(b for b in bits if b)


def compose(agenda: dict, user: User) -> tuple[str, str] | None:
    """(title, body) for the morning message, or None when there is nothing to say."""
    today, tomorrow, stale = agenda["today_items"], agenda["tomorrow"], agenda["needs_update"]
    soon = [d for d in agenda.get("deadlines", []) if d["days_left"] <= 7]
    if not (today or tomorrow or stale or soon):
        return None
    if today:
        title = f"Today: {len(today)} hearing{'s' if len(today) > 1 else ''}"
    elif tomorrow:
        title = f"No hearings today · {len(tomorrow)} tomorrow"
    elif soon:
        title = f"Deadline{'s' if len(soon) > 1 else ''} coming up: {len(soon)}"
    else:
        title = "No hearings today"
    lines = [_line(i) for i in today[:MAX_LINES]]
    if len(today) > MAX_LINES:
        lines.append(f"…and {len(today) - MAX_LINES} more")
    extra = []
    if today and tomorrow:
        extra.append(f"Tomorrow: {len(tomorrow)} hearing{'s' if len(tomorrow) > 1 else ''}.")
    for d in soon[:3]:
        when = (
            "today"
            if d["days_left"] == 0
            else ("OVERDUE" if d["days_left"] < 0 else f"in {d['days_left']} day{'s' if d['days_left'] > 1 else ''}")
        )
        extra.append(f"Deadline {when}: {d['title']} - {d['case_title']}.")
    if stale and user.role != Role.CLIENT:
        extra.append(f"{len(stale)} case{'s' if len(stale) > 1 else ''} need{'s' if len(stale) == 1 else ''} a next date.")
    body = "\n".join(lines + ([""] if lines and extra else []) + extra)
    return title, body


async def send_daily_digests(db: AsyncSession, now: datetime | None = None, limit: int = 500) -> dict:
    now = now or datetime.now(UTC)
    local = now.astimezone(LOCAL_TZ)
    if local.hour < settings.DIGEST_HOUR:
        return {"processed": 0}
    today = local.date()
    users = (
        (
            await db.execute(
                select(User)
                .where(
                    User.is_active.is_(True),
                    User.tenant_id.is_not(None),
                    User.notify_daily_digest.is_(True),
                    or_(User.last_digest_on.is_(None), User.last_digest_on < today),
                )
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    sent = 0
    for user in users:
        user.last_digest_on = today
        try:
            # lawyers and juniors: their own cases; firm admins and clients: everything they can see
            agenda = await build_agenda(db, user, mine=user.role in (Role.LAWYER, Role.JUNIOR_ADVOCATE), today=today)
            msg = compose(agenda, user)
            if msg is None:
                continue
            title, body = msg
            db.add(Notification(tenant_id=user.tenant_id, user_id=user.id, kind="daily_digest", title=title, body=body))
            if user.notify_email and user.email:
                try:
                    await get_email().send(user.email, f"Court Life · {title}", body + "\n\nOpen Court Life to see details.")
                    record_usage(db, user.tenant_id, get_email().name, "email")
                except ChannelError as e:
                    log.warning("digest email to %s failed: %s", user.id, e)
            sent += 1
        except Exception:
            log.exception("digest for %s failed", user.id)
    await db.flush()
    return {"processed": len(users), "sent": sent}
