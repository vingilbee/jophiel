"""the people table: an owner row, every phone person a person, links, notes by person

People, phase 1 (PLAN_PEOPLE_P1.md). ``memory_entities`` becomes the one people table:

- the owner gets a row of their own (``is_owner``; its id is the user's id; named from ``users.name``), and every
  fact with no entity points at it;
- every phone person gets an entity (``phone_people.entity_id``, not null, cascade);
- ``person_links``: two rows she found to be one person, a record that moves nothing (undone, not deleted);
- ``practice_notes.person_id``: who a talk / person note is about (the app chat's: the owner; the phone's: that
  phone person's entity). ``surface`` / ``place`` stay as where it was learned.

``semantic_memories.entity_id`` stays nullable (its foreign key sets null when an entity goes, and status-deleted
facts may still point at a pruned entity); code fills the owner in on insert (``models._fact_person``).

The backfill (``backfill``) is safe to run again. Downgrade puts facts back to no entity and drops the rest.

Revision ID: a1d5f8c3e7b9
Revises: d4b9e2a6f1c8
Create Date: 2026-12-05
"""
from alembic import op

revision = "a1d5f8c3e7b9"
down_revision = "d4b9e2a6f1c8"
branch_labels = None
depends_on = None


BACKFILL = [
    # The owner's row, for every user.
    """
    INSERT INTO memory_entities (id, user_id, kind, name, status, metadata, is_owner)
    SELECT u.id, u.id, 'person', coalesce(nullif(btrim(u.name), ''), 'the owner'), 'active',
           jsonb_build_object('names', jsonb_build_array(coalesce(nullif(btrim(u.name), ''), 'the owner'))), true
    FROM users u
    ON CONFLICT (id) DO NOTHING
    """,
    # Facts with no one named are the owner's.
    "UPDATE semantic_memories SET entity_id = user_id WHERE entity_id IS NULL",
    # Every phone person a person: an id first, then its row.
    "UPDATE phone_people SET entity_id = gen_random_uuid() WHERE entity_id IS NULL",
    """
    INSERT INTO memory_entities (id, user_id, kind, name, relation, status, metadata, created_at, updated_at)
    SELECT p.entity_id, p.user_id, 'person', nullif(btrim(coalesce(p.display_name, '')), ''),
           CASE WHEN btrim(coalesce(p.display_name, '')) = '' THEN 'someone on their phone' END,
           'active',
           jsonb_build_object('names', CASE WHEN btrim(coalesce(p.display_name, '')) = '' THEN '[]'::jsonb
                                            ELSE jsonb_build_array(p.display_name) END),
           p.first_seen_at, p.last_seen_at
    FROM phone_people p
    WHERE NOT EXISTS (SELECT 1 FROM memory_entities e WHERE e.id = p.entity_id)
    """,
    # Talk / person notes by person: the app chat's are the owner's, the phone's that phone person's.
    """
    UPDATE practice_notes SET person_id = user_id
    WHERE person_id IS NULL AND surface = 'conversation' AND kind IN ('talk', 'person')
    """,
    """
    UPDATE practice_notes n SET person_id = p.entity_id
    FROM phone_people p
    WHERE n.person_id IS NULL AND n.surface = 'phone_person' AND n.kind IN ('talk', 'person')
      AND p.user_id = n.user_id AND p.id::text = n.place
    """,
]


def backfill(connection) -> None:
    from sqlalchemy import text

    for statement in BACKFILL:
        connection.execute(text(statement))


def upgrade():
    op.execute("ALTER TABLE memory_entities ADD COLUMN IF NOT EXISTS is_owner boolean NOT NULL DEFAULT false")
    op.execute("ALTER TABLE memory_entities DROP CONSTRAINT IF EXISTS ck_memory_entities_owner")
    op.execute("ALTER TABLE memory_entities ADD CONSTRAINT ck_memory_entities_owner "
               "CHECK (NOT is_owner OR (id = user_id AND kind = 'person'))")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_entities_owner ON memory_entities (user_id) "
               "WHERE is_owner")
    op.execute("ALTER TABLE phone_people ADD COLUMN IF NOT EXISTS entity_id uuid")
    op.execute("ALTER TABLE practice_notes ADD COLUMN IF NOT EXISTS person_id uuid")

    backfill(op.get_bind())

    op.execute("ALTER TABLE phone_people ALTER COLUMN entity_id SET NOT NULL")
    op.execute("ALTER TABLE phone_people DROP CONSTRAINT IF EXISTS fk_phone_people_entity")
    op.execute("ALTER TABLE phone_people ADD CONSTRAINT fk_phone_people_entity FOREIGN KEY (entity_id, user_id) "
               "REFERENCES memory_entities (id, user_id) ON DELETE CASCADE")
    op.execute("ALTER TABLE phone_people DROP CONSTRAINT IF EXISTS phone_people_entity_id_key")
    op.execute("ALTER TABLE phone_people ADD CONSTRAINT phone_people_entity_id_key UNIQUE (entity_id)")

    op.execute("ALTER TABLE practice_notes DROP CONSTRAINT IF EXISTS fk_practice_notes_person")
    op.execute("ALTER TABLE practice_notes ADD CONSTRAINT fk_practice_notes_person FOREIGN KEY (person_id, user_id) "
               "REFERENCES memory_entities (id, user_id) ON DELETE CASCADE")
    op.execute("CREATE INDEX IF NOT EXISTS ix_practice_notes_person ON practice_notes (user_id, person_id) "
               "WHERE person_id IS NOT NULL")

    op.execute("""
    CREATE TABLE IF NOT EXISTS person_links (
        id uuid PRIMARY KEY,
        user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        entity_a uuid NOT NULL,
        entity_b uuid NOT NULL,
        basis varchar(8) NOT NULL,
        message_id uuid REFERENCES chat_messages (id) ON DELETE SET NULL,
        phone_conversation_id varchar(128),
        reason text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        undone_at timestamptz,
        undone_reason text,
        CONSTRAINT ck_person_links_order CHECK (entity_a < entity_b),
        CONSTRAINT ck_person_links_basis CHECK (basis IN ('owner', 'seen', 'claimed')),
        CONSTRAINT ck_person_links_reason CHECK (btrim(reason) <> ''),
        CONSTRAINT fk_person_links_a FOREIGN KEY (entity_a, user_id)
            REFERENCES memory_entities (id, user_id) ON DELETE CASCADE,
        CONSTRAINT fk_person_links_b FOREIGN KEY (entity_b, user_id)
            REFERENCES memory_entities (id, user_id) ON DELETE CASCADE
    )
    """)
    # One live record per pair and place (the app, or one phone conversation). Dropped first: an earlier build of
    # this revision made it per pair only.
    op.execute("DROP INDEX IF EXISTS uq_person_links_live")
    op.execute("CREATE UNIQUE INDEX uq_person_links_live ON person_links "
               "(user_id, entity_a, entity_b, coalesce(phone_conversation_id, '')) WHERE undone_at IS NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_person_links_a ON person_links (entity_a)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_person_links_b ON person_links (entity_b)")


def downgrade():
    op.execute("DROP TABLE IF EXISTS person_links")
    op.execute("DROP INDEX IF EXISTS ix_practice_notes_person")
    op.execute("ALTER TABLE practice_notes DROP CONSTRAINT IF EXISTS fk_practice_notes_person")
    op.execute("ALTER TABLE practice_notes DROP COLUMN IF EXISTS person_id")
    # Phone people's entities go with the column that names them (in phase 1 nothing else points at them).
    op.execute("ALTER TABLE phone_people DROP CONSTRAINT IF EXISTS fk_phone_people_entity")
    op.execute("DELETE FROM memory_entities e USING phone_people p WHERE p.entity_id = e.id")
    op.execute("ALTER TABLE phone_people DROP COLUMN IF EXISTS entity_id")
    # Facts about the owner go back to no entity, and the owner's rows go.
    op.execute("UPDATE semantic_memories SET entity_id = NULL WHERE entity_id = user_id")
    op.execute("DELETE FROM memory_entities WHERE is_owner")
    op.execute("DROP INDEX IF EXISTS uq_memory_entities_owner")
    op.execute("ALTER TABLE memory_entities DROP CONSTRAINT IF EXISTS ck_memory_entities_owner")
    op.execute("ALTER TABLE memory_entities DROP COLUMN IF EXISTS is_owner")
