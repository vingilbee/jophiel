"""her conversation reviewer: notes on how she talks and on the user, and her reviews of each conversation

``practice_notes.kind`` gains ``talk`` (her own habits with this person) and ``person`` (what she's learned about
them), kept on surface ``conversation``. ``conversation_reviews`` holds one row per reviewed stretch of a
conversation (services/conversation_review.py); a stretch is the messages after the newest row's
``through_sequence``. Every existing conversation is marked reviewed up to now (``outcome`` ``backlog``): reviews
start with what's said from here on, not with the whole history at once.

Revision ID: c3f8a1d6e9b2
Revises: a9c3e7f1b5d4
Create Date: 2026-11-30
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c3f8a1d6e9b2"
down_revision = "a9c3e7f1b5d4"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint("ck_practice_notes_kind", "practice_notes", type_="check")
    op.create_check_constraint("ck_practice_notes_kind", "practice_notes",
                               "kind IN ('tool', 'strategy', 'thing', 'talk', 'person')")
    op.create_table(
        "conversation_reviews",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("from_sequence", sa.BigInteger(), nullable=False),
        sa.Column("through_sequence", sa.BigInteger(), nullable=False),
        sa.Column("outcome", sa.String(24), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("looking_back", sa.Text(), nullable=True),
        sa.Column("watch", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("changes", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("questions", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("conversation_id", "through_sequence", name="uq_conversation_reviews_through"),
    )
    op.create_index("ix_conversation_reviews_user", "conversation_reviews", ["user_id", "created_at"])
    op.create_index("ix_conversation_reviews_conversation", "conversation_reviews",
                    ["conversation_id", "through_sequence"])
    op.execute("INSERT INTO conversation_reviews (id, user_id, conversation_id, from_sequence, through_sequence, "
               "outcome) SELECT gen_random_uuid(), user_id, id, 0, last_message_sequence, 'backlog' "
               "FROM conversations WHERE last_message_sequence > 0")


def downgrade():
    op.drop_index("ix_conversation_reviews_conversation", table_name="conversation_reviews")
    op.drop_index("ix_conversation_reviews_user", table_name="conversation_reviews")
    op.drop_table("conversation_reviews")
    op.execute("DELETE FROM practice_notes WHERE kind IN ('talk', 'person')")
    op.drop_constraint("ck_practice_notes_kind", "practice_notes", type_="check")
    op.create_check_constraint("ck_practice_notes_kind", "practice_notes", "kind IN ('tool', 'strategy', 'thing')")
