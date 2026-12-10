"""Her tools for joining two records of one person, and undoing that (PLAN_PEOPLE_P1.md §5).

Whether two are one is hers to judge; ``services/people.py`` keeps the rules (a link moves nothing, whose word it
rests on, the owner's word only from their own message). On a phone-scoped wake (``phone_scope``: the phone
conversation the wake may write to) she finds only the people in that conversation and "the user", and the
answer names nothing of the owner's side.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Literal

from langchain_core.tools import BaseTool, tool

from app.db.session import SessionLocal
from app.services import people
from app.services.people import PeopleError

Basis = Literal["owner", "seen", "claimed"]


def build_link_tools(user_id: uuid.UUID, *, message_id: uuid.UUID | None = None,
                     phone_scope: str | None = None) -> list[BaseTool]:
    """``message_id``: the user's own message this reply answers (the only thing ``basis="owner"`` can rest on).
    ``phone_scope``: a wake that can write to someone on the phone (its conversation: where a link made there is
    kept)."""

    def one(db, words: str):
        # Anyone she knows (PLAN_PEOPLE_P3.md: information is open on a phone wake too); a link made there is still
        # that conversation's own record (``people.link`` ``scoped``), and never rests on the owner's word.
        found = people.resolve(db, user_id, words)
        if not found:
            raise PeopleError(f'no one you know is "{" ".join(words.split())[:60]}"')
        if len(found) > 1:
            listed = "; ".join(w.text() for w in found[:people.SHOWN])
            raise PeopleError(f'"{" ".join(words.split())[:60]}" could be {len(found)} people ({listed}): name one '
                              "by its handle, or ask which they mean")
        return found[0]

    def run(fn) -> str:
        def call() -> str:
            with SessionLocal() as db:
                try:
                    result = fn(db)
                    db.commit()
                except PeopleError as exc:
                    db.rollback()
                    return f"Not done: {exc.message}."
            from app.services import system_signals
            system_signals.emit(user_id, "mind", "memory", "person_link")
            return result
        return call

    @tool
    async def same_person(a: str, b: str, why: str, basis: Basis) -> str:
        """Record that two people you know are one person: two records of the same someone (a person on the phone
        and someone the user has told you about, an old number and a new one, someone and the user themselves).
        Nothing moves: reading either reads both, and not_same_person undoes it.
        a, b: "the user", a handle you were shown in brackets (person:…, entity:…), or a name.
        why: in your own words, never someone's message.
        basis: whose word it rests on: "owner" the user told you so in their message, "seen" you saw it yourself,
        "claimed" only that person's own word."""
        def do(db) -> str:
            if basis == "owner" and phone_scope is not None:
                raise PeopleError("the user's word counts only from their own message to you in the app")
            first, second = one(db, a), one(db, b)
            row, made = people.link(db, user_id, first.id, second.id, basis=basis, reason=why,
                                    message_id=message_id,
                                    phone_conversation_id=phone_scope, scoped=phone_scope is not None)
            if not made:
                return f"Already one person: {first.text()} and {second.text()}."
            return f"Linked: {first.text()} is {second.text()} ({people.BASIS_WORDS[basis]})."
        return await asyncio.to_thread(run(do))

    @tool
    async def not_same_person(a: str, b: str, why: str) -> str:
        """Undo a link you made with same_person: they're two people after all. Each keeps exactly what it had.
        a, b: as for same_person. why: in your own words."""
        def do(db) -> str:
            first, second = one(db, a), one(db, b)
            people.unlink(db, user_id, first.id, second.id, reason=why, conversation=phone_scope)
            return f"Undone: {first.text()} and {second.text()} are two people again."
        return await asyncio.to_thread(run(do))

    return [same_person, not_same_person]
