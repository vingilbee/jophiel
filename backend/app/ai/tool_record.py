"""What her tools did in one evaluation, kept short (pure).

Every tool call of an evaluation is one entry: the tool, its main arguments, the first line of its answer. It goes
on her evaluation's record (``mind_evaluations.actions``) and her trace, and her history shows it on the reply it
belongs to (``services/chat._marker``): from the record, never in her words. So when she's asked "how do you know?",
the route she checked is there beside the answer she gave.

Never kept: what she types on their phone (``ARGS_NOT_KEPT``: the call's arguments go whole), the words of a message
or note (``TEXT_ARGS``), a phone screen's content (already cut to its record line by the caller), and other people's
messages a tool read back (``RESULT_NOT_KEPT``: the answer goes).
"""

from __future__ import annotations

import json
from typing import Any

ARGS_NOT_KEPT = frozenset({"phone_type"})  # what she types on their phone is never stored, refused or not
TEXT_ARGS = frozenset({"text", "body", "message", "content", "reply", "draft", "html", "cutting_in"})
RESULT_NOT_KEPT = frozenset({"check_notifications", "read_phone_conversation"})  # someone else's words

ARG_CHARS = 60
ARGS_CHARS = 160
RESULT_CHARS = 160
MAX_ENTRIES = 60
LINE_CHARS = 420  # a long turn stays a couple of lines in her history


def _clip(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def args_of(tool: str, raw: dict | str | None) -> str | None:
    """A call's main arguments as one short line ("destination=4315 Northlands Blvd, mode=walk"), or None."""
    if tool in ARGS_NOT_KEPT or raw in (None, "", {}):
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None  # cut off mid-stream: no guessing at what it said
    if not isinstance(raw, dict):
        return None
    parts = []
    for key, value in raw.items():
        if key in TEXT_ARGS or value in (None, "", [], {}, False):
            continue
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, default=str)
        parts.append(f"{key}={_clip(value, ARG_CHARS)}")
    return _clip(", ".join(parts), ARGS_CHARS) if parts else None


def first_line(tool: str, result: str | None) -> str:
    if tool in RESULT_NOT_KEPT:
        return ""
    for line in str(result or "").splitlines():
        if line.strip():
            return _clip(line, RESULT_CHARS)
    return ""


def entry(tool: str, raw_args: dict | str | None, result: str | None, status: str | None = None) -> dict[str, Any]:
    """One call as it's kept."""
    out: dict[str, Any] = {"tool": tool, "result": first_line(tool, result)}
    if (args := args_of(tool, raw_args)) is not None:
        out["args"] = args
    if status and status != "success":
        out["status"] = status
    return out


def kept(actions: list[dict]) -> list[dict]:
    """An evaluation's calls as its record keeps them (bounded)."""
    out = []
    for a in actions[:MAX_ENTRIES]:
        tool, args = str(a.get("tool") or "?"), a.get("args")
        if isinstance(args, str) and not args.lstrip().startswith("{"):
            # Already kept short when the call was seen (app/ai/chat.py): never read twice.
            kept_args = None if tool in ARGS_NOT_KEPT else args
            out.append({**entry(tool, None, a.get("result"), a.get("status")),
                        **({"args": kept_args} if kept_args else {})})
        else:
            out.append(entry(tool, args, a.get("result"), a.get("status")))
    return out


def line(actions: list[dict] | None) -> str:
    """Her tools as one line for her history: each call with its arguments and answer; repeats of one tool in a row
    folded ("phone_tap ×8, last: Tapped 'Next'"). Bounded: what doesn't fit is counted."""
    actions = [a for a in actions or [] if a.get("tool")]
    if not actions:
        return ""
    groups: list[list[dict]] = []
    for a in actions:
        if groups and groups[-1][0]["tool"] == a["tool"]:
            groups[-1].append(a)
        else:
            groups.append([a])
    pieces = []
    for group in groups:
        last = group[-1]
        if len(group) == 1:
            inside = "; ".join(x for x in (last.get("args"), last.get("result")) if x)
            pieces.append(f"{last['tool']} ({inside})" if inside else last["tool"])
        else:
            tail = f", last: {last['result']}" if last.get("result") else ""
            pieces.append(f"{last['tool']} ×{len(group)}{tail}")
    out, used = [], 0
    for i, piece in enumerate(pieces):
        if used + len(piece) > LINE_CHARS and out:
            rest = sum(len(g) for g in groups[i:])
            out.append(f"and {rest} more call{'s' if rest != 1 else ''}")
            break
        out.append(piece)
        used += len(piece) + 2
    return "; ".join(out)
