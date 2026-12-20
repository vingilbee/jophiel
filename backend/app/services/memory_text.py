"""A message as memory may read it: her words only as far as they were heard (an unheard part was never said to them),
without what was forgotten before letting go replaced forgetting. Fenced messages stay fenced: the fence table
outlives the code that made it, until both go.
"""
from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import MemoryForgottenSource
from app.services import heard as hearing

FORGOTTEN_MARK = "[forgotten]"


def heard(content: str | None, heard_chars: int | None, role: str) -> str:
    """What was said, on one line, as far as it was heard."""
    return " ".join((memory_view(content or "", heard_chars, role) or "").split())


def merge_spans(spans: list[list[int]]) -> list[list[int]]:
    out: list[list[int]] = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def memory_cuts(db: Session, user_id: uuid.UUID, message_ids) -> dict[uuid.UUID, list[list[int]] | None]:
    """Per fenced message: what memory may not read from it, as spans, or None for the whole message (any
    forget that fenced it whole wins)."""
    ids = [m for m in message_ids if m is not None]
    if not ids:
        return {}
    out: dict[uuid.UUID, list[list[int]] | None] = {}
    for message_id, spans in db.execute(select(MemoryForgottenSource.message_id, MemoryForgottenSource.spans).where(
            MemoryForgottenSource.user_id == user_id, MemoryForgottenSource.message_id.in_(ids))).all():
        if spans is None or (message_id in out and out[message_id] is None):
            out[message_id] = None
        else:
            out[message_id] = merge_spans([*(out.get(message_id) or []), *[list(s) for s in spans]])
    return out


def memory_view(content: str, heard_chars: int | None, role: str,
                cuts: list[list[int]] | None | bool = False) -> str | None:
    """A message as memory may read it: her words as far as heard, the forgotten spans replaced by a mark.
    None when the whole message is fenced. ``cuts``: False when nothing is fenced in it."""
    content = content or ""
    if cuts is None:
        return None
    cut = hearing.heard_cut(content, heard_chars) if role == "assistant" else len(content)
    body = content[:cut]
    if cuts:
        pieces, at = [], 0
        for start, end in merge_spans([list(c) for c in cuts]):
            if start >= len(body):
                break
            pieces += [body[at:start], FORGOTTEN_MARK]
            at = min(end, len(body))
        body = "".join(pieces) + body[at:]
    if role == "assistant" and cut < len(content):
        body = f"{body.rstrip()} {hearing.INTERRUPTED_MARKER}".strip()
    return body
