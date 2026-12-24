"""Live guidance (services/guidance.py): two steps in a row in the same words, a flicker of Maps' steps, and writing
only for a step that stayed.

Revision ID: c7d2a9e4f1b6
Revises: b3e7c1a9d5f2
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c7d2a9e4f1b6"
down_revision = "b3e7c1a9d5f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("guided_trips", sa.Column("step_repeat", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("guided_trips", sa.Column("before", postgresql.JSONB(), nullable=True))
    op.add_column("guided_trips", sa.Column("write_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for name in ("write_at", "before", "step_repeat"):
        op.drop_column("guided_trips", name)
