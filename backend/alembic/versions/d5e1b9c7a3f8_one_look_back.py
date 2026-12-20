"""One look back (PLAN_MEMORY_SIMPLE.md, step 1): one claim per stretch of a chat, carried out in steps.

- ``memory_writes`` stays the one claim and gains how far it got: ``step`` (the one to run next; ``attempts``, the
  lease and the backoff are that step's) and ``steps`` (each finished one: how it ended, its attempts, what it kept).
  At most one claim open per conversation, so a stretch is never read before the one it continues, nor by two workers.
- ``conversation_reviews`` becomes the second step's result: ``write_id``, the claim it came from. A phone review no
  longer needs a ``claim_key``.
- Everything said so far counts as looked back on, by both steps: open claims are closed, and whatever either of the
  two old processes hadn't reached is marked ``backlog``, so nothing one of them had finished is done twice.

Revision ID: d5e1b9c7a3f8
Revises: b4f8d2e6a9c1
Create Date: 2026-12-19
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d5e1b9c7a3f8"
down_revision = "b4f8d2e6a9c1"
branch_labels = None
depends_on = None

OPEN = "status IN ('pending', 'running')"


def upgrade() -> None:
    op.add_column("memory_writes", sa.Column("step", sa.String(24), nullable=True))
    op.add_column("memory_writes", sa.Column("steps", postgresql.JSONB, nullable=False,
                                             server_default=sa.text("'{}'::jsonb")))
    op.execute(f"UPDATE memory_writes SET status = 'backlog', claim_token = NULL, lease_expires_at = NULL, "
               f"finished_at = now() WHERE {OPEN}")
    op.execute("""
        INSERT INTO memory_writes (id, user_id, conversation_id, from_sequence, through_sequence, status, finished_at)
        SELECT gen_random_uuid(), c.user_id, c.id, coalesce(w.through, 0) + 1, c.last_message_sequence, 'backlog', now()
        FROM conversations c
        LEFT JOIN (SELECT conversation_id, max(through_sequence) AS through FROM memory_writes
                   WHERE conversation_id IS NOT NULL GROUP BY conversation_id) w ON w.conversation_id = c.id
        WHERE c.last_message_sequence > coalesce(w.through, 0)
    """)
    op.create_index("uq_memory_writes_app_open", "memory_writes", ["conversation_id"], unique=True,
                    postgresql_where=sa.text(f"conversation_id IS NOT NULL AND {OPEN}"))
    op.create_index("uq_memory_writes_phone_open", "memory_writes", ["user_id", "phone_conversation_id"], unique=True,
                    postgresql_where=sa.text(f"phone_conversation_id IS NOT NULL AND {OPEN}"))

    op.add_column("conversation_reviews", sa.Column(
        "write_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("memory_writes.id", ondelete="SET NULL"),
        nullable=True))
    op.create_index("uq_conversation_reviews_write", "conversation_reviews", ["write_id"], unique=True)
    op.drop_constraint("ck_conversation_reviews_source", "conversation_reviews", type_="check")
    op.create_check_constraint(
        "ck_conversation_reviews_source", "conversation_reviews",
        "(source = 'app' AND conversation_id IS NOT NULL AND through_sequence IS NOT NULL) "
        "OR (source = 'phone' AND phone_conversation_id IS NOT NULL)")


def downgrade() -> None:
    op.execute("UPDATE conversation_reviews SET claim_key = replace(id::text, '-', '') "
               "WHERE source = 'phone' AND claim_key IS NULL")
    op.drop_constraint("ck_conversation_reviews_source", "conversation_reviews", type_="check")
    op.create_check_constraint(
        "ck_conversation_reviews_source", "conversation_reviews",
        "(source = 'app' AND conversation_id IS NOT NULL AND through_sequence IS NOT NULL) "
        "OR (source = 'phone' AND phone_conversation_id IS NOT NULL AND claim_key IS NOT NULL)")
    op.drop_index("uq_conversation_reviews_write", table_name="conversation_reviews")
    op.drop_column("conversation_reviews", "write_id")
    op.drop_index("uq_memory_writes_phone_open", table_name="memory_writes")
    op.drop_index("uq_memory_writes_app_open", table_name="memory_writes")
    op.drop_column("memory_writes", "steps")
    op.drop_column("memory_writes", "step")
