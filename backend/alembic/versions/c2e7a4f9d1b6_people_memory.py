"""memory per person: a speaker per message, memories keyed by person, who told her, letting go, the writer's claims

People, phase 2a (PLAN_PEOPLE_P2.md). No behaviour change: the per-turn extractor still writes memories (it fills
the new fields); the stretch writer (services/memory_writer.py) runs in shadow, to its trace only.

- ``chat_messages.speaker_entity_id``: who said it (the owner's row for ``role = user``; null for hers). Backfilled.
- ``semantic_memories`` is unique per ``(user_id, entity_id, normalized_key)`` (nulls not distinct), no longer per
  ``(user_id, normalized_key)``: Theo's and Maya's ``relationship:mom_location`` are two memories.
- ``episodic_memories.entity_id``: who an episode is about (its ``about`` link's entity, else the owner's row).
- On facts and episodes: ``told_by_entity_id`` (who told her; null = she saw it herself), ``basis`` (``said``: about
  themselves; ``told``: someone else told her; ``saw``: she was there), ``sources`` (a list: ``{"app": message id}``
  or ``{"phone": conversation, "event": event id}``). Backfill: told by the owner, ``said`` when about the owner,
  else ``told``, from their source messages; a game episode is ``saw`` with no teller.
- Letting go (``let_go_at`` / ``let_go_by`` / ``let_go_source``) on facts, episodes and working items: kept, never
  deleted; nothing sets them yet (2c).
- ``memory_let_go_requests``: a request to let something go, kept until it's matched to what it covers.
- ``memory_writes``: the stretch writer's claims (one per conversation and ``through``, retried with a lease and
  backoff). Every existing conversation is marked ``backlog`` through its last message, so writing starts from now.

How she knows someone (talked with, or only heard of) is derived from what points at the row (the owner, a phone
person): no column (services/people.py ``known_how``).

``backfill`` is safe to run again. Downgrade drops it all and puts the per-user key back (it fails if two people
already share a key: that data can't be folded back without losing one).

Revision ID: c2e7a4f9d1b6
Revises: b8e3f6a2d9c4
Create Date: 2026-12-05
"""
from alembic import op

revision = "c2e7a4f9d1b6"
down_revision = "b8e3f6a2d9c4"
branch_labels = None
depends_on = None


BACKFILL = [
    # Every user has the owner's row (phase 1 made them; a user made since without one gets it here).
    """
    INSERT INTO memory_entities (id, user_id, kind, name, status, metadata, is_owner)
    SELECT u.id, u.id, 'person', coalesce(nullif(btrim(u.name), ''), 'the owner'), 'active',
           jsonb_build_object('names', jsonb_build_array(coalesce(nullif(btrim(u.name), ''), 'the owner'))), true
    FROM users u
    ON CONFLICT (id) DO NOTHING
    """,
    # The owner said every user message in the app.
    """
    UPDATE chat_messages m SET speaker_entity_id = c.user_id
    FROM conversations c
    WHERE m.conversation_id = c.id AND m.role = 'user' AND m.speaker_entity_id IS NULL
    """,
    "UPDATE semantic_memories SET entity_id = user_id WHERE entity_id IS NULL",
    # Facts: told by the owner, from the message they came from.
    """
    UPDATE semantic_memories SET
        told_by_entity_id = user_id,
        basis = CASE WHEN entity_id IS NULL OR entity_id = user_id THEN 'said' ELSE 'told' END,
        sources = CASE WHEN source_message_id IS NULL THEN '[]'::jsonb
                       ELSE jsonb_build_array(jsonb_build_object('app', source_message_id::text)) END
    WHERE basis IS NULL
    """,
    # Episodes: who they're about (their "about" link, else the owner).
    """
    UPDATE episodic_memories e SET entity_id = coalesce((
        SELECT l.entity_id FROM memory_entity_links l
        WHERE l.episode_id = e.id AND l.user_id = e.user_id AND l.role = 'about'
        ORDER BY l.id LIMIT 1), e.user_id)
    WHERE e.entity_id IS NULL
    """,
    # A game episode is what she saw herself; any other was told by the owner.
    """
    UPDATE episodic_memories SET told_by_entity_id = NULL, basis = 'saw'
    WHERE basis IS NULL AND context->>'source' = 'game'
    """,
    """
    UPDATE episodic_memories SET
        told_by_entity_id = user_id,
        basis = CASE WHEN entity_id = user_id THEN 'said' ELSE 'told' END
    WHERE basis IS NULL
    """,
    """
    UPDATE episodic_memories e SET sources = coalesce((
        SELECT jsonb_agg(jsonb_build_object('app', s.id) ORDER BY s.n)
        FROM jsonb_array_elements_text(e.source_message_ids) WITH ORDINALITY AS s(id, n)), '[]'::jsonb)
    WHERE e.sources = '[]'::jsonb AND jsonb_array_length(e.source_message_ids) > 0
    """,
    # Writing starts from now: every conversation's history so far is the backlog.
    """
    INSERT INTO memory_writes (id, user_id, conversation_id, from_sequence, through_sequence, status, finished_at)
    SELECT gen_random_uuid(), c.user_id, c.id, 1, c.last_message_sequence, 'backlog', now()
    FROM conversations c
    WHERE c.last_message_sequence > 0
      AND NOT EXISTS (SELECT 1 FROM memory_writes w WHERE w.conversation_id = c.id)
    """,
]


def backfill(connection) -> None:
    from sqlalchemy import text

    for statement in BACKFILL:
        connection.execute(text(statement))


def _memory_columns(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS told_by_entity_id uuid")
    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS basis varchar(8)")
    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS sources jsonb NOT NULL DEFAULT '[]'::jsonb")


def _let_go_columns(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS let_go_at timestamptz")
    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS let_go_by uuid")
    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS let_go_source jsonb")


def _fk(table: str, name: str, column: str) -> None:
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
    op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} FOREIGN KEY ({column}, user_id) "
               f"REFERENCES memory_entities (id, user_id) ON DELETE SET NULL ({column})")


def upgrade():
    op.execute("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS speaker_entity_id uuid")
    op.execute("ALTER TABLE chat_messages DROP CONSTRAINT IF EXISTS fk_chat_messages_speaker")
    op.execute("ALTER TABLE chat_messages ADD CONSTRAINT fk_chat_messages_speaker FOREIGN KEY (speaker_entity_id) "
               "REFERENCES memory_entities (id) ON DELETE SET NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_chat_messages_speaker ON chat_messages (speaker_entity_id) "
               "WHERE speaker_entity_id IS NOT NULL")

    op.execute("ALTER TABLE episodic_memories ADD COLUMN IF NOT EXISTS entity_id uuid")
    for table in ("semantic_memories", "episodic_memories"):
        _memory_columns(table)
    for table in ("semantic_memories", "episodic_memories", "working_items"):
        _let_go_columns(table)

    op.execute("""
    CREATE TABLE IF NOT EXISTS memory_let_go_requests (
        id uuid PRIMARY KEY,
        user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        asked_by uuid NOT NULL,
        words text NOT NULL,
        about text NOT NULL,
        source jsonb NOT NULL,
        status varchar(8) NOT NULL DEFAULT 'pending',
        matched jsonb NOT NULL DEFAULT '[]'::jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        matched_at timestamptz,
        CONSTRAINT ck_memory_let_go_requests_status CHECK (status IN ('pending', 'matched')),
        CONSTRAINT ck_memory_let_go_requests_text CHECK (btrim(words) <> '' AND btrim(about) <> ''),
        CONSTRAINT fk_memory_let_go_requests_asked_by FOREIGN KEY (asked_by, user_id)
            REFERENCES memory_entities (id, user_id) ON DELETE CASCADE
    )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_memory_let_go_requests_user ON memory_let_go_requests (user_id, status)")

    op.execute("""
    CREATE TABLE IF NOT EXISTS memory_writes (
        id uuid PRIMARY KEY,
        user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        conversation_id uuid REFERENCES conversations (id) ON DELETE CASCADE,
        phone_conversation_id varchar(128),
        from_sequence bigint,
        through_sequence bigint,
        from_seq double precision,
        through_seq double precision,
        events jsonb NOT NULL DEFAULT '[]'::jsonb,
        status varchar(16) NOT NULL DEFAULT 'pending',
        attempts integer NOT NULL DEFAULT 0,
        claim_token varchar(64),
        lease_expires_at timestamptz,
        next_attempt_at timestamptz NOT NULL DEFAULT now(),
        last_error text,
        result jsonb NOT NULL DEFAULT '{}'::jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        finished_at timestamptz,
        CONSTRAINT ck_memory_writes_status
            CHECK (status IN ('pending', 'running', 'written', 'nothing', 'failed', 'backlog')),
        CONSTRAINT ck_memory_writes_where CHECK (
            (conversation_id IS NOT NULL AND phone_conversation_id IS NULL
             AND from_sequence IS NOT NULL AND through_sequence IS NOT NULL AND from_sequence <= through_sequence)
            OR (conversation_id IS NULL AND phone_conversation_id IS NOT NULL
                AND from_seq IS NOT NULL AND through_seq IS NOT NULL AND from_seq <= through_seq))
    )
    """)
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_writes_app ON memory_writes "
               "(conversation_id, through_sequence) WHERE conversation_id IS NOT NULL")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_writes_phone ON memory_writes "
               "(user_id, phone_conversation_id, through_seq) WHERE phone_conversation_id IS NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_memory_writes_due ON memory_writes (status, next_attempt_at)")

    backfill(op.get_bind())

    for table in ("semantic_memories", "episodic_memories"):
        op.execute(f"ALTER TABLE {table} ALTER COLUMN basis SET NOT NULL")
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS ck_{table}_basis")
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_basis CHECK (basis IN ('said', 'told', 'saw'))")
        _fk(table, f"fk_{table}_told_by", "told_by_entity_id")
    for table in ("semantic_memories", "episodic_memories", "working_items"):
        _fk(table, f"fk_{table}_let_go_by", "let_go_by")
    _fk("episodic_memories", "fk_episodic_memories_entity", "entity_id")
    op.execute("CREATE INDEX IF NOT EXISTS ix_episodic_memories_entity ON episodic_memories (entity_id) "
               "WHERE entity_id IS NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_semantic_memories_told_by ON semantic_memories (told_by_entity_id) "
               "WHERE told_by_entity_id IS NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_episodic_memories_told_by ON episodic_memories (told_by_entity_id) "
               "WHERE told_by_entity_id IS NOT NULL")

    # Memories keyed by person.
    op.execute("ALTER TABLE semantic_memories DROP CONSTRAINT IF EXISTS uq_semantic_memory_user_key")
    op.execute("ALTER TABLE semantic_memories DROP CONSTRAINT IF EXISTS uq_semantic_memory_person_key")
    op.execute("ALTER TABLE semantic_memories ADD CONSTRAINT uq_semantic_memory_person_key "
               "UNIQUE NULLS NOT DISTINCT (user_id, entity_id, normalized_key)")


def downgrade():
    op.execute("ALTER TABLE semantic_memories DROP CONSTRAINT IF EXISTS uq_semantic_memory_person_key")
    op.execute("ALTER TABLE semantic_memories ADD CONSTRAINT uq_semantic_memory_user_key "
               "UNIQUE (user_id, normalized_key)")
    op.execute("DROP TABLE IF EXISTS memory_writes")
    op.execute("DROP TABLE IF EXISTS memory_let_go_requests")
    op.execute("DROP INDEX IF EXISTS ix_semantic_memories_told_by")
    op.execute("DROP INDEX IF EXISTS ix_episodic_memories_told_by")
    op.execute("DROP INDEX IF EXISTS ix_episodic_memories_entity")
    for table in ("semantic_memories", "episodic_memories", "working_items"):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS fk_{table}_let_go_by")
        for column in ("let_go_at", "let_go_by", "let_go_source"):
            op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}")
    for table in ("semantic_memories", "episodic_memories"):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS fk_{table}_told_by")
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS ck_{table}_basis")
        for column in ("told_by_entity_id", "basis", "sources"):
            op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}")
    op.execute("ALTER TABLE episodic_memories DROP CONSTRAINT IF EXISTS fk_episodic_memories_entity")
    op.execute("ALTER TABLE episodic_memories DROP COLUMN IF EXISTS entity_id")
    op.execute("DROP INDEX IF EXISTS ix_chat_messages_speaker")
    op.execute("ALTER TABLE chat_messages DROP CONSTRAINT IF EXISTS fk_chat_messages_speaker")
    op.execute("ALTER TABLE chat_messages DROP COLUMN IF EXISTS speaker_entity_id")
