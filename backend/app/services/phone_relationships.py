"""Her relationships with people on the phone (affinity B2: docs/PHONE_PHASE_8_AFFINITY_B2.md).

Builds on B1 (services/phone_people.py: people, conversations, her outbound replies). Code supplies facts and
enforces audience boundaries; her mind judges who was addressed, what an exchange meant and whether anything changed.

- **What she can read of a conversation** (``read_conversation``): the messages the phone shows now for that
  conversation (the notification carries the last few: nothing earlier is available), each with who wrote it (a
  ``person:`` handle), whether an ``owner`` message is her own reply come back (B1's echo match) or the phone's
  (the user's, or hers unconfirmed), what it replies to when the phone says, and what she has sent there through
  a reply button. Unknowns are said: a message in a direct chat on the user's account can be for them or for her,
  and nothing here decides which.
- **What she learns about people there** isn't here any more (2026-11-30, the user's decision): her readings of
  exchanges and the shadow labels (familiarity, warmth, initiative) were replaced by her looking back over each chat
  (services/phone_review.py: notes per person, from a short-lived trail). ``relationship_lines`` shows those notes.
- **Requests for space** (``note_request_for_space``): the person's exact words, active at once, kept apart from
  proposals and the note (a later note rewrite never touches it). ``everywhere`` or the conversation it was said in,
  and a topic when they named one (other topics stay open). She reads them (``read_person``) and so does the check
  on a reply before it goes out (``phone_reply_check``); no code matches topics.
- **What the user authorized** (``authorize_detail``): a detail for one person in one conversation; a direct chat's
  authorization never covers a group. Recorded only when the user's own message explicitly grants it
  (services/phone_authority.py); every reader checks the source again (``phone_authority.grant_stands``).
- **Inspection** (``review``): ``GET /api/memory/people/{id}/review``. Deleting a person
  (B1 ``delete_person``) removes every record here (cascade).

Review records keep a short scoped observation and references, never the notification's other text; long digit runs
(codes, account numbers) are refused in quotes and masked in observations.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import (
    PhoneContactBoundary, PhoneConversation, PhoneConversationMember, PhoneDisclosure, PhoneOutbound, PhonePerson, PhonePersonKey,
)
from app.db.session import SessionLocal
from app.services import phone_notifications, phone_people, phone_state

log = logging.getLogger(__name__)

EVENT_PREFIX = "msg:"
WORDS_CHARS = 300
TOPIC_CHARS = 120
DETAIL_CHARS = 500
TEXT_CHARS = 400
SENT_READ = 6
DIGITS = re.compile(r"\d(?:[\s\-.]?\d){3,}")  # four digits or more: a code, an account or card number


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clean(value: str | None, limit: int) -> str:
    words = " ".join((value or "").split())
    return words if len(words) <= limit else words[: limit - 1] + "…"


def _norm(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def _words(text: str) -> set[str]:
    from app.services.long_term_memory import _content_words

    return {w for w in _content_words(text or "") if len(w) >= 4}


def _mentions(topic: str, text: str) -> bool:
    """Whether ``text`` touches ``topic``: a content word of it, or (a topic of short words) the topic itself."""
    words = _words(topic)
    return bool(words & _words(text)) if words else _norm(topic) in _norm(text)


def event_handle(conversation_id: str | None, event_id: str) -> str:
    """The short handle she sees for one message ("msg:1a2b3c4d"): a hash, the phone's ids stay out of prompts."""
    return EVENT_PREFIX + hashlib.sha256(f"{conversation_id}\x00{event_id}".encode()).hexdigest()[:8]


def event_key(events: Iterable[str]) -> str:
    return hashlib.sha256("\x00".join(sorted(set(events))).encode()).hexdigest()[:40]


def _message_time(message: dict) -> datetime | None:
    raw = message.get("at")
    if not raw:
        return None
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# A conversation as the phone shows it now
# --------------------------------------------------------------------------- #

@dataclass
class Line:
    handle: str
    event_id: str
    sender_id: str | None
    sender: str | None
    text: str
    at: datetime | None
    reply_to: str | None  # the handle of the message it replies to, when the phone says
    from_phone: bool  # sender "owner": written on the phone itself
    hers: bool = False  # an owner message matched to one of her sends
    tied: bool = False  # newest only together with another message at the same time (phone_reply_check._newest)


def _lines(user_id: uuid.UUID, notifications: list) -> list[Line]:
    """The messages of these notifications (one conversation), oldest first, each once."""
    seen: dict[str, Line] = {}
    for n in notifications:
        for m in n.messages:
            event = phone_people.echo_id(m)
            if event in seen:
                continue
            reply = m.get("reply_to")
            seen[event] = Line(event_handle(n.conversation_id, event), event, m.get("sender_id"), m.get("sender"),
                               m.get("text") or "", _message_time(m),
                               event_handle(n.conversation_id, str(reply)) if reply else None,
                               m.get("sender_id") == phone_people.OWNER_SENDER)
    lines = list(seen.values())
    mine = phone_people.echoed(user_id, [line.event_id for line in lines if line.from_phone])
    for line in lines:
        line.hers = line.event_id in mine
    return sorted(lines, key=lambda line: (line.at is None, line.at or datetime.min.replace(tzinfo=timezone.utc)))


def _conversation_notifications(user_id: uuid.UUID, handle: str) -> tuple[object | None, list]:
    """The notification she named and every live one of the same conversation (usually just it)."""
    n = phone_notifications.find(user_id, handle)
    if n is None or not n.conversation_id:
        return n, [n] if n is not None else []
    same = [x for x in phone_notifications.live(user_id) or [] if x.conversation_id == n.conversation_id]
    return n, same or [n]


def read_conversation(user_id: uuid.UUID, handle: str, *, now: float | None = None) -> str:
    """What she can read of the conversation behind a notification: its messages with who wrote them, her own
    replies (confirmed or not), what each replies to when known, and what she sent there."""
    now = time.time() if now is None else now
    n, same = _conversation_notifications(user_id, handle)
    if n is None:
        return f"No notification [{_clean(handle, 20)}] is on their phone now (gone, or never there)."
    lines = _lines(user_id, same)
    where = phone_notifications.who(n)
    out = [f"Conversation behind [{n.ref}]: {where}"
           + (", a group" if n.is_group else ", a direct chat on their account")
           + (", can be replied to" if n.can_reply else "") + f" ({phone_notifications.THIRD_PARTY}).",
           "What the phone shows now (a notification carries only the latest few messages: nothing earlier is "
           "available here):"]
    people = phone_people.brackets(user_id, [(n.conversation_id, line.sender_id) for line in lines
                                             if line.sender_id and not line.from_phone], at=now)
    for line in lines:
        when = f"{phone_state.span(now - line.at.timestamp())} ago" if line.at else "time not given"
        if line.from_phone:
            who = ("you (your reply through a reply button, come back)" if line.hers else
                   "written on their phone (the user's own reply, or yours not confirmed: never assume it's yours)")
        else:
            who = f'"{_clean(line.sender, 40)}"' + (f" [{people[(n.conversation_id, line.sender_id)]}]"
                                                    if (n.conversation_id, line.sender_id) in people else "")
        reply = f", replying to [{line.reply_to}]" if line.reply_to else ""
        out.append(f"- [{line.handle}] {when}, {who}{reply}: \"{_clean(line.text, TEXT_CHARS)}\"")
    if not lines:
        out.append("- no messages (not a chat notification)")
    out.append("Not known from this: who each message is addressed to. On their account a message can be for them "
               "or for you; only the words, and who has been talking with whom, can say."
               + (" In a group, a message may be for anyone there." if n.is_group else ""))
    try:
        with SessionLocal() as db:
            sent = db.scalars(select(PhoneOutbound).where(
                PhoneOutbound.user_id == user_id, PhoneOutbound.conversation_id == n.conversation_id,
                PhoneOutbound.status.in_(("sent", "unknown"))).order_by(PhoneOutbound.created_at.desc())
                .limit(SENT_READ)).all() if n.conversation_id else []
    except SQLAlchemyError:
        log.warning("phone_relationships: a conversation's records could not be read", exc_info=True)
        out.append("What you sent here couldn't be read just now (don't assume nothing).")
        return "\n".join(out)
    if sent:
        out.append("What you've sent here through a reply button (newest first):")
        out += [f"- {phone_state.span(now - row.created_at.timestamp())} ago: \"{_clean(row.text, 200)}\""
                + (" (it may not have arrived)" if row.status == "unknown" else "") for row in sent]
    else:
        out.append("You haven't sent anything here.")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# What a request for space rests on
# --------------------------------------------------------------------------- #

class Refused(ValueError):
    """What she asked can't be recorded as asked: said back to her in plain words."""


@dataclass
class Cited:
    notification: object
    lines: list[Line]
    sender_id: str


def _cited(user_id: uuid.UUID, handle: str, about: list[str]) -> Cited:
    n, same = _conversation_notifications(user_id, handle)
    if n is None:
        raise Refused(f"no notification [{_clean(handle, 20)}] is on their phone now")
    if not n.conversation_id:
        raise Refused("that notification has no conversation the phone can tell apart")
    by_handle = {line.handle: line for line in _lines(user_id, same)}
    wanted = [h.strip().strip("[]").lower() for h in about or [] if h and h.strip()]
    if not wanted:
        raise Refused("name the messages it rests on (their msg: handles, from read_phone_conversation)")
    lines, unknown = [], []
    for h in dict.fromkeys(wanted):
        h = h if h.startswith(EVENT_PREFIX) else EVENT_PREFIX + h
        (lines.append(by_handle[h]) if h in by_handle else unknown.append(h))
    if unknown:
        raise Refused(f"{', '.join(unknown)} isn't a message of that conversation on the phone now")
    senders = {line.sender_id for line in lines if not line.from_phone and line.sender_id}
    if len(senders) != 1:
        raise Refused("it must rest on messages from one person (one sender besides the phone's own): note each "
                      "person's part on its own" if senders else
                      "none of those messages is from someone else (the phone's own messages can't be someone's)")
    return Cited(n, lines, senders.pop())


def _their_words(cited: Cited, words: str | None) -> str | None:
    words = _clean(words, WORDS_CHARS) or None
    if words is None:
        return None
    theirs = [line for line in cited.lines if line.sender_id == cited.sender_id]
    if not any(_norm(words) in _norm(line.text) for line in theirs):
        raise Refused("their_words must be their exact words, from one of the messages it rests on")
    if DIGITS.search(words):
        raise Refused("their_words has a long number in it (a code or account number is never kept): quote "
                      "without it")
    return words


def _resolve_records(db: Session, user_id: uuid.UUID, cited: Cited) -> tuple[PhonePerson, PhoneConversation]:
    """The person (locked) and the conversation, as B1 recorded them. A missing one is a lookup failure: nothing is
    created and nothing changes."""
    key = db.scalar(select(PhonePersonKey).where(PhonePersonKey.user_id == user_id,
                                                 PhonePersonKey.sender_id == cited.sender_id))
    person = db.get(PhonePerson, key.person_id, with_for_update=True) if key is not None else None
    conversation = db.scalar(select(PhoneConversation).where(
        PhoneConversation.user_id == user_id,
        PhoneConversation.conversation_id == cited.notification.conversation_id))
    if person is None or person.status != "active" or conversation is None:
        raise Refused("who wrote isn't recorded yet (couldn't look them up): nothing was changed")
    return person, conversation


# --------------------------------------------------------------------------- #
# Requests for space
# --------------------------------------------------------------------------- #

def note_request_for_space(user_id: uuid.UUID, handle: str, *, about: list[str], their_words: str,
                           everywhere: bool, topic: str | None = None) -> str:
    """A person clearly asked for space: their exact words, the scope they meant, a topic when they named one.
    Active at once; a replay has one effect."""
    try:
        cited = _cited(user_id, handle, about)
        words = _their_words(cited, their_words)
    except Refused as exc:
        return f"Not recorded: {exc}."
    if not words:
        return "Not recorded: a request for space rests on their own words (their_words)."
    topic = _clean(topic, TOPIC_CHARS) or None
    if topic and not _mentions(topic, words):
        return "Not recorded: the topic must be what they named in their words."
    key = event_key(line.event_id for line in cited.lines)
    try:
        with SessionLocal.begin() as db:
            person, conversation = _resolve_records(db, user_id, cited)
            made = db.scalar(insert(PhoneContactBoundary).values(
                id=uuid.uuid4(), user_id=user_id, person_id=person.id, conversation_id=conversation.id,
                scope="everywhere" if everywhere else "here", topic=topic, words=words, event_key=key,
            ).on_conflict_do_nothing(constraint="uq_phone_contact_boundaries_event").returning(
                PhoneContactBoundary.id))
    except Refused as exc:
        return f"Not recorded: {exc}."
    except SQLAlchemyError:
        log.warning("phone_relationships: a request for space could not be recorded", exc_info=True)
        return "Not recorded: their records couldn't be written just now. Nothing changed."
    if made is None:
        return "Already noted: this request was recorded before."
    where = "everywhere" if everywhere else "in this conversation"
    what = f"leave {topic} alone" if topic else "not to be reached out to"
    return (f"Recorded, and it holds now: {phone_people.handle(person.id)} asked {where} to {what}"
            + (" (other topics stay open)" if topic else "") + ".")


def active_boundaries(db: Session, user_id: uuid.UUID, person_id: uuid.UUID,
                      conversation_pk: uuid.UUID | None) -> list[PhoneContactBoundary]:
    """The person's requests for space that cover this conversation (everywhere, or said there), not lifted."""
    rows = db.scalars(select(PhoneContactBoundary).where(
        PhoneContactBoundary.user_id == user_id, PhoneContactBoundary.person_id == person_id,
        PhoneContactBoundary.lifted_at.is_(None)).order_by(PhoneContactBoundary.created_at)).all()
    return [r for r in rows if r.scope == "everywhere" or r.conversation_id == conversation_pk]


def relationship_lines(db: Session, user_id: uuid.UUID, person_id: uuid.UUID,
                       conversation_pk: uuid.UUID) -> list[str]:
    """What she knows of the person she'd answer, for a reply in one conversation
    (docs/PHONE_AFFINITY_PRIVACY_PLAN.md step 4): her notes on them from looking back over their chats
    (services/phone_review.py: about them only), and their requests for space that cover it. Knowing them never
    changes what she may tell them."""
    from app.services import phone_review

    person = db.get(PhonePerson, person_id)
    if person is None or person.user_id != user_id:
        return []
    name = _clean(person.display_name, 40) or phone_people.handle(person_id)
    out = [f"- {name} [{phone_people.handle(person_id)}]"]
    from app.services import people
    # Who else they are (people.py links, on whose word): only links made in this conversation, never one made in
    # the app chat (its labels and reasons are the owner's).
    room = db.get(PhoneConversation, conversation_pk)
    if room is not None and room.user_id == user_id:
        out += [f"- Linked by you: {line}" for line in people.link_lines(
            db, user_id, person.entity_id, conversation=room.conversation_id)]
    notes = phone_review.note_lines(db, user_id, person_id)
    if notes:
        out.append("- What you've come to know of them, from looking back over chats they were in (your own "
                   "reading, to weigh; what they say now comes first):")
        out += [f"  - {line}" for line in notes]
    else:
        out.append("- You have no notes on them yet: you don't know them beyond this conversation.")
    for b in active_boundaries(db, user_id, person_id, conversation_pk):
        here = b.conversation_id == conversation_pk
        if b.topic:
            out.append(f"- They asked you to leave {b.topic} alone" + (f': "{b.words}"' if here else
                       " (in another conversation, meant for here too)")
                       + ". Don't bring it up; if they raise it again themselves here, you may answer what they "
                       "say here.")
        else:
            out.append("- They asked for space" + (f': "{b.words}"' if here else " (meant everywhere)")
                       + ". Don't reach out to them; answer only if they write to you, and briefly.")
    out.append("- Knowing them, however well, never lets you tell them anything about the user: "
               "only what the user authorized for them here (below, when there is anything).")
    return out


def lift_boundary(db: Session, user_id: uuid.UUID, boundary_id: uuid.UUID) -> bool:
    row = db.get(PhoneContactBoundary, boundary_id)
    if row is None or row.user_id != user_id:
        return False
    row.lifted_at = row.lifted_at or _now()
    return True


# --------------------------------------------------------------------------- #
# What the user authorized for whom
# --------------------------------------------------------------------------- #

def authorize_detail(user_id: uuid.UUID, name: str, detail: str, *, conversation: str | None = None,
                     source_message_id: uuid.UUID | None = None, model=None) -> str:
    """The user told her to pass a detail to someone: for their direct chat unless a conversation is named (a group
    needs its own authorization). Only on the user's own reply turns, and only when their message
    (``source_message_id``, read from the app's record) explicitly grants that detail to that person there
    (services/phone_authority.py): otherwise nothing is recorded."""
    from app.services import phone_authority

    detail = _clean(detail, DETAIL_CHARS)
    if not detail:
        return "Not recorded: say the detail they authorized."
    if source_message_id is None:
        return "Not recorded: a permission rests on the user's own message, and there's none on this turn."
    try:
        with SessionLocal.begin() as db:
            people = phone_people.resolve(db, user_id, name)
            if len(people) != 1:
                return ("Not recorded: " + ("no one by that name has written on their phone" if not people else
                                            f"{len(people)} people match: ask which one (read_person lists them)")
                        + ".")
            person = people[0]
            rooms = db.scalars(select(PhoneConversation).join(
                PhoneConversationMember, PhoneConversationMember.conversation_id == PhoneConversation.id).where(
                PhoneConversationMember.person_id == person.id)).all()
            if conversation and conversation.strip():
                rooms = [c for c in rooms if c.title and _norm(conversation) in _norm(c.title)]
                missing = f'no conversation called "{_clean(conversation, 40)}" that they share with the user'
            else:
                rooms = [c for c in rooms if not c.is_group]
                missing = "no direct chat with them seen yet: name the conversation it's for"
            if len(rooms) != 1:
                return f"Not recorded: {missing if not rooms else 'more than one conversation matches: name it'}."
            room = rooms[0]
            ok, why = phone_authority.verify_grant(db, user_id, message_id=source_message_id, person_id=person.id,
                                                   conversation_pk=room.id, detail=detail, model=model)
            phone_authority._trace({"check": "grant", "user": str(user_id), "message": str(source_message_id),
                                    "person": str(person.id), "conversation": str(room.id), "stands": ok,
                                    "why": why, "late": False})
            if not ok:
                return (f"Not recorded: their message doesn't grant it ({why}). Nothing about them may be passed on "
                        "unless they tell you so themselves.")
            db.add(PhoneDisclosure(user_id=user_id, person_id=person.id, conversation_id=room.id, detail=detail,
                                   source_message_id=source_message_id, verified=True, verification=why[:300],
                                   verified_at=_now()))
    except SQLAlchemyError:
        log.warning("phone_relationships: an authorization could not be recorded", exc_info=True)
        return "Not recorded: it couldn't be written just now."
    where = f'the "{_clean(room.title, 40)}" group' if room.is_group else "their direct chat"
    return (f"Recorded: you may tell {phone_people.handle(person.id)} \"{detail}\" in {where} only (anywhere else, "
            "ask them again).")


# --------------------------------------------------------------------------- #
# Inspection
# --------------------------------------------------------------------------- #

def review(db: Session, user_id: uuid.UUID, person_id: uuid.UUID) -> dict | None:
    """Everything held about one person, for backend review: her notes on them, requests for space and
    authorizations."""
    from app.services import phone_review
    person = db.scalar(select(PhonePerson).where(PhonePerson.id == person_id, PhonePerson.user_id == user_id))
    if person is None:
        return None
    titles = {c.id: c.title for c in db.scalars(select(PhoneConversation).where(
        PhoneConversation.user_id == user_id))}

    def room(pk) -> dict | None:
        return None if pk is None else {"id": pk, "title": titles.get(pk)}

    return {
        "person": {"id": person.id, "handle": phone_people.handle(person.id), "display_name": person.display_name},
        "notes": [{"id": n.id, "kind": n.kind, "status": n.status, "source": n.source, "text": n.text,
                   "evidence": n.evidence, "updated_at": n.updated_at}
                  for n in phone_review._note_rows(db, user_id, [str(person_id)])],
        "boundaries": [{"id": b.id, "scope": b.scope, "topic": b.topic, "words": b.words,
                        "said_in": room(b.conversation_id), "created_at": b.created_at, "lifted_at": b.lifted_at}
                       for b in db.scalars(select(PhoneContactBoundary).where(
                           PhoneContactBoundary.person_id == person_id).order_by(PhoneContactBoundary.created_at))],
        "authorized": [{"id": d.id, "detail": d.detail, "audience": room(d.conversation_id),
                        "created_at": d.created_at, "revoked_at": d.revoked_at}
                       for d in db.scalars(select(PhoneDisclosure).where(PhoneDisclosure.person_id == person_id)
                                           .order_by(PhoneDisclosure.created_at))],
    }
