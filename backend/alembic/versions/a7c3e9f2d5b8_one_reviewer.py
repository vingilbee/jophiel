"""One reviewer (PLAN_PEOPLE_P4.md): every look back is a row, per person; watch lines per person; talk and person
notes on one surface.

- ``conversation_reviews``: ``source`` (app / phone), ``phone_conversation_id``, ``claim_key`` (a phone stretch's
  claim: unique per user and conversation), ``people`` (the people it covered, ``memory_entities`` ids, GIN);
  ``conversation_id``, ``from_sequence`` and ``through_sequence`` nullable (a phone stretch has none). Existing rows
  are the app's, about the owner.
- ``person_watch``: what she's still trying to understand about each person, one row per person (the owner's
  backfilled from their newest review).
- ``practice_notes``: talk / person notes all on surface ``conversation``, place = the person's ``memory_entities``
  id (was ``conversation`` for the owner's, ``phone_person`` + the phone person's id for everyone else's).

Revision ID: a7c3e9f2d5b8
Revises: f3c8e5b1a7d2
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a7c3e9f2d5b8"
down_revision = "f3c8e5b1a7d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversation_reviews", sa.Column("source", sa.String(8), nullable=False, server_default="app"))
    op.add_column("conversation_reviews", sa.Column("phone_conversation_id", sa.String(128), nullable=True))
    op.add_column("conversation_reviews", sa.Column("claim_key", sa.String(64), nullable=True))
    op.add_column("conversation_reviews", sa.Column("people", postgresql.ARRAY(postgresql.UUID(as_uuid=True)),
                                                    nullable=False, server_default=sa.text("'{}'::uuid[]")))
    for column in ("conversation_id", "from_sequence", "through_sequence"):
        op.alter_column("conversation_reviews", column, nullable=True)
    op.create_check_constraint(
        "ck_conversation_reviews_source", "conversation_reviews",
        "(source = 'app' AND conversation_id IS NOT NULL AND through_sequence IS NOT NULL) "
        "OR (source = 'phone' AND phone_conversation_id IS NOT NULL AND claim_key IS NOT NULL)")
    op.create_index("uq_conversation_reviews_phone_claim", "conversation_reviews",
                    ["user_id", "phone_conversation_id", "claim_key"], unique=True,
                    postgresql_where=sa.text("phone_conversation_id IS NOT NULL"))
    op.create_index("ix_conversation_reviews_people", "conversation_reviews", ["people"], postgresql_using="gin")
    # Every existing review was the app's: about the owner (whose row in the people table has their user id).
    op.execute("UPDATE conversation_reviews r SET people = ARRAY[r.user_id] "
               "WHERE EXISTS (SELECT 1 FROM memory_entities e WHERE e.id = r.user_id)")

    op.create_table(
        "person_watch",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("person_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("lines", postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("review_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("conversation_reviews.id", ondelete="SET NULL"), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["person_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                                name="fk_person_watch_person", ondelete="CASCADE"),
    )
    op.execute("""
        INSERT INTO person_watch (user_id, person_id, lines, review_id, updated_at)
        SELECT newest.user_id, newest.user_id, newest.watch, newest.id, newest.created_at
        FROM (SELECT DISTINCT ON (r.user_id) r.user_id, r.watch, r.id, r.created_at
              FROM conversation_reviews r
              WHERE r.outcome = 'reviewed'
              ORDER BY r.user_id, r.created_at DESC) newest  -- the newest review decides, an empty watch included
        JOIN memory_entities e ON e.id = newest.user_id
    """)

    op.execute("UPDATE practice_notes SET surface = 'conversation', place = person_id::text "
               "WHERE kind IN ('talk', 'person') AND surface IN ('conversation', 'phone_person') "
               "AND person_id IS NOT NULL")


def downgrade() -> None:
    op.execute("""
        UPDATE practice_notes n SET surface = 'phone_person', place = p.id::text
        FROM phone_people p
        WHERE n.kind IN ('talk', 'person') AND n.surface = 'conversation' AND p.entity_id = n.person_id
          AND n.person_id <> n.user_id
    """)
    op.execute("UPDATE practice_notes SET place = 'conversation' "
               "WHERE kind IN ('talk', 'person') AND surface = 'conversation'")
    op.drop_table("person_watch")
    op.execute("DELETE FROM conversation_reviews WHERE source = 'phone'")
    op.drop_index("ix_conversation_reviews_people", table_name="conversation_reviews")
    op.drop_index("uq_conversation_reviews_phone_claim", table_name="conversation_reviews")
    op.drop_constraint("ck_conversation_reviews_source", "conversation_reviews", type_="check")
    for column in ("conversation_id", "from_sequence", "through_sequence"):
        op.alter_column("conversation_reviews", column, nullable=False)
    for column in ("people", "claim_key", "phone_conversation_id", "source"):
        op.drop_column("conversation_reviews", column)
