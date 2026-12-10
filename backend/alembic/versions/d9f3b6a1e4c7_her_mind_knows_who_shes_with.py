"""her mind knows who she's with: promises per person, requests for space as memories, no grants

People, phase 3 (PLAN_PEOPLE_P3.md): information is open, control is not.

- ``working_items.person_id``: who an item is with (the other party of a promise, whose question or plan it is), a row
  of the people table. Every existing item is the owner's (backfilled); an insert that names no one is the owner's
  (``models._item_person``).
- ``semantic_memories.always_shown``: a memory shown whenever she's with that person, not left to recall (a request
  for space, in their own words).
- Requests for space (``phone_contact_boundaries``) become those memories: about the person, told by them, from the
  conversation they said it in. Lifted ones are dropped. The table goes.
- ``phone_disclosures`` (what the owner authorized her to tell whom) goes: she tells what she knows by her own
  judgement.

Not reversible in content: the downgrade puts both tables back empty and drops the converted memories.

Revision ID: d9f3b6a1e4c7
Revises: c2e7a4f9d1b6
Create Date: 2026-12-09
"""
from alembic import op

revision = "d9f3b6a1e4c7"
down_revision = "c2e7a4f9d1b6"
branch_labels = None
depends_on = None

KEY_PREFIX = "request_for_space:"


def upgrade() -> None:
    # Every user has the owner's row (phase 1); one made since without it gets it here.
    op.execute("""
        INSERT INTO memory_entities (id, user_id, kind, name, is_owner, metadata, status)
        SELECT u.id, u.id, 'person', coalesce(nullif(btrim(u.name), ''), 'the owner'), true,
               jsonb_build_object('names', jsonb_build_array(coalesce(nullif(btrim(u.name), ''), 'the owner'))),
               'active'
        FROM users u
        WHERE EXISTS (SELECT 1 FROM working_items w WHERE w.user_id = u.id)
        ON CONFLICT DO NOTHING
    """)
    op.execute("ALTER TABLE working_items ADD COLUMN person_id uuid")
    op.execute("UPDATE working_items SET person_id = user_id WHERE person_id IS NULL")
    op.execute("ALTER TABLE working_items ADD CONSTRAINT fk_working_items_person FOREIGN KEY (person_id, user_id) "
               "REFERENCES memory_entities (id, user_id) ON DELETE SET NULL (person_id)")
    op.execute("CREATE INDEX ix_working_items_person ON working_items (person_id) "
               "WHERE person_id IS NOT NULL AND closed_at IS NULL")

    op.execute("ALTER TABLE semantic_memories ADD COLUMN always_shown boolean NOT NULL DEFAULT false")
    op.execute(f"""
        INSERT INTO semantic_memories (
            id, user_id, kind, normalized_key, content, importance, confidence, status, entity_id,
            told_by_entity_id, basis, sources, always_shown, created_at, last_confirmed_at,
            access_count, evidence_count, revision, historical, supporting_episode_ids, contradicting_episode_ids,
            time_inferred)
        SELECT gen_random_uuid(), b.user_id, 'constraint', '{KEY_PREFIX}' || b.id::text,
               coalesce(nullif(btrim(p.display_name), ''), 'They')
                 || CASE WHEN b.topic IS NOT NULL THEN ' asked me to leave ' || b.topic || ' alone'
                         ELSE ' asked me for space' END
                 || CASE WHEN b.scope = 'here' THEN ' (in that chat)' ELSE '' END
                 || ': "' || b.words || '"',
               0.95, 1.0, 'active', p.entity_id, p.entity_id, 'said',
               jsonb_build_array(jsonb_build_object('phone', c.conversation_id)), true, b.created_at,
               b.created_at, 0, 1, 1, false, '[]'::jsonb, '[]'::jsonb, false
        FROM phone_contact_boundaries b
        JOIN phone_people p ON p.id = b.person_id
        JOIN phone_conversations c ON c.id = b.conversation_id
        WHERE b.lifted_at IS NULL
        ON CONFLICT DO NOTHING
    """)
    op.execute("DROP TABLE IF EXISTS phone_contact_boundaries")
    op.execute("DROP TABLE IF EXISTS phone_disclosures")


def downgrade() -> None:
    op.execute(f"DELETE FROM semantic_memories WHERE always_shown AND normalized_key LIKE '{KEY_PREFIX}%'")
    op.execute("ALTER TABLE semantic_memories DROP COLUMN IF EXISTS always_shown")
    op.execute("DROP INDEX IF EXISTS ix_working_items_person")
    op.execute("ALTER TABLE working_items DROP CONSTRAINT IF EXISTS fk_working_items_person")
    op.execute("ALTER TABLE working_items DROP COLUMN IF EXISTS person_id")
    op.execute("""
        CREATE TABLE phone_contact_boundaries (
            id uuid PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
            person_id uuid NOT NULL REFERENCES phone_people (id) ON DELETE CASCADE,
            conversation_id uuid NOT NULL REFERENCES phone_conversations (id) ON DELETE CASCADE,
            scope varchar(12) NOT NULL,
            topic varchar(120),
            words varchar(300) NOT NULL,
            event_key varchar(64) NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            lifted_at timestamptz,
            CONSTRAINT uq_phone_contact_boundaries_event UNIQUE (person_id, event_key),
            CONSTRAINT ck_phone_contact_boundaries_scope CHECK (scope IN ('everywhere', 'here'))
        )
    """)
    op.execute("CREATE INDEX ix_phone_contact_boundaries_user_id ON phone_contact_boundaries (user_id)")
    op.execute("CREATE INDEX ix_phone_contact_boundaries_person_id ON phone_contact_boundaries (person_id)")
    op.execute("""
        CREATE TABLE phone_disclosures (
            id uuid PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
            person_id uuid NOT NULL REFERENCES phone_people (id) ON DELETE CASCADE,
            conversation_id uuid NOT NULL REFERENCES phone_conversations (id) ON DELETE CASCADE,
            detail varchar(500) NOT NULL,
            source_message_id uuid REFERENCES chat_messages (id) ON DELETE SET NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            revoked_at timestamptz,
            verified boolean,
            verification varchar(300),
            verified_at timestamptz
        )
    """)
    op.execute("CREATE INDEX ix_phone_disclosures_user_id ON phone_disclosures (user_id)")
    op.execute("CREATE INDEX ix_phone_disclosures_person_id ON phone_disclosures (person_id)")
