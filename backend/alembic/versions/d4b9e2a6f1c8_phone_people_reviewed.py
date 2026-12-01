"""what she learns about people on the phone comes from looking back over their chats

Affinity B2's readings of exchanges and shadow labels are replaced by her conversation reviewer on chats on the
phone (services/phone_review.py): notes per person in ``practice_notes`` (surface ``phone_person``), from a trail
kept only in Redis. Dropped: ``phone_affinities`` (familiarity / warmth / initiative, only ever defaults),
``phone_exchanges``, ``phone_relationship_evidence``, ``phone_affinity_shadows``. Requests for space and what the
user authorized stay. Not reversible (the user's decision, 2026-11-30).

Revision ID: d4b9e2a6f1c8
Revises: c3f8a1d6e9b2
Create Date: 2026-11-30
"""
from alembic import op

revision = "d4b9e2a6f1c8"
down_revision = "c3f8a1d6e9b2"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("DROP TABLE IF EXISTS phone_relationship_evidence")
    op.execute("DROP TABLE IF EXISTS phone_affinity_shadows")
    op.execute("DROP TABLE IF EXISTS phone_exchanges")
    op.execute("DROP TABLE IF EXISTS phone_affinities")


def downgrade():
    raise NotImplementedError("the shadow relationship records are gone for good (2026-11-30)")
