"""Chats on the user's phone, waiting to be looked back on (2026-11-30). This module keeps the trail and nothing else;
when a chat is ready, claiming and reading it belong to services/chat_look_back.py.

- **The trail.** Every message a chat notification shows, once (by its event id), goes on a short-lived trail per
  conversation in Redis (``phone_review:trail:<user>:<conversation>``): never in Postgres. A message is let go
  (``release``: its entry becomes a tombstone, so the same message notified again isn't taken twice) once both steps
  of the look back that claimed it are done or have failed for good; at most after ``phone_review_trail_seconds``, and
  with everything else the phone reported when the user switches the notification sense off. Every chat she sees (the
  user's decision), whether or not she wrote there.
- **What's waiting** (``waiting``): one list per user of the conversations with a trail, by last activity.
- **Reading it** (``rows_for``): the trail's messages with her own sends there by time.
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

log = logging.getLogger(__name__)

USERS_KEY = "phone_review:users"
TOMBSTONE = "-"  # an entry she has looked back on: kept (never parsed) so the same message isn't added again
TEXT_CHARS = 1500


def _trail_key(user_id, conversation: str) -> str:
    return f"phone_review:trail:{user_id}:{conversation}"


def _due_key(user_id) -> str:
    """The user's conversations with something on their trail (score: last activity)."""
    return f"phone_review:due:{user_id}"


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
                pipe.zadd(_due_key(user_id), {n.conversation_id: now})
            pipe.expire(_due_key(user_id), _keep())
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
        conversations = [_text(c) for c in client.zrange(_due_key(user_id), 0, -1)]
        client.delete(_due_key(user_id), *[_trail_key(user_id, c) for c in conversations])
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



def before(user_id, conversation: str, events: list[str | None]) -> float | None:
    """The trail's place just before the first of these messages (they opened a new subject); None when none of them is
    on the trail any more."""
    client = _client()
    if client is None:
        return None
    try:
        found = [e.get("seq") or 0 for e in entries(client, user_id, conversation, [e for e in events if e])]
    except redis.RedisError:
        return None
    return min(found) - 0.0005 if found else None  # messages are 0.001 apart (``add``)


def waiting(client: redis.Redis, user_id) -> list[tuple[str, float]]:
    """The user's conversations with a trail, each with its last activity. Trails that expired leave the list, and a
    user with none left leaves ``USERS_KEY``."""
    out = []
    for raw, last in client.zrange(_due_key(user_id), 0, -1, withscores=True):
        conversation = _text(raw)
        if client.exists(_trail_key(user_id, conversation)):
            out.append((conversation, last))
        else:
            client.zrem(_due_key(user_id), conversation)
    if not out:
        client.srem(USERS_KEY, str(user_id))
        if client.exists(_due_key(user_id)):  # a message came in meanwhile
            client.sadd(USERS_KEY, str(user_id))
    return out


def release(client: redis.Redis, user_id, conversation: str, events: list[str]) -> int:
    """Let go of the entries a look back is done with (services/look_back.py): tombstones, so a later notification
    showing the same message doesn't add it again."""
    try:
        done = [e["event"] for e in entries(client, user_id, conversation, events)]
        if done:
            client.hset(_trail_key(user_id, conversation), mapping={e: TOMBSTONE for e in done})
        return len(done)
    except redis.RedisError:
        log.warning("phone_review: a trail's entries could not be let go for user %s", user_id)
        return 0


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
             entries: list[dict], sent: tuple[datetime, datetime] | None = None,
             ) -> tuple[PhoneConversation | None, dict[uuid.UUID, PhonePerson], list[Row]]:
    """A trail's entries as the stretch's messages, with her own sends there by time. ``sent``: her sends after the first time and up to the second are this stretch's; without
    it, every one since just before its first message."""
    from app.services import phone_people

    room = db.scalar(select(PhoneConversation).where(PhoneConversation.user_id == user_id,
                                                     PhoneConversation.conversation_id == conversation_id))
    entries = sorted(entries, key=lambda e: (_when(e.get("at")), e.get("seq") or 0))
    start = _when(entries[0].get("at")) if entries else datetime.now(timezone.utc)
    hers = phone_people.echoed(user_id, [e["event"] for e in entries if e.get("owner")])
    window = ([PhoneOutbound.created_at >= start - timedelta(minutes=2)] if sent is None
              else [PhoneOutbound.created_at > sent[0], PhoneOutbound.created_at <= sent[1]])
    sends = db.scalars(select(PhoneOutbound).where(
        PhoneOutbound.user_id == user_id, PhoneOutbound.conversation_id == conversation_id,
        PhoneOutbound.status.in_(("sent", "unknown")), *window)).all()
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
             for o in sends]
    rows.sort(key=lambda r: r.at)
    return room, persons, rows


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)
