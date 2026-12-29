"""Looking back on a chat (PLAN_MEMORY_SIMPLE.md, step 1): the app chat, or a chat on the owner's phone. One stretch,
two focused model calls, over the shared shell (services/look_back.py):

1. **What happened?** (``happened``) The memory writer's prompt and checks (app/ai/memory_writer.py): facts, events,
   plans, each about its person.
2. **What do I understand now?** (``understood``) The conversation reviewer's prompt and checks
   (app/ai/conversation_review.py): notes, watch lines, questions. It also reads what the first step just kept.

- **When** is one function, ``ready``: people look back when something ends, not when a timer runs out. First, she marked
  that the talk ended (her ``talk_ended`` tool, kept on her evaluation: code never reads words for it); the stretch
  ends there, and what came after is the next one's. A goodbye counts once nobody has written again for a few minutes
  (``PARTED``): "brb" and a call in the middle aren't an end, and what happens next says so. Else
  it's too much to hold (``conversation_review_max_messages``),
  or nobody has said anything for a while (``conversation_review_quiet_seconds``; less once she has been with someone
  else or in another chat, where she may need it: ``conversation_review_elsewhere_seconds``). At most ``STRETCH_MAX``
  messages at once, the rest in further stretches. The same for both kinds of chat.
- **One reading.** ``reading`` loads a stretch and both steps use it, so ``m4`` and ``p1`` are the same message and the
  same person in both, and neither sees a forgotten message. What only the second step shows is added there: her
  silences, her tools in one line, where they cut her off.
- **The second step may run much later** (a retry): everything it reads is loaded when it runs, and what the first one
  kept is read from the stored records, so what was let go, corrected or erased meanwhile is as it stands now. On the
  phone a memory reworded since is left out: its new words may come from somewhere else.
- **While a model thinks** something can be let go, corrected, erased or wiped. Each step reads again before it commits,
  and starts over when what it read no longer holds (``look_back.Changed``).
- **The phone.** The messages wait on their trail (services/phone_review.py) until both steps are done or have failed
  for good, then are let go. A trail gone before that ends the step as failed. Nothing of the messages is kept in the
  claim, the review, its trace or an error.
"""
from __future__ import annotations

import functools
import hashlib
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.ai import conversation_review as C
from app.ai import memory_writer as W
from app.core.config import get_settings
from app.db.models import (
    ChatMessage, Conversation, ConversationReview, EpisodicMemory, MemoryEntity, MemoryEntityLink,
    MemoryLetGoRequest, MemoryWrite, MindEvaluation, PageLine, PhoneConversation, PhoneOutbound, PhonePerson,
    WorkingItem,
)
from app.db.session import SessionLocal
from app.services import conversation_review as review_service
from app.services import look_back, memory_writer, phone_review, photos, tool_lessons
from app.services.look_back import Changed, Done, Gone

STRETCH_MAX = 80  # messages looked back on at once
SETTLE = timedelta(seconds=60)  # after she marked a new subject: her answer is still being said, or heard
PARTED = timedelta(minutes=5)  # after she marked a goodbye: someone who writes again in this time hadn't left
CANDIDATES = 20  # app conversations looked at per run
OPEN = ("pending", "running")
KEPT_MODELS = {"lines": (PageLine, "content"), "episodes": (EpisodicMemory, "summary"),
               "plans": (WorkingItem, "text")}


def _aware(when: datetime) -> datetime:
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)


# --------------------------------------------------------------------------- #
# When
# --------------------------------------------------------------------------- #


def ready(waiting: int, last: datetime | None, now: datetime, *, ended: bool = False,
          elsewhere: bool = False) -> bool:
    """Whether a chat with this many messages waiting, the last at this time, is looked back on now. ``ended``: she marked
    that the talk ended, and it held; ``elsewhere``: she has been with someone else or in another chat since ``last``. Only
    this function knows it."""
    settings = get_settings()
    if ended or waiting >= settings.conversation_review_max_messages:
        return True
    enough = settings.conversation_review_elsewhere_seconds if elsewhere else settings.conversation_review_quiet_seconds
    return last is None or now - last >= timedelta(seconds=enough)


def _end(db: Session, user_id: uuid.UUID, here, first: float,
         again: Callable[[float, datetime], bool]) -> tuple[float, datetime] | None:
    """The first end she marked in this chat (``here``) at or after its first waiting message, and from when it counts.
    ``again``: whether someone wrote there after that message, up to that time: then a goodbye wasn't one."""
    for through, how, at in db.execute(select(
            MindEvaluation.ended_through, MindEvaluation.ended, MindEvaluation.finished_at).where(
            MindEvaluation.user_id == user_id, here, MindEvaluation.ended_through >= first)
            .order_by(MindEvaluation.ended_through, MindEvaluation.finished_at)):
        counts = _aware(at) + (PARTED if how == "over" else SETTLE)
        if how != "over" or not again(through, counts):
            return through, counts
    return None


def _elsewhere(db: Session, user_id: uuid.UUID, here, last: datetime | None) -> bool:
    """She was with someone in another chat since this one's last message: answering the owner, or on a wake with
    someone on the phone (not merely thinking on her own)."""
    return last is not None and db.scalar(select(MindEvaluation.id).where(
        MindEvaluation.user_id == user_id, MindEvaluation.started_at > last, here.is_(False),
        (MindEvaluation.reason == "user_message") | MindEvaluation.phone_conversation_id.is_not(None),
    ).limit(1)) is not None


def due(db: Session, now: datetime) -> list[MemoryWrite]:
    return due_app(db, now) + due_phone(db, now)


def due_app(db: Session, now: datetime) -> list[MemoryWrite]:
    """The next stretch of each app conversation that's ready. One with a claim still open waits for it."""
    done = (select(MemoryWrite.conversation_id, func.max(MemoryWrite.through_sequence).label("through"),
                   func.bool_or(MemoryWrite.status.in_(OPEN)).label("open"))
            .where(MemoryWrite.conversation_id.is_not(None)).group_by(MemoryWrite.conversation_id).subquery())
    newest = (select(func.max(ChatMessage.created_at)).where(ChatMessage.conversation_id == Conversation.id)
              .correlate(Conversation).scalar_subquery())
    through = func.coalesce(done.c.through, 0)
    rows = db.execute(
        select(Conversation.id, Conversation.user_id, Conversation.last_message_sequence, through, newest)
        .outerjoin(done, done.c.conversation_id == Conversation.id)
        .where(Conversation.last_message_sequence > through, ~func.coalesce(done.c.open, False))
        .order_by(Conversation.updated_at).limit(CANDIDATES)).all()
    out = []
    for conversation_id, user_id, newest_sequence, read, last in rows:
        if photos.still_describing(db, conversation_id, int(read), now):
            continue  # a photo there is still being put into words (seconds, normally)
        waiting, last = newest_sequence - read, _aware(last) if last else None
        here = and_(MindEvaluation.conversation_id.is_not_distinct_from(conversation_id),
                    MindEvaluation.phone_conversation_id.is_(None))

        def again(through: float, until: datetime, conversation_id=conversation_id) -> bool:
            return db.scalar(select(ChatMessage.id).where(
                ChatMessage.conversation_id == conversation_id, ChatMessage.role == "user",
                ChatMessage.conversation_sequence > through,
                ChatMessage.created_at < until.astimezone(timezone.utc).replace(tzinfo=None),  # kept without a zone
            ).limit(1)) is not None

        end = _end(db, user_id, here, int(read) + 1, again)
        if ready(waiting, last, now, ended=end is not None and now >= end[1],
                 elsewhere=_elsewhere(db, user_id, here, last)):
            newest_sequence = min(newest_sequence, int(end[0])) if end else newest_sequence
            out.append(MemoryWrite(
                user_id=user_id, conversation_id=conversation_id, from_sequence=int(read) + 1,
                through_sequence=min(newest_sequence, int(read) + STRETCH_MAX), step=HAPPENED))
    return out


def due_phone(db: Session, now: datetime) -> list[MemoryWrite]:
    """The next stretch of each chat on a phone whose trail holds messages no claim has."""
    client = phone_review._client()
    if client is None:
        return []
    out = []
    for raw in client.smembers(phone_review.USERS_KEY):
        user = phone_review._text(raw)
        chats = phone_review.waiting(client, user)
        for conversation, last in chats:
            claims = db.execute(select(MemoryWrite.events, MemoryWrite.status).where(
                MemoryWrite.user_id == uuid.UUID(user), MemoryWrite.phone_conversation_id == conversation)).all()
            if any(status in OPEN for _, status in claims):
                continue
            claimed = {str(e) for events, _ in claims for e in events or ()}
            waiting = sorted((e for e in phone_review.entries(client, user, conversation) if e["event"] not in claimed),
                             key=lambda e: e.get("seq") or 0)
            if not waiting:
                continue
            at = datetime.fromtimestamp(last, timezone.utc)
            here = MindEvaluation.phone_conversation_id.is_not_distinct_from(conversation)

            def again(through: float, until: datetime, waiting=waiting) -> bool:
                # The owner's side there holds her own replies' echoes too: only someone else's words count.
                return any(through < (e.get("seq") or 0) < until.timestamp() and not e.get("owner") for e in waiting)

            end = _end(db, uuid.UUID(user), here, waiting[0].get("seq") or 0, again)
            if not ready(len(waiting), at, now, ended=end is not None and now >= end[1],
                         elsewhere=_elsewhere(db, uuid.UUID(user), here, at)):
                continue
            waiting = [e for e in waiting if end is None or (e.get("seq") or 0) <= end[0]][:STRETCH_MAX]
            out.append(MemoryWrite(
                user_id=uuid.UUID(user), phone_conversation_id=conversation, events=[e["event"] for e in waiting],
                from_seq=float(waiting[0].get("seq") or 0), through_seq=float(waiting[-1].get("seq") or 0),
                step=HAPPENED))
    return out


# --------------------------------------------------------------------------- #
# The stretch, read once for both steps
# --------------------------------------------------------------------------- #


def reading(db: Session, row: MemoryWrite) -> W.Stretch:
    """A claim's stretch: its messages with their refs, who's in it, and what she remembers of them."""
    if row.conversation_id is not None:
        return memory_writer.app_stretch(db, row)
    client = phone_review._client()
    entries = phone_review.entries(client, row.user_id, row.phone_conversation_id, list(row.events)) \
        if client is not None else []
    if not entries:
        raise Gone("the trail is gone (expired or wiped) before it was looked back on")
    return memory_writer.phone_stretch(db, row, entries, _sends_between(db, client, row, entries))


def _sends_between(db: Session, client, row: MemoryWrite, entries: list[dict]) -> tuple[datetime, datetime]:
    """Which of her own sends are this stretch's: up to the next message waiting (or the claim), and never one the
    stretch before this one had. The same at every attempt."""
    mine = set(row.events)
    start = min(phone_review._when(e.get("at")) for e in entries)
    after = [phone_review._when(e.get("at")) for e in phone_review.entries(client, row.user_id, row.phone_conversation_id)
             if e["event"] not in mine and (e.get("seq") or 0) > (row.through_seq or 0)]
    end = min([_aware(row.created_at), *after])
    since = start - timedelta(minutes=2)
    before = db.scalar(select(func.max(MemoryWrite.created_at)).where(
        MemoryWrite.user_id == row.user_id, MemoryWrite.phone_conversation_id == row.phone_conversation_id,
        MemoryWrite.created_at < row.created_at))
    if before is not None:
        since = max(since, min(_aware(before), start))
    return since, end


def _people_shown(stretch: W.Stretch) -> set[str]:
    return {p.entity_id for p in stretch.people}


def _holds(row: MemoryWrite, stretch: W.Stretch) -> None:
    """What the first step read, read again in a session of its own (never what this one already holds in memory):
    the same messages, people, and requests to let something go."""
    with SessionLocal() as fresh:
        now = reading(fresh, row)

        def seen(s: W.Stretch):
            return ([(m.ref, m.text, m.photo, m.who) for m in s.messages], {r.request_id for r in s.requests},
                    {k.record_id for k in s.known if k.let_go})

        # Someone this step just met isn't there yet for another session; someone erased is gone from it.
        if seen(now) != seen(stretch) or _people_shown(stretch) - _people_shown(now):
            raise Changed("what it read changed while it was written down")


# --------------------------------------------------------------------------- #
# Step 1: what happened
# --------------------------------------------------------------------------- #

HAPPENED = "happened"
UNDERSTOOD = "understood"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _kept_ids(db: Session, saved: dict) -> list[dict]:
    """What the step kept, for the next one: ids, and a digest of the words it was kept in (never the words)."""
    out = []
    for kind, (model, column) in KEPT_MODELS.items():
        for record_id in dict.fromkeys(saved.get(kind) or []):
            record = db.get(model, uuid.UUID(record_id))
            if record is not None:
                out.append({"kind": kind, "id": record_id, "digest": _digest(getattr(record, column))})
    return out


def _where(row: MemoryWrite) -> dict:
    if row.conversation_id is not None:
        return {"where": {"app": str(row.conversation_id)}, "range": [row.from_sequence, row.through_sequence]}
    return {"where": {"phone": row.phone_conversation_id}, "range": [row.from_seq, row.through_seq]}


def _written_record(row: MemoryWrite, now: datetime) -> dict:
    return {"at": now.isoformat(), "user_id": str(row.user_id), "write_id": str(row.id), "attempt": row.attempts,
            "shadow": False, **_where(row)}


def happened(db: Session, row: MemoryWrite, now: datetime, *, model=None) -> Done:
    record = _written_record(row, now)
    stretch = reading(db, row)
    record.update(messages=len(stretch.messages), entities=sorted(_people_shown(stretch)), known=len(stretch.known),
                  people={p.ref: {"entity": p.entity_id, "how": p.how, "spoke": p.spoke} for p in stretch.people})
    status, counts = memory_writer.write_stretch(db, row, stretch, record, model=model or memory_writer._model)
    if status != "nothing":
        _holds(row, stretch)
    record["outcome"] = status
    # A stretch only she spoke in has nothing for either step (decided here, once).
    return Done(status=status, result={**counts, "ids": _kept_ids(db, record.get("saved") or {})},
                trace=lambda: memory_writer._trace(record), last=status == "nothing")


def _happened_failed(row: MemoryWrite, status: str, error: str) -> None:
    memory_writer._trace({**_written_record(row, datetime.now(timezone.utc)), "outcome": f"{status}: {error}"})


# --------------------------------------------------------------------------- #
# Step 2: what she understands now
# --------------------------------------------------------------------------- #


def _just_kept(db: Session, row: MemoryWrite, names: dict[str, str]) -> list[tuple[str, str]] | None:
    """What the first step kept of this stretch, as it stands now, with who each is about. None when it failed."""
    from app.services import memory_entities

    first = (row.steps or {}).get(HAPPENED) or {}
    if first.get("status") != "written":
        return None
    out = []
    for kept in (first.get("result") or {}).get("ids") or []:
        model, column = KEPT_MODELS[kept["kind"]]
        record = db.get(model, uuid.UUID(kept["id"]))
        if record is None or record.user_id != row.user_id or record.let_go_at is not None:
            continue
        if model is EpisodicMemory and record.status != "active":
            continue
        text = getattr(record, column)
        if row.phone_conversation_id is not None and _digest(text) != kept["digest"]:
            continue  # reworded since, maybe from the owner's own side: never shown here
        about = (db.scalar(select(MemoryEntityLink.entity_id).where(  # a plan names who it's about by a link
            MemoryEntityLink.item_id == record.id, MemoryEntityLink.role == "about").limit(1))
                 if model is WorkingItem else record.entity_id) or row.user_id
        name = names.get(str(about))
        if name is None:
            entity = db.get(MemoryEntity, about)
            name = memory_entities.label(entity) if entity is not None else "someone"
        out.append((name, text))
    return out


def understanding(db: Session, row: MemoryWrite) -> C.Stretch:
    """The same stretch as the second step reads it: the same refs and labels, with her record of each turn, her notes
    on the people who wrote, and what the first step kept."""
    stretch = reading(db, row)
    user_id = row.user_id
    owner = " ".join((review_service._owner_name(db, user_id) or "").split()) or "the user"
    phone = stretch.phone
    wrote = [p for p in stretch.people if not p.me and (p.spoke or (p.owner and not phone))]
    persons = {p.entity_id: p for p in db.scalars(select(PhonePerson).where(
        PhonePerson.user_id == user_id, PhonePerson.status == "active",
        PhonePerson.entity_id.in_([uuid.UUID(p.entity_id) for p in wrote])))} if phone else {}
    names = {p.ref: owner if p.owner else _phone_name(persons.get(uuid.UUID(p.entity_id))) for p in wrote}

    def who(m: W.Message) -> str | None:
        return None if m.who is None else f"{names.get(m.who, 'someone')} ({m.who})"

    messages = _rows(db, [*stretch.before, *stretch.messages])

    def line(m: W.Message) -> C.Line:
        row_ = messages.get(m.source.get("app"))
        return C.Line(m.ref or None, review_service._at(m.at), "they" if m.who is not None else "you",
                      " ".join(filter(None, (m.text + _turn_marks(row_), m.photo))), m.source.get("app"), name=who(m),
                      source=m.source, said_at=m.at)

    close = {p.ref for p in wrote if p.owner}
    if persons:
        sent_to = set(db.scalars(select(func.coalesce(PhoneOutbound.recipient_person_id, PhoneOutbound.person_id)).where(
            PhoneOutbound.user_id == user_id, PhoneOutbound.conversation_id == row.phone_conversation_id,
            PhoneOutbound.status.in_(("sent", "unknown")))))
        close |= {p.ref for p in wrote if not p.owner and (found := persons.get(uuid.UUID(p.entity_id))) is not None
                  and found.id in sent_to}
    out = C.Stretch(
        before=[line(m) for m in stretch.before],
        lines=[line(m) for m in stretch.messages] if phone else _with_records(db, row, stretch.messages, messages, line),
        people={p.ref: p.entity_id for p in wrote}, names=names,
        owner=next((p.ref for p in wrote if p.owner), None), close=close, phone=phone,
        where=_phone_where(db, row, wrote, names, persons, owner) if phone else f"your conversation with {owner} in the app")
    review_service._fill(db, user_id, out)
    out.kept = _just_kept(db, row, {str(user_id): owner, **{p.entity_id: names[p.ref] for p in wrote}})
    # What was asked to be let go in these messages, found by the first step or by her when they asked.
    out.let_go = list(db.scalars(select(MemoryLetGoRequest.about).where(
        MemoryLetGoRequest.user_id == user_id, MemoryLetGoRequest.source.in_([m.source for m in stretch.messages]))
        .order_by(MemoryLetGoRequest.created_at)))
    # ...and what was let go before on these people's pages: never understood anew.
    out.let_go += [text for text in _let_go_lines(db, user_id, [uuid.UUID(p.entity_id) for p in wrote])
                   if text not in out.let_go]
    return out


def _let_go_lines(db: Session, user_id: uuid.UUID, entity_ids: list[uuid.UUID]) -> list[str]:
    from app.services import people

    ids = {e for p in entity_ids for e in people.linked(db, user_id, p, owner_side=p == user_id)}
    return list(db.scalars(select(PageLine.content).where(
        PageLine.user_id == user_id, PageLine.entity_id.in_(ids), PageLine.let_go_at.is_not(None))
        .order_by(PageLine.let_go_at.desc()).limit(memory_writer.KNOWN_LET_GO))) if ids else []


def _phone_name(person: PhonePerson | None) -> str:
    from app.services import phone_people

    return (phone_people._clean(person.display_name, 40) if person is not None else None) or "someone"


def _phone_where(db: Session, row: MemoryWrite, wrote: list[W.Person], names: dict[str, str], persons: dict,
                 owner: str) -> str:
    from app.services import phone_people

    room = db.scalar(select(PhoneConversation).where(PhoneConversation.user_id == row.user_id,
                                                     PhoneConversation.conversation_id == row.phone_conversation_id))
    contacts = {True: ", in their contacts", False: ", not in their contacts"}
    present = ", ".join(f"{p.ref} = {names[p.ref]}" + (
        contacts.get(persons[uuid.UUID(p.entity_id)].in_contacts, "") if uuid.UUID(p.entity_id) in persons else "")
        for p in wrote)
    kind = "a group chat" if room is not None and room.is_group else "a direct chat"
    title = f" \"{phone_people._clean(room.title, 60)}\"" if room is not None and room.title else ""
    app = f" on {room.app}" if room is not None and room.app else ""
    return f"{kind}{title}{app}, on {owner}'s phone. People: {present or 'none recorded'}."


def _rows(db: Session, messages: list[W.Message]) -> dict[str, ChatMessage]:
    ids = [uuid.UUID(m.source["app"]) for m in messages if "app" in m.source]
    return {str(m.id): m for m in db.scalars(select(ChatMessage).where(ChatMessage.id.in_(ids)))} if ids else {}


def _turn_marks(message: ChatMessage | None) -> str:
    """What only this step shows of a message of hers: that they cut her off, or that it never finished."""
    from app.services.heard import heard_cut

    if message is None or message.role != "assistant":
        return ""
    content = message.content or ""
    cut = " [they cut you off here]" if heard_cut(content, message.heard_chars) < len(content) else ""
    return cut + (f" [{message.status}]" if message.status in ("cancelled", "partial") else "")


def _with_records(db: Session, row: MemoryWrite, shown: list[W.Message], messages: dict[str, ChatMessage],
                  line) -> list[C.Line]:
    """The app's messages with her own record of each turn between them: her silences and why, her tools in one line."""
    if not shown:
        return []
    records = review_service._records(db, row.conversation_id, shown[0].at, shown[-1].at)
    silences = [(_aware(at), text) for at, text in records["silences"]]
    out: list[C.Line] = []
    for m in shown:
        while silences and silences[0][0] < m.at:
            at, text = silences.pop(0)
            out.append(C.Line(None, review_service._at(at), "record", text))
        out.append(line(m))
        tools = records["by_reply"].get(messages[m.source["app"]].id) if m.source["app"] in messages else None
        if tools:
            out.append(C.Line(None, review_service._at(m.at), "record", tools))
    return out + [C.Line(None, review_service._at(at), "record", text) for at, text in silences]


def understood(db: Session, row: MemoryWrite, now: datetime, *, judge=None, policy=None) -> Done:
    stretch = understanding(db, row)
    look = ConversationReview(
        user_id=row.user_id, write_id=row.id, source="phone" if stretch.phone else "app",
        conversation_id=row.conversation_id, phone_conversation_id=row.phone_conversation_id,
        from_sequence=row.from_sequence, through_sequence=row.through_sequence, outcome="running")

    def still() -> None:
        def seen(s: C.Stretch):
            return [line for line in s.lines if line.ref], s.people, s.notes, s.watch, s.kept, s.let_go

        # The owner's words are applied under the same lock: none lands between this read and the commit.
        db.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"memory:{row.user_id}"))))
        with SessionLocal() as fresh:
            if seen(understanding(fresh, row)) != seen(stretch):
                raise Changed("what it read changed while it was thinking")

    record = review_service.review(db, look, stretch, policy=policy, still=still, judge=judge)
    record["write_id"] = str(row.id)
    if stretch.phone:
        record = review_service.phone_trace({k: record[k] for k in (
            "at", "source", "user_id", "messages", "people", "write_id")}, record)
    counts = {"changes": len(look.changes or []), "questions": len(look.questions or [])}
    return Done(status="written" if record["outcome"] == "reviewed" else "nothing", result=counts,
                trace=lambda: review_service._trace(record))


def _understood_failed(row: MemoryWrite, status: str, error: str) -> None:
    review_service._trace({
        "at": datetime.now(timezone.utc).isoformat(), "source": "app" if row.conversation_id else "phone",
        "user_id": str(row.user_id), "write_id": str(row.id),
        "conversation_id": str(row.conversation_id) if row.conversation_id else None, "outcome": f"{status}: {error}"})


# --------------------------------------------------------------------------- #
# Step 3: what she learned about her own tools
# --------------------------------------------------------------------------- #

USED = "used"


def used(db: Session, row: MemoryWrite, now: datetime, *, lessons=None) -> Done:
    """Only a stretch of the app chat in which she used one of them (services/tool_lessons.py)."""
    if row.conversation_id is None:
        return Done(status="nothing")
    messages = reading(db, row).messages
    seen = tool_lessons.talk(db, row, messages)
    if seen is None:
        return Done(status="nothing")
    record = {**tool_lessons.review(db, row.user_id, seen, messages[-1].at, model=lessons), "write_id": str(row.id)}
    return Done(status="written", result={"calls": record["calls"], "changes": len(record["changes"])},
                trace=lambda: tool_lessons._trace(record))


def _used_failed(row: MemoryWrite, status: str, error: str) -> None:
    tool_lessons._trace({"at": datetime.now(timezone.utc).isoformat(), "user_id": str(row.user_id),
                         "write_id": str(row.id), "outcome": f"{status}: {error}"})


# --------------------------------------------------------------------------- #
# The kind
# --------------------------------------------------------------------------- #


def _finished(row: MemoryWrite) -> None:
    """Every step is done with these messages: they leave the phone's trail."""
    if row.phone_conversation_id is None:
        return
    client = phone_review._client()
    if client is not None:
        phone_review.release(client, row.user_id, row.phone_conversation_id, list(row.events or []))


def kind(*, due=due, model=None, judge=None, policy=None, lessons=None) -> look_back.Kind:
    """A chat as the shell runs it (the models given: scripted in tests)."""
    return look_back.Kind(
        due=due, private=lambda row: row.phone_conversation_id is not None, finished=_finished,
        steps=(look_back.Step(HAPPENED, functools.partial(happened, model=model), _happened_failed),
               look_back.Step(UNDERSTOOD, functools.partial(understood, judge=judge, policy=policy), _understood_failed),
               look_back.Step(USED, functools.partial(used, lessons=lessons), _used_failed)))


def run_once(*, now: datetime | None = None, due=due, model=None, judge=None, policy=None, lessons=None) -> bool:
    """Look back on one stretch of a chat. True when something was attempted."""
    return look_back.run_once(kind(due=due, model=model, judge=judge, policy=policy, lessons=lessons), now=now)


__all__ = ["ready", "due", "reading", "understanding", "happened", "understood", "used", "kind", "run_once"]
