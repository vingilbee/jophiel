"""What happened in a talk, the service side: the first step of looking back on a chat (services/chat_look_back.py
finds the stretch, claims it and retries it; the contract is app/ai/memory_writer.py). What it writes is kept
(``save``): lines on people's pages (services/pages.py), episodes and plans (services/long_term_memory.py
``keep_episode`` / ``keep_plan``), in the transaction that marks the step done. The per-turn pass only puts the
owner's explicit corrections on the page at once.

- **What it's given** (``app_stretch`` / ``phone_stretch``, the one reading both steps use): the stretch (refs
  ``m1``…; empty and forgotten messages have none), the people in it and those named, how she knows each, what she
  remembers of each of them (their page, with everyone they're linked to, whoever told her; episodes, on a phone
  stretch only from them or from that conversation; the owner's open plans, in the app), pending requests to let
  something go, corrections, each message's time and zone.
- **Checked** in code (``app/ai/memory_writer.check``), corrections re-read after the model ran (one applied while it
  ran is honoured), times grounded on the cited message they come from (``memory_time.ground`` with that message's
  time and zone). No privacy check on a phone stretch (PLAN_PEOPLE_P3.md: information is open; what she tells whom
  is her judgement).
- **Saved** under the user's memory lock, corrections read once more first; a plan said again revises the one it
  updates (never a second copy); the same thing said again is the same line; a disagreement is one line with both
  sides, until a message settles it; older words never overwrite newer ones; what a pending request to let go covers
  is kept as let go (services/memory_let_go.py).
- **Trace** (``var/memory_writer.jsonl``): every memory in full (also on real phone chats: the owner's choice, Q15),
  who it's about and who told her as people ids, every source; erasing a person wipes their lines (``erase_trace``).
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.ai import memory_writer as W
from app.core.config import get_settings
from app.db.models import (
    ChatJob, ChatMessage, EpisodicMemory, MemoryEntity, MemoryEntityLink, MemoryLetGoRequest, MemoryWrite, PageLine,
    PhonePerson, WorkingItem,
)

log = logging.getLogger(__name__)

TRACE_PATH = "var/memory_writer.jsonl"
BEFORE_SHOWN = 6
NAMED_SHOWN = 20  # people named in a stretch, at most
KNOWN_LINES = 60  # of one page: all of it when it fits, else what's always shown and the closest to this stretch
KNOWN_LET_GO = 30  # let go lines per person, so they aren't written again
KNOWN_EPISODES = 10  # per person
KNOWN_PLANS = 12


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(when: datetime | None) -> datetime:
    if when is None:
        return _now()
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)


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
    """What was said, as far as it was heard; what was forgotten is never read (services/memory_text.py)."""
    from app.services import memory_text

    text = memory_text.memory_view(message.content or "", message.heard_chars, message.role, cut)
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
           speakers: dict[uuid.UUID, set[uuid.UUID]], said: str) -> list[W.Known]:
    """What she remembers of each person here: the basics on their page (``said``, the stretch's words, picks from a
    long one), what of it was let go, and their newest episodes. ``speakers``: each person's entity -> everyone
    they're linked to (on a phone stretch, never the owner's side)."""
    from app.services import memory_time, pages

    out: list[W.Known] = []
    seen: set[uuid.UUID] = set()  # two linked people in one stretch: each memory once, under the first

    def add(row, about: str, **values) -> None:
        if row.id not in seen:
            seen.add(row.id)
            out.append(W.Known(
                ref=f"k{len(out) + 1}", about=about, record_id=str(row.id),
                told_by=_told(row.told_by_entity_id, people, user_id),
                when=row.time_words if memory_time.span(row) is not None else None,
                let_go=row.let_go_at is not None, **values))

    for entity_id, group in speakers.items():
        about = people.by_entity[entity_id]
        lines = pages.nearest(pages.basics(db, user_id, group, limit=None), said, KNOWN_LINES)
        lines += db.scalars(select(PageLine).where(
            PageLine.user_id == user_id, PageLine.entity_id.in_(list(group)), PageLine.part == pages.BASICS,
            PageLine.let_go_at.is_not(None)).order_by(PageLine.let_go_at.desc()).limit(KNOWN_LET_GO))
        for line in lines:
            add(line, about, kind=line.kind, text=line.content, key=line.normalized_key, disputed=bool(line.sides))
        query = select(EpisodicMemory).where(
            EpisodicMemory.user_id == user_id, EpisodicMemory.entity_id.in_(list(group)),
            EpisodicMemory.status == "active")
        if phone_conversation is not None:
            query = query.where(
                EpisodicMemory.entity_id != user_id,
                or_(EpisodicMemory.told_by_entity_id.is_(None), EpisodicMemory.told_by_entity_id != user_id),
                or_(EpisodicMemory.told_by_entity_id.in_(list(group)),
                    EpisodicMemory.sources.contains([{"phone": phone_conversation}])))
        for row in db.scalars(query.order_by(EpisodicMemory.event_at.desc()).limit(KNOWN_EPISODES)):
            add(row, about, kind="episode", text=row.summary, key=(row.context or {}).get("normalized_key"))
    return out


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
    from app.services import pages

    return [W.Correction(ref=f"c{i}", subject=c["line"].content, previous=c.get("was"), new=c.get("now") or "",
                         words=c.get("words") or "", said=c["at"].strftime("%d %b %Y %H:%M UTC"))
            for i, c in enumerate(pages.corrections(db, user_id, since, message_ids), 1)]


def app_stretch(db: Session, row: MemoryWrite) -> W.Stretch:
    from app.services import memory_text, people as people_service

    user_id = row.user_id
    messages = list(db.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == row.conversation_id, ChatMessage.conversation_sequence >= row.from_sequence,
        ChatMessage.conversation_sequence <= row.through_sequence).order_by(ChatMessage.conversation_sequence)))
    before = list(db.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == row.conversation_id, ChatMessage.conversation_sequence < row.from_sequence)
        .order_by(ChatMessage.conversation_sequence.desc()).limit(BEFORE_SHOWN)))[::-1]
    cuts = memory_text.memory_cuts(db, user_id, [m.id for m in messages + before])
    zones = _zones(db, user_id, messages + before)
    fallback = next((z for m in reversed(messages) if (z := zones.get(m.id))), None)
    owner = people_service.owner_entity(db, user_id)
    people = _People()
    people.add(W.OWNER_REF, owner.id, owner.name or "the owner", "talked")
    me = people_service.self_entity(db, user_id)  # her, what she keeps about herself (PLAN_HER_LIFE.md)
    people.add(W.SELF_REF, me.id, me.name or "Jophiel", "talked")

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
    known = _known(db, user_id, people, phone_conversation=None, speakers=groups,
                   said=" ".join(m.text for m in lines))
    known += _plans(db, user_id, people, len(known) + 1)
    since = lines[0].at if lines else _now()
    zone_note = f"times on their clock ({fallback})" if fallback else "times in UTC (their time zone unknown)"
    return W.Stretch(
        where=f"your conversation with the user in the app; {zone_note}", messages=lines, people=people.people,
        before=shown_before, known=known,
        requests=_requests(db, user_id, people, {e for g in groups.values() for e in g}),
        corrections=corrections(db, user_id, since, [m.id for m in messages]))


def phone_stretch(db: Session, row: MemoryWrite, entries: list[dict],
                  sent: tuple[datetime, datetime] | None = None) -> W.Stretch:
    """A phone conversation's claimed entries as the writer reads them: the people who wrote (p1…
    by first appearance), "the user" when they wrote there, her replies, and what she remembers of those people.
    ``sent``: when her own sends
    belong to it (``phone_review.rows_for``)."""
    from app.services import people as people_service, phone_people, phone_review

    user_id = row.user_id
    room, persons, rows = phone_review.rows_for(db, user_id, row.phone_conversation_id, entries, sent)
    people = _People()
    me = people_service.self_entity(db, user_id)  # her, what she keeps about herself (PLAN_HER_LIFE.md)
    people.add(W.SELF_REF, me.id, me.name or "Jophiel", "talked")
    speakers: dict[uuid.UUID, set[uuid.UUID]] = {me.id: {me.id}}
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
            speakers.setdefault(owner.id, {owner.id})
        lines.append(W.Message(ref=f"m{len(lines) + 1}", at=r.at, label=_label(r.at, None), who=who,
                               text=" ".join((r.text or "").split()), source=r.source))
        if who is not None:
            people.spoke(who)
    for entity_id in speakers:
        if entity_id not in (me.id, user_id):
            speakers[entity_id] = people_service.linked(db, user_id, entity_id, owner_side=False)
    # People she's only heard of in this conversation: what was told her here about someone not writing now.
    for entity in db.scalars(select(MemoryEntity).join(PageLine, PageLine.entity_id == MemoryEntity.id)
                             .where(PageLine.user_id == user_id, PageLine.part == "basics",
                                    PageLine.sources.contains([{"phone": row.phone_conversation_id}]),
                                    MemoryEntity.status == "active", ~MemoryEntity.is_owner,
                                    ~MemoryEntity.is_self)
                             .distinct().limit(NAMED_SHOWN)):
        if entity.id not in people.by_entity:
            from app.services import memory_entities
            how = people_service.known_how(db, user_id, [entity.id])[entity.id]
            prefix, name = ("p", f"{entity.name or 'someone'}, on their phone") if how == "talked" else (
                "h", memory_entities.label(entity))
            people.add(people.next_ref(prefix), entity.id, name, how)
            speakers[entity.id] = people_service.linked(db, user_id, entity.id, owner_side=False)
    known = _known(db, user_id, people, phone_conversation=row.phone_conversation_id, speakers=speakers,
                   said=" ".join(m.text for m in lines))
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


def save(db: Session, row: MemoryWrite, stretch: W.Stretch, checked: W.Checked, kept: list[W.Kept]) -> dict:
    """Keep what the writer wrote, in the caller's transaction (under the user's memory lock): lines on people's pages,
    episodes and plans, each about its person and told by who sent the message its words come from; disagreements
    with both their sides before anything is reworded, and the ones a message settles; what a pending request to let
    go covers kept as let go; requests found in the stretch recorded and matched. Each memory in
    its own savepoint: one that can't be kept never takes the others. Returns what was kept, by id."""
    from app.schemas.long_term_memory import EntityMention
    from app.services import long_term_memory as L
    from app.services import attachment_memory, memory_entities, memory_let_go, pages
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
    out: dict = {"lines": [], "episodes": [], "plans": [], "let_go": [], "conflicts": [], "settled": [],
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

    def sources(cited: list[str]) -> list[dict]:
        return [pages.cited(refs[r].source, teller(refs[r].who)) for r in cited if refs[r].source]

    def record_of(ref: str):
        k = known.get(ref)
        if k is None:
            return None
        model = {"plan": WorkingItem, "episode": EpisodicMemory}.get(k.kind, PageLine)
        found = db.get(model, uuid.UUID(k.record_id))
        return found if found is not None and found.user_id == user_id else None

    # Disagreements first, and how the ones settled here stand: a memory that only repeats a side of one changes
    # nothing after it.
    held: set[uuid.UUID] = set()

    def one(label: str, write) -> None:
        """Each in its own savepoint: one that can't be kept never takes the others."""
        try:
            with db.begin_nested():
                write()
                db.flush()
        except Exception as exc:  # noqa: BLE001
            log.warning("memory writer: %s not kept: %s", label if not stretch.phone else "a memory",
                        type(exc).__name__ if stretch.phone else exc)  # a phone chat's text is never logged
            out["skipped"].append(f"{label}: {type(exc).__name__}")

    def settle(x: dict) -> None:
        line = record_of(x["known"])
        if not isinstance(line, PageLine) or not line.sides:
            return
        wrote = pages.settle(db, line, x["content"], told_by=teller(x["by"]), sources=sources(x["refs"]),
                             said_at=refs[x["said_in"]].at)
        held.add(line.id)
        if wrote.kept:
            out["settled"].append(str(line.id))
            out["lines"].append(str(line.id))
        else:
            out["skipped"].append(f"settled {x['known']}: left as it was ({wrote.how})")

    def disagree(c: dict) -> None:
        entity, ok = person(c["about"])
        if not ok:
            out["skipped"].append(f"{c['about']} {c['key']}: no one it can be about")
            return
        whose = entity.id if entity is not None else user_id
        sides = []
        for x in c["sides"]:
            holder, ok = person(x["who"])
            said = refs[x["said_in"]]
            by = teller(x["by"])
            sides.append(pages.side((holder.id if holder is not None else user_id) if ok else by, x["says"], by=by,
                                    at=said.at, source=pages.cited(said.source, by), instead=x["instead"]))
        line = record_of(c["known"]) if c["known"] else pages.find(db, user_id, whose, c["key"])
        if isinstance(line, PageLine):
            if line.id in held:
                return  # settled here
            wrote = pages.dispute(db, line, sides)
            held.add(line.id)
            if not wrote.kept:
                out["skipped"].append(f"{c['about']} {c['key']}: left as it was ({wrote.how})")
                return
        else:
            line = pages.new_dispute(db, user_id, entity_id=whose, kind=c["kind"], key=c["key"],
                                     importance=c["importance"], sides=sides)
            if line is None:
                out["skipped"].append(f"{c['about']} {c['key']}: only one side to it")
                return
            held.add(line.id)
        out["conflicts"].append(str(line.id))
        out["lines"].append(str(line.id))

    for x in checked.settled:
        one(f"settled {x['known']}", lambda x=x: settle(x))
    for c in checked.conflicts:
        one(f"{c['about']} {c['key']}", lambda c=c: disagree(c))
    known_plans = L._known_plans(db, user_id) if not stretch.phone else []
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
                    same = target if isinstance(target, WorkingItem) else None
                    # A plan that only no longer fits keeps the words it was made in.
                    record = L.keep_plan(db, user_id, candidate, key, entity, involved, known_plans, message.text,
                                         message_id, message.at, message.zone, same=same,
                                         words=k.words or (same.user_words if same is not None else None))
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
                    # The line it says it changes, else the one of this person's own page with its key.
                    existing = target if isinstance(target, PageLine) else pages.find(db, user_id, whose, key)
                    if existing is not None and existing.id in held:
                        out["skipped"].append(f"{label}: people here disagree on it, or it was just settled")
                        continue
                    by = teller(k.told_by)
                    newest = max(refs[r].at for r in k.refs if refs[r].who == k.told_by
                                 or (k.told_by == W.SELF_REF and refs[r].who is None))
                    wrote = pages.keep(
                        db, user_id, candidate, entity_id=whose, existing=existing, told_by=by, basis=k.basis,
                        sources=sources(k.refs), user_text=message.text, said_at=newest, zone=message.zone,
                        corrects=bool(k.memory.corrects))
                    record = wrote.line
                    if not wrote.kept:
                        out["skipped"].append(f"{label}: left as it was ({wrote.how})")
                        continue
                    out["conflicts" if wrote.how == "disputed" else "lines"].append(str(record.id))
                    if wrote.how == "disputed":
                        out["lines"].append(str(record.id))
                    attachment_memory.link_reads(db, user_id, message_id, [record.id])  # files she read answering it
                if k.covered_by in requests:
                    asked = db.get(MemoryLetGoRequest, uuid.UUID(requests[k.covered_by].request_id))
                    if asked is not None and memory_let_go.allowed(db, user_id, asked.asked_by, record):
                        gone = memory_let_go.mark(db, record, by=asked.asked_by, source=asked.source)
                        memory_let_go.matched(asked, [gone] if gone is not None else [])
                        out["let_go"] += [str(gone.id)] if gone is not None else []
                db.flush()
        except Exception as exc:  # noqa: BLE001 - one memory that can't be kept never takes the others
            log.warning("memory writer: %s not kept: %s", label if not stretch.phone else "a memory",
                        type(exc).__name__ if stretch.phone else exc)  # a phone chat's text is never logged
            out["skipped"].append(f"{label}: {type(exc).__name__}")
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


def write_stretch(db: Session, row: MemoryWrite, stretch: W.Stretch, record: dict, *, model=_model) -> tuple[str, dict]:
    """What happened in a stretch: the model's answer, checked and kept (not committed). Fills the trace ``record``;
    returns how it ended and its counts."""
    if not stretch.spoke():
        return "nothing", {}  # only she spoke here: nothing anyone told her
    db.commit()  # nothing held while the model thinks (the claim is committed)
    writing = model(W.render(stretch), phone=stretch.phone)
    # Corrections are read again now: one applied while the model ran is honoured too.
    again = stretch.corrections if stretch.phone else corrections(
        db, row.user_id, stretch.messages[0].at, [uuid.UUID(m.source["app"]) for m in stretch.messages])
    checked = W.check(writing, stretch, corrections=again)
    kept, refused = checked.kept, []  # no privacy check on a phone stretch (PLAN_PEOPLE_P3.md)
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
        let_go=checked.let_go, conflicts=checked.conflicts, settled=checked.settled,
        same_person=checked.links, dropped=checked.dropped, adjusted=checked.adjusted, policy=refused,
        saved=saved)
    return "written", {"memories": len(memories), "let_go": len(checked.let_go), "conflicts": len(checked.conflicts),
                       "dropped": len(checked.dropped), "refused": len(refused),
                       "kept": {k: len(v) for k, v in saved.items() if k != "skipped"},
                       "skipped": len(saved["skipped"])}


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


__all__ = ["app_stretch", "phone_stretch", "write_stretch", "save", "erase_trace"]
