"""Her notes on things in a place (2026-11-28).

``practice_notes.kind`` gains ``thing``: one note per kind of thing in a game or app (a building, a trap, a hero, one
of her troops or spells): what it's called, what it looks like, where it turns up, what it did to what, what worked
against it. Her strategy reviewer keeps her own from what play showed (app/ai/strategy.check_things); her planner
and her mind (``read_play_notes``) read them.

Revision ID: e6c3a9f1d4b8
Revises: d1f4b7a2c9e5
"""
from alembic import op

revision = "e6c3a9f1d4b8"
down_revision = "d1f4b7a2c9e5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_practice_notes_kind", "practice_notes", type_="check")
    op.create_check_constraint("ck_practice_notes_kind", "practice_notes", "kind IN ('tool', 'strategy', 'thing')")


def downgrade() -> None:
    op.execute("DELETE FROM practice_notes WHERE kind = 'thing'")
    op.drop_constraint("ck_practice_notes_kind", "practice_notes", type_="check")
    op.create_check_constraint("ck_practice_notes_kind", "practice_notes", "kind IN ('tool', 'strategy')")
