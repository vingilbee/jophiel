"""Live guidance (services/guidance.py): the Maps trips she guides and the lines she writes for them ahead of time.

Revision ID: b3e7c1a9d5f2
Revises: d5b1f7a3c9e2
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b3e7c1a9d5f2"
down_revision = "d5b1f7a3c9e2"
branch_labels = None
depends_on = None


def _when(name: str, **kw) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **({"nullable": True} | kw))


def upgrade() -> None:
    op.create_table(
        "guided_trips",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("zone", sa.String(64), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="on"),
        sa.Column("end_reason", sa.String(24), nullable=True),
        sa.Column("step_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("written_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("step_text", sa.Text(), nullable=True),
        sa.Column("distance_text", sa.String(40), nullable=True),
        sa.Column("eta_text", sa.String(80), nullable=True),
        _when("step_at"), _when("missing_since"), _when("rerouted_at"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        _when("started_at", nullable=False, server_default=sa.func.now()), _when("ended_at"),
        sa.CheckConstraint("status IN ('on', 'ended')", name="ck_guided_trips_status"),
    )
    op.create_index("ix_guided_trips_user_id", "guided_trips", ["user_id"])
    op.create_index("uq_guided_trips_on", "guided_trips", ["user_id"], unique=True,
                    postgresql_where=sa.text("status = 'on'"))
    op.create_index("ix_guided_trips_conversation", "guided_trips", ["conversation_id", "started_at"])
    op.create_table(
        "guided_trip_lines",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("trip_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("guided_trips.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("step_seq", sa.Integer(), nullable=True),
        sa.Column("step_text", sa.Text(), nullable=False),
        sa.Column("source", sa.String(8), nullable=False),
        sa.Column("moment", sa.String(8), nullable=False),
        sa.Column("distance_m", sa.Integer(), nullable=False),
        sa.Column("words", sa.Text(), nullable=False),
        sa.Column("cut_in_words", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="making"),
        _when("claimed_at"),
        sa.Column("audio", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("sample_rate", sa.Integer(), nullable=True),
        _when("ready_at"),
        sa.Column("version", sa.String(8), nullable=True),
        sa.Column("heard_chars", sa.Integer(), nullable=True),
        sa.Column("cut_in_on", sa.String(8), nullable=True),
        _when("settled_at"),
        _when("created_at", nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("source IN ('her', 'maps')", name="ck_guided_trip_lines_source"),
        sa.CheckConstraint("moment IN ('soon', 'now')", name="ck_guided_trip_lines_moment"),
        sa.CheckConstraint("status IN ('making', 'ready', 'failed', 'replaced', 'passed', 'played', 'cut', "
                           "'dropped', 'notified')", name="ck_guided_trip_lines_status"),
    )
    op.create_index("ix_guided_trip_lines_trip", "guided_trip_lines", ["trip_id", "created_at"])
    op.create_index("ix_guided_trip_lines_making", "guided_trip_lines", ["created_at"],
                    postgresql_where=sa.text("status = 'making'"))


def downgrade() -> None:
    op.drop_table("guided_trip_lines")
    op.drop_table("guided_trips")
