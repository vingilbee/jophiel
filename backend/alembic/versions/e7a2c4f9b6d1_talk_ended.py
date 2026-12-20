"""When she looks back (PLAN_MEMORY_SIMPLE.md, step 1b): what an evaluation of hers says about it.

- ``mind_evaluations.ended`` / ``ended_through``: she marked that a talk ended (over / new_subject), and its last message (the app conversation's
  sequence, or the phone trail's ``seq``).
- ``mind_evaluations.phone_conversation_id``: the chat on the phone it was with, so a chat she has left is known.

Nothing to backfill: earlier talks end by quiet, as before.

Revision ID: e7a2c4f9b6d1
Revises: d5e1b9c7a3f8
Create Date: 2026-12-19
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "e7a2c4f9b6d1"
down_revision = "d5e1b9c7a3f8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("mind_evaluations", sa.Column("phone_conversation_id", sa.String(128), nullable=True))
    op.add_column("mind_evaluations", sa.Column("ended", sa.String(16), nullable=True))
    op.add_column("mind_evaluations", sa.Column("ended_through", sa.Float(), nullable=True))
    op.create_index("ix_mind_evaluations_ended", "mind_evaluations", ["user_id", "conversation_id"],
                    postgresql_where=sa.text("ended_through IS NOT NULL"))


def downgrade() -> None:
    op.drop_index("ix_mind_evaluations_ended", table_name="mind_evaluations")
    op.drop_column("mind_evaluations", "ended_through")
    op.drop_column("mind_evaluations", "ended")
    op.drop_column("mind_evaluations", "phone_conversation_id")
