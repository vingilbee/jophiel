"""Looking back on a chat with one step's model scripted and the other answering nothing: for tests about what a step
keeps. Both steps together, their claims and retries: test_look_back.py."""
from __future__ import annotations

from datetime import datetime, timezone

from app.ai import conversation_review as C
from app.ai import memory_writer as W
from app.services import chat_look_back


def keep_all(notes):
    return C.Verdicts(verdicts=[C.Verdict(id=n["id"], keep=True) for n in notes])


def write_once(*, now, model) -> bool:
    """One look back; only the first step (what happened) has something to say."""
    return chat_look_back.run_once(now=now, model=model, judge=lambda text: C.Review(summary="a talk"), policy=keep_all)


def review_once(*, now, judge, policy=keep_all) -> bool:
    """One look back; only the second step (what she understands now) has something to say."""
    if isinstance(now, (int, float)):
        now = datetime.fromtimestamp(now, timezone.utc)
    return chat_look_back.run_once(now=now, model=lambda text, *, phone: W.Writing(), judge=judge, policy=policy)
