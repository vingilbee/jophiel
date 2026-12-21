"""Memory ownership of optional game episodes from shared assessment revisions."""
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from app.db.models import EpisodicMemory


def latest_game(db, user_id, game):
    return db.scalar(select(EpisodicMemory).where(
        EpisodicMemory.user_id == user_id, EpisodicMemory.status == "active",
        EpisodicMemory.context["source"].astext == "game", EpisodicMemory.context["game"].astext == game,
        EpisodicMemory.event_at >= datetime.now(timezone.utc) - timedelta(days=7))
        .order_by(EpisodicMemory.event_at.desc()).limit(1))
