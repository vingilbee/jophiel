"""Her ``let_go`` tool (PLAN_PEOPLE_P2.md 2c): someone asked her to forget something, and she lets it go.

Letting go keeps the memory and leaves it out of what's put in front of her, out of her follow-ups and out of
anything she passes on (services/memory_let_go.py); she still knows it if they bring it up. Whose words count is
checked against what was actually said, never taken from her: on the user's reply turns, their words must be in the
message she's answering; on a wake kept to one phone conversation (``phone_scope``), in that conversation's messages
from the person she names, and there the request covers only what that person (or someone linked to them by the
owner's word or by what she saw) told her, and the answer names nothing of the owner's side.
"""
from __future__ import annotations

import asyncio
import uuid

from langchain_core.tools import BaseTool, tool

from app.db.models import ChatMessage
from app.db.session import SessionLocal
from app.services import memory_let_go
from app.services.memory_let_go import LetGoError


def _plain(text: str | None) -> str:
    return " ".join((text or "").split()).casefold()


def _said_in(words: str, text: str | None) -> bool:
    return bool(_plain(words)) and _plain(words) in _plain(text)


def _phone_source(db, user_id: uuid.UUID, conversation: str, asker: uuid.UUID, words: str) -> dict | None:
    """The newest message in that conversation from this person whose text holds their words."""
    from app.services import phone_review

    client = phone_review._client()
    if client is None:
        raise LetGoError("their messages can't be read just now")
    _room, persons, rows = phone_review.rows_for(db, user_id, conversation,
                                                 phone_review.entries(client, user_id, conversation))
    for row in reversed(rows):
        person = persons.get(row.person) if row.who == "person" else None
        if person is not None and person.entity_id == asker and _said_in(words, row.text):
            return row.source
    return None


def build_let_go_tools(user_id: uuid.UUID, *, message_id: uuid.UUID | None = None,
                       phone_scope: str | None = None) -> list[BaseTool]:
    """``message_id``: the user's own message this reply answers. ``phone_scope``: a wake kept to one phone
    conversation. One of the two."""

    def do(who: str | None, words: str, about: str) -> str:
        from app.services import people

        with SessionLocal() as db:
            try:
                if phone_scope is not None:
                    found = people.resolve(db, user_id, who or "", phone_scope=phone_scope)
                    found = [w for w in found if not people.is_owner(user_id, w.id)]
                    if len(found) != 1:
                        raise LetGoError("name the one person in this conversation who asked (their name or handle)")
                    asker = found[0].id
                    source = _phone_source(db, user_id, phone_scope, asker, words)
                    if source is None:
                        raise LetGoError("their words must be copied exactly from their own message here")
                else:
                    message = db.get(ChatMessage, message_id) if message_id is not None else None
                    if message is None or message.role != "user" or not _said_in(words, message.content):
                        raise LetGoError("their words must be copied exactly from the message you're answering")
                    asker, source = people.owner_entity(db, user_id).id, {"app": str(message_id)}
                row, let = memory_let_go.request(db, user_id, asked_by=asker, words=words, about=about,
                                                 source=source)
                db.commit()
            except LetGoError as exc:
                db.rollback()
                return f"Not done: {exc.message}."
        from app.services import system_signals
        system_signals.emit(user_id, "mind", "memory", "let_go")
        if let:
            return (f"Let go: {len(let)} memor{'y' if len(let) == 1 else 'ies'}. You keep {'it' if len(let) == 1 else 'them'}, "
                    "but won't bring it up or pass it on; if they bring it up, you still know.")
        if row.status == "matched":
            return "Already let go."
        return ("Noted: nothing you keep matches it yet. Whatever of it you'd keep from this conversation is let go "
                "when it's written down.")

    if phone_scope is not None:
        @tool
        async def let_go(who: str, words: str, about: str) -> str:
            """Someone in this conversation asked you to forget something ("forget I told you that", "don't
            remember this"): let it go. You keep it, but you won't bring it up or pass it on. Only what they told
            you.
            who: the person who asked (their name or handle).
            words: their words asking it, copied exactly from their message here.
            about: what they meant, in your own words ("Maya's diagnosis")."""
            return await asyncio.to_thread(do, who, words, about)
    else:
        @tool
        async def let_go(words: str, about: str) -> str:
            """The user asked you to forget something ("forget I said that", "don't keep that", "forget what Theo
            said about Maya"): let it go. You keep it, but you won't bring it up, follow it up or pass it on; if
            they bring it up themselves, you still know.
            words: their words asking it, copied exactly from their message.
            about: what they meant, in your own words ("the argument with their brother")."""
            return await asyncio.to_thread(do, None, words, about)

    return [let_go]
