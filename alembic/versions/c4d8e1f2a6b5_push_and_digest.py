"""push notifications, daily digest preferences, app settings

Revision ID: c4d8e1f2a6b5
Revises: b7e2d4f1a9c3
Create Date: 2026-11-19
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "c4d8e1f2a6b5"
down_revision = "b7e2d4f1a9c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("notify_push", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("users", sa.Column("notify_daily_digest", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("users", sa.Column("last_digest_on", sa.Date(), nullable=True))
    op.add_column("notifications", sa.Column("pushed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_notifications_pushed_at", "notifications", ["pushed_at"])
    # existing notifications are history, not news: never push them
    op.execute("UPDATE notifications SET pushed_at = created_at")
    op.create_table(
        "push_subscriptions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("endpoint", sa.Text(), nullable=False, unique=True),
        sa.Column("p256dh", sa.String(200), nullable=False),
        sa.Column("auth", sa.String(100), nullable=False),
        sa.Column("user_agent", sa.String(300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_push_subscriptions_user_id", "push_subscriptions", ["user_id"])
    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(100), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("app_settings")
    op.drop_table("push_subscriptions")
    op.drop_index("ix_notifications_pushed_at", table_name="notifications")
    op.drop_column("notifications", "pushed_at")
    op.drop_column("users", "last_digest_on")
    op.drop_column("users", "notify_daily_digest")
    op.drop_column("users", "notify_push")
