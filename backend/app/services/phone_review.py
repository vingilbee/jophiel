"""Looking back over chats on the user's phone (2026-11-30, the user's decision): her conversation reviewer
(app/ai/conversation_review.py) on the people she meets there. It replaces affinity B2's readings of exchanges and
shadow labels (familiarity, warmth, initiative); requests for space, what the user authorized and the check on every
outgoing message stay as they were (services/phone_relationships.py, phone_reply_check.py).

- **The trail.** Every message a chat notification shows, once (by its event id), goes on a short-lived trail per
  conversation in Redis (``phone_review:trail:<user>:<conversation>``): never in Postgres. Two readers take it: this
  review and her memory writer (services/memory_writer.py, PLAN_PEOPLE_P2.md 2d), each its own stretch. A message
  is let go (its entry becomes a tombstone, so the same message notified again isn't taken twice) only once both have
  finished with it (``prune``: the review's ``reviewed`` set and the writer's finished claims); at most after
  ``phone_review_trail_seconds``, and with everything else the phone reported when the user switches the
  notification sense off. Every chat she sees (the user's decision), whether or not she wrote there.
- **When.** A conversation's trail is reviewed once it has been quiet ``conversation_review_quiet_seconds``.
- **The stretch.** The trail's messages with her own replies there (``phone_outbound``) by time. People are
  labelled p1, p2… by first appearance; a message written on the phone is the user's, or hers when it matched one of
  her sends. Nothing else of the user's is shown.
- **The review.** The conversation reviewer in its phone form: notes about one person each (``about``), no watch
  lines or questions; a check model reads each against the phone policy (nothing about the user, nothing about
  anyone else; fails closed).
- **Notes.** ``practice_notes`` on surface ``phone_person``, place = the person's id, ``person_id`` = their row in
  the people table (services/people.py); read by person, with everyone they're linked to except the owner (a phone
  read holds nothing of the owner's); forgotten with the person (``phone_people.delete_person``). She reads a person's notes only where that person is concerned: a wake that can
  write to them (``phone_relationships.relationship_lines``) and ``read_person``.
- Trace: ``var/phone_reviews.jsonl`` (counts and changes, never the messages).
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import redis
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import conversation_review as C
from app.core.config import get_settings
from app.db.models import PhoneConversation, PhoneOutbound, PhonePerson, PhonePersonKey, PracticeNote
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

SURFACE = "phone_person"
TRACE_PATH = "var/phone_reviews.jsonl"
USERS_KEY = "phone_review:users"
TOMBSTONE = "-"  # an entry both readers are done with: kept (never parsed) so the same message isn't added again
TEXT_CHARS = 1500
TRAIL_MESSAGES = 300  # per conversation: past it the review is due at once
WAKEUPS = "macrovision:phone-review:wakeups"


def _trail_key(user_id, conversation: str) -> str:
    return f"phone_review:trail:{user_id}:{conversation}"


def _due_key(user_id) -> str:
    return f"phone_review:due:{user_id}"


def write_due_key(user_id) -> str:
    """The memory writer's own list of conversations with something on their trail (score: last activity)."""
    return f"phone_review:write_due:{user_id}"


def _reviewed_key(user_id, conversation: str) -> str:
    return f"phone_review:reviewed:{user_id}:{conversation}"


def _client() -> redis.Redis | None:
    url = get_settings().redis_url
    return redis.Redis.from_url(url) if url else None


def _keep() -> int:
    return int(get_settings().phone_review_trail_seconds)


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


# --------------------------------------------------------------------------- #
# The trail
# --------------------------------------------------------------------------- #


def add(user_id, notifications, *, now: float | None = None) -> None:
    """Put the messages of these posted chat notifications on their conversations' trails (each message once).
    Never raises: the phone's report never fails because of this."""
    from app.services import phone_people

    client = _client()
    chats = [n for n in notifications if getattr(n, "conversation_id", None) and getattr(n, "messages", None)]
    if client is None or not chats:
        return
    now = time.time() if now is None else now
    try:
        with client.pipeline() as pipe:
            for n in chats:
                key = _trail_key(user_id, n.conversation_id)
                for i, m in enumerate(n.messages):
                    entry = {"seq": now + i / 1000,  # the phone's order, for messages in the same second
                             "sender_id": m.get("sender_id"), "sender": m.get("sender"),
                             "text": " ".join(str(m.get("text") or "").split())[:TEXT_CHARS],
                             "at": m.get("at") or datetime.fromtimestamp(now, timezone.utc).isoformat(),
                             "owner": m.get("sender_id") == phone_people.OWNER_SENDER,
                             "in_contacts": m.get("in_contacts")}
                    pipe.hsetnx(key, phone_people.echo_id(m), json.dumps(entry, ensure_ascii=False))
                pipe.expire(key, _keep())
                pipe.expire(_reviewed_key(user_id, n.conversation_id), _keep())  # lasts as long as its trail
                pipe.zadd(_due_key(user_id), {n.conversation_id: now})
                pipe.zadd(write_due_key(user_id), {n.conversation_id: now})
            pipe.expire(_due_key(user_id), _keep())
            pipe.expire(write_due_key(user_id), _keep())
            pipe.sadd(USERS_KEY, str(user_id))
            pipe.execute()
    except redis.RedisError:
        log.warning("phone_review: a trail could not be written for user %s", user_id)


def wipe(user_id) -> None:
    """Everything on the user's trails (the notification sense was switched off)."""
    client = _client()
    if client is None:
        return
    try:
        conversations = {_text(c) for key in (_due_key(user_id), write_due_key(user_id))
                         for c in client.zrange(key, 0, -1)}
        client.delete(_due_key(user_id), write_due_key(user_id),
                      *[k for c in conversations for k in (_trail_key(user_id, c), _reviewed_key(user_id, c))])
    except redis.RedisError:
        log.warning("phone_review: trails could not be wiped for user %s", user_id)


def parse(raw: dict) -> list[dict]:
    """A trail's live entries (tombstones and anything unreadable left out), each with its event id."""
    out = []
    for event, value in (raw or {}).items():
        try:
            entry = json.loads(value)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append({**entry, "event": _text(event)})
    return out


def entries(client: redis.Redis, user_id, conversation: str, events: list[str] | None = None) -> list[dict]:
    """The trail's live entries; ``events``: only these (the ones still there)."""
    key = _trail_key(user_id, conversation)
    if events is None:
        return parse(client.hgetall(key))
    if not events:
        return []
    return parse({e: v for e, v in zip(events, client.hmget(key, events)) if v is not None})


def _take(client: redis.Redis, user_id, conversation: str) -> list[dict]:
    """What the review hasn't read of one conversation's trail, taken off its list in one step. The entries stay
    for the memory writer until ``prune`` lets them go."""
    with client.pipeline() as pipe:  # MULTI: read and take off the list together
        pipe.hgetall(_trail_key(user_id, conversation))
        pipe.smembers(_reviewed_key(user_id, conversation))
        pipe.zrem(_due_key(user_id), conversation)
        raw, reviewed, _ = pipe.execute()
    done = {_text(e) for e in reviewed or ()}
    return [e for e in parse(raw) if e["event"] not in done]


def _reviewed(client: redis.Redis, user_id, conversation: str, events: list[str]) -> None:
    if not events:
        return
    with client.pipeline() as pipe:
        pipe.sadd(_reviewed_key(user_id, conversation), *events)
        pipe.expire(_reviewed_key(user_id, conversation), _keep())
        pipe.execute()


def prune(client: redis.Redis, user_id, conversation: str) -> int:
    """Let go of the entries both readers are done with (reviewed, and in a finished claim of the memory writer):
    each becomes a tombstone, so a later notification showing the same message doesn't add it again."""
    from app.db.models import MEMORY_WRITE_FINISHED, MemoryWrite

    try:
        reviewed = {_text(e) for e in client.smembers(_reviewed_key(user_id, conversation))}
        if not reviewed:
            return 0
        with SessionLocal() as db:
            written = {str(e) for events in db.scalars(select(MemoryWrite.events).where(
                MemoryWrite.user_id == uuid.UUID(str(user_id)), MemoryWrite.phone_conversation_id == conversation,
                MemoryWrite.status.in_(MEMORY_WRITE_FINISHED))) for e in events or ()}
        done = sorted(reviewed & written & {e["event"] for e in entries(client, user_id, conversation)})
        if done:
            client.hset(_trail_key(user_id, conversation), mapping={e: TOMBSTONE for e in done})
        return len(done)
    except redis.RedisError:
        log.warning("phone_review: a trail could not be pruned for user %s", user_id)
        return 0


def _due(client: redis.Redis, user_id, now: float) -> str | None:
    quiet = get_settings().conversation_review_quiet_seconds
    ready = client.zrangebyscore(_due_key(user_id), 0, now - quiet, start=0, num=1)
    if ready:
        return _text(ready[0])
    for conversation in client.zrange(_due_key(user_id), 0, -1):  # a long one is due at once
        conversation = _text(conversation)
        reviewed = {_text(e) for e in client.smembers(_reviewed_key(user_id, conversation))}
        if sum(1 for e in entries(client, user_id, conversation) if e["event"] not in reviewed) >= TRAIL_MESSAGES:
            return conversation
    return None


# --------------------------------------------------------------------------- #
# The stretch
# --------------------------------------------------------------------------- #


def _when(raw) -> datetime:
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _label_at(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%b %d %H:%M UTC")


@dataclass(frozen=True)
class Row:
    """One message of a phone stretch, in order: ``who`` is ``person`` (someone on the phone), ``user`` (written on
    the phone itself) or ``her`` (one of her sends); ``source`` where it came from (an event id, or her send's id)."""

    at: datetime
    who: str
    text: str
    person: uuid.UUID | None
    source: dict


def rows_for(db: Session, user_id: uuid.UUID, conversation_id: str,
             entries: list[dict]) -> tuple[PhoneConversation | None, dict[uuid.UUID, PhonePerson], list[Row]]:
    """A trail's entries as the stretch's messages, with her own sends there by time (the reviewer's and the memory
    writer's one reading)."""
    from app.services import phone_people

    room = db.scalar(select(PhoneConversation).where(PhoneConversation.user_id == user_id,
                                                     PhoneConversation.conversation_id == conversation_id))
    entries = sorted(entries, key=lambda e: (_when(e.get("at")), e.get("seq") or 0))
    start = _when(entries[0].get("at")) if entries else datetime.now(timezone.utc)
    hers = phone_people.echoed(user_id, [e["event"] for e in entries if e.get("owner")])
    sent = db.scalars(select(PhoneOutbound).where(
        PhoneOutbound.user_id == user_id, PhoneOutbound.conversation_id == conversation_id,
        PhoneOutbound.status.in_(("sent", "unknown")),
        PhoneOutbound.created_at >= start - timedelta(minutes=2))).all()
    senders = {e.get("sender_id") for e in entries if e.get("sender_id") and not e.get("owner")}
    keys = {k.sender_id: k.person_id for k in db.scalars(select(PhonePersonKey).where(
        PhonePersonKey.user_id == user_id, PhonePersonKey.sender_id.in_(senders or {""})))}
    persons = {p.id: p for p in db.scalars(select(PhonePerson).where(
        PhonePerson.id.in_(set(keys.values()) or {uuid.uuid4()}), PhonePerson.status == "active"))}

    rows: list[Row] = []
    for e in entries:
        source = {"phone": conversation_id, "event": e["event"]}
        if e.get("owner"):
            if e["event"] not in hers:  # hers comes from her own sends, below
                rows.append(Row(_when(e.get("at")), "user", e.get("text") or "", None, source))
            continue
        person = keys.get(e.get("sender_id"))
        if person in persons:
            rows.append(Row(_when(e.get("at")), "person", e.get("text") or "", person, source))
    rows += [Row(_aware(o.created_at), "her", o.text, None, {"phone": conversation_id, "sent": str(o.id)})
             for o in sent]
    rows.sort(key=lambda r: r.at)
    return room, persons, rows


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def stretch_for(db: Session, user_id: uuid.UUID, conversation_id: str,
                entries: list[dict]) -> tuple[C.Stretch, PhoneConversation | None]:
    from app.services import phone_people

    room, persons, rows = rows_for(db, user_id, conversation_id, entries)
    labels: dict[uuid.UUID, str] = {}
    lines: list[C.Line] = []
    for i, (at, who, text, person) in enumerate(((r.at, r.who, r.text, r.person) for r in rows), 1):
        if who == "person":
            label = labels.setdefault(person, f"p{len(labels) + 1}")
            name = f"{phone_people._clean(persons[person].display_name, 40) or 'someone'} ({label})"
            lines.append(C.Line(f"m{i}", _label_at(at), "they", text, name=name))
        elif who == "user":
            lines.append(C.Line(f"m{i}", _label_at(at), "they", text, name="The user"))
        else:
            lines.append(C.Line(f"m{i}", _label_at(at), "you", text))
    people = {label: str(pid) for pid, label in labels.items()}
    groups = _groups(db, user_id, list(people.values()))
    label_by_phone = {v: k for k, v in people.items()}
    label_of = {entity: label_by_phone[phone] for entity, phone in groups.items()}
    # Each speaker's own notes are under their own label, even when two in the chat are linked, so each one's cap
    # is counted on its own (C.check counts by label).
    own = {str(persons[uuid.UUID(pid)].entity_id): label for label, pid in people.items()}
    label_of.update(own)
    notes = [_view(r, label_of, linked=str(r.person_id) not in own)
             for r in _note_rows(db, user_id, list(people.values()), groups)]
    present = ", ".join(f"{label} = {phone_people._clean(persons[uuid.UUID(pid)].display_name, 40) or 'someone'}"
                        + {True: ", in their contacts", False: ", not in their contacts"}.get(
                            persons[uuid.UUID(pid)].in_contacts, "")
                        for label, pid in people.items())
    kind = "a group chat" if room is not None and room.is_group else "a direct chat"
    title = f" \"{phone_people._clean(room.title, 60)}\"" if room is not None and room.title else ""
    app = f" on {room.app}" if room is not None and room.app else ""
    where = f"{kind}{title}{app}, on the user's phone. People: {present or 'none recorded'}."
    return C.Stretch(before=[], lines=lines, notes=notes, people=people, where=where), room


def _groups(db: Session, user_id: uuid.UUID, person_ids: list[str]) -> dict[str, str]:
    """Every row in the people table each phone person is (``people.linked``, never the owner's side), by entity id
    -> that phone person's id. Notes of anyone linked to them are theirs to read."""
    from app.services import people

    out: dict[str, str] = {}
    if not person_ids:
        return out
    for phone_id, entity_id in db.execute(select(PhonePerson.id, PhonePerson.entity_id).where(
            PhonePerson.user_id == user_id, PhonePerson.id.in_([uuid.UUID(p) for p in person_ids]))):
        for entity in people.linked(db, user_id, entity_id, owner_side=False):
            out.setdefault(str(entity), str(phone_id))
    return out


def _note_rows(db: Session, user_id: uuid.UUID, person_ids: list[str],
               groups: dict[str, str] | None = None) -> list[PracticeNote]:
    """Her notes on these phone people (by their phone ids) and everyone they're linked to, owner aside."""
    from app.services import people

    groups = _groups(db, user_id, person_ids) if groups is None else groups
    return people.note_rows(db, user_id, {uuid.UUID(e) for e in groups}, C.KINDS)


def _view(row: PracticeNote, label_of: dict[str, str], *, linked: bool = False) -> C.Note:
    from app.services import conversation_review as review
    note = review._view(row, linked=linked)
    return C.Note(**{**note.__dict__, "about": label_of.get(str(row.person_id))})


# --------------------------------------------------------------------------- #
# The review
# --------------------------------------------------------------------------- #


def _judge(text: str) -> C.Review:
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.ai.agent import get_chat_model, invoke_private
    settings = get_settings()
    model = get_chat_model(settings.conversation_review_model, settings.conversation_review_reasoning_effort,
                           settings.conversation_review_max_tokens)
    return invoke_private(model.with_structured_output(C.Review),
                          [SystemMessage(C.system_prompt(phone=True)), HumanMessage(content=text)])


def _policy(notes: list[dict]) -> C.Verdicts:
    from app.services import conversation_review as review
    return review._policy(notes, policy=C.PHONE_POLICY)


def review(user_id: uuid.UUID, conversation_id: str, entries: list[dict], *, judge=_judge, policy=_policy,
           apply: bool = True) -> dict:
    """Review one taken trail and keep what passes. Returns the trace record (no message text in it)."""
    from app.services import conversation_review as service

    with SessionLocal() as db:
        stretch, room = stretch_for(db, user_id, conversation_id, entries)
    trace = {"at": datetime.now(timezone.utc).isoformat(), "user_id": str(user_id),
             "conversation": str(room.id) if room is not None else None, "messages": len(stretch.lines),
             "people": len(stretch.people), "notes": len(stretch.notes), "applied": apply}
    if not stretch.people:
        return {**trace, "outcome": "nothing"}  # only the user and her: nobody to learn about here
    result = judge(C.render_stretch(stretch))
    kept, dropped = C.check(result, stretch)
    from app.services import people
    with SessionLocal() as db:
        own = set(db.scalars(select(PhonePerson.entity_id).where(
            PhonePerson.user_id == user_id, PhonePerson.id.in_([uuid.UUID(p) for p in stretch.people.values()]))))
        kept, linked = people.own_changes(kept, {str(r.id): r for r in _note_rows(
            db, user_id, list(stretch.people.values()))}, own)
    dropped += linked
    kept, refused = service._passing(kept, policy)
    trace.update(outcome="reviewed", summary=result.summary, dropped=dropped + refused)
    if not apply:
        return {**trace, "changes": [c.__dict__ for c in kept]}
    with SessionLocal.begin() as db:
        rows = {str(r.id): r for r in _note_rows(db, user_id, list(stretch.people.values()))}
        changed = service._apply_notes(db, user_id, kept, rows=rows, surface=SURFACE,
                                       place=lambda c: stretch.people[c.about])
    return {**trace, "changes": changed}


def _trace(record: dict) -> None:
    try:
        os.makedirs(os.path.dirname(TRACE_PATH), exist_ok=True)
        with open(TRACE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        log.warning("phone_review: the trace couldn't be written")


def run_once(*, now: float | None = None, judge=_judge, policy=_policy) -> bool:
    """Review one quiet conversation's trail. True when one was taken."""
    client = _client()
    if client is None:
        return False
    now = time.time() if now is None else now
    for raw in client.smembers(USERS_KEY):
        user = _text(raw)
        conversation = _due(client, user, now)
        if conversation is None:
            if not client.exists(_due_key(user), write_due_key(user)):  # the memory writer reads this list too
                client.srem(USERS_KEY, user)
            continue
        taken = _take(client, user, conversation)
        if not taken:
            continue
        try:
            record = review(uuid.UUID(user), conversation, taken, judge=judge, policy=policy)
        except Exception as exc:  # noqa: BLE001 - this stretch's review is lost; what she does is unaffected
            log.exception("phone_review: reviewing a chat failed")
            record = {"at": datetime.now(timezone.utc).isoformat(), "user_id": user,
                      "outcome": f"failed: {type(exc).__name__}: {str(exc)[:200]}"}
        finally:
            _reviewed(client, user, conversation, [e["event"] for e in taken])
            prune(client, user, conversation)
        _trace(record)
        return True
    return False


# --------------------------------------------------------------------------- #
# What she reads
# --------------------------------------------------------------------------- #


def note_lines(db: Session, user_id: uuid.UUID, person_id: uuid.UUID) -> list[str]:
    """Her notes on one person, as she reads them where that person is concerned."""
    rows = _note_rows(db, user_id, [str(person_id)])
    return [C.note_line(C.Note(str(r.id), r.kind, r.status, r.text, source=r.source))[2:] for r in rows]


def forget(db: Session, user_id: uuid.UUID, person_id: uuid.UUID) -> None:
    """Her notes on a person she's forgetting (in the caller's transaction): their own, never a linked person's."""
    for row in db.scalars(select(PracticeNote).where(PracticeNote.user_id == user_id, PracticeNote.surface == SURFACE,
                                                     PracticeNote.place == str(person_id))):
        db.delete(row)
