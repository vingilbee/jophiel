"""Her own life (PLAN_HER_LIFE.md, piece 1): what she did, kept as hers, and her sense of her recent days.

What she keeps about herself points at her own row in the people table (``people.self_entity``). Three ways in, and
only these:

- **Her opinions and tastes**, from her own words: the memory writer (app/ai/memory_writer.py ``check``) keeps them
  as hers; what someone else says about her stays theirs until she agrees.
- **Her sessions** (``keep_session``): each new review of what her hands did (``practice_reviews``) becomes one
  episode about her, ``saw``, its source the review, in the review's own transaction (one review, one episode, never
  two). Only the review's words: no screen contents.
- **What passed between her and someone**: the ``saw`` episodes the writer already keeps are read as her life too
  (``lately``), never saved twice.

Nothing else becomes her past: "I went for a walk" with no record is never kept.

**Lately** (``lately``): her newest events of the last ``LATELY_DAYS`` days, at most ``LATELY_LINES``, newest first,
each with its day, for each turn's moment (app/ai/prompts.py). The rest she's reminded of by recall, like anything.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.db.models import EpisodicMemory, PracticeReview, self_id
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

SESSION = "session"  # an episode's ``context.source`` when it's one of her sessions
LATELY_DAYS = 7
LATELY_LINES = 4
LINE_CHARS = 220
SURFACES = {"phone": "On the phone", "desktop": "On her desktop"}


def _cut(text: str | None, limit: int) -> str:
    words = " ".join(str(text or "").split())
    return words if len(words) <= limit else words[: limit - 1] + "…"


def session_text(review: PracticeReview) -> str:
    """One of her sessions in the review's words: where, what she did and how it went, how it ended."""
    where = SURFACES.get(review.surface, f"On the {review.surface}")
    places = ", ".join(str(p) for p in (review.places or []) if p)
    head = f"{where}, in {places}" if places else where
    text = f"{head}: {' '.join((review.summary or '').split())}"
    if review.result:
        text += f" It ended: {' '.join(review.result.split())}."
    return _cut(text, 1000)


def keep_session(db: Session, review: PracticeReview) -> EpisodicMemory | None:
    """One episode about her for a session review, in the caller's transaction (the review's own). None when the
    review says nothing, or it already has its episode."""
    from app.schemas.long_term_memory import MemoryCandidate
    from app.services import long_term_memory as L, people

    if review.id is None:
        review.id = uuid.uuid4()
    if not " ".join((review.summary or "").split()):
        return None
    source = {"practice": str(review.id)}
    if db.scalar(select(EpisodicMemory.id).where(EpisodicMemory.user_id == review.user_id,
                                                 EpisodicMemory.sources.contains([source])).limit(1)) is not None:
        return None
    me = people.self_entity(db, review.user_id)
    content = session_text(review)
    candidate = MemoryCandidate(kind="episode", normalized_key=f"session:{review.id}", content=content,
                                importance=0.4, confidence=0.9)
    at = review.created_at or datetime.now(timezone.utc)
    episode = L.keep_episode(db, review.user_id, None, candidate, candidate.normalized_key, me, [], "", at, None,
                             None, told_by=None, basis="saw", source=source,
                             owner_entity=lambda: people.owner_entity(db, review.user_id).id)
    episode.context = {**(episode.context or {}), "source": SESSION, "review_id": str(review.id),
                       "surface": review.surface, "places": list(review.places or [])}
    db.flush()
    return episode


def _day(at: datetime, zone: str | None) -> str:
    from app.services import memory_time

    tz, _ = memory_time.zone_of(zone)
    aware = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return f"{aware.astimezone(tz):%a %d %b}"


def recent(db: Session, user_id: uuid.UUID, *, now: datetime | None = None, days: int = LATELY_DAYS,
           limit: int = LATELY_LINES) -> list[EpisodicMemory]:
    """Her newest events, only what a record shows she did: episodes about her that she saw herself (her sessions;
    never someone's claim about her, ``told``) and her game sessions. An episode she only watched between other
    people (a group chat she reads) isn't hers. In the last ``days``, newest first. Let go ones never."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    return list(db.scalars(select(EpisodicMemory).where(
        EpisodicMemory.user_id == user_id, EpisodicMemory.status == "active", EpisodicMemory.let_go_at.is_(None),
        EpisodicMemory.event_at >= since, EpisodicMemory.event_at <= now,
        EpisodicMemory.basis == "saw",
        or_(EpisodicMemory.entity_id == self_id(user_id), EpisodicMemory.context["source"].astext == "game"))
        .order_by(EpisodicMemory.event_at.desc(), EpisodicMemory.created_at.desc()).limit(limit)))


def lately_lines(db: Session, user_id: uuid.UUID, *, zone: str | None = None, now: datetime | None = None) -> list[str]:
    return [f"- {_day(e.event_at, zone)}: {_cut(e.summary, LINE_CHARS)}" for e in recent(db, user_id, now=now)]


def lately(user_id: uuid.UUID, *, zone: str | None = None, now: datetime | None = None) -> str | None:
    """Her recent days for a turn's moment; None when there's nothing (no section). Never fails a turn."""
    try:
        with SessionLocal() as db:
            lines = lately_lines(db, user_id, zone=zone, now=now)
    except Exception:  # noqa: BLE001
        log.exception("her life: reading her recent days failed")
        return None
    return "\n".join(lines) or None
