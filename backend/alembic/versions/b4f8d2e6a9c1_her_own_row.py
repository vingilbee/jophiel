"""Her own row in the people table (PLAN_HER_LIFE.md, piece 1): ``memory_entities.is_self``.

One per account, beside the owner's: kind ``person``, named Jophiel, its id fixed from the account's
(``models.self_id``: uuid5 of the user id), so code finds it with no lookup. Every memory already says who it's about;
she becomes one more person it can be about. Nothing about her is backfilled: she has no past (agreed 2).

Revision ID: b4f8d2e6a9c1
Revises: a7c3e9f2d5b8
Create Date: 2026-12-11
"""
from __future__ import annotations

import uuid

import sqlalchemy as sa
from alembic import op

revision = "b4f8d2e6a9c1"
down_revision = "a7c3e9f2d5b8"
branch_labels = None
depends_on = None

# The same namespace as app/db/models.py SELF_NAMESPACE (copied: a migration never imports the app's models).
SELF_NAMESPACE = uuid.UUID("6f1d3c2a-8e4b-4f7a-9c5d-2b8e1a4f6c3d")


def upgrade() -> None:
    op.add_column("memory_entities", sa.Column("is_self", sa.Boolean(), nullable=False, server_default="false"))
    op.create_check_constraint("ck_memory_entities_self", "memory_entities",
                               "NOT is_self OR (kind = 'person' AND NOT is_owner)")
    op.create_index("uq_memory_entities_self", "memory_entities", ["user_id"], unique=True,
                    postgresql_where=sa.text("is_self"))
    connection = op.get_bind()
    for (user_id,) in connection.execute(sa.text("SELECT id FROM users")):
        connection.execute(sa.text(
            "INSERT INTO memory_entities (id, user_id, kind, name, status, metadata, is_self) "
            "VALUES (:id, :user_id, 'person', 'Jophiel', 'active', '{\"names\": [\"Jophiel\"]}'::jsonb, true) "
            "ON CONFLICT (id) DO NOTHING"), {"id": uuid.uuid5(SELF_NAMESPACE, str(user_id)), "user_id": user_id})


def downgrade() -> None:
    # What was kept about her goes with her row (facts and episodes point at it; their entity is set to null).
    op.execute("DELETE FROM semantic_memories WHERE entity_id IN (SELECT id FROM memory_entities WHERE is_self)")
    op.execute("DELETE FROM episodic_memories WHERE entity_id IN (SELECT id FROM memory_entities WHERE is_self)")
    op.execute("DELETE FROM memory_entities WHERE is_self")
    op.drop_index("uq_memory_entities_self", table_name="memory_entities")
    op.drop_constraint("ck_memory_entities_self", "memory_entities", type_="check")
    op.drop_column("memory_entities", "is_self")
