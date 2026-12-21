"""Tokens her phone play uses (2026-12-20): one line per model call, numbers only, in ``var/phone_usage.jsonl``.

``UsageMeter`` is a callback on a turn that has her phone hands: it keeps the calls of her own loop once her hands
have done something in the turn (``used()``), so turns that only talk aren't counted. The look at what a swipe changed
(``tools/phone_changed.py``) runs detached from the turn, so it notes its own. Read it with
``uv run python scripts/phone_usage_report.py``. Never raises into the run.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

TRACE = Path("var/phone_usage.jsonl")


def note(message: Any, *, what: str, turn: str | None = None) -> None:
    """One model answer's tokens. ``what``: "play" (her loop) or "changed" (the look at a swipe)."""
    try:
        usage = getattr(message, "usage_metadata", None) or {}
        if not usage:
            return
        meta = getattr(message, "response_metadata", None) or {}
        row = {"at": time.time(), "what": what, "turn": turn,
               "model": meta.get("model_name") or meta.get("model") or "?",
               "input": usage.get("input_tokens") or 0,
               "cached": (usage.get("input_token_details") or {}).get("cache_read") or 0,
               "written": (usage.get("input_token_details") or {}).get("cache_creation") or 0,
               "output": usage.get("output_tokens") or 0}
        TRACE.parent.mkdir(parents=True, exist_ok=True)
        with TRACE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:  # noqa: BLE001 - a count is never worth a turn
        pass


class UsageMeter(BaseCallbackHandler):
    run_inline = True
    raise_error = False

    def __init__(self, turn: str, used: Callable[[], bool]) -> None:
        self._turn, self._used = turn, used

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        try:
            message = response.generations[0][0].message
        except (AttributeError, IndexError):
            return
        if self._used():
            note(message, what="play", turn=self._turn)
