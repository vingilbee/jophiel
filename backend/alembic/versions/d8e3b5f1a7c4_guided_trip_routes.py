"""Live guidance by GPS (PLAN_GPS_GUIDANCE.md, step 2): a trip's lines belong to the steps of Google's route.

Revision ID: d8e3b5f1a7c4
Revises: c7d2a9e4f1b6
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d8e3b5f1a7c4"
down_revision = "c7d2a9e4f1b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("guided_trips", sa.Column("guided_by", sa.String(8), nullable=False, server_default="maps"))
    op.add_column("guided_trips", sa.Column("route_id", sa.String(32), nullable=True))
    op.add_column("guided_trips", sa.Column("route_tries", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("guided_trips", sa.Column("route_write_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint("ck_guided_trips_guided_by", "guided_trips", "guided_by IN ('maps', 'coming', 'route')")
    op.add_column("guided_trip_lines", sa.Column("route_id", sa.String(32), nullable=True))
    op.add_column("guided_trip_lines", sa.Column("route_step", sa.Integer(), nullable=True))


def downgrade() -> None:
    for name in ("route_step", "route_id"):
        op.drop_column("guided_trip_lines", name)
    op.drop_constraint("ck_guided_trips_guided_by", "guided_trips", type_="check")
    for name in ("route_write_at", "route_tries", "route_id", "guided_by"):
        op.drop_column("guided_trips", name)
