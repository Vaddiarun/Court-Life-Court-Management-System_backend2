"""Subscription billing with Razorpay Checkout (UPI, cards, netbanking).

Flow: POST /billing/checkout -> Razorpay order -> browser opens Razorpay Checkout ->
POST /billing/verify with the signed result (instant activation). The Razorpay webhook
(POST /billing/webhook, events payment.captured / order.paid / payment.failed) is the backup
that activates the plan even if the browser closes before /verify.
"""

import json
import logging
import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import DB, FirmAdmin, Staff, audit
from app.core.config import settings
from app.models import Payment, Tenant
from app.models.enums import Role
from app.services import billing as svc

log = logging.getLogger(__name__)
router = APIRouter(prefix="/billing", tags=["billing"])

GSTIN_PATTERN = r"^[0-9]{2}[A-Z0-9]{13}$"


class CheckoutIn(BaseModel):
    plan: Literal["individual", "small_firm", "professional"]
    cycle: Literal["monthly", "yearly"] = "yearly"
    gstin: str | None = Field(None, pattern=GSTIN_PATTERN)


class VerifyIn(BaseModel):
    order_id: str = Field(max_length=64)
    payment_id: str = Field(max_length=64)
    signature: str = Field(max_length=200)


def _payment_out(p: Payment) -> dict:
    return {
        "id": str(p.id),
        "plan": p.plan,
        "plan_name": svc.PLANS[p.plan].name if p.plan in svc.PLANS else p.plan,
        "cycle": p.cycle,
        "amount": p.amount_paise / 100,
        "status": p.status,
        "method": p.method,
        "invoice_no": p.invoice_no,
        "period_start": p.period_start,
        "period_end": p.period_end,
        "paid_at": p.paid_at,
        "created_at": p.created_at,
    }


async def _overview(db, tenant: Tenant) -> dict:
    st = svc.subscription_state(tenant)
    lim = svc.limits_for(tenant)
    payments = (
        (
            await db.execute(
                select(Payment).where(Payment.tenant_id == tenant.id, Payment.status == "paid").order_by(Payment.paid_at.desc()).limit(50)
            )
        )
        .scalars()
        .all()
    )
    return {
        **st,
        "plan_name": svc.PLANS[tenant.plan].name if tenant.plan in svc.PLANS else tenant.plan.replace("_", " ").title(),
        "limits": None
        if lim is None
        else {"max_staff": lim.max_staff, "max_cases": lim.max_cases, "calls_per_month": lim.calls_per_month, "plan_name": lim.name},
        "usage": await svc.usage(db, tenant.id),
        "gstin": (tenant.settings or {}).get("gstin"),
        "enforced": settings.BILLING_ENFORCE,
        "mode": svc.mode(),
        "gst_rate": settings.BILLING_GST_RATE,
        "plans": svc.plan_payload(),
        "payments": [_payment_out(p) for p in payments],
    }


@router.get("/plans")
async def plans():
    return {"plans": svc.plan_payload(), "trial_days": settings.BILLING_TRIAL_DAYS, "gst_rate": settings.BILLING_GST_RATE}


@router.get("/status")
async def billing_status(user: Staff, db: DB):
    """Small summary every staff screen can use for the trial/expiry banner."""
    tenant = await db.get(Tenant, user.tenant_id)
    st = svc.subscription_state(tenant)
    return {"state": st["state"], "days_left": st["days_left"], "ends_on": st["ends_on"], "can_pay": user.role == Role.FIRM_ADMIN}


@router.get("")
async def overview(admin: FirmAdmin, db: DB):
    return await _overview(db, await db.get(Tenant, admin.tenant_id))


@router.post("/checkout")
async def checkout(body: CheckoutIn, admin: FirmAdmin, db: DB, request: Request):
    tenant = await db.get(Tenant, admin.tenant_id)
    amount = svc.price_paise(body.plan, body.cycle)
    if body.gstin:
        tenant.settings = {**(tenant.settings or {}), "gstin": body.gstin}
    gstin = body.gstin or (tenant.settings or {}).get("gstin")
    receipt = f"cl_{tenant.slug[:20]}_{uuid.uuid4().hex[:8]}"
    order_id = await svc.create_order(
        amount, receipt, {"tenant_id": str(tenant.id), "firm": tenant.name[:200], "plan": body.plan, "cycle": body.cycle}
    )
    payment = Payment(
        id=uuid.uuid4(),
        tenant_id=tenant.id,
        plan=body.plan,
        cycle=body.cycle,
        amount_paise=amount,
        gst_paise=svc.gst_part(amount),
        order_id=order_id,
        buyer_gstin=gstin,
        created_by_id=admin.id,
    )
    db.add(payment)
    await audit(db, admin, "billing.checkout", "payment", payment.id, {"plan": body.plan, "cycle": body.cycle, "amount": amount}, request)
    await db.flush()
    plan = svc.PLANS[body.plan]
    return {
        "mode": svc.mode(),
        "key_id": settings.RAZORPAY_KEY_ID or "mock",
        "order_id": order_id,
        "amount": amount,
        "currency": "INR",
        "name": "Court Life",
        "description": f"{plan.name} plan - {body.cycle}",
        "prefill": {"name": admin.full_name, "email": admin.email or tenant.contact_email or "", "contact": admin.phone or ""},
    }


@router.post("/verify")
async def verify(body: VerifyIn, admin: FirmAdmin, db: DB, request: Request):
    payment = (
        await db.execute(select(Payment).where(Payment.order_id == body.order_id, Payment.tenant_id == admin.tenant_id))
    ).scalar_one_or_none()
    if not payment:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")
    if not svc.checkout_signature_ok(body.order_id, body.payment_id, body.signature):
        payment.error = "signature mismatch"
        await db.flush()
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "We could not confirm this payment. If money was deducted, it will be confirmed automatically within a few minutes.",
        )
    method = await svc.fetch_payment_method(body.payment_id)
    if await svc.mark_paid(db, payment, body.payment_id, method):
        await audit(db, admin, "billing.paid", "payment", payment.id, {"invoice": payment.invoice_no}, request)
    return await _overview(db, await db.get(Tenant, admin.tenant_id))


@router.post("/webhook", include_in_schema=False)
async def webhook(request: Request, db: DB):
    raw = await request.body()
    if not svc.webhook_signature_ok(raw, request.headers.get("X-Razorpay-Signature")):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "bad signature")
    try:
        event = json.loads(raw)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "bad payload") from e
    kind = event.get("event", "")
    pay = ((event.get("payload") or {}).get("payment") or {}).get("entity") or {}
    order_id = pay.get("order_id") or (((event.get("payload") or {}).get("order") or {}).get("entity") or {}).get("id")
    if not order_id:
        return {"ok": True, "ignored": kind}
    payment = (await db.execute(select(Payment).where(Payment.order_id == order_id))).scalar_one_or_none()
    if not payment:
        return {"ok": True, "ignored": "unknown order"}
    if kind in ("payment.captured", "order.paid") and pay.get("id"):
        if await svc.mark_paid(db, payment, pay["id"], pay.get("method")):
            await audit(
                db,
                None,
                "billing.paid",
                "payment",
                payment.id,
                {"invoice": payment.invoice_no, "via": "webhook"},
                tenant_id=payment.tenant_id,
            )
            log.info("billing: plan activated by webhook for tenant %s", payment.tenant_id)
    elif kind == "payment.failed" and payment.status != "paid":
        payment.error = (pay.get("error_description") or "payment failed")[:500]
        payment.status = "failed"
    await db.flush()
    return {"ok": True}


@router.get("/payments/{payment_id}/invoice")
async def invoice(payment_id: uuid.UUID, user: Staff, db: DB):
    payment = await db.get(Payment, payment_id)
    if not payment or payment.status != "paid" or (user.role != Role.SUPER_ADMIN and payment.tenant_id != user.tenant_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invoice not found")
    if user.role not in (Role.FIRM_ADMIN, Role.SUPER_ADMIN):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the firm admin can download invoices")
    tenant = await db.get(Tenant, payment.tenant_id)
    pdf = svc.invoice_pdf(payment, tenant)
    name = (payment.invoice_no or "invoice").replace("/", "-")
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})
