"""Her reader online: one model call with OpenAI's web search and no other tool (contract ``app/ai/web_read.py``).

Only her question (and the date and time zone where the user is) goes to it: never her prompt, the conversation or
anything she remembers. It answers with claims
and their links (``web_read.parse`` keeps only links the search returned). Each read leaves one line of numbers in
``var/web_reads.jsonl`` (tokens, searches, claims kept and dropped, seconds; never the question or the claims).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.ai import web_read as contract
from app.core.config import get_settings

log = logging.getLogger(__name__)

TRACE = Path("var/web_reads.jsonl")


class Failed(RuntimeError):
    """The read didn't happen. ``kind``: timeout / error / unreadable."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


_client = None


def _openai():
    global _client
    if _client is None:
        from openai import AsyncOpenAI

        _client = AsyncOpenAI(api_key=get_settings().openai_api_key, max_retries=1)
    return _client


def _sources(response: Any) -> tuple[list[str], int]:
    """Every page the search returned or opened, or the answer cited, and how many search steps it ran."""
    urls: list[str] = []
    searches = 0
    for item in getattr(response, "output", None) or []:
        kind = getattr(item, "type", None)
        if kind == "web_search_call":
            searches += 1
            action = getattr(item, "action", None)
            if getattr(action, "url", None):  # open_page / find_in_page: the page it opened
                urls.append(action.url)
            for source in getattr(action, "sources", None) or []:
                url = getattr(source, "url", None) or (source.get("url") if isinstance(source, dict) else None)
                if url:
                    urls.append(url)
        elif kind == "message":
            for part in getattr(item, "content", None) or []:
                for note in getattr(part, "annotations", None) or []:
                    if getattr(note, "type", None) == "url_citation" and getattr(note, "url", None):
                        urls.append(note.url)
    return urls, searches


def _trace(row: dict) -> None:
    try:
        TRACE.parent.mkdir(parents=True, exist_ok=True)
        with TRACE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:  # noqa: BLE001 - a count is never worth a read
        pass


async def read(question: str, *, zone: str | None = None) -> contract.Reading:
    """Read up on ``question``, with her date and time in ``zone`` (the user's) so "tomorrow" means hers, and the
    search tool told that zone (no place: OpenAI's ``user_location``). Raises ``Failed`` when it couldn't."""
    settings = get_settings()
    started = time.monotonic()
    row: dict = {"at": time.time(), "model": settings.web_read_model}
    kwargs: dict = {}
    search: dict = {"type": "web_search"}
    if contract.zone_of(zone) is not None:
        search["user_location"] = {"type": "approximate", "timezone": zone}
    if settings.web_read_reasoning_effort:
        kwargs["reasoning"] = {"effort": settings.web_read_reasoning_effort}
    try:
        response = await asyncio.wait_for(_openai().responses.create(
            model=settings.web_read_model, instructions=contract.instructions(datetime.now(timezone.utc), zone),
            input=question, tools=[search], include=["web_search_call.action.sources"], store=False,
            text={"format": {"type": "json_schema", "name": "reading", "strict": True, "schema": contract.SCHEMA}},
            **kwargs), timeout=settings.web_read_max_seconds)
    except asyncio.TimeoutError:
        _trace({**row, "failed": "timeout", "seconds": round(time.monotonic() - started, 1)})
        raise Failed("timeout") from None
    except Exception as exc:  # noqa: BLE001
        log.warning("web_read: the reader failed (%s)", type(exc).__name__)
        _trace({**row, "failed": "error", "error": type(exc).__name__,
                "seconds": round(time.monotonic() - started, 1)})
        raise Failed("error") from None
    usage = getattr(response, "usage", None)
    row.update(seconds=round(time.monotonic() - started, 1),
               input=getattr(usage, "input_tokens", 0) or 0,
               cached=getattr(getattr(usage, "input_tokens_details", None), "cached_tokens", 0) or 0,
               output=getattr(usage, "output_tokens", 0) or 0)
    sources, searches = _sources(response)
    try:
        reading = contract.parse(question, getattr(response, "output_text", "") or "", sources, searches=searches)
    except (ValueError, TypeError):
        _trace({**row, "failed": "unreadable", "searches": searches})
        raise Failed("unreadable") from None
    _trace({**row, "searches": searches, "sources": len(set(sources)), "claims": len(reading.claims),
            "dropped": reading.dropped})
    return reading
