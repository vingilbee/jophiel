"""Promises per person (PLAN_PEOPLE_P3.md, Q12): a promise to Theo is Theo's.

A working item carries who it's with (``working_items.person_id``, the people table; the owner's row for the owner's).
What's open with someone is shown when she's with them and listed in the owner's chat as theirs (memory_manager's view
names them). A promise to someone on the phone is kept only by words that reach them in their conversation: a reply
the phone took (``kept_by_reply``, read by the same promise check as the app chat's, services/promise_check.py),
never by her words to the owner (``to_owner``: the app chat's delivery keeps only the owner's promises).

Who a new item is with: on a wake that can write to someone on the phone, the sender and conversation that wake is
bound to (``with_whom``: its follow-up, or its one bound message), never the owner and never whoever wrote last
there; when that can't be told, the tool says so (``Unbound``). Otherwise the owner, unless she names someone
(``person``: resolved by services/people.py, never matched on names to decide who's who).

A promise bound to someone on the phone keeps its conversation (``working_items.phone_conversation_id``): a reply
keeps it only when it was delivered in that conversation to that person (``phone_outbound.recipient_person_id``),
whenever it's first known as sent: the phone's done at once, a late done, or its echo (``kept_by_reply``;
idempotent: a promise already kept is never read again).
"""
from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import PhonePerson, WorkingItem
from app.db.session import SessionLocal

log = logging.getLogger(__name__)


class Unbound(ValueError):
    """Who this phone wake is with can't be told from what it's bound to: nothing is kept for anyone."""


def with_whom(db: Session, ev) -> tuple[uuid.UUID | None, dict | None]:
    """Who a promise made on this evaluation is with, and the phone follow-up that reaches them (``person_id``,
    ``conversation_id``, ``sender_id``…: ``phone_replies.follow_up_for``'s shape) when it's someone on the phone.
    ``(None, None)``: not a phone wake (the owner). On a phone wake it's the sender and conversation the wake is
    bound to: its follow-up, or the one person and conversation its bound messages share. Raises ``Unbound`` when
    that isn't there or can't be read: never the owner, never the newest sender."""
    from app.services import phone_replies

    if ev is None or getattr(ev, "phone_scope", None) is None:
        return None, None
    follow_up = getattr(ev, "phone_follow_up", None)
    if follow_up is not None:
        conversation, sender = follow_up.get("conversation_id"), follow_up.get("sender_id")
        person_id = follow_up.get("person_id")
    else:
        bound = {(t.get("conversation_id"), t.get("sender_id")) for t in getattr(ev, "reply_targets", None) or []}
        if len(bound) != 1:
            raise Unbound("this wake isn't bound to one person in one conversation"
                          + (f" (it answers {len(bound)})" if bound else "") + ", so who it's with can't be told: "
                          "nothing was kept. Name them (person) if it's for someone you know")
        conversation, sender = next(iter(bound))
        person_id = None
    if not conversation or not sender:
        raise Unbound("the conversation or sender this wake is bound to isn't known: nothing was kept")
    if person_id is None:
        try:
            person_id = phone_replies._person_for(ev.user_id, conversation, sender)
        except Exception as exc:  # noqa: BLE001 - what can't be read binds no one
            raise Unbound("who they are couldn't be read just now: nothing was kept") from exc
    person = db.get(PhonePerson, uuid.UUID(str(person_id))) if person_id else None
    if person is None or person.user_id != ev.user_id or person.entity_id is None:
        raise Unbound("who wrote there isn't recorded yet: nothing was kept")
    base = follow_up or {"person_id": str(person.id), "conversation_id": conversation, "sender_id": sender,
                         "is_group": bool(next((t.get("is_group") for t in ev.reply_targets), False)),
                         "event_id": next((t.get("event_id") for t in ev.reply_targets), None)}
    return person.entity_id, {**base, "person_id": str(person.id), "set_on": "phone"}


def bind(entry: WorkingItem | None, follow_up: dict | None) -> None:
    """Record the conversation a promise to someone on the phone was made in (the only one that can keep it)."""
    if entry is not None and follow_up and follow_up.get("conversation_id"):
        entry.phone_conversation_id = str(follow_up["conversation_id"])[:128]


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


def open_with(db: Session, user_id: uuid.UUID, entity_ids, *,
              kinds: tuple[str, ...] = ("commitment",)) -> list[WorkingItem]:
    """What's open of hers with these people (a ``linked`` set): her promises by default; ``kinds`` adds or picks
    others (``question``: her questions for them, from looking back: PLAN_PEOPLE_P4.md P6)."""
    ids = [e for e in entity_ids if e is not None]
    if not ids:
        return []
    return list(db.scalars(select(WorkingItem).where(
        WorkingItem.user_id == user_id, WorkingItem.kind.in_(kinds), WorkingItem.owner == "columbina",
        WorkingItem.closed_at.is_(None), WorkingItem.person_id.in_(ids)).order_by(WorkingItem.created_at)))


def open_in(db: Session, user_id: uuid.UUID, conversation_id: str, entity_ids) -> list[uuid.UUID]:
    """Her open promises to these people (a ``linked`` set) bound to this phone conversation, oldest first."""
    ids = [e for e in entity_ids if e is not None]
    if not ids:
        return []
    return list(db.scalars(select(WorkingItem.id).where(
        WorkingItem.user_id == user_id, WorkingItem.kind == "commitment", WorkingItem.owner == "columbina",
        WorkingItem.closed_at.is_(None), WorkingItem.phone_conversation_id == conversation_id,
        WorkingItem.person_id.in_(ids)).order_by(WorkingItem.created_at)))


def _first(evaluation) -> uuid.UUID | None:
    """The promise whose wake this evaluation is, if any (read first)."""
    raw = ((getattr(evaluation, "wake", None) or {}).get("input") or {}).get("item")
    try:
        return uuid.UUID(str(raw)) if raw else None
    except ValueError:
        return None


def kept_by_reply(user_id: uuid.UUID, conversation_id: str | None, recipient: uuid.UUID | None, text: str, *,
                  evaluation=None, judge=None) -> str:
    """Words the phone delivered in ``conversation_id`` to ``recipient`` (the phone person the reply was bound to):
    the promises to them (and anyone linked to them) bound to that conversation these words carry out are kept now;
    another member's in the same group never are. No recipient known: none, read by the promise check (fails closed: a promise it can't read stays open). The promise this
    wake is for is read first, then the rest in batches of ``promise_check.MAX``, so none is skipped. Idempotent: a
    promise already kept isn't read again. Returns a line for her, or ""."""
    from app.services import memory_manager, people, promise_check

    if not conversation_id or recipient is None or not (text or "").strip():
        return ""
    with SessionLocal() as db:
        person = db.get(PhonePerson, recipient)
        if person is None or person.user_id != user_id or person.entity_id is None:
            return ""
        ids = open_in(db, user_id, conversation_id, people.linked(db, user_id, person.entity_id))
    if not ids:
        return ""
    first = _first(evaluation)
    if first in ids:
        ids = [first] + [i for i in ids if i != first]
    done = []
    reasons = getattr(evaluation, "keeping", {}) or {}
    for at in range(0, len(ids), promise_check.MAX):
        promises = promise_check.candidates(user_id, ids[at:at + promise_check.MAX])
        kept, _ = promise_check.check(promises, text, judge=judge)
        if not kept:
            continue
        with SessionLocal.begin() as db:
            for item_id, revision in kept.items():
                entry = memory_manager.keep_promise(db, user_id, item_id, message_id=None,
                                                    reason=reasons.get(item_id) or "your words reached them there",
                                                    revision=revision)
                if entry is not None:
                    done.append(f'[{memory_manager.ref(entry)}] "{entry.text}"')
    return ("Kept, now that it reached them: " + "; ".join(done) + ".") if done else ""


def kept_by_late_receipt(action_id: uuid.UUID, *, judge=None, background: bool = True) -> None:
    """A reply of hers first known as sent after she'd moved on, by the phone's late done or by its echo coming back
    (services/phone_actions.py ``_record_late``, services/phone_people.py ``ingest``): the same completion as one
    done at once (``kept_by_reply``, idempotent), for the person it was bound to. In the background by default: the
    request that brought the news never waits on a model."""
    from app.db.models import PhoneOutbound

    def run() -> None:
        try:
            with SessionLocal() as db:
                row = db.get(PhoneOutbound, action_id)
                if row is None or row.asked_by != "her" or row.status != "sent":
                    return
                user_id, conversation_id, recipient, text = (row.user_id, row.conversation_id,
                                                             row.recipient_person_id, row.text)
            kept_by_reply(user_id, conversation_id, recipient, text, judge=judge)
        except Exception:  # noqa: BLE001 - bookkeeping never changes what was sent
            log.exception("person_promises: a late receipt's promises couldn't be read")

    if not background:
        run()
        return
    import threading
    threading.Thread(target=run, name="late-receipt-promises", daemon=True).start()
