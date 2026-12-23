"""Every tool call of an evaluation of her mind, kept short: ``mind_evaluations.actions``, a list of ``{"tool",
"args", "result"}`` (app/ai/tool_record.py: main arguments, first line of the answer; never what she types, a
message's words or a screen). Her history shows them on the reply they belong to. ``tools`` stays names only.
Evaluations from before keep an empty list.

Revision ID: c4a9e2f6d8b3
Revises: b7d3e9a1f5c2
"""
from __future__ import annotations

from alembic import op

revision = "c4a9e2f6d8b3"
down_revision = "b7d3e9a1f5c2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE mind_evaluations ADD COLUMN actions JSONB NOT NULL DEFAULT '[]'::jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE mind_evaluations DROP COLUMN actions")
