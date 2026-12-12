"""Phone push notifications and the daily morning summary."""

import base64
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.core.timeutil import LOCAL_TZ, today_local
from app.models import Notification, PushSubscription, User
from app.providers.messaging import MockEmailProvider
from app.services import push as push_mod
from app.services.digest import send_daily_digests
from app.services.push import send_pending_pushes
from tests.conftest import API, add_case

SUB = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc123", "keys": {"p256dh": "BPk" + "A" * 84, "auth": "x" * 22}}


async def test_push_key_subscribe_and_delivery(client, firm, Session, monkeypatch):
    key = (await client.get(f"{API}/push/key")).json()["public_key"]
    raw = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
    assert len(raw) == 65 and raw[0] == 4  # uncompressed P-256 point, what browsers expect
    assert (await client.get(f"{API}/push/key")).json()["public_key"] == key  # stable

    r = await client.post(f"{API}/push/subscribe", headers=firm.h("lawyer"), json=SUB)
    assert r.status_code == 201
    await client.post(f"{API}/push/subscribe", headers=firm.h("lawyer"), json=SUB)  # same device twice: one row
    assert (await client.get(f"{API}/push/status", headers=firm.h("lawyer"))).json() == {"devices": 1, "enabled": True}

    sent = []

    def fake_send(sub, payload, pem):
        sent.append((sub.endpoint, payload))

    monkeypatch.setattr(push_mod, "_send_sync", fake_send)
    # any new in-app notification is pushed, linking to its case
    case = await add_case(client, firm)
    async with Session() as db:
        lawyer = await db.get(User, uuid.UUID(firm.lawyer["id"]))
        db.add(
            Notification(tenant_id=lawyer.tenant_id, user_id=lawyer.id, kind="case_update", title="New date", case_id=uuid.UUID(case["id"]))
        )
        await db.commit()
        res = await send_pending_pushes(db)
        await db.commit()
    assert res["sent"] >= 1 and sent and sent[-1][0] == SUB["endpoint"]
    assert any(f"/cases/{case['id']}" in p for _, p in sent)
    # nothing is pushed twice
    sent.clear()
    async with Session() as db:
        await send_pending_pushes(db)
        await db.commit()
    assert sent == []

    # an old unsent notification is not pushed late
    async with Session() as db:
        lawyer = await db.get(User, uuid.UUID(firm.lawyer["id"]))
        db.add(
            Notification(
                tenant_id=lawyer.tenant_id,
                user_id=lawyer.id,
                kind="x",
                title="old",
                created_at=datetime.now(UTC) - timedelta(hours=2),
            )
        )
        await db.commit()
        await send_pending_pushes(db)
        await db.commit()
    assert sent == []

    # a device that was uninstalled (410) is removed
    monkeypatch.setattr(push_mod, "_send_sync", lambda sub, payload, pem: 410)
    r = await client.post(f"{API}/push/test", headers=firm.h("lawyer"))
    assert r.json() == {"sent": 0}
    async with Session() as db:
        assert (await db.execute(select(PushSubscription))).scalars().all() == []


async def test_daily_digest_once_a_day(client, firm, Session):
    case = await add_case(client, firm)
    t = today_local()
    await client.post(
        f"{API}/hearings",
        headers=firm.h("lawyer"),
        json={"case_id": case["id"], "hearing_date": t.isoformat(), "start_time": "10:30", "purpose": "Arguments", "court_room": "5"},
    )
    early = datetime.combine(t, datetime.min.time(), LOCAL_TZ).replace(hour=7, minute=30)
    at8 = early.replace(hour=8, minute=2)

    async with Session() as db:
        assert (await send_daily_digests(db, now=early))["processed"] == 0  # before 8 am: nothing
        await db.commit()
        res = await send_daily_digests(db, now=at8)
        await db.commit()
    assert res["sent"] >= 1
    rows = (await client.get(f"{API}/notifications", headers=firm.h("lawyer"))).json()
    items = rows["items"] if isinstance(rows, dict) else rows
    digest = [n for n in items if n["kind"] == "daily_digest"]
    assert len(digest) == 1
    assert digest[0]["title"] == "Today: 1 hearing"
    assert "10:30" in digest[0]["body"] and "Hall 5" in digest[0]["body"] and "Arguments" in digest[0]["body"]
    assert any("Today: 1 hearing" in m["subject"] for m in MockEmailProvider.sent)

    # second run the same day: no repeat
    async with Session() as db:
        await send_daily_digests(db, now=at8 + timedelta(hours=1))
        await db.commit()
    items = (await client.get(f"{API}/notifications", headers=firm.h("lawyer"))).json()
    items = items["items"] if isinstance(items, dict) else items
    assert len([n for n in items if n["kind"] == "daily_digest"]) == 1

    # people can switch it off
    r = await client.patch(f"{API}/auth/me", headers=firm.h("lawyer"), json={"notify_daily_digest": False})
    assert r.status_code == 200 and r.json()["notify_daily_digest"] is False
    async with Session() as db:
        await db.execute(update(User).values(last_digest_on=None))
        await db.commit()
        await send_daily_digests(db, now=at8 + timedelta(days=0, minutes=30))
        await db.commit()
    items = (await client.get(f"{API}/notifications", headers=firm.h("lawyer"))).json()
    items = items["items"] if isinstance(items, dict) else items
    assert len([n for n in items if n["kind"] == "daily_digest"]) == 1
