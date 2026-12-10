"""A reply of hers knows who it answered, in a group too (PLAN_PEOPLE_P3.md review): a delivered reply keeps only the
promises to that person in that conversation, whichever way it's found to be sent.

Revision ID: f3c8e5b1a7d2
Revises: e2b7d4a9c1f6
Create Date: 2026-12-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f3c8e5b1a7d2"
down_revision = "e2b7d4a9c1f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("phone_outbound", sa.Column("recipient_person_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key("fk_phone_outbound_recipient", "phone_outbound", "phone_people", ["recipient_person_id"],
                          ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint("fk_phone_outbound_recipient", "phone_outbound", type_="foreignkey")
    op.drop_column("phone_outbound", "recipient_person_id")
