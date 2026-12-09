"""Her memory writer, the service side (PLAN_PEOPLE_P2.md 2b and 2d; the contract is app/ai/memory_writer.py).

**Her memory's writer** since the switch (2c, the owner's decision after the dry1 / dry2 test, 2026-12-05): what it
writes is kept (``save``) through the one save path the per-turn pass also has (services/long_term_memory.py
``keep_fact`` / ``keep_episode`` / ``keep_plan``), in the same transaction that marks its stretch written. The per-turn
pass keeps only the owner's corrections and disagreements with what she knows, at once.

- **Any stretch.** The writer takes a conversation and a range: an app conversation's messages ``from_sequence`` →
  ``through_sequence``, or a phone conversation's trail entries (their event ids). It doesn't know why a stretch ends
  where it does, so a later rule for when to write reuses it unchanged, at any size.
- **When** is one function, ``due`` (a placeholder: the owner will decide how she actually takes things in). For now it
  reads the conversation reviewer's settings: quiet ``conversation_review_quiet_seconds``, or
  ``conversation_review_max_messages`` waiting. Replacing it changes nothing else (``run_once(due=...)``).
- **Claimed** by inserting its ``memory_writes`` row (unique per conversation and ``through``). **Retried, never
  lost**: a lease, attempts and backoff like a memory job, then ``failed`` with the error kept, shown on the System
  page. A stretch only she spoke in (her wake conversations) is claimed as ``nothing``. A failed write never fails
  the conversation review, nor the other way round: they're separate claims and threads.
- **What it's given** (``app_stretch`` / ``phone_stretch``): the stretch (the reviewer's ``m1``… refs), the people in
  it and those named, how she knows each, what she remembers of each of them (per person, with everyone they're linked
  to; on a phone stretch never anything about or told by the owner, and only what that person told her or what came
  from that conversation), pending requests to let something go, corrections, unresolved disagreements on what's
  shown, each message's time and zone.
- **Checked** in code (``app/ai/memory_writer.check``), corrections re-read after the model ran (one applied while it
  ran is honoured), times grounded on the cited message they come from (``memory_time.ground`` with that message's
  time and zone), and on a phone stretch each memory read against ``PHONE_POLICY`` by a check model (fails closed).
- **The phone trail waits for it** (services/phone_review.py ``prune``): entries go only once the review and the
  writer have both finished with them; a failed write retries from what's kept.
- **Saved** under the user's memory lock, corrections read once more first; a plan said again revises the one it
  updates (never a second copy); a disagreement leaves its fact as it was, kept unresolved; what a pending request
  to let go covers is kept as let go (services/memory_let_go.py).
- **Trace**: every memory in full (also on real phone chats: the owner's choice, Q15), who it's about and who told
  her as people ids, every source; erasing a person wipes their lines (``erase_trace``).
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import secrets
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai import memory_writer as W
from app.core.config import get_settings
from app.db.models import (
    ChatJob, ChatMessage, Conversation, EpisodicMemory, MemoryCorrection, MemoryEntity, MemoryEntityLink,
    MemoryLetGoRequest, MemoryWrite, PhonePerson, SemanticMemory, WorkingItem,
)
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

TRACE_PATH = "var/memory_writer.jsonl"
STRETCH_MAX = 80  # messages per claim: a longer backlog is written in several stretches
BEFORE_SHOWN = 6
CANDIDATES = 20  # conversations looked at per run
NAMED_SHOWN = 20  # people named in a stretch, at most
KNOWN_FACTS = 25  # per person
KNOWN_EPISODES = 10  # per person
KNOWN_PLANS = 12
MAX_ATTEMPTS = 5
LEASE = timedelta(minutes=15)
PHONE_TRAIL_MESSAGES = 300  # a phone trail this long is due at once (as for its review)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(when: datetime | None) -> datetime:
    if when is None:
        return _now()
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)


# --------------------------------------------------------------------------- #
# When to write (the placeholder) and claiming
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Due:
    """A stretch ready to be claimed: an app conversation's range, or a phone conversation's entries."""

    user_id: uuid.UUID
    conversation_id: uuid.UUID | None = None
    from_sequence: int | None = None
    through_sequence: int | None = None
    phone_conversation_id: str | None = None
    events: tuple[str, ...] = ()
    from_seq: float | None = None
    through_seq: float | None = None


def due(db: Session, now: datetime | None = None) -> list[Due]:
    """PLACEHOLDER (the owner, 2026-12-05): when she writes memory will be decided later, the way people actually
    take things in. For now: the conversation reviewer's rule, quiet ``conversation_review_quiet_seconds`` or
    ``conversation_review_max_messages`` waiting. Only this function knows it; the writer takes any stretch."""
    return due_app(db, now) + due_phone(now)


def _written_through(db: Session):
    return (select(MemoryWrite.conversation_id, func.max(MemoryWrite.through_sequence).label("through"))
            .where(MemoryWrite.conversation_id.is_not(None)).group_by(MemoryWrite.conversation_id).subquery())


def due_app(db: Session, now: datetime | None = None) -> list[Due]:
    now = now or _now()
    settings = get_settings()
    done = _written_through(db)
    rows = db.execute(
        select(Conversation, func.coalesce(done.c.through, 0))
        .outerjoin(done, done.c.conversation_id == Conversation.id)
        .where(Conversation.last_message_sequence > func.coalesce(done.c.through, 0))
        .order_by(Conversation.updated_at).limit(CANDIDATES)).all()
    out = []
    for conversation, through in rows:
        newest = db.scalar(select(func.max(ChatMessage.created_at)).where(
            ChatMessage.conversation_id == conversation.id))
        waiting = conversation.last_message_sequence - through
        quiet = newest is None or now - _aware(newest) >= timedelta(seconds=settings.conversation_review_quiet_seconds)
        if quiet or waiting >= settings.conversation_review_max_messages:
            start = int(through) + 1
            out.append(Due(user_id=conversation.user_id, conversation_id=conversation.id, from_sequence=start,
                           through_sequence=min(conversation.last_message_sequence, start + STRETCH_MAX - 1)))
    return out


def _phone_claimed(db: Session, user_id: uuid.UUID, conversation: str) -> set[str]:
    """Every trail entry a claim of the writer already holds for this conversation (whatever became of it)."""
    return {str(e) for events in db.scalars(select(MemoryWrite.events).where(
        MemoryWrite.user_id == user_id, MemoryWrite.phone_conversation_id == conversation)) for e in events or ()}


def due_phone(now: datetime | None = None) -> list[Due]:
    """Phone conversations whose trail holds entries no claim has, quiet a while (or long)."""
    from app.services import phone_review

    client = phone_review._client()
    if client is None:
        return []
    at = (now or _now()).timestamp()
    quiet = get_settings().conversation_review_quiet_seconds
    out: list[Due] = []
    with SessionLocal() as db:
        for raw in client.smembers(phone_review.USERS_KEY):
            user = phone_review._text(raw)
            key = phone_review.write_due_key(user)
            for raw_conv, score in client.zrange(key, 0, -1, withscores=True):
                conversation = phone_review._text(raw_conv)
                live = phone_review.entries(client, user, conversation)
                if not client.exists(phone_review._trail_key(user, conversation)):
                    client.zrem(key, conversation)
                    continue
                claimed = _phone_claimed(db, uuid.UUID(user), conversation)
                waiting = sorted((e for e in live if e["event"] not in claimed), key=lambda e: e.get("seq") or 0)
                if not waiting:
                    continue
                if score > at - quiet and len(waiting) < PHONE_TRAIL_MESSAGES:
                    continue
                waiting = waiting[:STRETCH_MAX * 2]
                out.append(Due(user_id=uuid.UUID(user), phone_conversation_id=conversation,
                               events=tuple(e["event"] for e in waiting),
                               from_seq=float(waiting[0].get("seq") or 0), through_seq=float(waiting[-1].get("seq") or 0)))
    return out


def claim(db: Session, stretch: Due) -> MemoryWrite | None:
    """Take the stretch by inserting its row; None when another took it."""
    row = MemoryWrite(user_id=stretch.user_id, conversation_id=stretch.conversation_id,
                      from_sequence=stretch.from_sequence, through_sequence=stretch.through_sequence,
                      phone_conversation_id=stretch.phone_conversation_id, events=list(stretch.events),
                      from_seq=stretch.from_seq, through_seq=stretch.through_seq, status="pending")
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return row


def _lease(db: Session, write_id: uuid.UUID, now: datetime) -> tuple[MemoryWrite, str] | None:
    token = secrets.token_urlsafe(32)
    row = db.scalar(select(MemoryWrite).where(
        MemoryWrite.id == write_id,
        or_(MemoryWrite.status == "pending",
            (MemoryWrite.status == "running") & (MemoryWrite.lease_expires_at <= now)),
    ).with_for_update(skip_locked=True))
    if row is None:
        return None
    row.status, row.attempts, row.claim_token = "running", row.attempts + 1, token
    row.lease_expires_at = now + LEASE
    db.commit()
    return row, token


def _retry_due(db: Session, now: datetime) -> uuid.UUID | None:
    """A claimed stretch waiting for its (next) attempt, or one whose worker died mid-write."""
    return db.scalar(select(MemoryWrite.id).where(or_(
        (MemoryWrite.status == "pending") & (MemoryWrite.next_attempt_at <= now),
        (MemoryWrite.status == "running") & (MemoryWrite.lease_expires_at <= now),
    )).order_by(MemoryWrite.next_attempt_at).limit(1))


def _backoff(attempts: int) -> timedelta:
    return timedelta(minutes=min(60, 2 ** attempts))


# --------------------------------------------------------------------------- #
# What the writer reads
# --------------------------------------------------------------------------- #


def _label(at: datetime, zone: str | None) -> str:
    from app.services import memory_time

    tz, _ = memory_time.zone_of(zone)
    return f"{at.astimezone(tz):%a %d %b %Y, %H:%M}"


def _zones(db: Session, user_id: uuid.UUID, messages: list[ChatMessage]) -> dict[uuid.UUID, str | None]:
    """The zone each message's turn reported (her reply shares its turn's), never the server's own."""
    turns = {m.turn_id for m in messages if m.turn_id is not None}
    by_turn: dict[uuid.UUID, str] = {}
    if turns:
        for turn_id, payload in db.execute(select(ChatJob.turn_id, ChatJob.payload).where(
                ChatJob.turn_id.in_(turns), ChatJob.user_id == user_id)):
            zone = (payload or {}).get("zone")
            if isinstance(zone, str) and zone:
                by_turn[turn_id] = zone
    return {m.id: by_turn.get(m.turn_id) for m in messages}


def _heard(message: ChatMessage, cut: bool | list) -> str | None:
    """What was said, as far as it was heard; what was forgotten is never read (services/memory_forget.py)."""
    from app.services import memory_forget

    text = memory_forget.memory_view(message.content or "", message.heard_chars, message.role, cut)
    return None if text is None else " ".join(text.split())


class _People:
    """The people of one stretch, by ref: who they are, how she knows them, and their entity ids."""

    def __init__(self) -> None:
        self.people: list[W.Person] = []
        self.by_entity: dict[uuid.UUID, str] = {}

    def add(self, ref: str, entity_id: uuid.UUID, name: str, how: str, spoke: bool = False) -> str:
        if entity_id in self.by_entity:
            return self.by_entity[entity_id]
        self.people.append(W.Person(ref=ref, entity_id=str(entity_id), name=name, how=how, spoke=spoke))
        self.by_entity[entity_id] = ref
        return ref

    def spoke(self, ref: str) -> None:
        self.people = [W.Person(**{**asdict(p), "spoke": True}) if p.ref == ref else p for p in self.people]

    def next_ref(self, prefix: str) -> str:
        return f"{prefix}{sum(1 for p in self.people if p.ref.startswith(prefix)) + 1}"


def _named(db: Session, user_id: uuid.UUID, text: str, *, phone: bool) -> list[tuple[MemoryEntity, PhonePerson | None]]:
    """People the stretch names: someone she's only heard of (the owner's world), or, in the app, someone on the
    phone the owner names. Read the way the extractor reads mentions (``memory_entities.mentioned``); never a guess
    that two are one."""
    from app.services import memory_entities

    if phone:
        return []  # a phone stretch reads nothing of the owner's world: its people are who wrote, and the new ones
    rows = [(e, None) for e in memory_entities.known(db, user_id, text)
            if e.kind == "person" and memory_entities.mentioned(e, text)]
    for entity, person in db.execute(select(MemoryEntity, PhonePerson).join(
            PhonePerson, PhonePerson.entity_id == MemoryEntity.id).where(
            MemoryEntity.user_id == user_id, MemoryEntity.status == "active", PhonePerson.status == "active")):
        if entity.name and memory_entities.bases(entity.name) & memory_entities.bases(text):
            rows.append((entity, person))
    return rows[:NAMED_SHOWN]


def _told(told_by: uuid.UUID | None, people: _People, user_id: uuid.UUID) -> str | None:
    if told_by is None:
        return None
    if told_by in people.by_entity:
        return people.by_entity[told_by]
    return "the user" if told_by == user_id else "someone else"


def _known(db: Session, user_id: uuid.UUID, people: _People, *, phone_conversation: str | None,
           speakers: dict[uuid.UUID, set[uuid.UUID]]) -> list[W.Known]:
    """What she remembers of each person here, per person (never the user-wide newest few thousand). ``speakers``:
    each person's entity -> everyone they're linked to (on a phone stretch, never the owner's side). On a phone
    stretch: only what came from that conversation or that person told her, and nothing about or told by the owner."""
    from app.services import memory_conflicts, memory_time

    out: list[W.Known] = []
    facts_shown: list[SemanticMemory] = []
    seen: set[uuid.UUID] = set()  # two linked people in one stretch: each memory once, under the first
    for entity_id, group in speakers.items():
        about = people.by_entity[entity_id]
        for model, limit, order in ((SemanticMemory, KNOWN_FACTS, SemanticMemory.last_confirmed_at),
                                    (EpisodicMemory, KNOWN_EPISODES, EpisodicMemory.event_at)):
            query = select(model).where(model.user_id == user_id, model.entity_id.in_(list(group)),
                                        model.status == "active")
            if phone_conversation is not None:
                query = query.where(
                    model.entity_id != user_id,
                    or_(model.told_by_entity_id.is_(None), model.told_by_entity_id != user_id),
                    or_(model.told_by_entity_id.in_(list(group)),
                        model.sources.contains([{"phone": phone_conversation}])))
            for row in db.scalars(query.order_by(order.desc()).limit(limit)):
                if row.id in seen:
                    continue
                seen.add(row.id)
                span = memory_time.span(row)
                out.append(W.Known(
                    ref=f"k{len(out) + 1}", about=about, record_id=str(row.id),
                    kind=row.kind if model is SemanticMemory else "episode",
                    text=row.content if model is SemanticMemory else row.summary,
                    key=row.normalized_key if model is SemanticMemory else (row.context or {}).get("normalized_key"),
                    told_by=_told(row.told_by_entity_id, people, user_id),
                    when=row.time_words if span is not None else None, let_go=row.let_go_at is not None))
                if model is SemanticMemory:
                    facts_shown.append(row)
    unresolved = memory_conflicts.open_for(db, user_id, [f.id for f in facts_shown])
    by_id = {str(f.id): f for f in facts_shown}
    return [W.Known(**{**asdict(k), "unresolved": memory_conflicts.note(unresolved.get(by_id[k.record_id].id, []))})
            if k.record_id in by_id and unresolved.get(by_id[k.record_id].id) else k for k in out]


def _plans(db: Session, user_id: uuid.UUID, people: _People, start: int) -> list[W.Known]:
    """The owner's open plans (the app only), each about who its "about" link names, else the owner."""
    rows = list(db.scalars(select(WorkingItem).where(
        WorkingItem.user_id == user_id, WorkingItem.kind == "plan", WorkingItem.closed_at.is_(None))
        .order_by(WorkingItem.updated_at.desc()).limit(KNOWN_PLANS)))
    about = {item: entity for item, entity in db.execute(select(MemoryEntityLink.item_id, MemoryEntityLink.entity_id)
                                                         .where(MemoryEntityLink.item_id.in_([r.id for r in rows]),
                                                                MemoryEntityLink.role == "about"))} if rows else {}
    from app.services.long_term_memory import plan_key

    return [W.Known(ref=f"k{start + i}", about=people.by_entity.get(about.get(r.id), W.OWNER_REF), kind="plan",
                    text=r.text, record_id=str(r.id), key=plan_key(r), told_by=W.OWNER_REF, when=r.time_words,
                    let_go=r.let_go_at is not None)
            for i, r in enumerate(rows)]


def _requests(db: Session, user_id: uuid.UUID, people: _People, askers: set[uuid.UUID]) -> list[W.LetGoRequest]:
    rows = db.scalars(select(MemoryLetGoRequest).where(
        MemoryLetGoRequest.user_id == user_id, MemoryLetGoRequest.status == "pending",
        MemoryLetGoRequest.asked_by.in_(list(askers) or [uuid.uuid4()])).order_by(MemoryLetGoRequest.created_at))
    return [W.LetGoRequest(ref=f"r{i}", asked_by=people.by_entity.get(r.asked_by, "someone"), about=r.about,
                           words=r.words, request_id=str(r.id)) for i, r in enumerate(rows, 1)]


def corrections(db: Session, user_id: uuid.UUID, since: datetime, message_ids: list[uuid.UUID]) -> list[W.Correction]:
    """The owner's corrections during the stretch or after it began (one applied while the writer ran included)."""
    rows = db.scalars(select(MemoryCorrection).where(
        MemoryCorrection.user_id == user_id, MemoryCorrection.status != "failed",
        or_(MemoryCorrection.source_message_id.in_(message_ids or [uuid.uuid4()]),
            MemoryCorrection.said_at >= since)).order_by(MemoryCorrection.said_at))
    return [W.Correction(ref=f"c{i}", subject=c.subject, previous=c.previous_value, new=c.new_value,
                         words=c.user_words, said=_aware(c.said_at).strftime("%d %b %Y %H:%M UTC"))
            for i, c in enumerate(rows, 1)]


def app_stretch(db: Session, row: MemoryWrite) -> W.Stretch:
    from app.services import memory_forget, people as people_service

    user_id = row.user_id
    messages = list(db.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == row.conversation_id, ChatMessage.conversation_sequence >= row.from_sequence,
        ChatMessage.conversation_sequence <= row.through_sequence).order_by(ChatMessage.conversation_sequence)))
    before = list(db.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == row.conversation_id, ChatMessage.conversation_sequence < row.from_sequence)
        .order_by(ChatMessage.conversation_sequence.desc()).limit(BEFORE_SHOWN)))[::-1]
    cuts = memory_forget.memory_cuts(db, user_id, [m.id for m in messages + before])
    zones = _zones(db, user_id, messages + before)
    fallback = next((z for m in reversed(messages) if (z := zones.get(m.id))), None)
    owner = people_service.owner_entity(db, user_id)
    people = _People()
    people.add(W.OWNER_REF, owner.id, owner.name or "the owner", "talked")

    def line(m: ChatMessage, ref: str | None) -> W.Message | None:
        text = _heard(m, cuts.get(m.id, False))
        if not text:
            return None
        zone = zones.get(m.id) or fallback
        at = _aware(m.created_at)
        who = None
        if m.role == "user":
            who = people.by_entity.get(m.speaker_entity_id or user_id, W.OWNER_REF)
        return W.Message(ref=ref or "", at=at, label=_label(at, zone), who=who, text=text, zone=zone,
                         source={"app": str(m.id)})

    lines = []
    for m in messages:
        made = line(m, f"m{len(lines) + 1}")
        if made is not None:
            lines.append(made)
            if made.who is not None:
                people.spoke(made.who)
    shown_before = [b for b in (line(m, None) for m in before) if b is not None]
    text = " ".join(m.text for m in lines if m.who is not None)
    for entity, phone in _named(db, user_id, text, phone=False):
        if phone is not None:
            name = f"{phone.display_name or entity.name}, on their phone"
            people.add(people.next_ref("p"), entity.id, name, "talked")
        else:
            from app.services import memory_entities
            people.add(people.next_ref("h"), entity.id, memory_entities.label(entity), "heard")
    groups = {uuid.UUID(p.entity_id): people_service.linked(db, user_id, uuid.UUID(p.entity_id))
              for p in people.people}
    known = _known(db, user_id, people, phone_conversation=None, speakers=groups)
    known += _plans(db, user_id, people, len(known) + 1)
    since = lines[0].at if lines else _now()
    zone_note = f"times on their clock ({fallback})" if fallback else "times in UTC (their time zone unknown)"
    return W.Stretch(
        where=f"your conversation with the user in the app; {zone_note}", messages=lines, people=people.people,
        before=shown_before, known=known,
        requests=_requests(db, user_id, people, {e for g in groups.values() for e in g}),
        corrections=corrections(db, user_id, since, [m.id for m in messages]))


def phone_stretch(db: Session, row: MemoryWrite, entries: list[dict]) -> W.Stretch:
    """A phone conversation's claimed entries as the writer reads them: the people who wrote (p1… as the reviewer
    labels them), "the user" when they wrote there, her replies, and what she remembers of those people from this
    conversation or from them; nothing else of the owner's."""
    from app.services import people as people_service, phone_people, phone_review

    user_id = row.user_id
    room, persons, rows = phone_review.rows_for(db, user_id, row.phone_conversation_id, entries)
    people = _People()
    speakers: dict[uuid.UUID, set[uuid.UUID]] = {}
    lines: list[W.Message] = []
    for r in rows:
        who = None
        if r.who == "person":
            person = persons[r.person]
            name = phone_people._clean(person.display_name, 40) or "someone"
            who = people.add(people.next_ref("p"), person.entity_id, f"{name}, on their phone", "talked")
            speakers.setdefault(person.entity_id, set())
        elif r.who == "user":
            owner = people_service.owner_entity(db, user_id)
            who = people.add(W.OWNER_REF, owner.id, "The user", "talked")
        lines.append(W.Message(ref=f"m{len(lines) + 1}", at=r.at, label=_label(r.at, None), who=who,
                               text=" ".join((r.text or "").split()), source=r.source))
        if who is not None:
            people.spoke(who)
    for entity_id in speakers:
        speakers[entity_id] = people_service.linked(db, user_id, entity_id, owner_side=False)
    # People she's only heard of in this conversation: what was told her here about someone not writing now.
    for entity in db.scalars(select(MemoryEntity).join(SemanticMemory, SemanticMemory.entity_id == MemoryEntity.id)
                             .where(SemanticMemory.user_id == user_id, SemanticMemory.status == "active",
                                    SemanticMemory.sources.contains([{"phone": row.phone_conversation_id}]),
                                    MemoryEntity.status == "active", ~MemoryEntity.is_owner)
                             .distinct().limit(NAMED_SHOWN)):
        if entity.id not in people.by_entity:
            from app.services import memory_entities
            how = people_service.known_how(db, user_id, [entity.id])[entity.id]
            prefix, name = ("p", f"{entity.name or 'someone'}, on their phone") if how == "talked" else (
                "h", memory_entities.label(entity))
            people.add(people.next_ref(prefix), entity.id, name, how)
            speakers[entity.id] = people_service.linked(db, user_id, entity.id, owner_side=False)
    known = _known(db, user_id, people, phone_conversation=row.phone_conversation_id, speakers=speakers)
    kind = "a group chat" if room is not None and room.is_group else "a direct chat"
    title = f' "{phone_people._clean(room.title, 60)}"' if room is not None and room.title else ""
    app = f" on {room.app}" if room is not None and room.app else ""
    return W.Stretch(where=f"{kind}{title}{app}, on the user's phone; times in UTC", messages=lines,
                     people=people.people, phone=True, known=known,
                     requests=_requests(db, user_id, people, {e for g in speakers.values() for e in g}))


# --------------------------------------------------------------------------- #
# The models
# --------------------------------------------------------------------------- #


def _model(text: str, *, phone: bool) -> W.Writing:
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.ai.agent import get_chat_model, invoke_private
    settings = get_settings()
    model = get_chat_model(settings.memory_writer_model, settings.memory_writer_reasoning_effort,
                           settings.memory_writer_max_tokens)
    return invoke_private(model.with_structured_output(W.Writing),
                          [SystemMessage(W.system_prompt(phone=phone)), HumanMessage(content=text)])


def _policy(memories: list[dict]) -> W.Verdicts:
    from app.services.long_term_memory import _client
    settings = get_settings()
    response = _client().responses.parse(
        model=(settings.memory_writer_check_model or settings.conversation_review_check_model
               or settings.memory_thought_model or settings.subagent_model),
        input=[{"role": "system", "content": W.PHONE_POLICY},
               {"role": "user", "content": json.dumps({"memories": memories}, ensure_ascii=False)}],
        text_format=W.Verdicts)
    if response.output_parsed is None:
        raise ValueError("no verdicts")
    return response.output_parsed


def _passing(kept: list[W.Kept], policy) -> tuple[list[W.Kept], list[dict]]:
    """A phone stretch's memories through the policy check; fails closed (none kept when it can't answer)."""
    if not kept:
        return kept, []
    asked = [{"id": str(i), "about": k.about, "kind": k.memory.kind, "text": k.memory.content}
             for i, k in enumerate(kept)]
    try:
        verdicts = {v.id: v for v in policy(asked).verdicts}
    except Exception as exc:  # noqa: BLE001 - fails closed
        log.exception("memory writer: the policy check failed")
        return [], [{"memory": k.memory.key, "keep": False, "why": f"policy check failed ({type(exc).__name__})"}
                    for k in kept]
    out, refused = [], []
    for i, k in enumerate(kept):
        v = verdicts.get(str(i))
        if v is not None and v.keep:
            out.append(k)
        else:
            refused.append({"memory": k.memory.key, "keep": False, "why": v.why if v else "no verdict"})
    return out, refused


# --------------------------------------------------------------------------- #
# Writing a stretch
# --------------------------------------------------------------------------- #


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value


def _grounded(k: W.Kept, stretch: W.Stretch) -> dict:
    """The time the memory's words carry, read against the message they're in (its time and zone)."""
    from app.services import memory_time

    message = stretch.refs()[k.grounded_on]
    role = {"plan": "future", "episode": "past"}.get(k.memory.kind, "any")
    values = memory_time.ground(k.memory.time, user_text=message.text, said_at=message.at, zone=message.zone,
                                role=role)
    return {key: _iso(v) for key, v in values.items()}


def _memory_record(k: W.Kept, stretch: W.Stretch, new_people: dict) -> dict:
    people = stretch.by_person()
    refs = stretch.refs()
    known = {x.ref: x for x in stretch.known}
    requests = {r.ref: r for r in stretch.requests}
    m = k.memory
    about = people.get(k.about)
    return {
        "about": k.about, "about_entity": about.entity_id if about else None,
        "about_new": new_people[k.about].model_dump() if k.new_person else None,
        "told_by": k.told_by, "told_by_entity": people[k.told_by].entity_id if k.told_by in people else None,
        "basis": k.basis, "kind": m.kind, "key": m.key.strip().lower(), "content": " ".join(m.content.split()),
        "importance": m.importance, "confidence": m.confidence, "attribute": m.attribute, "value": m.value,
        "qualifier": m.qualifier, "historical": m.historical, "time": _grounded(k, stretch), "words": k.words,
        "participants": [p for p in m.participants if p in people or p in new_people],
        "whose": m.whose if m.kind == "plan" else None, "plan_status": m.plan_status if m.kind == "plan" else None,
        "updates": {"ref": k.updates, "record_id": known[k.updates].record_id} if k.updates else None,
        "corrects": m.corrects and k.updates is not None,
        "covered_by": requests[k.covered_by].request_id if k.covered_by else None,
        "refs": k.refs, "sources": [refs[r].source for r in k.refs], "grounded_on": refs[k.grounded_on].source,
    }


# --------------------------------------------------------------------------- #
# Saving (PLAN_PEOPLE_P2.md 2c): through the one save path both writers use (services/long_term_memory.py)
# --------------------------------------------------------------------------- #


def _candidate(k: W.Kept, *, phone: bool):
    """The writer's memory as the save path takes it. On a phone stretch a plan is kept as a dated fact about them:
    open plans are her working memory with the owner (follow-ups, what's due), never someone else's on the phone."""
    from app.schemas.long_term_memory import MemoryCandidate

    m = k.memory
    return MemoryCandidate(
        kind="fact" if (m.kind == "plan" and phone) else m.kind, normalized_key=m.key.strip().lower()[:255],
        content=" ".join(m.content.split())[:1000], importance=m.importance, confidence=m.confidence,
        attribute=m.attribute, value=m.value, qualifier=m.qualifier, historical=bool(m.historical), time=m.time,
        user_words=k.words, plan_status=m.plan_status)


def _cite_all(record, sources: list[dict]) -> None:
    """Every message the memory cites, among its sources (newest kept)."""
    from app.services.long_term_memory import SOURCES_KEPT

    have = list(record.sources or [])
    for source in sources:
        if source not in have:
            have.append(source)
    record.sources = have[-SOURCES_KEPT:]


def _conflict(db: Session, row: MemoryWrite, fact: SemanticMemory, stated: str, message: W.Message) -> bool:
    """A disagreement kept unresolved (services/memory_conflicts.py): memory never picks a side; her mind is woken
    once in that conversation. App stretches only (a conflict row cites the owner's app message)."""
    from sqlalchemy.dialects.postgresql import insert

    from app.db.models import MemoryConflict

    if fact.status != "active" or "app" not in message.source:
        return False
    message_id = uuid.UUID(message.source["app"])
    if fact.source_message_id == message_id:
        return False  # the same message can't disagree with itself
    db.execute(insert(MemoryConflict).values(
        id=uuid.uuid4(), user_id=row.user_id, fact_id=fact.id, fact_revision=fact.revision,
        known_content=fact.content, stated=" ".join(stated.split())[:300], user_words=" ".join(message.text.split())[:500],
        source_message_id=message_id, conversation_id=row.conversation_id, memory_job_id=None,
    ).on_conflict_do_nothing(constraint="uq_memory_conflicts_once"))
    return True


def save(db: Session, row: MemoryWrite, stretch: W.Stretch, checked: W.Checked, kept: list[W.Kept]) -> dict:
    """Keep what the writer wrote, in the caller's transaction (under the user's memory lock): facts, episodes and
    plans through the shared save path, each about its person and told by who sent the message its words come from;
    disagreements kept unresolved before anything is reworded; what a pending request to let go covers kept as let
    go; requests found in the stretch recorded and matched; disagreements its messages settle closed. Each memory in
    its own savepoint: one that can't be kept never takes the others. Returns what was kept, by id."""
    from app.schemas.long_term_memory import EntityMention
    from app.services import long_term_memory as L
    from app.services import memory_conflicts, memory_entities, memory_let_go, memory_reconcile
    from app.services import people as people_service

    user_id = row.user_id
    refs, known, persons = stretch.refs(), {k.ref: k for k in stretch.known}, stretch.by_person()
    requests = {r.ref: r for r in stretch.requests}
    rows = {p.ref: e for p in stretch.people if not p.owner
            for e in [db.get(MemoryEntity, uuid.UUID(p.entity_id))] if e is not None and e.user_id == user_id}
    app_ids = [uuid.UUID(m.source["app"]) for m in stretch.messages if "app" in m.source]
    resolver = memory_entities.Resolver(db, user_id, dict(rows), " ".join(m.text for m in stretch.messages),
                                        app_ids[0] if app_ids else None)
    made: dict[str, MemoryEntity | None] = {}
    out: dict = {"facts": [], "episodes": [], "plans": [], "let_go": [], "conflicts": [], "settled": [],
                 "requests": [], "skipped": []}

    def person(ref: str) -> tuple[MemoryEntity | None, bool]:
        """Who a ref is: (None, True) the owner; (row, True) someone; (None, False) no one it can be kept about."""
        if ref == W.OWNER_REF:
            return None, True
        if ref in rows:
            return rows[ref], True
        if ref in checked.new_people:
            if ref not in made:
                n = checked.new_people[ref]
                made[ref] = resolver.resolve(EntityMention(kind="person", name=n.name, relation=n.relation))
            return made[ref], made[ref] is not None
        return None, False

    def teller(ref: str | None) -> uuid.UUID | None:
        if ref is None:
            return None
        return user_id if ref == W.OWNER_REF else uuid.UUID(persons[ref].entity_id)

    def record_of(ref: str):
        k = known.get(ref)
        if k is None:
            return None
        model = {"plan": WorkingItem, "episode": EpisodicMemory}.get(k.kind, SemanticMemory)
        found = db.get(model, uuid.UUID(k.record_id))
        return found if found is not None and found.user_id == user_id else None

    # Disagreements first: a fact a message here disagrees with is left as it was (never reworded in this write).
    held: set[uuid.UUID] = set()
    for c in checked.conflicts:
        fact = record_of(c["known"]) if c["known"] else None
        if isinstance(fact, SemanticMemory) and row.conversation_id is not None \
                and _conflict(db, row, fact, c["stated"], refs[c["refs"][-1]]):
            held.add(fact.id)
            out["conflicts"].append(str(fact.id))
    known_plans = L._known_plans(db, user_id) if not stretch.phone else []
    revised: list[tuple] = []
    kept_records: list[tuple[W.Kept, object]] = []
    for k in kept:
        label = f"{k.about} {k.memory.key}"
        entity, ok = person(k.about)
        if not ok:
            out["skipped"].append(f"{label}: no one it can be about")
            continue
        message = refs[k.grounded_on]
        message_id = uuid.UUID(message.source["app"]) if "app" in message.source else None
        candidate = _candidate(k, phone=stretch.phone)
        key = candidate.normalized_key
        target = record_of(k.updates) if k.updates else None
        involved = [e for e in (person(p)[0] for p in k.memory.participants if p not in (k.about, W.OWNER_REF))
                    if e is not None]
        try:
            with db.begin_nested():
                if candidate.kind == "plan":
                    record = L.keep_plan(db, user_id, candidate, key, entity, involved, known_plans, message.text,
                                         message_id, message.at, message.zone,
                                         same=target if isinstance(target, WorkingItem) else None, words=k.words)
                    if record is None:
                        out["skipped"].append(f"{label}: not a plan it could keep or close")
                        continue
                    out["plans"].append(str(record.id))
                elif candidate.kind == "episode":
                    record = L.keep_episode(
                        db, user_id, row.conversation_id, candidate, key, entity, involved, message.text, message.at,
                        message.zone, message_id, told_by=teller(k.told_by), basis=k.basis, source=message.source,
                        owner_entity=lambda: people_service.owner_entity(db, user_id).id)
                    _cite_all(record, [refs[r].source for r in k.refs])
                    out["episodes"].append(str(record.id))
                else:
                    whose = entity.id if entity is not None else user_id
                    existing = target if isinstance(target, SemanticMemory) and target.status == "active" else None
                    if existing is None:  # the same thing for the same person (never someone else's under the key)
                        existing = db.scalar(select(SemanticMemory).where(
                            SemanticMemory.user_id == user_id, SemanticMemory.entity_id == whose,
                            SemanticMemory.normalized_key == key))
                    if existing is not None and existing.id in held:
                        out["skipped"].append(f"{label}: a message here disagrees with it; left as it was")
                        continue
                    if existing is not None and (existing.let_go_at is not None or existing.status != "active"):
                        out["skipped"].append(f"{label}: what it would change was let go or is gone")
                        continue
                    record, change = L.keep_fact(
                        db, user_id, row.conversation_id, candidate, existing.normalized_key if existing else key,
                        entity, existing, message.text, message.at, message.zone, message_id,
                        told_by=teller(k.told_by), basis=k.basis, source=message.source,
                        corrects=lambda _before, _after, m=k.memory: bool(m.corrects))
                    _cite_all(record, [refs[r].source for r in k.refs])
                    if change is not None:
                        revised.append((change, message_id))
                    out["facts"].append(str(record.id))
                if k.covered_by in requests:
                    asked = db.get(MemoryLetGoRequest, uuid.UUID(requests[k.covered_by].request_id))
                    if asked is not None and memory_let_go.allowed(db, user_id, asked.asked_by, record):
                        memory_let_go.mark(record, by=asked.asked_by, source=asked.source)
                        memory_let_go.matched(asked, [record])
                        out["let_go"].append(str(record.id))
                db.flush()
                kept_records.append((k, record))
        except Exception as exc:  # noqa: BLE001 - one memory that can't be kept never takes the others
            log.warning("memory writer: %s not kept: %s", label, exc)
            out["skipped"].append(f"{label}: {type(exc).__name__}")
    # A disagreement inside the stretch ("Lisbon" early, "Porto" later): kept unresolved against what was kept from
    # its earlier words, if anything was.
    for c in checked.conflicts:
        if c["known"] or row.conversation_id is None:
            continue
        earlier, later = set(c["refs"][:-1]), refs[c["refs"][-1]]
        for k, record in kept_records:
            if isinstance(record, SemanticMemory) and k.about == c["about"] and earlier & set(k.refs) \
                    and _conflict(db, row, record, c["stated"], later):
                out["conflicts"].append(str(record.id))
                break
    for (fact, old_content, old_revision), message_id in revised:
        # The revision answers any disagreement with the version it replaced; what relies on it is rechecked.
        memory_conflicts.settle(db, fact, "fact_changed", message_id=message_id)
        if message_id is not None:
            memory_reconcile.queue(db, fact=fact, old_content=old_content, old_revision=old_revision,
                                   message_id=message_id, job_id=None)
    changed = {fact.id for (fact, _c, _r), _m in revised}
    for ref in checked.settled:
        fact = record_of(ref)
        if isinstance(fact, SemanticMemory) and fact.id not in changed and fact.id not in held \
                and fact.status == "active":
            memory_conflicts.settle(db, fact, "known_confirmed", message_id=app_ids[-1] if app_ids else None)
            out["settled"].append(str(fact.id))
    for asked in checked.let_go:
        # A request in the stretch she didn't act on in the moment (or did: the same source is one row).
        who = teller(asked["asked_by"])
        covers = [r for r in (record_of(c) for c in asked["covers"]) if r is not None]
        request, let = memory_let_go.request(db, user_id, asked_by=who, words=asked["words"], about=asked["about"],
                                             source=refs[asked["said_in"]].source, covers=covers or None)
        out["requests"].append(str(request.id))
        out["let_go"] += [str(r.id) for r in let]
    db.flush()
    return out


def _entities(stretch: W.Stretch) -> list[str]:
    return sorted({p.entity_id for p in stretch.people})


def write(db: Session, write_id: uuid.UUID, *, model=_model, policy=_policy, now: datetime | None = None) -> dict:
    """One attempt at a claimed stretch. Returns its trace record. Never raises: a failure is retried with backoff,
    then ``failed`` with its error kept."""
    from app.services import phone_review

    now = now or _now()
    leased = _lease(db, write_id, now)
    if leased is None:
        return {}
    row, token = leased
    record: dict = {"at": now.isoformat(), "user_id": str(row.user_id), "write_id": str(row.id),
                    "attempt": row.attempts, "shadow": False}
    if row.conversation_id is not None:
        record.update(where={"app": str(row.conversation_id)}, range=[row.from_sequence, row.through_sequence])
    else:
        record.update(where={"phone": row.phone_conversation_id}, range=[row.from_seq, row.through_seq])
    status, result, error = "written", {}, None
    try:
        if row.conversation_id is not None:
            stretch = app_stretch(db, row)
        else:
            client = phone_review._client()
            entries = phone_review.entries(client, row.user_id, row.phone_conversation_id, list(row.events)) \
                if client is not None else []
            if not entries:
                raise _Gone("the trail is gone (expired or wiped) before it was written")
            stretch = phone_stretch(db, row, entries)
        record.update(messages=len(stretch.messages), entities=_entities(stretch), known=len(stretch.known),
                      people={p.ref: {"entity": p.entity_id, "how": p.how, "spoke": p.spoke} for p in stretch.people})
        if not stretch.spoke():
            status = "nothing"  # only she spoke here: nothing anyone told her
        else:
            db.commit()  # nothing held while the model thinks (the claim is committed)
            writing = model(W.render(stretch), phone=stretch.phone)
            # Corrections are read again now: one applied while the model ran is honoured too.
            again = stretch.corrections if stretch.phone else corrections(
                db, row.user_id, stretch.messages[0].at, [uuid.UUID(m.source["app"]) for m in stretch.messages])
            checked = W.check(writing, stretch, corrections=again)
            kept, refused = (_passing(checked.kept, policy) if stretch.phone else (checked.kept, []))
            # Saved under the user's memory lock, the owner's corrections read once more: one applied while the
            # model or the policy check ran is honoured, and none can land between this read and the commit.
            db.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"memory:{row.user_id}"))))
            if not stretch.phone:
                fresh = corrections(db, row.user_id, stretch.messages[0].at,
                                    [uuid.UUID(m.source["app"]) for m in stretch.messages])
                late = [k for k in kept if W._corrected(k.memory, fresh)]
                checked.dropped += [f"{k.about} {k.memory.key}: a correction made while it wrote" for k in late]
                kept = [k for k in kept if k not in late]
            memories = [_memory_record(k, stretch, checked.new_people) for k in kept]
            saved = save(db, row, stretch, checked, kept)
            record.update(
                memories=memories, new_people={r: n.model_dump() for r, n in checked.new_people.items()},
                let_go=checked.let_go, conflicts=checked.conflicts, settled=[
                    {"ref": s, "record_id": next(k.record_id for k in stretch.known if k.ref == s)}
                    for s in checked.settled],
                same_person=checked.links, dropped=checked.dropped, adjusted=checked.adjusted, policy=refused,
                saved=saved)
            result = {"memories": len(memories), "let_go": len(checked.let_go), "conflicts": len(checked.conflicts),
                      "dropped": len(checked.dropped), "refused": len(refused),
                      "kept": {k: len(v) for k, v in saved.items() if k != "skipped"},
                      "skipped": len(saved["skipped"])}
    except Exception as exc:  # noqa: BLE001 - retried, then failed and shown
        db.rollback()
        error = f"{type(exc).__name__}: {str(exc)[:500]}"
        log.warning("memory writer: writing %s failed: %s", write_id, error, exc_info=not isinstance(exc, _Gone))
        final = isinstance(exc, _Gone) or row.attempts >= MAX_ATTEMPTS
        status = "failed" if final else "pending"
    values = {"status": status, "claim_token": None, "lease_expires_at": None, "last_error": error}
    if status == "pending":
        values["next_attempt_at"] = now + _backoff(row.attempts)
    else:
        values.update(finished_at=_now(), result=result)
    done = db.execute(update(MemoryWrite).where(MemoryWrite.id == write_id, MemoryWrite.claim_token == token)
                      .values(**values))
    if done.rowcount != 1:
        db.rollback()
        return {}  # another worker reclaimed it after this lease ran out: theirs stands
    db.commit()
    record["outcome"] = status if error is None else f"{status}: {error}"
    if row.phone_conversation_id is not None and status != "pending":
        client = phone_review._client()
        if client is not None:
            phone_review.prune(client, row.user_id, row.phone_conversation_id)
    return record


class _Gone(Exception):
    """What a phone stretch was made of isn't there any more: no retry can bring it back."""


def run_once(*, now: datetime | None = None, due=due, model=_model, policy=_policy) -> bool:
    """Write one stretch: a claimed one waiting for its next attempt first, else the first ``due`` one claimed now.
    True when one was attempted here."""
    now = now or _now()
    with SessionLocal() as db:
        write_id = _retry_due(db, now)
        if write_id is None:
            for stretch in due(db, now):
                row = claim(db, stretch)
                if row is not None:
                    write_id = row.id
                    break
        if write_id is None:
            return False
        record = write(db, write_id, model=model, policy=policy, now=now)
    if not record:
        return False  # another worker holds it
    _trace(record)
    log.info("memory writer: %s", {k: record.get(k) for k in ("where", "messages", "outcome")})
    return True


# --------------------------------------------------------------------------- #
# The trace
# --------------------------------------------------------------------------- #


def _locked(path: str):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    handle = open(path + ".lock", "a")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def _trace(record: dict) -> None:
    try:
        lock = _locked(TRACE_PATH)
        try:
            with open(TRACE_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        finally:
            lock.close()
    except OSError:
        log.warning("memory writer: the trace couldn't be written")


def erase_trace(user_id: uuid.UUID, entity_id: uuid.UUID) -> int:
    """Erasing a person (services/people.py ``forget``) takes their lines from the trace: every record of a stretch
    they were in. Returns how many went."""
    if not os.path.exists(TRACE_PATH):
        return 0
    removed = 0
    try:
        lock = _locked(TRACE_PATH)
        try:
            kept: list[str] = []
            with open(TRACE_PATH, encoding="utf-8") as f:
                for line in f:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        kept.append(line)
                        continue
                    if record.get("user_id") == str(user_id) and str(entity_id) in (record.get("entities") or []):
                        removed += 1
                    else:
                        kept.append(line)
            if removed:
                temporary = f"{TRACE_PATH}.{os.getpid()}.{int(time.time() * 1000)}"
                with open(temporary, "w", encoding="utf-8") as f:
                    f.writelines(kept)
                os.replace(temporary, TRACE_PATH)
        finally:
            lock.close()
    except OSError:
        log.warning("memory writer: the trace couldn't be rewritten for an erased person")
    return removed


# --------------------------------------------------------------------------- #
# What the System page shows
# --------------------------------------------------------------------------- #


def failures(db: Session, user_id: uuid.UUID, limit: int = 10) -> list[MemoryWrite]:
    """Stretches whose write failed for good, or is failing and waiting to retry."""
    return list(db.scalars(select(MemoryWrite).where(
        MemoryWrite.user_id == user_id, MemoryWrite.last_error.is_not(None),
        MemoryWrite.status.in_(("failed", "pending"))).order_by(MemoryWrite.created_at.desc()).limit(limit)))


__all__ = ["due", "claim", "write", "run_once", "app_stretch", "phone_stretch", "erase_trace", "failures", "Due"]
