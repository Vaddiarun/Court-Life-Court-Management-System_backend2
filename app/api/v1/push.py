"""Phone push notifications: the app registers each device here."""

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from app.api.deps import DB, CurrentUser
from app.models import Notification, PushSubscription
from app.services.push import push_to_user, vapid_keys

router = APIRouter(prefix="/push", tags=["push"])


class Keys(BaseModel):
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)


class SubscriptionIn(BaseModel):
    endpoint: str = Field(max_length=2000)
    keys: Keys


class EndpointIn(BaseModel):
    endpoint: str


@router.get("/key")
async def public_key(db: DB):
    """Public key the browser needs to subscribe (safe to share)."""
    _, public = await vapid_keys(db)
    await db.commit()
    return {"public_key": public}


@router.post("/subscribe", status_code=201)
async def subscribe(body: SubscriptionIn, user: CurrentUser, db: DB, request: Request):
    sub = (await db.execute(select(PushSubscription).where(PushSubscription.endpoint == body.endpoint))).scalar_one_or_none()
    if sub is None:
        sub = PushSubscription(endpoint=body.endpoint)
        db.add(sub)
    sub.user_id, sub.p256dh, sub.auth = user.id, body.keys.p256dh, body.keys.auth
    sub.user_agent = (request.headers.get("user-agent") or "")[:300]
    if not user.notify_push:
        user.notify_push = True  # turning it on from a device means they want it
    await db.flush()
    return {"ok": True}


@router.post("/unsubscribe")
async def unsubscribe(body: EndpointIn, user: CurrentUser, db: DB):
    await db.execute(delete(PushSubscription).where(PushSubscription.endpoint == body.endpoint, PushSubscription.user_id == user.id))
    return {"ok": True}


@router.get("/status")
async def status(user: CurrentUser, db: DB):
    n = len((await db.execute(select(PushSubscription.id).where(PushSubscription.user_id == user.id))).all())
    return {"devices": n, "enabled": user.notify_push}


@router.post("/test")
async def test_push(user: CurrentUser, db: DB):
    """Send a test notification to every device of the signed-in person straight away."""
    from datetime import UTC, datetime

    n = Notification(
        tenant_id=user.tenant_id,
        user_id=user.id,
        kind="test",
        title="Court Life notifications are on",
        body="You will get hearing reminders and updates here.",
        pushed_at=datetime.now(UTC),
    )
    db.add(n)
    await db.flush()
    sent = await push_to_user(db, user.id, n.title, n.body, "/notifications", tag="test")
    return {"sent": sent}
