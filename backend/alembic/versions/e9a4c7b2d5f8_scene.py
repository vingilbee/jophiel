"""Her picture of what's going on (PLAN_AWARENESS.md, step 3): the picture's state and its lines.

Revision ID: e9a4c7b2d5f8
Revises: d8e3b5f1a7c4
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e9a4c7b2d5f8"
down_revision = "d8e3b5f1a7c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    jsonb = postgresql.JSONB
    op.create_table(
        "scenes",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("read", jsonb(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("phone", jsonb(none_as_null=True), nullable=True),
        sa.Column("doing", jsonb(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("her", jsonb(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("zone", sa.String(64), nullable=True),
        sa.Column("next_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "scene_lines",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("part", sa.String(8), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("how", sa.String(16), nullable=False),
        sa.Column("since", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("doubt", sa.Text(), nullable=True),
        sa.Column("doubted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("changes", jsonb(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_why", sa.Text(), nullable=True),
        sa.CheckConstraint("part IN ('people', 'around', 'ahead', 'unknown')", name="ck_scene_lines_part"),
        sa.CheckConstraint("how IN ('told', 'looked_up', 'sensed', 'guessed')", name="ck_scene_lines_how"),
        sa.CheckConstraint("btrim(text) <> ''", name="ck_scene_lines_text"),
        sa.CheckConstraint("(doubt IS NULL) = (doubted_at IS NULL)", name="ck_scene_lines_doubt"),
        sa.CheckConstraint("(ended_at IS NULL) = (ended_why IS NULL)", name="ck_scene_lines_ended"),
        sa.UniqueConstraint("user_id", "number", name="uq_scene_lines_number"),
    )
    op.create_index("ix_scene_lines_open", "scene_lines", ["user_id"], postgresql_where=sa.text("ended_at IS NULL"))
    op.create_index("ix_scene_lines_ended", "scene_lines", ["ended_at"],
                    postgresql_where=sa.text("ended_at IS NOT NULL"))


def downgrade() -> None:
    op.drop_table("scene_lines")
    op.drop_table("scenes")
