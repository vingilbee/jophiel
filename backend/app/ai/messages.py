"""Conversions between our plain role/content turns and LangChain messages.

Kept separate from ``chat.py`` because the sub-agent layer needs the same
conversions and importing them from ``chat.py`` would be a cycle.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

# A single chat turn from the caller: {"role": "user"|"assistant"|"record", "content": str}, optionally with a
# "marker" (services/chat.get_history): the app's line about when it was said, and "photos": the pictures the user
# attached to it that she still sees ({"id", "jpeg_b64"}, services/photos.py).
ChatTurn = dict[str, Any]


def to_lc_messages(history: Iterable[ChatTurn]) -> list[BaseMessage]:
    """Convert stored turns into LangChain messages, one per turn and never merged. The app's own lines (a turn's
    ``marker``, a ``record`` turn) are system messages of their own, so nothing in a user's text can pass for them
    and nothing in them passes for words she said."""
    messages: list[BaseMessage] = []
    for turn in history:
        role, content = turn["role"], turn["content"]
        if turn.get("marker"):
            messages.append(SystemMessage(turn["marker"]))
        if role == "record":
            messages.append(SystemMessage(content))
        elif role == "user":
            messages.append(HumanMessage(_with_photos(content, turn["photos"]) if turn.get("photos") else content))
        elif role == "assistant":
            messages.append(AIMessage(content))
        else:
            raise ValueError(f"Unsupported message role: {role!r}")
    return messages


def _with_photos(content: str, photos: list[dict[str, str]]) -> list[dict[str, Any]]:
    """The message with its pictures, each after its id. Always built the same way: the prompt cache depends on it."""
    blocks: list[dict[str, Any]] = [{"type": "text", "text": content}]
    for photo in photos:
        blocks.append({"type": "text", "text": f"[Photo {photo['id']}:]"})
        blocks.append({"type": "image_url", "image_url": {
            "url": "data:image/jpeg;base64," + photo["jpeg_b64"], "detail": "high"}})
    return blocks


def extract_text(content: Any) -> str:
    """Pull plain text out of a message's content.

    Providers may return either a string or a list of typed blocks; only plain
    text belongs in the UI and persisted assistant transcript.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "".join(parts)
    return ""


def refused(result: str) -> bool:
    """A tool's answer that it didn't do what she asked (her tools' own wording: "Not done: ..." / "Failed: ...")."""
    head = (result or "").lstrip()[:12].lower()
    return head.startswith(("not done", "failed"))
