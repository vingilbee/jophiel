"""What the photos on a message show: ``chat_messages.photo_notes``, ``{image_id: {"text", "tries", "next"}}``, written in
the background (services/photos.py) and matched by transcript search (``search_tsv`` made again over both). Messages
from before keep null: their photos aren't described, only opened by id.

Revision ID: b7d3e9a1f5c2
Revises: a2c6e8f1d4b7
"""
from __future__ import annotations

from alembic import op

revision = "b7d3e9a1f5c2"
down_revision = "a2c6e8f1d4b7"
branch_labels = None
depends_on = None

HEARD = ("to_tsvector('english'::regconfig, CASE WHEN heard_chars IS NULL THEN content "
         "ELSE left(content, heard_chars) END)")


def _search(expression: str) -> None:
    op.execute("ALTER TABLE chat_messages DROP COLUMN search_tsv")  # its index goes with it
    op.execute(f"ALTER TABLE chat_messages ADD COLUMN search_tsv TSVECTOR GENERATED ALWAYS AS ({expression}) STORED")
    op.execute("CREATE INDEX ix_chat_messages_search ON chat_messages USING gin (search_tsv)")


def upgrade() -> None:
    op.execute("ALTER TABLE chat_messages ADD COLUMN photo_notes JSONB")
    _search(HEARD + " || COALESCE(to_tsvector('english'::regconfig, photo_notes), ''::tsvector)")
    op.execute("CREATE INDEX ix_chat_messages_photo_notes ON chat_messages (created_at) "
               "WHERE photo_notes IS NOT NULL")


def downgrade() -> None:
    _search(HEARD)
    op.execute("DROP INDEX ix_chat_messages_photo_notes")
    op.execute("ALTER TABLE chat_messages DROP COLUMN photo_notes")
