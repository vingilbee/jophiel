"""What changed on the phone after a swipe or a gesture (2026-12-20): a fact beside the picture she gets back.

She gets the new picture after every action and had to see for herself what it did. In a game that went wrong: a swipe
of hers cleared a strip of crops and she told the user it only moved the view (twice). Here a stronger model sees only
the screen before and the one after, never what she meant or said, and says what is different. One line in the tool's
answer, right after its first:

    What changed (from only the two pictures): A strip of crops is gone, leaving bare soil. The sickle disappeared.

She waits for it (a few seconds), so only for what she misjudges and can't be told by a tap's line (``phone_under``):
swipes and several fingers. No advice, and never compared with what she wanted: what to make of it is hers. Never
raises: a failure is no line. Same question and pictures as her practice reviewer's look at each action
(``app/ai/practice_look.py``). The pictures go to the model's provider like her screens; nothing of them is kept, and
the trace has only timing.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from app.ai import phone_usage
from app.ai import practice_look as look
from app.core.config import get_settings

log = logging.getLogger(__name__)

ACTIONS = frozenset({"swipe", "gesture"})
TIMEOUT_SECONDS = 12.0
MAX_TOKENS = 2000
TRACE = Path("var/phone_changed.jsonl")
LINE = "What changed (from only the two pictures, before and after): {said}"


async def _ask(did: str, images: list[str]) -> str:
    from langchain_core.messages import HumanMessage

    from app.ai.agent import PRIVATE_RUN, get_chat_model
    from app.ai.messages import extract_text
    settings = get_settings()
    model = get_chat_model(settings.phone_changed_model, settings.phone_changed_reasoning_effort, MAX_TOKENS)
    content: list[dict] = [{"type": "text", "text": look.CHANGED.format(did=look.plain(did))}]
    content += [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + i, "detail": "high"}}
                for i in images]
    reply = await model.ainvoke([HumanMessage(content=content)], config=dict(PRIVATE_RUN))
    phone_usage.note(reply, what="changed")
    return extract_text(reply.content)


async def changed(before: str | None, after: str | None, did: str, marks: list[dict] | None, *, ask=None) -> str | None:
    """The line for her tool's answer, or None (a picture missing, or the model failed or took too long)."""
    if not before or not after:
        return None
    from app.services.practice_look import before_after
    started = time.monotonic()
    try:
        images = await asyncio.to_thread(before_after, [before, after], 0, marks or [])
        said = " ".join((await asyncio.wait_for((ask or _ask)(did, images), timeout=TIMEOUT_SECONDS) or "").split())
    except Exception as exc:  # noqa: BLE001 - she looks for herself this time
        log.warning("phone_changed: comparing the two screens failed: %s", type(exc).__name__)
        _trace(started, f"failed: {type(exc).__name__}")
        return None
    _trace(started, "said" if said else "empty")
    return LINE.format(said=said[:look.CHANGED_CHARS]) if said else None


def _trace(started: float, outcome: str) -> None:
    try:
        TRACE.parent.mkdir(parents=True, exist_ok=True)
        with TRACE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.time(), "outcome": outcome,
                                "ms": round((time.monotonic() - started) * 1000)}) + "\n")
    except OSError:
        pass
