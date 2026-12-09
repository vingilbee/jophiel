"""Promises per person (PLAN_PEOPLE_P3.md, Q12): a promise to Theo is Theo's.

A working item carries who it's with (``working_items.person_id``, the people table; the owner's row for the owner's).
What's open with someone is shown when she's with them and listed in the owner's chat as theirs (memory_manager's view
names them). A promise to someone on the phone is kept only by words that reach them in their conversation: a reply
the phone took (``kept_by_reply``, read by the same promise check as the app chat's, services/promise_check.py),
never by her words to the owner (``to_owner``: the app chat's delivery keeps only the owner's promises).

Who a new item is with: on a wake that can write to someone on the phone, the person she'd answer (``with_whom``);
otherwise the owner, unless she names someone (``person``: resolved by services/people.py, never matched on names to
decide who's who).
"""
from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import PhonePerson, WorkingItem
from app.db.session import SessionLocal

log = logging.getLogger(__name__)


def with_whom(db: Session, ev) -> tuple[uuid.UUID | None, dict | None]:
    """Who a promise made on this evaluation is with, and the phone follow-up that reaches them (the conversation
    it binds to, ``phone_replies.follow_up_for``'s shape) when it's someone on the phone. ``(None, None)``: the
    owner (no one to bind)."""
    from app.services import phone_replies

    if ev is None or getattr(ev, "phone_scope", None) is None:
        return None, None
    follow_up = getattr(ev, "phone_follow_up", None)
    if follow_up is None:
        targets = getattr(ev, "reply_targets", None) or []
        if not targets:
            return None, None
        try:
            follow_up = phone_replies.follow_up_for(ev.user_id, targets[-1]["handle"])
        except ValueError:
            follow_up = None
    person = db.get(PhonePerson, uuid.UUID(str(follow_up["person_id"]))) if follow_up and follow_up.get(
        "person_id") else None
    if person is None or person.user_id != ev.user_id:
        return None, None
    return person.entity_id, {**follow_up, "set_on": "phone"}


def name(db: Session, user_id: uuid.UUID, person_id: uuid.UUID | None) -> str | None:
    """How she reads who an item is with: None for the owner (and for no one recorded)."""
    from app.services import people

    if person_id is None or person_id == user_id:
        return None
    who = people.who(db, user_id, person_id)
    if who is None:
        return "someone you no longer know"
    if who.phone is not None:
        from app.services import phone_people
        return phone_people._clean(who.phone.display_name, 40) or "someone on their phone"
    from app.services import memory_entities
    return memory_entities.label(who.entity)


def to_owner(db: Session, user_id: uuid.UUID, item_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """Of these items, the ones her words to the owner can keep: the owner's (or no one's)."""
    if not item_ids:
        return []
    rows = db.execute(select(WorkingItem.id, WorkingItem.person_id).where(
        WorkingItem.user_id == user_id, WorkingItem.id.in_(item_ids))).all()
    theirs = {row.id for row in rows if row.person_id not in (None, user_id)}
    return [i for i in item_ids if i not in theirs]


def open_with(db: Session, user_id: uuid.UUID, entity_ids) -> list[WorkingItem]:
    """Her open promises to these people (a ``linked`` set)."""
    ids = [e for e in entity_ids if e is not None]
    if not ids:
        return []
    return list(db.scalars(select(WorkingItem).where(
        WorkingItem.user_id == user_id, WorkingItem.kind == "commitment", WorkingItem.owner == "columbina",
        WorkingItem.closed_at.is_(None), WorkingItem.person_id.in_(ids)).order_by(WorkingItem.created_at)))


def kept_by_reply(user_id: uuid.UUID, entity_id: uuid.UUID | None, text: str, *, evaluation=None,
                  judge=None) -> str:
    """Words the phone took for someone (``entity_id``): the promises to them these words carry out are kept now,
    read by the promise check (fails closed: a promise it can't read stays open). Returns a line for her, or ""."""
    from app.services import memory_manager, people, promise_check

    if entity_id is None or not (text or "").strip():
        return ""
    with SessionLocal() as db:
        ids = [p.id for p in open_with(db, user_id, people.linked(db, user_id, entity_id))]
    if not ids:
        return ""
    promises = promise_check.candidates(user_id, ids)
    kept, _ = promise_check.check(promises, text, judge=judge)
    if not kept:
        return ""
    done = []
    with SessionLocal.begin() as db:
        for item_id, revision in kept.items():
            reason = (getattr(evaluation, "keeping", {}) or {}).get(item_id) or "your words reached them there"
            entry = memory_manager.keep_promise(db, user_id, item_id, message_id=None, reason=reason,
                                                revision=revision)
            if entry is not None:
                done.append(f'[{memory_manager.ref(entry)}] "{entry.text}"')
    return ("Kept, now that it reached them: " + "; ".join(done) + ".") if done else ""
