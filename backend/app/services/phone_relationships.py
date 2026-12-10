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
- **Requests for space** (``note_request_for_space``, PLAN_PEOPLE_P3.md): her own choice, kept as a memory about
  that person in their own words, told by them, from the conversation they said it in, and always shown when she's
  with them (``semantic_memories.always_shown``: ``shown_always``), never left to recall. Nothing in code holds her
  back on it: what it asks is hers to honour. Taking it back is letting it go (services/memory_let_go.py).
- **What she knows of someone** (``relationship_lines``): her notes on them, who else they are, and what they asked
  of her. Information is open (PLAN_PEOPLE_P3.md): what she tells whom is her own judgement.
- **Inspection** (``review``): ``GET /api/memory/people/{id}/review``. Deleting a person
  (B1 ``delete_person``) removes every record here (``people.forget``).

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

from app.db.models import PhoneConversation, PhoneOutbound, PhonePerson, PhonePersonKey, SemanticMemory
from app.db.session import SessionLocal
from app.services import phone_notifications, phone_people, phone_state

log = logging.getLogger(__name__)

EVENT_PREFIX = "msg:"
WORDS_CHARS = 300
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
# Requests for space: a memory of that person, always shown with them
# --------------------------------------------------------------------------- #

SPACE_KEY = "request_for_space:"


def note_request_for_space(user_id: uuid.UUID, handle: str, *, about: list[str], their_words: str) -> str:
    """Someone asked her for space or to leave something alone: kept as a memory about them, in their exact words,
    told by them, from this conversation, shown whenever she's with them. A replay has one effect."""
    try:
        cited = _cited(user_id, handle, about)
        words = _their_words(cited, their_words)
    except Refused as exc:
        return f"Not kept: {exc}."
    if not words:
        return "Not kept: it rests on their own words (their_words)."
    key = SPACE_KEY + event_key(line.event_id for line in cited.lines)
    conversation_id = cited.notification.conversation_id
    try:
        with SessionLocal.begin() as db:
            person, _ = _resolve_records(db, user_id, cited)
            name = _clean(person.display_name, 40) or "They"
            content = f'{name} asked me: "{words}"'
            made = db.scalar(insert(SemanticMemory).values(
                id=uuid.uuid4(), user_id=user_id, kind="constraint", normalized_key=key, content=content,
                importance=0.95, confidence=1.0, status="active", entity_id=person.entity_id,
                told_by_entity_id=person.entity_id, basis="said", always_shown=True,
                sources=[{"phone": conversation_id, "event": line.event_id} for line in cited.lines
                         if line.sender_id == cited.sender_id],
            ).on_conflict_do_nothing(constraint="uq_semantic_memory_person_key").returning(SemanticMemory.id))
    except Refused as exc:
        return f"Not kept: {exc}."
    except SQLAlchemyError:
        log.warning("phone_relationships: a request for space could not be kept", exc_info=True)
        return "Not kept: it couldn't be written just now. Nothing changed."
    if made is None:
        return "Already kept: you remember this request."
    return (f"Kept: you'll remember it whenever you're with {phone_people.handle(person.id)}, in their words "
            f'("{words}"). If they take it back, let it go.')


def shown_always(db: Session, user_id: uuid.UUID, entity_ids) -> list[SemanticMemory]:
    """Memories about these people (a ``linked`` set) shown whenever she's with them: active, not let go."""
    ids = [e for e in entity_ids if e is not None]
    if not ids:
        return []
    return list(db.scalars(select(SemanticMemory).where(
        SemanticMemory.user_id == user_id, SemanticMemory.always_shown.is_(True),
        SemanticMemory.status == "active", SemanticMemory.let_go_at.is_(None),
        SemanticMemory.entity_id.in_(ids)).order_by(SemanticMemory.created_at)))


def relationship_lines(db: Session, user_id: uuid.UUID, person_id: uuid.UUID,
                       conversation_pk: uuid.UUID | None = None) -> list[str]:
    """What she knows of someone on the phone when she's with them: who else they are, her notes on them from
    looking back over chats they were in, and what they asked of her (always shown). ``conversation_pk`` is kept for
    callers; everything she knows of them is open to her anywhere (PLAN_PEOPLE_P3.md)."""
    from app.services import conversation_review, people

    person = db.get(PhonePerson, person_id)
    if person is None or person.user_id != user_id:
        return []
    name = _clean(person.display_name, 40) or phone_people.handle(person_id)
    out = [f"- {name} [{phone_people.handle(person_id)}]"]
    out += [f"- Linked by you: {line}" for line in people.link_lines(db, user_id, person.entity_id)]
    notes = conversation_review.note_lines(db, user_id, person.entity_id)
    if notes:
        out.append("- What you've come to know of them, from looking back over chats they were in (your own "
                   "reading, to weigh; what they say now comes first):")
        out += [f"  - {line}" for line in notes]
    else:
        out.append("- You have no notes on them yet: you don't know them beyond what you remember of them.")
    watch = conversation_review.watch_lines(db, user_id, person.entity_id)
    if watch:
        out.append("- What you're still trying to understand about them (from looking back):")
        out += [f"  - {line}" for line in watch]
    asked = shown_always(db, user_id, people.linked(db, user_id, person.entity_id))
    if asked:
        out.append("- What they asked of you, in their words (you keep it with them; if they take it back, let it "
                   "go):")
        out += [f"  - [fact:{m.id.hex[:8]}] {_clean(m.content, 300)}" for m in asked]
    return out


# --------------------------------------------------------------------------- #
# Inspection
# --------------------------------------------------------------------------- #

def review(db: Session, user_id: uuid.UUID, person_id: uuid.UUID) -> dict | None:
    """Everything held about one person on the phone, for backend review: her notes on them, and what they asked of
    her (memories always shown with them)."""
    from app.services import conversation_review, people
    person = db.scalar(select(PhonePerson).where(PhonePerson.id == person_id, PhonePerson.user_id == user_id))
    if person is None:
        return None
    return {
        "person": {"id": person.id, "handle": phone_people.handle(person.id), "display_name": person.display_name},
        "notes": [{"id": n.id, "kind": n.kind, "status": n.status, "source": n.source, "text": n.text,
                   "evidence": n.evidence, "updated_at": n.updated_at}
                  for n in people.note_rows(db, user_id, people.linked(db, user_id, person.entity_id, owner_side=False),
                                            ("talk", "person"))],
        "watch": conversation_review.watch_lines(db, user_id, person.entity_id),
        "asked": [{"id": m.id, "content": m.content, "created_at": m.created_at}
                  for m in shown_always(db, user_id, people.linked(db, user_id, person.entity_id))],
    }
