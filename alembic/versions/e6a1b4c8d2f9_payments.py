"""payments (Razorpay subscription billing)

Revision ID: e6a1b4c8d2f9
Revises: d5f9a2b3c7e8
Create Date: 2026-12-12
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from alembic import op

revision = "e6a1b4c8d2f9"
down_revision = "d5f9a2b3c7e8"
branch_labels = None
depends_on = None

UUID = PG_UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "payments",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("tenant_id", UUID, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("plan", sa.String(30), nullable=False),
        sa.Column("cycle", sa.String(10), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("gst_paise", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("currency", sa.String(3), nullable=False, server_default="INR"),
        sa.Column("status", sa.String(20), nullable=False, server_default="created"),
        sa.Column("provider", sa.String(20), nullable=False, server_default="razorpay"),
        sa.Column("order_id", sa.String(64), nullable=False),
        sa.Column("payment_id", sa.String(64)),
        sa.Column("method", sa.String(30)),
        sa.Column("period_start", sa.Date()),
        sa.Column("period_end", sa.Date()),
        sa.Column("invoice_no", sa.String(40)),
        sa.Column("buyer_gstin", sa.String(20)),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.Column("created_by_id", UUID, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_payments_tenant_id", "payments", ["tenant_id"])
    op.create_index("ix_payments_status", "payments", ["status"])
    op.create_index("ix_payments_order_id", "payments", ["order_id"], unique=True)
    op.create_index("ix_payments_payment_id", "payments", ["payment_id"])
    op.create_unique_constraint("uq_payments_invoice_no", "payments", ["invoice_no"])


def downgrade() -> None:
    op.drop_table("payments")
