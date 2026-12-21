"""A message as memory may read it: her words only as far as they were heard (an unheard part was never said to
them)."""
from __future__ import annotations

from app.services import heard as hearing


def heard(content: str | None, heard_chars: int | None, role: str) -> str:
    """What was said, on one line, as far as it was heard."""
    return " ".join(memory_view(content or "", heard_chars, role).split())


def memory_view(content: str, heard_chars: int | None, role: str) -> str:
    """A message as memory may read it: her words as far as heard, marked when she was cut off."""
    content = content or ""
    cut = hearing.heard_cut(content, heard_chars) if role == "assistant" else len(content)
    body = content[:cut]
    if role == "assistant" and cut < len(content):
        body = f"{body.rstrip()} {hearing.INTERRUPTED_MARKER}".strip()
    return body
