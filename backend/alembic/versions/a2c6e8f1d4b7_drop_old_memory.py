"""Drop the old memory (PLAN_MEMORY_SIMPLE.md, step 2's end): facts became page lines (migration f3b8d6a1c9e4), so
the facts table goes, with the five parts that repaired it (corrections and their fact revisions, what a working item
relied on, disagreements, duplicate checks), the old forgetting and its fences on messages, every ``fact_id`` that
pointed at a fact, a working item's ``premise_conflict_id`` and ``checked_facts``, and the talk / person practice
notes (what she understands of people is on their pages). Nothing reads any of it since step 2. Also
``hands_jobs`` / ``hands_steps``, if a database has them again.

Not reversible: the rows are gone. The downgrade refuses.

Revision ID: a2c6e8f1d4b7
Revises: f3b8d6a1c9e4
"""
from __future__ import annotations

from alembic import op

revision = "a2c6e8f1d4b7"
down_revision = "f3b8d6a1c9e4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # What pointed at a fact: its rows go, then the column. Its multi-column constraints go with the column in
    # Postgres, so they're made again without it.
    op.execute("DELETE FROM memory_evidence WHERE fact_id IS NOT NULL")
    op.execute("DELETE FROM recall_references WHERE fact_id IS NOT NULL")
    op.execute("DELETE FROM recall_reconstruction_sources WHERE fact_id IS NOT NULL")
    op.execute("ALTER TABLE memory_evidence DROP CONSTRAINT IF EXISTS ck_memory_evidence_target")
    op.execute("ALTER TABLE memory_evidence DROP CONSTRAINT IF EXISTS uq_memory_evidence")
    op.execute("ALTER TABLE recall_references DROP CONSTRAINT IF EXISTS ck_recall_references_target")
    op.execute("DROP INDEX IF EXISTS uq_recall_references_supplied")
    op.execute("ALTER TABLE recall_reconstruction_sources "
               "DROP CONSTRAINT IF EXISTS ck_recall_reconstruction_sources_target")
    for table in ("memory_evidence", "recall_references", "recall_reconstruction_sources"):
        op.execute(f"ALTER TABLE {table} DROP COLUMN fact_id")
    op.execute("ALTER TABLE memory_evidence ADD CONSTRAINT ck_memory_evidence_target "
               "CHECK (num_nonnulls(item_id, event_id, entity_id, line_id) = 1)")
    op.execute("ALTER TABLE memory_evidence ADD CONSTRAINT uq_memory_evidence UNIQUE NULLS NOT DISTINCT "
               "(item_id, event_id, entity_id, role, message_id, session_event_id, thought_id, experience_id, "
               "observation_id, line_id)")
    op.execute("ALTER TABLE recall_references ADD CONSTRAINT ck_recall_references_target "
               "CHECK (num_nonnulls(episode_id, event_id, item_id, message_id, line_id) = 1)")
    op.execute("CREATE UNIQUE INDEX uq_recall_references_supplied ON recall_references "
               "(receipt_id, episode_id, event_id, item_id, message_id, line_id) NULLS NOT DISTINCT "
               "WHERE relation = 'supplied'")
    op.execute("ALTER TABLE recall_reconstruction_sources ADD CONSTRAINT ck_recall_reconstruction_sources_target "
               "CHECK (num_nonnulls(episode_id, event_id, item_id, message_id, observation_id, experience_id, "
               "session_event_id, thought_id, line_id) = 1)")

    # A working item's disagreement and the fact revisions it was checked against.
    op.execute("ALTER TABLE working_items DROP CONSTRAINT IF EXISTS fk_working_items_premise_conflict")
    op.execute("DROP INDEX IF EXISTS ix_working_items_premise_conflict")
    op.execute("ALTER TABLE working_items DROP COLUMN premise_conflict_id")
    op.execute("ALTER TABLE working_items DROP COLUMN checked_facts")

    # The fixers' tables, the old forgetting, then the facts.
    for table in ("memory_upkeep_pairs", "memory_forgotten_sources", "memory_forgets", "memory_conflicts",
                  "memory_dependencies", "memory_fact_revisions", "memory_corrections", "semantic_memories"):
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("DROP FUNCTION IF EXISTS memory_corrections_owner_check()")
    # feature/phone-hands's job tables, back in a database that ran that branch again after c1e5a9d3f7b2.
    op.execute("DROP TABLE IF EXISTS hands_steps")
    op.execute("DROP TABLE IF EXISTS hands_jobs")

    # Talk / person notes: pages hold what she understands of people.
    op.execute("DELETE FROM practice_notes WHERE kind IN ('talk', 'person') OR surface = 'conversation'")
    op.execute("ALTER TABLE practice_notes DROP CONSTRAINT IF EXISTS fk_practice_notes_person")
    op.execute("DROP INDEX IF EXISTS ix_practice_notes_person")
    op.execute("ALTER TABLE practice_notes DROP COLUMN person_id")
    op.execute("ALTER TABLE practice_notes DROP CONSTRAINT IF EXISTS ck_practice_notes_kind")
    op.execute("ALTER TABLE practice_notes ADD CONSTRAINT ck_practice_notes_kind "
               "CHECK (kind IN ('tool', 'strategy', 'thing'))")


def downgrade() -> None:
    raise RuntimeError("the old memory's rows are gone: restore a backup from before a2c6e8f1d4b7 instead")
