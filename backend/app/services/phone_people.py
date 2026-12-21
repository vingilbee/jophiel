"""People she meets through the user's phone (affinity B1: docs/PHONE_PHASE_8_AFFINITY_B1.md).

Who wrote, told apart by the phone's opaque sender ids, which conversations they share, her relationship record
with each (the defaults only in B1: nothing here changes a label or the note) and what she said to whom through a
reply button (``phone_outbound``). Names, opaque ids and her own sent text only: no message text from anyone else
is stored here.

- **Ingestion** (``ingest``, from ``phone_notifications.report`` after its Redis write, its own transaction): a
  conversation per ``conversation_id``, a person per sender id (created with a key only
  when the key truly doesn't exist), memberships. Never merged automatically; the same snapshot twice changes only
  ``last_seen_at``; a failure logs and never fails the phone's report.
- **Her replies echoed back** (``record_outbound`` / ``settle_outbound`` from ``phone_actions.act``; matching in
  ingestion): a new ``owner`` message in that conversation within ``ECHO_WINDOW`` whose normalized text equals one
  sent-or-unknown row's, and only one, is hers. Anything ambiguous stays "answered from the phone": the user's
  words are never claimed as hers.
- **What her moments say** (``known`` / ``bracket``): a ``person:`` handle, contact or not, new or seen before,
  whether she has spoken with them, the other conversations they share with the user (titles only). Never a label
  or a score.
- **"How do you feel about Rina?"** (``read_person``): what she knows of that person (her notes from looking back
  over their chats, services/conversation_review.py), on the user's reply turns.
- **B2** (services/phone_relationships.py): requests for space, memories of that person shown by ``read_person``.
- **Inspection** (``inspect`` / ``delete_person``): ``/api/memory/people``. Deleting a person forgets them
  (services/people.py ``forget``): keys, memberships, her notes on them, their row in the people table and its
  links; her sent text stays (``person_id`` dropped).
- **Who they are** (PLAN_PEOPLE_P1.md): every phone person is a person, an entity of their own made with them
  (``entity_id``); the tables here are how she reaches them. Two alike names stay two until she links them.

Facts only: nothing here decides what she does.
"""
from __future__ import annotations

import hashlib
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import String, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import (
    MemoryEntity, PhoneConversation, PhoneConversationMember, PhoneOutbound, PhonePerson, PhonePersonKey,
)
from app.db.session import SessionLocal
from app.services import phone_state

log = logging.getLogger(__name__)

OWNER_SENDER = "owner"  # phone_notifications.OWNER_SENDER: a message written on the phone itself
HANDLE_PREFIX = "person:"
NAMES_KEPT = 10  # earlier display names kept per person
NAME_CHARS = 40
ECHO_WINDOW = timedelta(minutes=10)
CLOCK_SKEW = timedelta(seconds=60)  # the phone's clock against ours, when an echo is matched
NEW_SECONDS = 600  # a person first seen this close to a notification is "new" in it
SHARED_SHOWN = 3
SENT_CHARS = 200  # her own sent words, as a line beside news shows them
SENT_SHOWN = 3

# A reply's result (phone_actions statuses) -> what the outbound row says.
SETTLED = {"done": "sent", "failed": "failed", "refused": "failed", "expired": "failed", "notified": "failed",
           "unconfirmed": "unknown"}


def handle(person_id: uuid.UUID | str) -> str:
    """The short handle she sees ("person:7c1e2a9b"): a hash, the ids stay out of prompts."""
    return HANDLE_PREFIX + hashlib.sha256(str(person_id).encode()).hexdigest()[:8]


def _clean(value: str | None, limit: int) -> str:
    words = " ".join((value or "").split())
    return words if len(words) <= limit else words[: limit - 1] + "…"


def _normalized(text: str | None) -> str:
    return " ".join((text or "").split()).casefold()


def _utc(at: float) -> datetime:
    return datetime.fromtimestamp(at, timezone.utc)


def _message_at(message: dict, fallback: datetime) -> datetime:
    raw = message.get("at")
    if not raw:
        return fallback
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return fallback
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def echo_id(message: dict) -> str:
    """A message's own id for echo matching: the phone's ``event_id``, else a hash of what identifies it."""
    if message.get("event_id"):
        return str(message["event_id"])[:128]
    raw = f"{message.get('sender_id')}\x00{message.get('at')}\x00{message.get('text')}"
    return "h:" + hashlib.sha256(raw.encode()).hexdigest()[:40]


# --------------------------------------------------------------------------- #
# Ingestion
# --------------------------------------------------------------------------- #

SENT_BY_ECHO = "phone_people.sent_by_echo"  # session info: replies of hers its echoes settled as sent


def ingest(user_id: uuid.UUID | str, snapshots: Iterable[tuple[Any, list[dict]]], *,
           now: float | None = None) -> bool:
    """Record who wrote in these posted snapshots, in order, in one transaction of its own. Each is
    (``phone_notifications.Notification``, the owner messages that snapshot shows for the first time): only those
    are matched as her replies coming back. Returns whether it worked; a failure is logged, never raised."""
    snapshots = [(n, fresh) for n, fresh in snapshots if n.messages]
    if not snapshots:
        return True
    at = _utc(time.time() if now is None else now)
    user = uuid.UUID(str(user_id))
    try:
        with SessionLocal.begin() as db:
            for notification, fresh in snapshots:
                _ingest_one(db, user, notification, at, fresh)
            sent = list(db.info.pop(SENT_BY_ECHO, []))
    except Exception:  # noqa: BLE001 - the phone's report never fails because of this
        log.warning("phone_people: could not record who wrote for user %s", user_id, exc_info=True)
        return False
    # Replies of hers first known as sent from their echo (committed now): what they carried out is read, as for one
    # the phone said was done (services/person_promises.py, idempotent).
    if sent:
        from app.services import person_promises
        for action_id in sent:
            person_promises.kept_by_late_receipt(action_id)
    return True


def _ingest_one(db: Session, user_id: uuid.UUID, n: Any, now: datetime, fresh_owner: list[dict]) -> None:
    conversation = None
    if n.conversation_id:
        values = {"user_id": user_id, "conversation_id": n.conversation_id,
                  "conversation_identity": n.conversation_identity, "package": n.package, "app": n.app,
                  "is_group": bool(n.is_group), "title": (n.conversation or n.title or None), "last_seen_at": now}
        statement = insert(PhoneConversation).values(id=uuid.uuid4(), **values)
        statement = statement.on_conflict_do_update(
            constraint="uq_phone_conversations_conversation",
            set_={"conversation_identity": func.coalesce(statement.excluded.conversation_identity,
                                                         PhoneConversation.conversation_identity),
                  "package": func.coalesce(statement.excluded.package, PhoneConversation.package),
                  "app": func.coalesce(statement.excluded.app, PhoneConversation.app),
                  "is_group": statement.excluded.is_group,
                  "title": func.coalesce(statement.excluded.title, PhoneConversation.title),
                  "last_seen_at": func.greatest(statement.excluded.last_seen_at, PhoneConversation.last_seen_at)})
        conversation = db.scalar(statement.returning(PhoneConversation.id))
    for message in n.messages:
        sender_id = message.get("sender_id")
        if not sender_id or sender_id == OWNER_SENDER:
            continue
        person = _person_for(db, user_id, message, now)
        if conversation is not None:
            statement = insert(PhoneConversationMember).values(
                conversation_id=conversation, person_id=person.id, last_message_at=_message_at(message, now))
            db.execute(statement.on_conflict_do_update(
                index_elements=[PhoneConversationMember.conversation_id, PhoneConversationMember.person_id],
                set_={"last_message_at": func.greatest(PhoneConversationMember.last_message_at,
                                                       statement.excluded.last_message_at)}))
    if n.conversation_id and fresh_owner:
        _match_echoes(db, user_id, n.conversation_id, fresh_owner, now)


def _person_for(db: Session, user_id: uuid.UUID, message: dict, now: datetime) -> PhonePerson:
    """The person behind a sender id: created with its key only when the key doesn't exist."""
    sender_id = str(message["sender_id"])
    name = _clean(message.get("sender"), 120) or None
    key = db.scalar(select(PhonePersonKey).where(PhonePersonKey.user_id == user_id,
                                                 PhonePersonKey.sender_id == sender_id))
    if key is None:
        try:
            with db.begin_nested():
                # Who they are: a person of their own in the people table (services/people.py), made with them.
                entity = MemoryEntity(user_id=user_id, kind="person", name=name,
                                      relation=None if name else "someone on their phone",
                                      metadata_={"names": [name] if name else []})
                db.add(entity)
                db.flush()
                person = PhonePerson(user_id=user_id, display_name=name, names=[], in_contacts=message.get("in_contacts"),
                                     first_seen_at=now, last_seen_at=now, entity_id=entity.id)
                db.add(person)
                db.flush()
                db.add(PhonePersonKey(user_id=user_id, sender_id=sender_id,
                                      identity=message.get("identity") or "name", person_id=person.id))
                db.flush()
            return person
        except IntegrityError:  # another report created them first
            key = db.scalar(select(PhonePersonKey).where(PhonePersonKey.user_id == user_id,
                                                         PhonePersonKey.sender_id == sender_id))
            if key is None:
                raise
    person = db.get(PhonePerson, key.person_id, with_for_update=True)
    if name and name != person.display_name:
        if person.display_name and person.display_name not in person.names:
            person.names = [*person.names, person.display_name][-NAMES_KEPT:]
        person.display_name = name
        entity = db.get(MemoryEntity, person.entity_id)
        if entity is not None:  # their row in the people table follows the name the phone shows
            names = [n for n in (entity.metadata_ or {}).get("names", []) if n != name]
            entity.metadata_ = {**(entity.metadata_ or {}), "names": [*names, name][-NAMES_KEPT:]}
            entity.name, entity.relation = name, None
    if message.get("in_contacts") is not None and message["in_contacts"] != person.in_contacts:
        person.in_contacts = message["in_contacts"]
    if now > person.last_seen_at:
        person.last_seen_at = now
    return person


def _match_echoes(db: Session, user_id: uuid.UUID, conversation_id: str, messages: list[dict],
                  now: datetime) -> None:
    """Her replies coming back as ``owner`` messages newly shown in this conversation: matched only when exactly
    one of her sends fits. An owner message seen in an earlier snapshot is never matched later (it was there
    before the send, or already judged), so a reply still in flight (``sending``: the phone posted it before its
    receipt came back) is matched too: the echo shows it was sent, and a timeout after it never makes it unknown.
    A reply first known as sent this way has what it carried out read once it's committed (``ingest``)."""
    for message in messages:
        if message.get("sender_id") != OWNER_SENDER or not _normalized(message.get("text")):
            continue
        event = echo_id(message)
        if db.scalar(select(PhoneOutbound.id).where(PhoneOutbound.user_id == user_id,
                                                    PhoneOutbound.echo_event_id == event)):
            continue
        at = _message_at(message, now)
        rows = db.scalars(select(PhoneOutbound).where(
            PhoneOutbound.user_id == user_id, PhoneOutbound.conversation_id == conversation_id,
            PhoneOutbound.status.in_(("sending", "sent", "unknown")), PhoneOutbound.echo_event_id.is_(None),
            PhoneOutbound.created_at >= at - ECHO_WINDOW, PhoneOutbound.created_at <= at + CLOCK_SKEW,
        ).with_for_update()).all()
        same = [row for row in rows if _normalized(row.text) == _normalized(message.get("text"))]
        if len(same) != 1:
            continue  # the user's own words, or ambiguous: never claimed as hers
        row = same[0]
        try:
            with db.begin_nested():
                row.echo_event_id = event
                first_sent = row.status in ("sending", "unknown")
                if first_sent:
                    row.status = "sent"
                row.settled_at = row.settled_at or now
                db.flush()
            if first_sent and row.asked_by == "her":
                db.info.setdefault(SENT_BY_ECHO, []).append(row.id)
        except IntegrityError:
            continue


# --------------------------------------------------------------------------- #
# What she said to whom
# --------------------------------------------------------------------------- #

def record_outbound(user_id: uuid.UUID, action_id: uuid.UUID, *, key: str, conversation_id: str | None,
                    revision: int, text: str, asked_by: str = "user") -> bool:
    """A ``reply_notification`` about to be dispatched (``sending``). ``person_id`` only for a direct chat with one
    known member. Returns whether it was recorded (a failure is logged: the send itself isn't blocked)."""
    try:
        with SessionLocal.begin() as db:
            person_id = None
            if conversation_id:
                conversation = db.scalar(select(PhoneConversation).where(
                    PhoneConversation.user_id == user_id, PhoneConversation.conversation_id == conversation_id))
                if conversation is not None and not conversation.is_group:
                    members = db.scalars(select(PhoneConversationMember.person_id).where(
                        PhoneConversationMember.conversation_id == conversation.id).limit(2)).all()
                    person_id = members[0] if len(members) == 1 else None
            db.add(PhoneOutbound(id=action_id, user_id=user_id, conversation_id=conversation_id, person_id=person_id,
                                 notification_key=key, revision=revision, text=text, asked_by=asked_by,
                                 status="sending"))
        return True
    except SQLAlchemyError:
        log.warning("phone_people: a reply could not be recorded before sending", exc_info=True)
        return False


def claim_outbound(user_id: uuid.UUID, attempt_key: str, *, key: str, conversation_id: str, revision: int,
                   text: str, person_id: uuid.UUID | None,
                   recipient_person_id: uuid.UUID | None = None) -> uuid.UUID | None:
    """Claim one attempt of hers (affinity B3, services/phone_replies.py) before it's published: the ``sending``
    row, under ``attempt_key``. Returns its action id, or None when that attempt was already claimed (or the claim
    couldn't be written: then nothing is sent). ``person_id`` only for a direct chat; ``recipient_person_id``: the
    person it answers, in a group too (whose promises its delivery may keep)."""
    try:
        with SessionLocal.begin() as db:
            claimed = db.scalar(insert(PhoneOutbound).values(
                id=uuid.uuid4(), user_id=user_id, conversation_id=conversation_id, person_id=person_id,
                recipient_person_id=recipient_person_id, notification_key=key, revision=revision, text=text, asked_by="her", status="sending",
                attempt_key=attempt_key[:300],
            ).on_conflict_do_nothing(index_elements=["user_id", "attempt_key"],
                                     index_where=PhoneOutbound.attempt_key.is_not(None))
                .returning(PhoneOutbound.id))
        return claimed
    except SQLAlchemyError:
        log.warning("phone_people: a reply attempt could not be claimed", exc_info=True)
        return None


def settle_outbound(action_id: uuid.UUID, result: str) -> bool:
    """A reply's result: ``done`` -> sent, ``failed`` / ``refused`` / ``expired`` -> failed, no answer
    (``unconfirmed``) -> unknown (never resent). A late answer settles an unknown one, unless an echo already
    showed it was sent. Returns whether this call settled it as sent (once per reply)."""
    status = SETTLED.get(result)
    if status is None:
        return False
    try:
        with SessionLocal.begin() as db:
            changed = db.scalar(update(PhoneOutbound).where(
                PhoneOutbound.id == action_id,
                or_(PhoneOutbound.status == "sending",
                    (PhoneOutbound.status == "unknown") & PhoneOutbound.echo_event_id.is_(None)),
            ).values(status=status, settled_at=None if status == "unknown" else func.now())
                .returning(PhoneOutbound.id))
        return changed is not None and status == "sent"
    except SQLAlchemyError:
        log.warning("phone_people: a reply's result could not be recorded", exc_info=True)
        return False


def echoed(user_id: uuid.UUID | str, events: Iterable[str]) -> set[str]:
    """Which of these owner messages are her replies coming back (an empty set when unknown: never claimed)."""
    events = list(dict.fromkeys(events))
    if not events:
        return set()
    try:
        with SessionLocal() as db:
            return set(db.scalars(select(PhoneOutbound.echo_event_id).where(
                PhoneOutbound.user_id == uuid.UUID(str(user_id)), PhoneOutbound.echo_event_id.in_(events))))
    except SQLAlchemyError:
        log.warning("phone_people: echoes could not be read", exc_info=True)
        return set()


def recent_sends(user_id: uuid.UUID | str, conversation_ids: Iterable[str | None], *, at: float,
                 window: timedelta = ECHO_WINDOW) -> dict[str, str]:
    """What she last sent into each of these conversations within ``window`` of ``at``, as a note for the line
    that shows it ("you sent "Okay." here 50 s ago"): her own words, so a message of hers coming back is never read
    as someone else's news. Sends still in flight or unconfirmed count (they may be what's showing); failed ones
    don't. Nothing for a conversation with none, or when it can't be read (logged)."""
    wanted = [c for c in dict.fromkeys(conversation_ids) if c]
    if not wanted:
        return {}
    since = _utc(at) - window
    try:
        with SessionLocal() as db:
            rows = db.execute(
                select(PhoneOutbound.conversation_id, PhoneOutbound.text, PhoneOutbound.created_at,
                       PhoneOutbound.status)
                .where(PhoneOutbound.user_id == uuid.UUID(str(user_id)),
                       PhoneOutbound.conversation_id.in_(wanted),
                       PhoneOutbound.status.in_(("sending", "sent", "unknown")),
                       PhoneOutbound.created_at >= since)
                .order_by(PhoneOutbound.created_at.desc())).all()
    except SQLAlchemyError:
        log.warning("phone_people: her recent sends could not be read", exc_info=True)
        return {}
    out: dict[str, str] = {}
    for conversation_id, text, created_at, status in rows:
        if conversation_id in out:
            continue  # the latest only
        ago = phone_state.span(max(0.0, at - created_at.timestamp()))
        state = "" if status == "sent" else (" (still sending)" if status == "sending" else " (not confirmed)")
        out[conversation_id] = f'you sent "{_clean(text, SENT_CHARS)}" here {ago} ago{state}'
    return out


# --------------------------------------------------------------------------- #
# Who wrote, as her moments say it
# --------------------------------------------------------------------------- #

@dataclass
class Shared:
    conversation_id: str
    title: str | None
    is_group: bool
    app: str | None


@dataclass
class Known:
    person_id: uuid.UUID
    display_name: str | None
    names: list[str]
    in_contacts: bool | None
    first_seen_at: datetime
    last_seen_at: datetime
    conversations: list[Shared] = field(default_factory=list)
    sent: int = 0
    last_sent_at: datetime | None = None

    @property
    def handle(self) -> str:
        return handle(self.person_id)


def _known(db: Session, user_id: uuid.UUID, people: list[PhonePerson]) -> dict[uuid.UUID, Known]:
    ids = [p.id for p in people]
    out = {p.id: Known(p.id, p.display_name, list(p.names or []), p.in_contacts, p.first_seen_at, p.last_seen_at)
           for p in people}
    if not ids:
        return out
    rows = db.execute(select(PhoneConversationMember.person_id, PhoneConversation.conversation_id,
                             PhoneConversation.title, PhoneConversation.is_group, PhoneConversation.app)
                      .join(PhoneConversation, PhoneConversation.id == PhoneConversationMember.conversation_id)
                      .where(PhoneConversationMember.person_id.in_(ids))
                      .order_by(PhoneConversationMember.last_message_at.desc().nulls_last()))
    for person_id, conversation_id, title, is_group, app in rows:
        out[person_id].conversations.append(Shared(conversation_id, title, is_group, app))
    for person_id, count, last in db.execute(
            select(PhoneOutbound.person_id, func.count(), func.max(PhoneOutbound.created_at))
            .where(PhoneOutbound.user_id == user_id, PhoneOutbound.person_id.in_(ids), PhoneOutbound.status == "sent")
            .group_by(PhoneOutbound.person_id)):
        out[person_id].sent, out[person_id].last_sent_at = count, last
    return out


def known(user_id: uuid.UUID | str, sender_ids: Iterable[str]) -> dict[str, Known] | None:
    """What she knows about each sender id that has a person (a sender id with none is left out). None when the
    records can't be read (unknown, never "new")."""
    sender_ids = [s for s in dict.fromkeys(sender_ids) if s and s != OWNER_SENDER]
    if not sender_ids:
        return {}
    user = uuid.UUID(str(user_id))
    try:
        with SessionLocal() as db:
            keys = db.execute(select(PhonePersonKey.sender_id, PhonePerson)
                              .join(PhonePerson, PhonePerson.id == PhonePersonKey.person_id)
                              .where(PhonePersonKey.user_id == user, PhonePersonKey.sender_id.in_(sender_ids))).all()
            found = _known(db, user, [person for _, person in keys])
            return {sender_id: found[person.id] for sender_id, person in keys}
    except SQLAlchemyError:
        log.warning("phone_people: who wrote could not be looked up", exc_info=True)
        return None


def _where(shared: Shared) -> str:
    title = _clean(shared.title, NAME_CHARS)
    if shared.is_group:
        return f'"{title}" group' if title else "a group"
    return "a direct chat" + (f" ({_clean(shared.app, 20)})" if shared.app else "")


def bracket(person: Known | None, *, conversation_id: str | None, at: float, looked_up: bool = True) -> str:
    """What she knows about who wrote, for a notification line: "person:7c1e2a9b, a contact, you two haven't
    spoken; also in "Band" group". ``looked_up`` False (the records couldn't be read) or no person recorded:
    "couldn't look them up", never "new"."""
    if person is None or not looked_up:
        return "couldn't look them up"
    parts = [person.handle]
    if person.in_contacts is True:
        parts.append("a contact")
    elif person.in_contacts is False:
        parts.append("not in their contacts")
    age = at - person.first_seen_at.timestamp()
    parts.append("new" if age < NEW_SECONDS else f"seen before (first {phone_state.span(age)} ago)")
    if person.sent:
        parts.append(f"you've written to them {person.sent} time{'s' if person.sent != 1 else ''}, last "
                     f"{phone_state.span(at - person.last_sent_at.timestamp())} ago")
    else:
        parts.append("you two haven't spoken")
    text = ", ".join(parts)
    others = [s for s in person.conversations if s.conversation_id != conversation_id][:SHARED_SHOWN]
    if others:
        text += "; also in " + ", ".join(_where(s) for s in others)
    return text


def brackets(user_id: uuid.UUID | str, senders: Iterable[tuple[str | None, str]], *, at: float) -> dict[tuple, str]:
    """``bracket`` for each (conversation id, sender id), with one lookup."""
    senders = [(c, s) for c, s in dict.fromkeys(senders) if s and s != OWNER_SENDER]
    if not senders:
        return {}
    found = known(user_id, [s for _, s in senders])
    return {(c, s): bracket((found or {}).get(s), conversation_id=c, at=at, looked_up=found is not None)
            for c, s in senders}


# --------------------------------------------------------------------------- #
# "How do you feel about Rina?" and inspection
# --------------------------------------------------------------------------- #

def resolve(db: Session, user_id: uuid.UUID, name: str) -> list[PhonePerson]:
    """People by a handle ("person:7c1e2a9b") or a name (shown now or before; exact first, else a part of it)."""
    wanted = " ".join((name or "").split())
    if not wanted:
        return []
    people = list(db.scalars(select(PhonePerson).where(PhonePerson.user_id == user_id,
                                                       PhonePerson.status == "active")
                             .order_by(PhonePerson.last_seen_at.desc())))
    if wanted.lower().startswith(HANDLE_PREFIX):
        return [p for p in people if handle(p.id).startswith(wanted.lower())]
    needle = wanted.casefold()
    names = {p.id: [n.casefold() for n in [p.display_name, *(p.names or [])] if n] for p in people}
    exact = [p for p in people if needle in names[p.id]]
    return exact or [p for p in people if any(needle in n for n in names[p.id])]


def _span_ago(at: datetime | None, now: float) -> str:
    return f"{phone_state.span(now - at.timestamp())} ago" if at else "never"


def _shared_line(person: Known) -> str:
    if not person.conversations:
        return "no conversation recorded"
    return ", ".join(_where(s) for s in person.conversations[:6])


def read_person(user_id: uuid.UUID, name: str, *, now: float | None = None) -> str:
    """Her record for one person on the phone, as her read tool returns it (several matches: listed, to ask)."""
    now = time.time() if now is None else now
    try:
        with SessionLocal() as db:
            people = resolve(db, user_id, name)
            if not people:
                return (f'No one called "{_clean(name, NAME_CHARS)}" has written on their phone that you can tell '
                        "apart (someone appears here once they've written in a chat notification). Nothing about "
                        "them is recorded.")
            found = _known(db, user_id, people)
            if len(people) > 1:
                lines = [f"{len(people)} people match \"{_clean(name, NAME_CHARS)}\": ask them which one they mean."]
                for p in people[:8]:
                    k = found[p.id]
                    contact = {True: "a contact", False: "not in their contacts"}.get(k.in_contacts, "contact unknown")
                    lines.append(f'- [{k.handle}] "{_clean(k.display_name, NAME_CHARS)}", {contact}; '
                                 f"{_shared_line(k)}; last seen {_span_ago(k.last_seen_at, now)}")
                return "\n".join(lines)
            person = people[0]
            k = found[person.id]
            from app.services import conversation_review, pages, people, person_promises
            notes = conversation_review.note_lines(db, user_id, person.entity_id)
            watch = conversation_review.watch_lines(db, user_id, person.entity_id)
            questions = [e.text for e in person_promises.open_with(
                db, user_id, people.linked(db, user_id, person.entity_id, owner_side=False), kinds=("question",))]
            links = people.link_lines(db, user_id, person.entity_id)
            everyone = people.linked(db, user_id, person.entity_id)
            page = [line for line in pages.basics(db, user_id, everyone) if not line.always_shown]
            basics, more = [pages.text(db, line) for line in page], pages.count(db, user_id, everyone)
            sent = db.scalars(select(PhoneOutbound).where(
                PhoneOutbound.user_id == user_id, PhoneOutbound.person_id == person.id,
                PhoneOutbound.status.in_(("sent", "unknown"))).order_by(PhoneOutbound.created_at.desc())
                .limit(SENT_SHOWN)).all()
            # What they asked of her (requests for space): memories always shown with them.
            from app.services import phone_relationships
            space = phone_relationships.shown_always(db, user_id, everyone)
            more -= len(page) + len(space)
    except SQLAlchemyError:
        log.warning("phone_people: a person could not be read", exc_info=True)
        return "Couldn't read what you know about them just now. Don't say nothing is recorded."
    contact = {True: "a contact of theirs", False: "not in their contacts"}.get(k.in_contacts, "contact unknown")
    earlier = f" (earlier shown as {', '.join(repr(n) for n in k.names[-3:])})" if k.names else ""
    lines = [f'[{k.handle}] "{_clean(k.display_name, NAME_CHARS)}"{earlier}: {contact}; first seen '
             f"{_span_ago(k.first_seen_at, now)}, last seen {_span_ago(k.last_seen_at, now)}.",
             f"Conversations they share with the user: {_shared_line(k)}."]
    if links:
        lines.append("Who else they are (your links, and whose word each rests on):")
        lines.extend(f"- {line}" for line in links)
    if basics:
        lines.append("What you know about them:")
        lines.extend(f"- {_clean(line, 400)}" for line in basics)
        if more > 0:
            lines.append(f"- ({more} more: search_memories finds them.)")
    if notes:
        lines.append("What you've come to know of them, from looking back over chats they were in (your own "
                     "reading; never shown to them):")
        lines.extend(f"- {line}" for line in notes)
    else:
        lines.append("You have no notes on them yet: you haven't looked back over a chat with them.")
    if watch:
        lines.append("What you're still trying to understand about them:")
        lines.extend(f"- {line}" for line in watch)
    if questions:
        lines.append("Questions of yours for them, not asked yet or waiting on their answer (asking is your call):")
        lines.extend(f"- {_clean(q, 300)}" for q in questions)
    if space:
        lines.append("What they've asked of you: " + "; ".join(_clean(m.content, 300) for m in space))
    if sent:
        lines.append("What you've sent them through a reply button (newest first):")
        lines.extend(f"- {_span_ago(row.created_at, now)}: '{_clean(row.text, 200)}'"
                     + (" (it may not have arrived)" if row.status == "unknown" else "") for row in sent)
    else:
        lines.append("You haven't sent them anything.")
    if not notes and not sent:
        lines.append("In plain terms: you two haven't really spoken; whatever you feel about them can only come "
                     "from what you've seen.")
    return "\n".join(lines)


def inspect(db: Session, user_id: uuid.UUID, *, limit: int = 100, offset: int = 0,
            name: str | None = None) -> tuple[list[dict], int]:
    """One page of people (newest seen first, then by id: a stable order), with her notes on them, shared
    conversations and what she sent them, and how many there are in all. ``name``: only those whose name (shown
    now or before) contains it."""
    query = select(PhonePerson).where(PhonePerson.user_id == user_id)
    if name and name.strip():
        needle = f"%{' '.join(name.split())}%"
        query = query.where(or_(PhonePerson.display_name.ilike(needle),
                                func.cast(PhonePerson.names, String).ilike(needle)))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    people = list(db.scalars(query.order_by(PhonePerson.last_seen_at.desc(), PhonePerson.id)
                             .limit(limit).offset(offset)))
    found = _known(db, user_id, people)
    from app.services import conversation_review
    keys: dict[uuid.UUID, list[str]] = {}
    for person_id, identity in db.execute(select(PhonePersonKey.person_id, PhonePersonKey.identity).where(
            PhonePersonKey.user_id == user_id, PhonePersonKey.person_id.in_([p.id for p in people]))):
        keys.setdefault(person_id, []).append(identity)
    out = []
    for person in people:
        k = found[person.id]
        out.append({
            "id": person.id, "handle": k.handle, "display_name": person.display_name, "names": k.names,
            "in_contacts": person.in_contacts, "status": person.status, "identities": keys.get(person.id, []),
            "first_seen_at": person.first_seen_at, "last_seen_at": person.last_seen_at,
            "conversations": [{"title": s.title, "is_group": s.is_group, "app": s.app} for s in k.conversations],
            "notes": conversation_review.note_lines(db, user_id, person.entity_id),
            "watch": conversation_review.watch_lines(db, user_id, person.entity_id),
            "sent": k.sent, "last_sent_at": k.last_sent_at,
        })
    return out, total


def delete_person(db: Session, user_id: uuid.UUID, person_id: uuid.UUID) -> bool:
    """Forget one person (services/people.py ``forget``): keys and memberships go (cascade), and with them their
    requests for space and what the user authorized for them; her notes on them, their row in the people table and
    its links go too; someone they were linked to stays; her sent text stays."""
    from app.services import people
    person = db.scalar(select(PhonePerson).where(PhonePerson.id == person_id, PhonePerson.user_id == user_id))
    if person is None:
        return False
    return people.forget(db, user_id, person.entity_id)
