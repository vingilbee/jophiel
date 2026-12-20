"""Conversations and her mind's background side (docs/MIND_ARCHITECTURE.md).

A conversation is not a source of background thinking any more: every message wakes her mind directly
(``services/mind_turn.py``), what she noted is in her working memory, and what she chose to come back to wakes her
later (``coordinator.schedule_wake``). Nothing here decides when she should think about a promise, an intention
or a quiet stretch: those are her own choices, made with her tools.

What stays is ``SOURCE.sweep`` (the mind worker, every ``SWEEP_SECONDS``): a new open question of hers she hasn't
asked, once, while that conversation is quiet (services/open_questions.py ``hand_over``), handed over unchanged:
whether to ask, think it over or leave it is hers. A disagreement between people no longer wakes her: it's a line with
both sides on that person's page (services/pages.py), and looking back may make a question of it.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.ai.mind.contracts import Rhythm
from app.ai.mind.situation import Situation

log = logging.getLogger(__name__)
NAME = "conversation"
CONVERSATION = Situation(NAME, "talking with {user} in chat")

SWEEP_SECONDS = 30.0


class ConversationEvents:
    """What the mind worker runs for conversations: no polling, no thoughts of its own, only memory's events
    handed to her mind."""

    name = NAME
    rhythm = Rhythm("event")
    shadow = False

    def __init__(self) -> None:
        self._last_sweep = 0.0

    def enabled(self) -> bool:
        return True

    def gate_situation(self) -> Situation:
        return CONVERSATION

    def situation(self) -> Situation:
        return CONVERSATION

    def thinks_when_quiet(self) -> bool:
        return False

    def handoff_scope(self, db: Session, user_id: uuid.UUID) -> None:
        return None

    def sweep(self, db: Session, at: float) -> list[str]:
        """Every SWEEP_SECONDS: a new open question of hers, not asked yet, while they're quiet: handed to her once
        (open_questions.py). Returns what happened."""
        from app.services import open_questions

        if at - self._last_sweep < SWEEP_SECONDS:
            return []
        self._last_sweep = at
        return open_questions.hand_over(db, datetime.fromtimestamp(at, timezone.utc))


SOURCE = ConversationEvents()
