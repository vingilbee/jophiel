"""Her strategy notes and their reviews (2026-11-28).

- ``practice_notes.kind``: ``tool`` (how to use her tools well in a place: every note so far) or ``strategy`` (free
  text on how to play there: what to do against what, in what order). Her planner (``plan_ahead``) reads a place's
  strategy notes; her hands read only its tool notes.
- ``strategy_reviews``: every look back of her strategy reviewer at a stretch of play (services/strategy.py): what
  the play was, how her plans held up against what the screens showed, the user's strategies she used, and what it
  changed. The next review of the same place reads the newest few.

Revision ID: d1f4b7a2c9e5
Revises: c9d2e6a4f8b1
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d1f4b7a2c9e5"
down_revision = "c9d2e6a4f8b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("practice_notes", sa.Column("kind", sa.String(10), nullable=False, server_default="tool"))
    op.create_check_constraint("ck_practice_notes_kind", "practice_notes", "kind IN ('tool', 'strategy')")
    op.create_table(
        "strategy_reviews",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("surface", sa.String(16), nullable=False),
        sa.Column("places", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("planned", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("plan_judgment", sa.Text(), nullable=True),
        sa.Column("user_notes", sa.Text(), nullable=True),
        sa.Column("looking_back", sa.Text(), nullable=True),
        sa.Column("plans", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("changes", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_strategy_reviews_user", "strategy_reviews", ["user_id", "surface", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_strategy_reviews_user", table_name="strategy_reviews")
    op.drop_table("strategy_reviews")
    op.drop_constraint("ck_practice_notes_kind", "practice_notes", type_="check")
    op.drop_column("practice_notes", "kind")
