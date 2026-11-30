"""Her picture of a place: the worlds she comes into are counted, and controls are the whole place's (2026-11-28).

- ``place_layouts.worlds``: {lowered name: {"name", "visits", "last"}}, counted each time she comes into a world;
  the updater reads it to tell names that come back (her village) from one visit (an opponent's base). Started
  from the worlds her entries were kept under, one visit each (how often she came before wasn't counted).
- Controls (buttons, bars, counters fixed to the screen) move to the place's own world (``''``): they're the same
  in every world, and kept per world they were saved again under every new name.

Downgrade drops the counts; controls stay with the place (which world they were first seen in isn't kept).

Revision ID: c9d2e6a4f8b1
Revises: b2f7c4e9a1d8
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c9d2e6a4f8b1"
down_revision = "b2f7c4e9a1d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("place_layouts", sa.Column("worlds", postgresql.JSONB(), nullable=False,
                                             server_default=sa.text("'{}'::jsonb")))
    op.execute("""
        UPDATE place_layouts l SET worlds = w.worlds FROM (
            SELECT place_id, jsonb_object_agg(lower(world), jsonb_build_object(
                'name', world, 'visits', 1, 'last', extract(epoch FROM last_seen))) AS worlds
            FROM (SELECT place_id, world, max(seen_at) AS last_seen FROM place_entries
                  WHERE world <> '' GROUP BY place_id, world) e
            GROUP BY place_id
        ) w WHERE l.id = w.place_id
    """)
    op.execute("UPDATE place_entries SET world = '' WHERE kind = 'control' AND world <> ''")


def downgrade() -> None:
    op.drop_column("place_layouts", "worlds")
