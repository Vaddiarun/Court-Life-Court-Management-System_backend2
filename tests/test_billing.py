"""Subscription billing: plans, trial/expiry, Razorpay checkout (mock), webhook, invoices, plan limits."""

import hashlib
import hmac
import json
from datetime import timedelta

from sqlalchemy import update

from app.core.config import settings
from app.core.timeutil import today_local
from app.models import Payment, Tenant
from app.services.billing import gst_part
from tests.conftest import API, add_case


async def _set_sub(Session, tenant_id, ends, trial=False, plan="small_firm"):
    async with Session() as s:
        await s.execute(
            update(Tenant).where(Tenant.id == tenant_id).values(subscription_ends_at=ends, plan=plan, settings={"billing_trial": trial})
        )
        await s.commit()


async def _pay(client, firm, plan="individual", cycle="yearly", gstin=None):
    r = await client.post(f"{API}/billing/checkout", headers=firm.h("admin"), json={"plan": plan, "cycle": cycle, "gstin": gstin})
    assert r.status_code == 200, r.text
    co = r.json()
    assert co["mode"] == "mock" and co["order_id"].startswith("order_mock_")
    v = await client.post(
        f"{API}/billing/verify", headers=firm.h("admin"), json={"order_id": co["order_id"], "payment_id": "pay_test1", "signature": "mock"}
    )
    assert v.status_code == 200, v.text
    return co, v.json()


async def test_overview_trial_checkout_invoice(client, firm, Session):
    # Admin-onboarded firm: managed, no limits, no prompts
    ov = (await client.get(f"{API}/billing", headers=firm.h("admin"))).json()
    assert ov["state"] == "managed" and ov["limits"] is None and len(ov["plans"]) == 3
    assert (await client.get(f"{API}/billing", headers=firm.h("lawyer"))).status_code == 403
    st = (await client.get(f"{API}/billing/status", headers=firm.h("lawyer"))).json()
    assert st == {"state": "managed", "days_left": None, "ends_on": None, "can_pay": False}

    today = today_local()
    await _set_sub(Session, firm.tenant_id, today + timedelta(days=5), trial=True)
    ov = (await client.get(f"{API}/billing", headers=firm.h("admin"))).json()
    assert ov["state"] == "trial" and ov["days_left"] == 5 and ov["limits"]["max_staff"] == 10

    # Bad signature is refused and the plan is untouched
    co = (await client.post(f"{API}/billing/checkout", headers=firm.h("admin"), json={"plan": "individual", "cycle": "yearly"})).json()
    bad = await client.post(
        f"{API}/billing/verify", headers=firm.h("admin"), json={"order_id": co["order_id"], "payment_id": "pay_x", "signature": "nope"}
    )
    assert bad.status_code == 400
    assert (await client.post(f"{API}/billing/checkout", headers=firm.h("admin"), json={"plan": "gold"})).status_code == 422

    # Pay the yearly Solo plan: trial ends, the year starts today
    co, ov = await _pay(client, firm, gstin="36ABCDE1234F1Z5")
    assert co["amount"] == 2_499_00
    assert ov["state"] == "active" and ov["plan"] == "individual" and ov["plan_name"] == "Solo"
    assert ov["ends_on"] == str(today + timedelta(days=364)) and ov["gstin"] == "36ABCDE1234F1Z5"
    p = ov["payments"][0]
    assert p["invoice_no"].startswith("CL/") and p["invoice_no"].endswith("00001") and p["method"] == "upi"

    # Renewal of the same plan extends from the current end date
    _, ov2 = await _pay(client, firm)
    assert ov2["ends_on"] == str(today + timedelta(days=364 + 365)) and len(ov2["payments"]) == 2

    # Invoice PDF for the admin only
    r = await client.get(f"{API}/billing/payments/{p['id']}/invoice", headers=firm.h("admin"))
    assert r.status_code == 200 and r.content[:4] == b"%PDF" and "attachment" in r.headers["content-disposition"]
    assert (await client.get(f"{API}/billing/payments/{p['id']}/invoice", headers=firm.h("lawyer"))).status_code == 403
    assert gst_part(2_499_00) == 38_120


async def test_webhook_activates_once(client, firm, Session, monkeypatch, other_firm):
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "whsec_test")
    co = (await client.post(f"{API}/billing/checkout", headers=firm.h("admin"), json={"plan": "small_firm", "cycle": "monthly"})).json()
    body = json.dumps(
        {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_W1", "order_id": co["order_id"], "method": "card"}}}}
    ).encode()
    sig = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()
    assert (await client.post(f"{API}/billing/webhook", content=body, headers={"X-Razorpay-Signature": "bad"})).status_code == 400
    for _ in range(2):  # Razorpay retries; must stay idempotent
        r = await client.post(f"{API}/billing/webhook", content=body, headers={"X-Razorpay-Signature": sig})
        assert r.status_code == 200
    ov = (await client.get(f"{API}/billing", headers=firm.h("admin"))).json()
    assert ov["state"] == "active" and ov["plan"] == "small_firm" and len(ov["payments"]) == 1
    assert ov["payments"][0]["method"] == "card" and ov["ends_on"] == str(today_local() + timedelta(days=29))
    # Another firm cannot download it
    pid = ov["payments"][0]["id"]
    assert (await client.get(f"{API}/billing/payments/{pid}/invoice", headers=other_firm.h("admin"))).status_code == 404
    async with Session() as s:
        assert (await s.get(Payment, __import__("uuid").UUID(pid))).payment_id == "pay_W1"


async def test_enforcement_blocks_expired_and_limits(client, firm, Session, monkeypatch):
    await add_case(client, firm)  # managed firm: always fine
    monkeypatch.setattr(settings, "BILLING_ENFORCE", True)
    r = await client.post(f"{API}/cases", headers=firm.h("lawyer"), json={"title": "C v D", "court_name": "City Civil Court"})
    assert r.status_code == 201, r.text
    await _set_sub(Session, firm.tenant_id, today_local() - timedelta(days=1))
    r = await client.post(f"{API}/cases", headers=firm.h("lawyer"), json={"title": "A v B", "court_name": "City Civil Court"})
    assert r.status_code == 402 and "expired" in r.json()["detail"]
    # Active Solo plan: 3 staff max (admin, lawyer, junior already there)
    await _set_sub(Session, firm.tenant_id, today_local() + timedelta(days=30), plan="individual")
    r = await client.post(
        f"{API}/firm/users", headers=firm.h("admin"), json={"full_name": "New Lawyer", "role": "lawyer", "phone": "+919000099911"}
    )
    assert r.status_code == 402 and "3 team members" in r.json()["detail"]
    # Clients are never limited
    r = await client.post(
        f"{API}/firm/users", headers=firm.h("admin"), json={"full_name": "Client X", "role": "client", "phone": "+919000099912"}
    )
    assert r.status_code == 201, r.text
