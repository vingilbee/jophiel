"""What a note rests on (2026-11-28).

``practice_notes.basis``: ``seen`` (play, the game's own screens, the user's word: every note so far) or ``general``
(a note on a thing in a game from what the model knows of the game, not yet seen in play; always to_try, and play
rewrites it as seen or removes it; app/ai/strategy.check_things).

Revision ID: f8a2c5e9b1d3
Revises: e6c3a9f1d4b8
"""
import sqlalchemy as sa
from alembic import op

revision = "f8a2c5e9b1d3"
down_revision = "e6c3a9f1d4b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("practice_notes", sa.Column("basis", sa.String(8), nullable=False, server_default="seen"))
    op.create_check_constraint("ck_practice_notes_basis", "practice_notes", "basis IN ('seen', 'general')")


def downgrade() -> None:
    op.drop_constraint("ck_practice_notes_basis", "practice_notes", type_="check")
    op.drop_column("practice_notes", "basis")
