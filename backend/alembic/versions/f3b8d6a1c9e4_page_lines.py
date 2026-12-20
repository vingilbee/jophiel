"""One page per person (PLAN_MEMORY_SIMPLE.md, step 2): ``page_lines``, what she knows about each person as short
lines, basics and understanding.

Only adds: memory evidence, recall references and reconstruction sources can point at a line (``line_id``). The old
facts, the talk and person notes and the fixers' tables stay until a later migration drops them. Pages start empty:
nothing is converted.

Revision ID: f3b8d6a1c9e4
Revises: e7a2c4f9b6d1
Create Date: 2026-12-19
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f3b8d6a1c9e4"
down_revision = "e7a2c4f9b6d1"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
JSONB = postgresql.JSONB()
EMPTY = sa.text("'[]'::jsonb")
WHEN = sa.DateTime(timezone=True)

# table -> (its "exactly one target" check, the targets before this migration)
TARGETS = {
    "memory_evidence": ("ck_memory_evidence_target", "item_id, event_id, fact_id, entity_id"),
    "recall_references": ("ck_recall_references_target", "fact_id, episode_id, event_id, item_id, message_id"),
    "recall_reconstruction_sources": (
        "ck_recall_reconstruction_sources_target",
        "fact_id, episode_id, event_id, item_id, message_id, observation_id, experience_id, session_event_id, "
        "thought_id"),
}
EVIDENCE = ["item_id", "event_id", "fact_id", "entity_id", "role", "message_id", "session_event_id", "thought_id",
            "experience_id", "observation_id"]
SUPPLIED = ["receipt_id", "fact_id", "episode_id", "event_id", "item_id", "message_id"]


def _uniques(columns: list[str]) -> None:
    """The two uniqueness rules that list every target, with or without ``line_id``."""
    op.drop_constraint("uq_memory_evidence", "memory_evidence", type_="unique")
    op.create_unique_constraint("uq_memory_evidence", "memory_evidence", EVIDENCE + columns,
                                postgresql_nulls_not_distinct=True)
    op.drop_index("uq_recall_references_supplied", table_name="recall_references")
    op.create_index("uq_recall_references_supplied", "recall_references", SUPPLIED + columns, unique=True,
                    postgresql_where=sa.text("relation = 'supplied'"), postgresql_nulls_not_distinct=True)


def upgrade() -> None:
    op.create_table(
        "page_lines",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("user_id", UUID, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity_id", UUID, nullable=False),
        sa.Column("part", sa.String(16), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("normalized_key", sa.String(255), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embedding", JSONB, nullable=True),
        sa.Column("importance", sa.Float(), nullable=False, server_default="0.5"),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(8), nullable=False, server_default="known"),
        sa.Column("source", sa.String(8), nullable=False, server_default="hers"),
        sa.Column("pinned", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("evidence", sa.Text(), nullable=True),
        sa.Column("sides", JSONB, nullable=True),
        sa.Column("history", JSONB, nullable=False, server_default=EMPTY),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("said_at", WHEN, nullable=True),
        sa.Column("expires_at", WHEN, nullable=True),
        sa.Column("historical", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("always_shown", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("created_at", WHEN, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", WHEN, nullable=False, server_default=sa.func.now()),
        sa.Column("time_words", sa.Text(), nullable=True),
        sa.Column("time_start", WHEN, nullable=True),
        sa.Column("time_end", WHEN, nullable=True),
        sa.Column("time_precision", sa.String(16), nullable=True),
        sa.Column("time_inferred", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("time_zone", sa.String(64), nullable=True),
        sa.Column("time_repeats", JSONB, nullable=True),
        sa.Column("time_said_at", WHEN, nullable=True),
        sa.Column("told_by_entity_id", UUID, nullable=True),
        sa.Column("basis", sa.String(8), nullable=False),
        sa.Column("sources", JSONB, nullable=False, server_default=EMPTY),
        sa.Column("let_go_at", WHEN, nullable=True),
        sa.Column("let_go_by", UUID, nullable=True),
        sa.Column("let_go_source", JSONB, nullable=True),
        sa.CheckConstraint("(part = 'basics' AND kind IN ('fact', 'preference', 'goal', 'constraint')) OR "
                           "(part = 'understanding' AND kind IN ('talk', 'person'))", name="ck_page_lines_kind"),
        sa.CheckConstraint("status IN ('known', 'to_try')", name="ck_page_lines_status"),
        sa.CheckConstraint("source IN ('hers', 'user')", name="ck_page_lines_source"),
        sa.CheckConstraint("importance BETWEEN 0 AND 1", name="ck_page_lines_importance"),
        sa.CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_page_lines_confidence"),
        sa.CheckConstraint("btrim(content) <> ''", name="ck_page_lines_content"),
        sa.CheckConstraint("sides IS NULL OR jsonb_array_length(sides) >= 2", name="ck_page_lines_sides"),
        sa.CheckConstraint("(time_start IS NULL) = (time_end IS NULL) AND (time_start IS NULL OR "
                           "time_start < time_end)", name="ck_page_lines_time_bounds"),
        sa.CheckConstraint("time_precision IS NULL OR time_precision IN ('day', 'days', 'week', 'month', 'season', 'year', "
                           "'unknown', 'repeating')",
                           name="ck_page_lines_time_precision"),
        sa.CheckConstraint("(time_words IS NULL) = (time_precision IS NULL) AND (time_words IS NULL) = "
                           "(time_said_at IS NULL) AND (time_words IS NULL OR btrim(time_words) <> '')",
                           name="ck_page_lines_time_words"),
        sa.CheckConstraint("time_start IS NULL OR time_precision <> 'unknown'", name="ck_page_lines_time_unknown"),
        sa.CheckConstraint("(time_repeats IS NOT NULL) = (time_precision IS NOT DISTINCT FROM 'repeating')",
                           name="ck_page_lines_time_repeats"),
        sa.CheckConstraint("basis IN ('said', 'told', 'saw')", name="ck_page_lines_basis"),
        sa.UniqueConstraint("id", "user_id", name="uq_page_lines_id_user"),
        sa.ForeignKeyConstraint(["entity_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                                ondelete="CASCADE", name="fk_page_lines_entity"),
        sa.ForeignKeyConstraint(["told_by_entity_id", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                                ondelete="SET NULL (told_by_entity_id)", name="fk_page_lines_told_by"),
        sa.ForeignKeyConstraint(["let_go_by", "user_id"], ["memory_entities.id", "memory_entities.user_id"],
                                ondelete="SET NULL (let_go_by)", name="fk_page_lines_let_go_by"),
    )
    op.create_index("ix_page_lines_page", "page_lines", ["user_id", "entity_id", "part"])
    op.create_index("ix_page_lines_key", "page_lines", ["user_id", "entity_id", "normalized_key"],
                    postgresql_where=sa.text("normalized_key IS NOT NULL"))
    op.create_index("ix_page_lines_told_by", "page_lines", ["told_by_entity_id"],
                    postgresql_where=sa.text("told_by_entity_id IS NOT NULL"))
    for table, (check, targets) in TARGETS.items():
        op.add_column(table, sa.Column("line_id", UUID, nullable=True))
        op.create_foreign_key(f"fk_{table}_line", table, "page_lines", ["line_id", "user_id"], ["id", "user_id"],
                              ondelete="CASCADE")
        op.create_index(f"ix_{table}_line", table, ["line_id"], postgresql_where=sa.text("line_id IS NOT NULL"))
        op.drop_constraint(check, table, type_="check")
        op.create_check_constraint(check, table, f"num_nonnulls({targets}, line_id) = 1")
    _uniques(["line_id"])


def downgrade() -> None:
    for table in TARGETS:  # what pointed at a line has nothing to point at
        op.execute(f"DELETE FROM {table} WHERE line_id IS NOT NULL")
    _uniques([])
    for table, (check, targets) in TARGETS.items():
        op.drop_constraint(check, table, type_="check")
        op.create_check_constraint(check, table, f"num_nonnulls({targets}) = 1")
        op.drop_index(f"ix_{table}_line", table_name=table)
        op.drop_constraint(f"fk_{table}_line", table, type_="foreignkey")
        op.drop_column(table, "line_id")
    op.drop_table("page_lines")
