"""A promise to someone on the phone knows its conversation (PLAN_PEOPLE_P3.md review): only a reply delivered there
keeps it.

Revision ID: e2b7d4a9c1f6
Revises: d9f3b6a1e4c7
Create Date: 2026-12-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "e2b7d4a9c1f6"
down_revision = "d9f3b6a1e4c7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("working_items", sa.Column("phone_conversation_id", sa.String(128), nullable=True))
    op.execute("CREATE INDEX ix_working_items_phone_conversation ON working_items (user_id, phone_conversation_id) "
               "WHERE phone_conversation_id IS NOT NULL AND closed_at IS NULL")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_working_items_phone_conversation")
    op.drop_column("working_items", "phone_conversation_id")
