"""case_imports: bulk CNR import batches and their rows

Revision ID: b7e2d4f1a9c3
Revises: a3f1c9e2b7d4
Create Date: 2026-11-19
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "b7e2d4f1a9c3"
down_revision = "a3f1c9e2b7d4"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "case_imports",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("tenant_id", UUID, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by_id", UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("source_name", sa.String(300), nullable=True),
        sa.Column("lead_lawyer_id", UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sync_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_case_imports_tenant_id", "case_imports", ["tenant_id"])
    op.create_table(
        "case_import_items",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("import_id", UUID, sa.ForeignKey("case_imports.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tenant_id", UUID, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("cnr", sa.String(16), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("case_id", UUID, sa.ForeignKey("cases.id", ondelete="SET NULL"), nullable=True),
        sa.Column("title", sa.String(500), nullable=True),
        sa.Column("message", sa.String(500), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_try_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_case_import_items_import_id", "case_import_items", ["import_id"])
    op.create_index("ix_case_import_items_status", "case_import_items", ["status"])
    op.create_index("ix_case_import_items_next_try_at", "case_import_items", ["next_try_at"])


def downgrade() -> None:
    op.drop_table("case_import_items")
    op.drop_table("case_imports")
