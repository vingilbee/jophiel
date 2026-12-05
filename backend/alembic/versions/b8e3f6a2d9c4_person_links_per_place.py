"""person links: one live record per pair and place

A link is kept once per pair *and place*: the app, or one phone conversation (``phone_conversation_id``). A phone
wake's link is its own record beside one made in the app, and the owner's confirmation in the app is its own
record beside a phone claim, whichever came first (services/people.py). ``a1d5f8c3e7b9`` made the index per pair
only; this replaces it, on databases that already ran that revision as on fresh ones.

Downgrade goes back to one live link per pair: where a pair has several live records, the earliest stays live and
the others are undone (with a reason saying so) before the old index is made.

Revision ID: b8e3f6a2d9c4
Revises: a1d5f8c3e7b9
Create Date: 2026-12-05
"""
from alembic import op

revision = "b8e3f6a2d9c4"
down_revision = "a1d5f8c3e7b9"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("DROP INDEX IF EXISTS uq_person_links_live")
    op.execute("CREATE UNIQUE INDEX uq_person_links_live ON person_links "
               "(user_id, entity_a, entity_b, coalesce(phone_conversation_id, '')) WHERE undone_at IS NULL")


def downgrade():
    op.execute("""
    UPDATE person_links l SET undone_at = now(), undone_reason = 'one live link per pair (downgrade)'
    WHERE l.undone_at IS NULL AND EXISTS (
        SELECT 1 FROM person_links o
        WHERE o.user_id = l.user_id AND o.entity_a = l.entity_a AND o.entity_b = l.entity_b
          AND o.undone_at IS NULL AND (o.created_at, o.id::text) < (l.created_at, l.id::text))
    """)
    op.execute("DROP INDEX IF EXISTS uq_person_links_live")
    op.execute("CREATE UNIQUE INDEX uq_person_links_live ON person_links (user_id, entity_a, entity_b) "
               "WHERE undone_at IS NULL")
