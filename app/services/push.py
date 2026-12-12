"""Phone/desktop push notifications (Web Push).

Every in-app notification is also pushed to the user's installed app / browser within about a
minute: the cron tick calls send_pending_pushes(). The signing key (VAPID) is generated once by
the server and kept in the database, so there is nothing to configure.
"""

import asyncio
import base64
import json
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import AppSetting, Notification, PushSubscription, User

log = logging.getLogger("courtlife.push")

PUSH_MAX_AGE = timedelta(minutes=15)  # older unsent notifications are not pushed (no late floods)
_KEY = "vapid_private_pem"
_cache: dict[str, str] = {}


def _public_key_b64(pem: str) -> str:
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid01

    v = Vapid01.from_pem(pem.encode())
    raw = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


async def vapid_keys(db: AsyncSession) -> tuple[str, str]:
    """(private PEM, public key for the browser), created on first use."""
    if "pem" not in _cache:
        row = await db.get(AppSetting, _KEY)
        if row is None:
            from cryptography.hazmat.primitives import serialization
            from py_vapid import Vapid01

            v = Vapid01()
            v.generate_keys()
            pem = v.private_key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            ).decode()
            db.add(AppSetting(key=_KEY, value=pem))
            await db.flush()
        else:
            pem = row.value
        _cache["pem"] = pem
        _cache["public"] = _public_key_b64(pem)
    return _cache["pem"], _cache["public"]


def _url_for(n: Notification) -> str:
    if n.kind == "daily_digest":
        return "/today"
    if n.case_id:
        return f"/cases/{n.case_id}"
    return "/notifications"


def _send_sync(sub: PushSubscription, payload: str, pem: str) -> int | None:
    """Returns an HTTP status when the subscription is gone (404/410), else None."""
    from py_vapid import Vapid01
    from pywebpush import WebPushException, webpush

    try:
        webpush(
            subscription_info={"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}},
            data=payload,
            vapid_private_key=Vapid01.from_pem(pem.encode()),
            vapid_claims={"sub": f"mailto:{settings.PUSH_CONTACT_EMAIL}"},
            ttl=3600,
            timeout=10,
        )
    except WebPushException as e:
        status = getattr(e.response, "status_code", None)
        if status in (404, 410):
            return status
        log.warning("push failed (%s): %s", status, str(e)[:200])
    return None


async def push_to_user(db: AsyncSession, user_id, title: str, body: str | None, url: str, tag: str | None = None) -> int:
    subs = (await db.execute(select(PushSubscription).where(PushSubscription.user_id == user_id))).scalars().all()
    if not subs:
        return 0
    pem, _ = await vapid_keys(db)
    payload = json.dumps({"title": title, "body": body or "", "url": url, "tag": tag})
    sent = 0
    for sub in subs:
        gone = await asyncio.to_thread(_send_sync, sub, payload, pem)
        if gone:
            await db.delete(sub)
        else:
            sent += 1
    return sent


async def send_pending_pushes(db: AsyncSession, limit: int = 300) -> dict:
    now = datetime.now(UTC)
    # anything too old is marked done without sending
    await db.execute(
        update(Notification).where(Notification.pushed_at.is_(None), Notification.created_at < now - PUSH_MAX_AGE).values(pushed_at=now)
    )
    rows = (
        await db.execute(
            select(Notification, User)
            .join(User, User.id == Notification.user_id)
            .where(Notification.pushed_at.is_(None))
            .order_by(Notification.created_at)
            .limit(limit)
            .with_for_update(of=Notification, skip_locked=True)
        )
    ).all()
    sent = 0
    for n, user in rows:
        n.pushed_at = now
        if not user.notify_push or not user.is_active:
            continue
        try:
            sent += await push_to_user(db, user.id, n.title, n.body, _url_for(n), tag=str(n.id))
        except Exception:
            log.exception("push for notification %s failed", n.id)
    await db.flush()
    return {"processed": len(rows), "sent": sent}
