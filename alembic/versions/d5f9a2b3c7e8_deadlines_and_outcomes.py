"""deadlines (limitation tracker) and hearing outcomes

Revision ID: d5f9a2b3c7e8
Revises: c4d8e1f2a6b5
Create Date: 2026-12-06
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "d5f9a2b3c7e8"
down_revision = "c4d8e1f2a6b5"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.add_column("hearings", sa.Column("outcome", sa.String(30), nullable=True))
    op.add_column("hearings", sa.Column("outcome_note", sa.Text(), nullable=True))
    op.add_column("hearings", sa.Column("client_message", sa.Text(), nullable=True))
    op.add_column("hearings", sa.Column("outcome_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("hearings", sa.Column("outcome_by_id", UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    op.add_column("hearings", sa.Column("client_notified_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "deadlines",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("tenant_id", UUID, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("case_id", UUID, sa.ForeignKey("cases.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rule_key", sa.String(40), nullable=False, server_default="custom"),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("from_date", sa.Date(), nullable=True),
        sa.Column("days", sa.Integer(), nullable=True),
        sa.Column("excluded_days", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("legal_basis", sa.String(200), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="open"),
        sa.Column("auto_created", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("reminder_id", UUID, sa.ForeignKey("reminders.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_by_id", UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_deadlines_tenant_id", "deadlines", ["tenant_id"])
    op.create_index("ix_deadlines_case_id", "deadlines", ["case_id"])
    op.create_index("ix_deadlines_due_date", "deadlines", ["due_date"])
    op.create_index("ix_deadlines_status", "deadlines", ["status"])


def downgrade() -> None:
    op.drop_table("deadlines")
    for col in ("client_notified_at", "outcome_by_id", "outcome_at", "client_message", "outcome_note", "outcome"):
        op.drop_column("hearings", col)
