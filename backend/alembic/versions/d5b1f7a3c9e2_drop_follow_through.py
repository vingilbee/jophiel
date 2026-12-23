"""Follow-through is gone (PLAN_RELIABLE_HANDS.md step 3): ``follow_through_attempts`` is dropped, and wakes still
waiting from it or from code's 10 s phone look are cancelled (its checks, its act wakes, the looks): she comes back
only through her own come_back_to, and a promise's condition met wakes her once (services/promise_conditions.py).
Not reversible: the attempts aren't kept anywhere else.

Revision ID: d5b1f7a3c9e2
Revises: c4a9e2f6d8b3
"""
from __future__ import annotations

from alembic import op

revision = "d5b1f7a3c9e2"
down_revision = "c4a9e2f6d8b3"
branch_labels = None
depends_on = None

ACTIVE = "('queued', 'waiting_for_memory', 'running')"


def upgrade() -> None:
    op.execute(f"""
        UPDATE coordinator_work
        SET status = 'cancelled', error_code = 'follow_through_removed',
            cancellation_generation = cancellation_generation + 1
        WHERE status IN {ACTIVE}
          AND ((kind = 'wake' AND (input->>'follow_check' IS NOT NULL OR input->>'origin' LIKE 'phone_look:%'))
               OR (kind = 'mind' AND input->>'wake' = 'follow_through'))
    """)
    op.execute("DROP TABLE follow_through_attempts")


def downgrade() -> None:
    raise NotImplementedError("follow_through_attempts was dropped; its rows are gone")
