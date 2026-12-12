"""Subscription billing: plans, trial/expiry status, plan limits, Razorpay orders and GST invoices.

Prices are GST-inclusive and live in PLANS below, so changing a price is a one-line edit.
A firm with no subscription_ends_at is "managed" (onboarded by the platform admin, billed
offline): it never sees limits or payment prompts.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import httpx
from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.timeutil import today_local
from app.models import CallAttempt, Case, Payment, Tenant, User
from app.models.enums import Role

STAFF_ROLES = (Role.FIRM_ADMIN, Role.LAWYER, Role.JUNIOR_ADVOCATE)
CYCLE_DAYS = {"monthly": 30, "yearly": 365}
TRIAL_PLAN = "small_firm"


@dataclass(frozen=True)
class PlanDef:
    key: str
    name: str
    tagline: str
    monthly_paise: int
    yearly_paise: int
    max_staff: int
    max_cases: int
    calls_per_month: int
    features: tuple[str, ...]


PLANS: dict[str, PlanDef] = {
    "individual": PlanDef(
        "individual",
        "Solo",
        "For an advocate with a clerk or junior",
        299_00,
        2_499_00,
        3,
        300,
        200,
        ("Up to 3 team members", "300 cases", "200 reminder calls a month", "Client updates in their language", "Deadline tracker"),
    ),
    "small_firm": PlanDef(
        "small_firm",
        "Firm",
        "For growing chambers and firms",
        999_00,
        9_999_00,
        10,
        2000,
        1000,
        ("Up to 10 team members", "2,000 cases", "1,000 reminder calls a month", "Bulk case import", "Everything in Solo"),
    ),
    "professional": PlanDef(
        "professional",
        "Professional",
        "For larger firms",
        2_499_00,
        24_999_00,
        25,
        10000,
        3000,
        ("Up to 25 team members", "10,000 cases", "3,000 reminder calls a month", "Priority support", "Everything in Firm"),
    ),
}


def plan_payload() -> list[dict]:
    out = []
    for p in PLANS.values():
        out.append(
            {
                "key": p.key,
                "name": p.name,
                "tagline": p.tagline,
                "monthly": p.monthly_paise / 100,
                "yearly": p.yearly_paise / 100,
                "yearly_saving": round((p.monthly_paise * 12 - p.yearly_paise) / 100),
                "max_staff": p.max_staff,
                "max_cases": p.max_cases,
                "calls_per_month": p.calls_per_month,
                "features": list(p.features),
            }
        )
    return out


def price_paise(plan: str, cycle: str) -> int:
    p = PLANS[plan]
    return p.yearly_paise if cycle == "yearly" else p.monthly_paise


def gst_part(total_paise: int) -> int:
    """GST contained in a GST-inclusive amount."""
    r = settings.BILLING_GST_RATE
    return round(total_paise * r / (100 + r)) if r > 0 else 0


# ------------------------------------------------------------------ status & limits
def subscription_state(tenant: Tenant, today: date | None = None) -> dict:
    today = today or today_local()
    ends = tenant.subscription_ends_at
    trial = bool((tenant.settings or {}).get("billing_trial"))
    if ends is None:
        state = "managed"
    elif ends < today:
        state = "expired"
    elif trial:
        state = "trial"
    else:
        state = "active"
    days_left = (ends - today).days if ends else None
    plan_key = TRIAL_PLAN if state == "trial" else tenant.plan
    return {"state": state, "ends_on": ends, "days_left": days_left, "plan": tenant.plan, "limits_plan": plan_key}


def limits_for(tenant: Tenant) -> PlanDef | None:
    st = subscription_state(tenant)
    if st["state"] == "managed":
        return None
    return PLANS.get(st["limits_plan"]) or PLANS[TRIAL_PLAN]


async def usage(db: AsyncSession, tenant_id: uuid.UUID) -> dict:
    cases = (await db.execute(select(func.count(Case.id)).where(Case.tenant_id == tenant_id))).scalar() or 0
    staff = (
        await db.execute(
            select(func.count(User.id)).where(User.tenant_id == tenant_id, User.role.in_(STAFF_ROLES), User.is_active.is_(True))
        )
    ).scalar() or 0
    month_start = datetime.combine(today_local().replace(day=1), datetime.min.time(), tzinfo=UTC)
    calls = (
        await db.execute(
            select(func.count(CallAttempt.id)).where(CallAttempt.tenant_id == tenant_id, CallAttempt.created_at >= month_start)
        )
    ).scalar() or 0
    return {"cases": cases, "staff": staff, "calls_this_month": calls}


async def ensure_can_add(db: AsyncSession, tenant_id: uuid.UUID, what: str, n: int = 1) -> None:
    """Raise 402 when billing enforcement is on and the firm is expired or at its plan limit.
    `what` is "cases" or "staff"."""
    if not settings.BILLING_ENFORCE:
        return
    tenant = await db.get(Tenant, tenant_id)
    st = subscription_state(tenant)
    if st["state"] == "managed":
        return
    if st["state"] == "expired":
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "Your Court Life plan has expired. Please renew it in Billing to continue.")
    plan = limits_for(tenant)
    u = await usage(db, tenant_id)
    if what == "cases" and u["cases"] + n > plan.max_cases:
        raise HTTPException(
            status.HTTP_402_PAYMENT_REQUIRED,
            f"Your {plan.name} plan allows {plan.max_cases:,} cases. Please upgrade in Billing to add more.",
        )
    if what == "staff" and u["staff"] + n > plan.max_staff:
        raise HTTPException(
            status.HTTP_402_PAYMENT_REQUIRED,
            f"Your {plan.name} plan allows {plan.max_staff} team members. Please upgrade in Billing to add more.",
        )


def start_trial(tenant: Tenant) -> None:
    tenant.plan = TRIAL_PLAN
    tenant.subscription_ends_at = today_local() + timedelta(days=settings.BILLING_TRIAL_DAYS)
    tenant.settings = {**(tenant.settings or {}), "billing_trial": True}


# ------------------------------------------------------------------ Razorpay
def mode() -> str:
    k = settings.RAZORPAY_KEY_ID
    if not k or not settings.RAZORPAY_KEY_SECRET:
        return "mock"
    return "live" if k.startswith("rzp_live_") else "test"


async def create_order(amount_paise: int, receipt: str, notes: dict) -> str:
    if mode() == "mock":
        if settings.ENVIRONMENT == "production":
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Online payment is not set up yet. Please contact support.")
        return f"order_mock_{secrets.token_hex(7)}"
    auth = base64.b64encode(f"{settings.RAZORPAY_KEY_ID}:{settings.RAZORPAY_KEY_SECRET}".encode()).decode()
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(
                "https://api.razorpay.com/v1/orders",
                headers={"Authorization": f"Basic {auth}"},
                json={"amount": amount_paise, "currency": "INR", "receipt": receipt[:40], "notes": notes},
            )
    except httpx.HTTPError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Could not reach the payment gateway. Please try again.") from e
    if r.status_code >= 300:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The payment gateway refused the order. Please try again or contact support.")
    return r.json()["id"]


async def fetch_payment_method(payment_id: str) -> str | None:
    if mode() == "mock":
        return "upi"
    auth = base64.b64encode(f"{settings.RAZORPAY_KEY_ID}:{settings.RAZORPAY_KEY_SECRET}".encode()).decode()
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"https://api.razorpay.com/v1/payments/{payment_id}", headers={"Authorization": f"Basic {auth}"})
        return r.json().get("method") if r.status_code < 300 else None
    except httpx.HTTPError:
        return None


def _hmac(secret: str, msg: bytes) -> str:
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def checkout_signature_ok(order_id: str, payment_id: str, signature: str) -> bool:
    if mode() == "mock":
        return settings.ENVIRONMENT != "production" and signature == "mock"
    expected = _hmac(settings.RAZORPAY_KEY_SECRET, f"{order_id}|{payment_id}".encode())
    return hmac.compare_digest(expected, signature or "")


def webhook_signature_ok(body: bytes, signature: str | None) -> bool:
    if not settings.RAZORPAY_WEBHOOK_SECRET:
        return False
    return hmac.compare_digest(_hmac(settings.RAZORPAY_WEBHOOK_SECRET, body), signature or "")


# ------------------------------------------------------------------ activation
def _fy(d: date) -> str:
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y}-{str(y + 1)[-2:]}"


async def _next_invoice_no(db: AsyncSession, d: date) -> str:
    prefix = f"CL/{_fy(d)}/"
    n = (await db.execute(select(func.count(Payment.id)).where(Payment.invoice_no.like(prefix + "%")))).scalar() or 0
    return f"{prefix}{n + 1:05d}"


async def mark_paid(db: AsyncSession, payment: Payment, payment_id: str, method: str | None = None) -> bool:
    """Idempotent: activates/extends the firm's plan once per order. Returns True if newly paid."""
    if payment.status == "paid":
        return False
    tenant = await db.get(Tenant, payment.tenant_id, with_for_update=True)
    today = today_local()
    st = subscription_state(tenant, today)
    # Renewals extend from the current end date; trials, expired firms and plan changes start today.
    if st["state"] == "active" and tenant.plan == payment.plan and tenant.subscription_ends_at:
        start = tenant.subscription_ends_at + timedelta(days=1)
    else:
        start = today
    end = start + timedelta(days=CYCLE_DAYS[payment.cycle] - 1)
    plan = PLANS[payment.plan]
    tenant.plan = payment.plan
    tenant.subscription_ends_at = end
    tenant.monthly_call_allowance = plan.calls_per_month
    tenant.settings = {**(tenant.settings or {}), "billing_trial": False}
    if tenant.status != "active":
        tenant.status = "active"
    payment.status = "paid"
    payment.payment_id = payment_id
    payment.method = method
    payment.paid_at = datetime.now(UTC)
    payment.period_start, payment.period_end = start, end
    payment.invoice_no = await _next_invoice_no(db, today)
    payment.error = None
    await db.flush()
    return True


# ------------------------------------------------------------------ invoice PDF
def _rs(paise: int) -> str:
    return f"Rs. {paise / 100:,.2f}"


def invoice_pdf(payment: Payment, tenant: Tenant) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    w, h = A4
    x0, y = 20 * mm, h - 22 * mm
    taxed = bool(settings.BILLING_SELLER_GSTIN) and payment.gst_paise > 0
    c.setFont("Helvetica-Bold", 18)
    c.drawString(x0, y, "TAX INVOICE" if taxed else "PAYMENT RECEIPT")
    c.setFont("Helvetica", 9)
    c.drawRightString(w - x0, y, f"Invoice no: {payment.invoice_no}")
    c.drawRightString(w - x0, y - 12, f"Date: {(payment.paid_at or payment.created_at).astimezone(UTC).date().strftime('%d-%m-%Y')}")

    y -= 30
    c.setFont("Helvetica-Bold", 10)
    c.drawString(x0, y, settings.BILLING_SELLER_NAME)
    c.setFont("Helvetica", 9)
    yy = y - 12
    for line in [
        *(settings.BILLING_SELLER_ADDRESS or "").split("\n"),
        settings.BILLING_SELLER_EMAIL,
        f"GSTIN: {settings.BILLING_SELLER_GSTIN}" if settings.BILLING_SELLER_GSTIN else "",
    ]:
        if line.strip():
            c.drawString(x0, yy, line.strip())
            yy -= 11

    bx = w / 2 + 5 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(bx, y, "Billed to")
    c.setFont("Helvetica", 9)
    yb = y - 12
    for line in [
        tenant.name,
        *(tenant.address or "").split("\n"),
        tenant.contact_email or "",
        tenant.contact_phone or "",
        f"GSTIN: {payment.buyer_gstin}" if payment.buyer_gstin else "",
    ]:
        if line and line.strip():
            c.drawString(bx, yb, line.strip()[:60])
            yb -= 11

    y = min(yy, yb) - 18
    c.setFillColor(colors.HexColor("#EEF2FF"))
    c.rect(x0, y - 4, w - 2 * x0, 16, stroke=0, fill=1)
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(x0 + 4, y, "Description")
    c.drawString(x0 + 95 * mm, y, "SAC")
    c.drawString(x0 + 115 * mm, y, "Period")
    c.drawRightString(w - x0 - 4, y, "Amount")
    y -= 18
    plan = PLANS.get(payment.plan)
    c.setFont("Helvetica", 9)
    c.drawString(x0 + 4, y, f"Court Life {plan.name if plan else payment.plan} plan ({payment.cycle})")
    c.drawString(x0 + 95 * mm, y, "998314")
    period = f"{payment.period_start:%d-%m-%Y} to {payment.period_end:%d-%m-%Y}" if payment.period_start and payment.period_end else "-"
    c.drawString(x0 + 115 * mm, y, period)
    base = payment.amount_paise - payment.gst_paise if taxed else payment.amount_paise
    c.drawRightString(w - x0 - 4, y, _rs(base))
    y -= 8
    c.line(x0, y, w - x0, y)
    y -= 14
    rows = []
    if taxed:
        rows.append((f"GST @ {settings.BILLING_GST_RATE:g}%", _rs(payment.gst_paise)))
    rows.append(("Total paid", _rs(payment.amount_paise)))
    for i, (label, val) in enumerate(rows):
        c.setFont("Helvetica-Bold" if i == len(rows) - 1 else "Helvetica", 10 if i == len(rows) - 1 else 9)
        c.drawString(x0 + 115 * mm, y, label)
        c.drawRightString(w - x0 - 4, y, val)
        y -= 14
    y -= 10
    c.setFont("Helvetica", 8.5)
    c.setFillColor(colors.HexColor("#475569"))
    for line in [
        f"Paid online via Razorpay ({payment.method or 'online'}). Payment ID: {payment.payment_id or '-'}",
        "Amounts are inclusive of GST." if taxed else "",
        "This is a computer-generated document and does not need a signature.",
    ]:
        if line:
            c.drawString(x0, y, line)
            y -= 11
    c.showPage()
    c.save()
    return buf.getvalue()
