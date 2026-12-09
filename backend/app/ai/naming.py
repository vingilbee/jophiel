"""Her prompts name people (PLAN_PEOPLE_P3.md, Q6/Q18).

"The user" in text she reads is the owner, by name: whose phone, screen and accounts they are, and who she's speaking
with in the app chat. Someone else she's with is named where she's with them (services/mind_phone_scope.py). With no
name given, "your owner". Code identifiers (``user_id``) stay. Pure: a substitution over words, applied to her
prompt and to the descriptions of the tools she's given (app/ai/chat.py).
"""
from __future__ import annotations

import re

FALLBACK = "your owner"
_USER = re.compile(r"\b([Tt])he user(['’]s)?\b")


def owner(name: str | None) -> str:
    """The owner as she reads them: their name, or "your owner"."""
    return " ".join((name or "").split()) or FALLBACK


def name_people(text: str | None, name: str | None) -> str | None:
    """``text`` with "the user" (and "the user's") read as the owner by name."""
    if not text:
        return text
    who = owner(name)

    def put(match: re.Match) -> str:
        said = who if who != FALLBACK or match.group(1) == "t" else "Your owner"
        return said + ("'s" if match.group(2) else "")

    return _USER.sub(put, text)
