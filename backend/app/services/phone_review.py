"""Chats on the user's phone, waiting to be looked back on (2026-11-30; one reviewer since PLAN_PEOPLE_P4.md: the
review itself is services/conversation_review.py). This module keeps the trail and nothing else.

- **The trail.** Every message a chat notification shows, once (by its event id), goes on a short-lived trail per
  conversation in Redis (``phone_review:trail:<user>:<conversation>``): never in Postgres. Two readers take it: the
  conversation reviewer and her memory writer (services/memory_writer.py, PLAN_PEOPLE_P2.md 2d), each its own
  stretch. A message is let go (its entry becomes a tombstone, so the same message notified again isn't taken twice)
  only once both have finished with it (``prune``: the review's ``reviewed`` set and the writer's finished claims);
  at most after ``phone_review_trail_seconds``, and with everything else the phone reported when the user switches
  the notification sense off. Every chat she sees (the user's decision), whether or not she wrote there.
- **When it's due** (``due``): quiet ``conversation_review_quiet_seconds``, or at
  ``conversation_review_max_messages`` unreviewed messages, as in the app.
- **Taking it** (``take``): what the review hasn't read, off the due list and marked reviewed in one server-side
  step (a worker that finds it already off gets nothing; a message arriving during the review is the next
  stretch's alone).
- **Reading it** (``rows_for``): the trail's messages with her own sends there by time, the reviewer's and the
  memory writer's one reading.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import redis
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import PhoneConversation, PhoneOutbound, PhonePerson, PhonePersonKey
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

USERS_KEY = "phone_review:users"
TOMBSTONE = "-"  # an entry both readers are done with: kept (never parsed) so the same message isn't added again
TEXT_CHARS = 1500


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


# One step on the server: off the due list, and every entry not yet reviewed marked reviewed as it's taken, so a
# message arriving while the model thinks (it puts the conversation back on the due list) is the next stretch's
# alone, and another worker never takes these again.
_TAKE = """
if redis.call('ZREM', KEYS[3], ARGV[1]) == 0 then return {} end
local raw = redis.call('HGETALL', KEYS[1])
local out = {}
for i = 1, #raw, 2 do
  if raw[i + 1] ~= ARGV[3] and redis.call('SISMEMBER', KEYS[2], raw[i]) == 0 then
    redis.call('SADD', KEYS[2], raw[i])
    out[#out + 1] = raw[i]
    out[#out + 1] = raw[i + 1]
  end
end
if #out > 0 then redis.call('EXPIRE', KEYS[2], ARGV[2]) end
return out
"""


def take(client: redis.Redis, user_id, conversation: str) -> list[dict]:
    """What the review hasn't read of one conversation's trail, taken off its due list and marked reviewed in one
    step (``_TAKE``): nothing when another worker took it first. The entries stay for the memory writer until
    ``prune`` lets them go. A review that fails afterwards loses its stretch, as before."""
    flat = client.eval(_TAKE, 3, _trail_key(user_id, conversation), _reviewed_key(user_id, conversation),
                       _due_key(user_id), conversation, _keep(), TOMBSTONE)
    return parse(dict(zip(flat[0::2], flat[1::2])))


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


def due(client: redis.Redis, user_id, now: float) -> str | None:
    """A conversation whose trail is due for review: quiet long enough, or holding as many unreviewed messages as an
    app stretch may."""
    settings = get_settings()
    ready = client.zrangebyscore(_due_key(user_id), 0, now - settings.conversation_review_quiet_seconds,
                                 start=0, num=1)
    if ready:
        return _text(ready[0])
    for conversation in client.zrange(_due_key(user_id), 0, -1):  # a long one is due at once
        conversation = _text(conversation)
        done = {_text(e) for e in client.smembers(_reviewed_key(user_id, conversation))}
        if sum(1 for e in entries(client, user_id, conversation)
               if e["event"] not in done) >= settings.conversation_review_max_messages:
            return conversation
    return None


# --------------------------------------------------------------------------- #
# Reading it
# --------------------------------------------------------------------------- #


def _when(raw) -> datetime:
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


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
