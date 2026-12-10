"""Her conversation reviewer, the service side (PLAN_CONVERSATION_LEARNING.md; one reviewer for the app chat and
chats on the phone, PLAN_PEOPLE_P4.md; the contract is app/ai/conversation_review.py).

- **Two sources, one stretch.** The app chat: the messages of one conversation after its newest review row's
  ``through_sequence``, with the owner as the one person there. A chat on the owner's phone: what its trail holds that
  the review hasn't read (services/phone_review.py: Redis only), with her own sends there, each person labelled, the
  owner too when they wrote. Due once quiet ``conversation_review_quiet_seconds``, or at
  ``conversation_review_max_messages`` unreviewed messages; app first when both are due (``run_once``, the
  ``conversation-review`` worker thread).
- **Claims.** Every review is a ``conversation_reviews`` row, inserted first: an app stretch is unique per
  conversation and ``through_sequence``; a phone stretch is taken off its trail's due list in one Redis step, then
  claimed by ``claim_key`` (a hash of the entries it took), unique per conversation. A stretch whose review fails is
  lost, the way a practice stretch is (what she does is unaffected). A phone row holds no message text.
- **The review.** One model call, ``app/ai/conversation_review.check`` keeps what the stretch can carry (each note
  about one person, caps per person), a check model reads every new or rewritten note against the one written
  policy (fails closed), and the notes, the watch lines and the row change in one transaction.
- **Per person.** Notes on surface ``conversation``, place = the person's row in the people table. Watch lines in
  ``person_watch``, replaced only for the people a review covered and only for those she talks with there (the
  owner, and anyone she has written to in that chat). Past reviews read by person (``people`` overlap).
- **Her questions** become thoughts of hers (``mind_thoughts``, trigger ``look_back``) handed to memory as a hard
  thought's are (``thought_concluded``), with who they're about (and, for someone on the phone, their conversation):
  services/thought_memory.py keeps them as that person's, services/open_questions.py may bring one up.
- **What she reads** (``for_turn``: the owner's notes and watch lines; ``note_lines`` / ``watch_lines``: anyone's).
- Trace: ``var/conversation_reviews.jsonl`` (``source``; for the phone counts and changes, never the messages).
"""
from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import logging
import os
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai import conversation_review as C
from app.core.config import get_settings
from app.db.models import (ChatMessage, Conversation, ConversationReview, MindEvaluation, MindThought, PersonWatch,
                           PhoneConversation, PhoneOutbound, PracticeNote, User, WorkingItem)
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

TRACE_PATH = "var/conversation_reviews.jsonl"
HISTORY_KEPT = 5
CANDIDATES = 20  # conversations with unreviewed messages looked at per run
OPEN_QUESTIONS_SHOWN = 20


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(when: datetime | None) -> datetime | None:
    """Message times are stored without a zone (UTC): every comparison and label uses aware UTC."""
    if when is None:
        return None
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)


def _at(when: datetime | None) -> str:
    return _aware(when).strftime("%b %d %H:%M UTC") if when else "?"


def _owner_name(db: Session, user_id: uuid.UUID) -> str | None:
    return db.scalar(select(User.name).where(User.id == user_id))


# --------------------------------------------------------------------------- #
# What's due, and claiming it
# --------------------------------------------------------------------------- #


def due(db: Session, now: datetime | None = None) -> list[tuple[Conversation, int]]:
    """App conversations with a stretch due for review, oldest first: (conversation, reviewed through)."""
    now = now or _now()
    settings = get_settings()
    done = (select(ConversationReview.conversation_id,
                   func.max(ConversationReview.through_sequence).label("through"))
            .where(ConversationReview.source == "app")
            .group_by(ConversationReview.conversation_id).subquery())
    rows = db.execute(
        select(Conversation, func.coalesce(done.c.through, 0))
        .outerjoin(done, done.c.conversation_id == Conversation.id)
        .where(Conversation.last_message_sequence > func.coalesce(done.c.through, 0))
        .order_by(Conversation.updated_at).limit(CANDIDATES)).all()
    out = []
    for conversation, through in rows:
        newest = _aware(db.scalar(select(func.max(ChatMessage.created_at)).where(
            ChatMessage.conversation_id == conversation.id)))
        waiting = conversation.last_message_sequence - through
        quiet = newest is None or now - newest >= timedelta(seconds=settings.conversation_review_quiet_seconds)
        if quiet or waiting >= settings.conversation_review_max_messages:
            out.append((conversation, int(through)))
    return out


def _claim(db: Session, conversation: Conversation, through: int) -> ConversationReview | None:
    """Take the stretch (through, last_message_sequence] by inserting its review row; None when another took it."""
    row = ConversationReview(user_id=conversation.user_id, source="app", conversation_id=conversation.id,
                             from_sequence=through + 1, through_sequence=conversation.last_message_sequence,
                             outcome="running")
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return row


def claim_key(entries: list[dict]) -> str:
    """A phone stretch's identity: the trail entries it took."""
    return hashlib.sha256("\n".join(sorted(str(e["event"]) for e in entries)).encode()).hexdigest()[:64]


def _claim_phone(db: Session, user_id: uuid.UUID, conversation: str, entries: list[dict]) -> ConversationReview | None:
    row = ConversationReview(user_id=user_id, source="phone", phone_conversation_id=conversation,
                             claim_key=claim_key(entries), outcome="running")
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return row


# --------------------------------------------------------------------------- #
# What the reviewer reads
# --------------------------------------------------------------------------- #


def _heard(message: ChatMessage) -> str:
    from app.services.heard import heard_text
    text = heard_text(message.content or "", message.heard_chars)
    if message.role == "assistant" and message.heard_chars is not None and len(text) < len(message.content or ""):
        text += " [they cut you off here]"
    if message.role == "assistant" and message.status in ("cancelled", "partial"):
        text += f" [{message.status}]"
    return text


def _tools_line(tools: list) -> str | None:
    names = [t.get("tool") if isinstance(t, dict) else str(t) for t in tools or []]
    names = [n for n in names if n]
    if not names:
        return None
    counts = Counter(names)
    phone = sum(n for name, n in counts.items() if name.startswith("phone_") or name == "read_phone_screen")
    parts = []
    if phone:
        parts.append(f"your hands on their phone, {phone} actions")
    parts += [f"{name}" + (f" ×{n}" if n > 1 else "") for name, n in counts.most_common()
              if not (name.startswith("phone_") or name == "read_phone_screen")][:8]
    return "your tools this turn: " + ", ".join(parts)


def _records(db: Session, conversation_id: uuid.UUID, start: datetime, end: datetime) -> dict:
    """Her evaluations in the window: by assistant message id (tools), and her silences as (time, line)."""
    rows = db.scalars(select(MindEvaluation).where(
        MindEvaluation.conversation_id == conversation_id, MindEvaluation.started_at >= start - timedelta(minutes=1),
        MindEvaluation.started_at <= end + timedelta(minutes=1)).order_by(MindEvaluation.started_at)).all()
    by_reply: dict[uuid.UUID, str] = {}
    silences: list[tuple[datetime, str]] = []
    for e in rows:
        line = _tools_line(e.tools)
        if e.assistant_message_id is not None and line:
            by_reply[e.assistant_message_id] = line
        elif e.outcome == "silent":
            why = f": {C._cut(e.silence_reason, 200)}" if e.silence_reason else ""
            woke = "" if e.reason == "user_message" else f" (woken: {e.reason})"
            silences.append((e.started_at, f"you chose silence{woke}{why}"))
    return {"by_reply": by_reply, "silences": silences}


OWNER_LABEL = "p1"  # the owner's label in the app chat: the one person there


def app_stretch(db: Session, user_id: uuid.UUID, conversation_id: uuid.UUID, start: int, end: int) -> C.Stretch:
    """A stretch of the app chat: the owner is its one person."""
    messages = db.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == conversation_id, ChatMessage.conversation_sequence >= start,
        ChatMessage.conversation_sequence <= end).order_by(ChatMessage.conversation_sequence)).all()
    skipped = max(0, len(messages) - C.STRETCH_SHOWN)
    messages = messages[skipped:]
    before = db.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == conversation_id, ChatMessage.conversation_sequence < start)
        .order_by(ChatMessage.conversation_sequence.desc()).limit(C.BEFORE_SHOWN)).all()[::-1]
    owner = " ".join((_owner_name(db, user_id) or "").split()) or "the user"
    speaker = f"{owner} ({OWNER_LABEL})"

    def name(m: ChatMessage) -> str | None:
        return speaker if m.role == "user" else None

    lines: list[C.Line] = []
    if messages:
        records = _records(db, conversation_id, _aware(messages[0].created_at), _aware(messages[-1].created_at))
        silences = [(_aware(at), text) for at, text in records["silences"]]
        for i, m in enumerate(messages, 1):
            while silences and silences[0][0] < _aware(m.created_at):
                at, text = silences.pop(0)
                lines.append(C.Line(None, _at(at), "record", text))
            lines.append(C.Line(f"m{i}", _at(m.created_at), "they" if m.role == "user" else "you", _heard(m),
                                str(m.id), name=name(m)))
            if m.id in records["by_reply"]:
                lines.append(C.Line(None, _at(m.created_at), "record", records["by_reply"][m.id]))
        lines += [C.Line(None, _at(at), "record", text) for at, text in silences]
    stretch = C.Stretch(before=[C.Line(None, _at(m.created_at), "they" if m.role == "user" else "you", _heard(m),
                                       name=name(m)) for m in before],
                        lines=lines, skipped=skipped, people={OWNER_LABEL: str(user_id)},
                        names={OWNER_LABEL: owner}, owner=OWNER_LABEL, close={OWNER_LABEL},
                        where=f"your conversation with {owner} in the app")
    _fill(db, user_id, stretch)
    return stretch


def phone_stretch(db: Session, user_id: uuid.UUID, conversation_id: str,
                  entries: list[dict]) -> tuple[C.Stretch, PhoneConversation | None]:
    """A chat on the owner's phone from its trail: everyone who wrote has a label by first appearance (the owner
    too, when they wrote); she talks with the owner and with anyone she has written to in this chat."""
    from app.services import phone_people, phone_review

    room, persons, rows = phone_review.rows_for(db, user_id, conversation_id, entries)
    owner = " ".join((_owner_name(db, user_id) or "").split()) or "the user"
    labels: dict[str, str] = {}  # entity id -> label
    names: dict[str, str] = {}
    phone_of: dict[str, uuid.UUID] = {}  # label -> phone person id
    owner_label = None

    def label_for(entity: str, name: str) -> str:
        if entity not in labels:
            labels[entity] = f"p{len(labels) + 1}"
            names[labels[entity]] = name
        return labels[entity]

    lines: list[C.Line] = []
    for i, r in enumerate(rows, 1):
        at = r.at.astimezone(timezone.utc).strftime("%b %d %H:%M UTC")
        if r.who == "person":
            person = persons[r.person]
            label = label_for(str(person.entity_id), phone_people._clean(person.display_name, 40) or "someone")
            phone_of[label] = person.id
            lines.append(C.Line(f"m{i}", at, "they", r.text, name=f"{names[label]} ({label})"))
        elif r.who == "user":
            owner_label = label_for(str(user_id), owner)
            lines.append(C.Line(f"m{i}", at, "they", r.text, name=f"{owner} ({owner_label})"))
        else:
            lines.append(C.Line(f"m{i}", at, "you", r.text))
    people = {label: entity for entity, label in labels.items()}
    close = {owner_label} if owner_label else set()
    if phone_of:
        wrote_to = set(db.scalars(select(func.coalesce(PhoneOutbound.recipient_person_id, PhoneOutbound.person_id))
                                  .where(PhoneOutbound.user_id == user_id,
                                         PhoneOutbound.conversation_id == conversation_id,
                                         PhoneOutbound.status.in_(("sent", "unknown")))))
        close |= {label for label, pid in phone_of.items() if pid in wrote_to}
    present = ", ".join(
        f"{label} = {names[label]}" + ("" if label == owner_label else
                                       {True: ", in their contacts", False: ", not in their contacts"}.get(
                                           persons[phone_of[label]].in_contacts, ""))
        for label in people)
    kind = "a group chat" if room is not None and room.is_group else "a direct chat"
    title = f" \"{phone_people._clean(room.title, 60)}\"" if room is not None and room.title else ""
    app = f" on {room.app}" if room is not None and room.app else ""
    stretch = C.Stretch(before=[], lines=lines, people=people, names=names, owner=owner_label, close=close,
                        where=f"{kind}{title}{app}, on {owner}'s phone. People: {present or 'none recorded'}.",
                        phone=True)
    _fill(db, user_id, stretch)
    return stretch, room


def _linked(db: Session, user_id: uuid.UUID, entity: uuid.UUID) -> set[uuid.UUID]:
    """Everyone this person is: the owner with everyone linked to them; anyone else never through the owner's side
    (services/people.py)."""
    from app.services import people

    return people.linked(db, user_id, entity, owner_side=entity == user_id)


def _fill(db: Session, user_id: uuid.UUID, stretch: C.Stretch) -> None:
    """Her notes on the people here (and everyone linked to them: read only), her past looks back at conversations
    with them, their watch lines and her open questions about them."""
    from app.services import people

    if stretch.owner is not None:
        people.owner_entity(db, user_id)  # their row in the people table, made on first need
    own = {uuid.UUID(e) for e in stretch.people.values()}
    label_of: dict[uuid.UUID, str] = {}
    for label, entity in stretch.people.items():
        for e in _linked(db, user_id, uuid.UUID(entity)):
            label_of.setdefault(e, label)
    # Each person's own notes under their own label, even when two here are linked: each one's caps are their own.
    label_of.update({uuid.UUID(e): label for label, e in stretch.people.items()})
    stretch.notes = [_view(r, about=label_of.get(r.person_id), linked=r.person_id not in own)
                     for r in people.note_rows(db, user_id, set(label_of), C.KINDS)]
    stretch.past = _past(db, user_id, own)
    for label, entity in stretch.people.items():
        if label not in stretch.close:
            continue
        stretch.watch[label] = watch_of(db, user_id, uuid.UUID(entity))
        stretch.open_questions[label] = _open_questions(db, user_id, _linked(db, user_id, uuid.UUID(entity)))


def _view(row: PracticeNote, *, about: str | None = None, linked: bool = False) -> C.Note:
    return C.Note(id=str(row.id), kind=row.kind, status=row.status, text=row.text, source=row.source,
                  pinned=row.pinned, evidence=row.evidence, revision=row.revision, history=list(row.history or []),
                  updated=row.updated_at.date().isoformat() if row.updated_at else None, about=about, linked=linked)


def _past(db: Session, user_id: uuid.UUID, people: set[uuid.UUID]) -> list[C.Past]:
    """Her newest looks back at conversations with any of these people, wherever they were."""
    if not people:
        return []
    rows = db.scalars(select(ConversationReview).where(
        ConversationReview.user_id == user_id, ConversationReview.outcome == "reviewed",
        ConversationReview.people.overlap(list(people)))
        .order_by(ConversationReview.created_at.desc()).limit(C.PAST_SHOWN)).all()
    return [C.Past(_at(r.created_at), r.summary or "", r.looking_back,
                   "a chat on the phone" if r.source == "phone" else "the app chat") for r in rows]


def watch_of(db: Session, user_id: uuid.UUID, person_id: uuid.UUID) -> list[str]:
    """What she's still trying to understand about one person."""
    row = db.get(PersonWatch, (user_id, person_id))
    return [str(line) for line in (row.lines if row else []) if line]


def current_watch(db: Session, user_id: uuid.UUID) -> list[str]:
    """The owner's watch lines (their row in the people table has their user id)."""
    return watch_of(db, user_id, user_id)


def _open_questions(db: Session, user_id: uuid.UUID, people: set[uuid.UUID]) -> list[str]:
    return list(db.scalars(select(WorkingItem.text).where(
        WorkingItem.user_id == user_id, WorkingItem.kind == "question", WorkingItem.owner == "columbina",
        WorkingItem.closed_at.is_(None), WorkingItem.person_id.in_(list(people) or [uuid.uuid4()]))
        .order_by(WorkingItem.created_at.desc()).limit(OPEN_QUESTIONS_SHOWN)))


# --------------------------------------------------------------------------- #
# The models
# --------------------------------------------------------------------------- #


def _judge(text: str, *, system: str) -> C.Review:
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.ai.agent import get_chat_model, invoke_private
    settings = get_settings()
    model = get_chat_model(settings.conversation_review_model, settings.conversation_review_reasoning_effort,
                           settings.conversation_review_max_tokens)
    return invoke_private(model.with_structured_output(C.Review),
                          [SystemMessage(system), HumanMessage(content=text)])


def _policy(notes: list[dict]) -> C.Verdicts:
    from app.services.long_term_memory import _client
    settings = get_settings()
    response = _client().responses.parse(
        model=settings.conversation_review_check_model or settings.memory_thought_model or settings.subagent_model,
        input=[{"role": "system", "content": C.POLICY},
               {"role": "user", "content": json.dumps({"notes": notes}, ensure_ascii=False)}],
        text_format=C.Verdicts)
    if response.output_parsed is None:
        raise ValueError("no verdicts")
    return response.output_parsed


def _passing(kept: list[C.Checked], policy, names: dict[str, str] | None = None) -> tuple[list[C.Checked], list[str]]:
    """The policy check over every new or rewritten note (each with the name of whom it's about); fails closed (none
    of them kept when it can't answer)."""
    names = names or {}
    texts = [c for c in kept if c.action != "remove"]
    if not texts:
        return kept, []
    asked = [{"id": str(i), "kind": c.kind, "text": c.text, **({"about": names[c.about]} if c.about in names else {})}
             for i, c in enumerate(texts)]
    try:
        verdicts = {v.id: v for v in policy(asked).verdicts}
    except Exception as exc:  # noqa: BLE001 - fails closed
        log.exception("conversation review: the policy check failed")
        return [c for c in kept if c.action == "remove"], [f"policy check failed ({type(exc).__name__}): "
                                                            f"{len(texts)} notes not kept"]
    out, dropped = [], []
    for c in kept:
        if c.action == "remove":
            out.append(c)
            continue
        v = verdicts.get(str(texts.index(c)))
        if v is not None and v.keep:
            out.append(c)
        else:
            dropped.append(f"{c.action} {C._cut(c.text, 60)!r}: {v.why if v else 'no verdict'}")
    return out, dropped


# --------------------------------------------------------------------------- #
# Keeping what passed
# --------------------------------------------------------------------------- #


def _apply_notes(db: Session, user_id: uuid.UUID, kept: list[C.Checked], stretch: C.Stretch,
                 rows: dict[str, PracticeNote]) -> list[dict]:
    """Keep what passed: a new note on surface ``conversation``, place = the person's row in the people table."""
    changed = []
    for c in kept:
        if c.action == "create":
            entity = stretch.people[c.about]
            row = PracticeNote(user_id=user_id, surface=C.SURFACE, place=entity, person_id=uuid.UUID(entity),
                               kind=c.kind, status=c.status, source="practice", text=c.text,
                               evidence=c.evidence or None)
            db.add(row)
            db.flush()
            note = str(row.id)
        elif c.action == "rewrite":
            row = rows[c.note]
            row.history = ([{"text": row.text, "status": row.status, "at": _now().date().isoformat()}]
                           + list(row.history or []))[:HISTORY_KEPT]
            row.text, row.status, row.evidence = c.text, c.status, c.evidence or row.evidence
            row.revision += 1
            note = c.note
        else:
            db.delete(rows.pop(c.note))
            note = c.note
        changed.append({"action": c.action, "note": note, "kind": c.kind, "status": c.status, "text": c.text,
                        "evidence": c.evidence, "about": stretch.people.get(c.about or "")})
    return changed


def _keep_watch(db: Session, user_id: uuid.UUID, review_id: uuid.UUID, stretch: C.Stretch,
                watch: dict[str, list[str]]) -> list[dict]:
    """Each covered person's lines replaced (only the people this review covered and talks with)."""
    out = []
    for label, lines in watch.items():
        person = uuid.UUID(stretch.people[label])
        db.execute(pg_insert(PersonWatch).values(user_id=user_id, person_id=person, lines=lines, review_id=review_id)
                   .on_conflict_do_update(index_elements=["user_id", "person_id"],
                                          set_={"lines": lines, "review_id": review_id, "updated_at": func.now()}))
        out.append({"person": str(person), "lines": lines})
    return out


def _hand_questions(db: Session, user_id: uuid.UUID, row: ConversationReview, stretch: C.Stretch,
                    questions: list[tuple[str, str, str, list[str]]]) -> list[dict]:
    """Each question a thought of hers, handed to memory like a hard thought's conclusion, with whom it's about (and,
    for someone on the phone, the conversation it can be asked in)."""
    from app.services import memory_manager, observation

    out = []
    when = _now()
    where = "a chat on the phone" if row.source == "phone" else "your conversation"
    instance = (f"phone:{row.phone_conversation_id}" if row.source == "phone"
                else f"conversation:{row.conversation_id}")
    for i, (label, question, why, message_ids) in enumerate(questions):
        person = stretch.people[label]
        on_phone = row.source == "phone" and label != stretch.owner
        reason = f"From looking back over {where} ({_at(when)}), about {stretch.names.get(label)}: {why}"
        thought = MindThought(user_id=user_id, level="hard", text=question[:1000], status="done", trigger="look_back",
                              conclusion_kind="question", question=question, thinking=reason,
                              source="conversation", activity_id=row.conversation_id)
        db.add(thought)
        db.flush()
        context = memory_manager.thought_context(db, user_id, "conversation", None)
        observation.record(db, observation.Report(
            user_id=user_id, source="mind", source_instance=instance,
            source_event_key=f"look_back:{row.id}:{i}", kind="thought_concluded",
            payload={"thought_id": str(thought.id), "conclusion_kind": "question", "conclusion": question,
                     "question": question, "reason": reason, "trigger": "look_back", "topic": None,
                     "person_id": person,
                     "phone_conversation_id": row.phone_conversation_id if on_phone else None,
                     "basis": {"messages": message_ids[-40:], "memories": [], "observations": []}},
            occurred_at=when, context_id=context.id, thought_id=thought.id))
        out.append({"question": question, "why": why, "thought": str(thought.id), "person": person})
    return out


def review(db: Session, row: ConversationReview, *, stretch: C.Stretch | None = None, judge=None, policy=_policy,
           apply: bool = True) -> dict:
    """Review the stretch a claimed row covers and keep what passes (``apply=False``: nothing kept, for trying it on
    an old stretch). ``stretch``: a phone row's (built from its trail; an app row's is read here). Returns the trace
    record (for a phone stretch, no message text)."""
    if stretch is None:
        stretch = app_stretch(db, row.user_id, row.conversation_id, row.from_sequence, row.through_sequence)
    owner = _owner_name(db, row.user_id)
    own = [uuid.UUID(e) for e in stretch.people.values()]
    trace: dict = {"at": _now().isoformat(), "source": row.source, "user_id": str(row.user_id),
                   "conversation_id": str(row.conversation_id) if row.conversation_id else None,
                   "phone_conversation": row.phone_conversation_id,
                   "from": row.from_sequence, "through": row.through_sequence,
                   "messages": sum(1 for line in stretch.lines if line.ref), "people": len(stretch.people),
                   "notes": len(stretch.notes), "past": len(stretch.past), "applied": apply}
    row.people = own
    if not any(line.who == "they" for line in stretch.lines):
        trace["outcome"] = "nothing"
        row.outcome = "nothing"
        return trace
    db.commit()  # nothing held while the model thinks (the claimed row is already committed)
    judge = judge or functools.partial(_judge, system=C.system_prompt(phone=stretch.phone, owner=owner))
    result = judge(C.render_stretch(stretch, owner=owner))
    kept, dropped = C.check(result, stretch)
    if stretch.phone:  # what's kept of a chat on the phone holds none of its text, wherever it's kept
        said = [line.text for line in stretch.lines if line.ref]

        def keep(text):
            return C.scrub(text, said) or ""

        result = result.model_copy(update={k: keep(getattr(result, k)) for k in ("summary", "reading",
                                                                                  "looking_back")})
        kept = [dataclasses.replace(c, text=keep(c.text), evidence=keep(c.evidence)) for c in kept]
    from app.services import people
    rows = {str(r.id): r for r in people.note_rows(
        db, row.user_id, {e for p in own for e in _linked(db, row.user_id, p)}, C.KINDS)}
    kept, linked = people.own_changes(kept, rows, set(own))
    kept, refused = _passing(kept, policy, stretch.names)
    dropped += linked
    watch = C.check_watch(result, stretch)
    questions, unasked = C.check_questions(result, stretch)
    if stretch.phone:
        watch = {label: [keep(line) for line in lines] for label, lines in watch.items()}
        questions = [(label, keep(q), keep(why), ids) for label, q, why, ids in questions]
    trace.update(outcome="reviewed", summary=result.summary, reading=result.reading,
                 looking_back=result.looking_back, watch={stretch.people[k]: v for k, v in watch.items()},
                 dropped=dropped + refused + unasked)
    if not apply:
        trace.update(changes=[c.__dict__ for c in kept],
                     questions=[{"question": q, "why": w, "about": stretch.people[label]}
                                for label, q, w, _ in questions])
        return trace
    changed = _apply_notes(db, row.user_id, kept, stretch, rows)
    kept_watch = _keep_watch(db, row.user_id, row.id, stretch, watch)
    asked = _hand_questions(db, row.user_id, row, stretch, questions)
    # Her reading goes with the summary: the next look back reads what she understood, not only what happened.
    summary = result.summary + (f" {result.reading}" if result.reading else "")
    row.outcome, row.summary, row.looking_back = "reviewed", summary, result.looking_back or None
    row.watch, row.changes, row.questions = kept_watch, changed, asked
    trace.update(changes=changed, questions=asked)
    return trace


def _trace(record: dict) -> None:
    try:
        os.makedirs(os.path.dirname(TRACE_PATH), exist_ok=True)
        with open(TRACE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        log.warning("conversation review: the trace couldn't be written")


def _failed(db: Session, row_id: uuid.UUID) -> None:
    db.rollback()
    failed = db.get(ConversationReview, row_id)
    if failed is not None:
        failed.outcome = "failed"
        db.commit()


def run_once(*, now: datetime | float | None = None, judge=None, policy=_policy) -> bool:
    """Review one due stretch, the app's first. True when one was taken."""
    if isinstance(now, (int, float)):
        now = datetime.fromtimestamp(now, timezone.utc)
    return _run_app(now, judge, policy) or _run_phone(now, judge, policy)


def _run_app(now: datetime | None, judge, policy) -> bool:
    with SessionLocal() as db:
        for conversation, through in due(db, now):
            row = _claim(db, conversation, through)
            if row is None:
                continue
            try:
                record = review(db, row, judge=judge, policy=policy)
                db.commit()
            except Exception as exc:  # noqa: BLE001 - the stretch is lost; what she does is unaffected
                log.exception("conversation review: reviewing a stretch failed")
                _failed(db, row.id)
                record = {"at": _now().isoformat(), "source": "app", "conversation_id": str(conversation.id),
                          "outcome": f"failed: {type(exc).__name__}: {str(exc)[:200]}"}
            _trace(record)
            log.info("conversation review: %s", {k: record.get(k) for k in ("conversation_id", "messages", "outcome")})
            return True
    return False


def _run_phone(now: datetime | None, judge, policy) -> bool:
    """One quiet (or long) chat on the phone: its unread trail taken off the due list in one step, then claimed."""
    from app.services import phone_review

    client = phone_review._client()
    if client is None:
        return False
    stamp = (now or _now()).timestamp()
    for raw in client.smembers(phone_review.USERS_KEY):
        user = phone_review._text(raw)
        conversation = phone_review.due(client, user, stamp)
        if conversation is None:
            if not client.exists(phone_review._due_key(user), phone_review.write_due_key(user)):
                client.srem(phone_review.USERS_KEY, user)  # the memory writer reads this list too
            continue
        taken = phone_review.take(client, user, conversation)
        if not taken:
            continue
        user_id = uuid.UUID(user)
        try:
            record = _review_phone(user_id, conversation, taken, judge=judge, policy=policy)
        except Exception as exc:  # noqa: BLE001 - this stretch's review is lost; what she does is unaffected
            # Only the kind of failure, never its text: an error can carry the messages it was handed (a model's
            # validation error echoes its input), and nothing of a phone chat is kept outside the trail.
            log.error("conversation review: reviewing a chat on the phone failed (%s)", type(exc).__name__)
            record = {"at": _now().isoformat(), "source": "phone", "user_id": user,
                      "outcome": f"failed: {type(exc).__name__}"}
        finally:
            phone_review.prune(client, user, conversation)  # taken = reviewed: marked when taken
        _trace(record)
        log.info("conversation review: %s", {k: record.get(k) for k in ("source", "messages", "outcome")})
        return True
    return False


def _review_phone(user_id: uuid.UUID, conversation: str, entries: list[dict], *, judge=None,
                  policy=_policy) -> dict:
    with SessionLocal() as db:
        stretch, room = phone_stretch(db, user_id, conversation, entries)
        base = {"at": _now().isoformat(), "source": "phone", "user_id": str(user_id),
                "phone_conversation": str(room.id) if room is not None else None,
                "messages": len(stretch.lines), "people": len(stretch.people)}
        if not stretch.people:
            return {**base, "outcome": "nothing"}  # only her own sends: nobody to learn about here
        row = _claim_phone(db, user_id, conversation, entries)
        if row is None:
            return {**base, "outcome": "taken"}
        try:
            record = review(db, row, stretch=stretch, judge=judge, policy=policy)
            db.commit()
        except Exception:
            _failed(db, row.id)
            raise
        # The phone's trace is counts and what changed, never narrative: everything written stays in the database,
        # scrubbed, where the owner can read and erase it.
        return {**base, **{k: record.get(k) for k in ("outcome", "notes", "past", "applied")},
                "changes": [{k: c.get(k) for k in ("action", "note", "kind", "status", "about")}
                            for c in record.get("changes") or []],
                "watch": {person: len(lines) for person, lines in (record.get("watch") or {}).items()},
                "questions": len(record.get("questions") or []), "dropped": len(record.get("dropped") or [])}


# --------------------------------------------------------------------------- #
# What she reads
# --------------------------------------------------------------------------- #


def note_lines(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID | None) -> list[str]:
    """Her notes on one person (with everyone linked to them; for anyone but the owner, never through the owner's
    side), as she reads them where that person is concerned."""
    from app.services import people

    if entity_id is None:
        return []
    rows = people.note_rows(db, user_id, _linked(db, user_id, entity_id), C.KINDS)
    return [C.note_line(C.Note(str(r.id), r.kind, r.status, r.text, source=r.source))[2:] for r in rows]


def watch_lines(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID | None) -> list[str]:
    """What she's still trying to understand about one person."""
    return watch_of(db, user_id, entity_id) if entity_id is not None else []


def reviews_of(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID, *, limit: int = 20) -> list[ConversationReview]:
    """Her looks back that covered this person, newest first (the System page)."""
    return list(db.scalars(select(ConversationReview).where(
        ConversationReview.user_id == user_id, ConversationReview.people.any(entity_id))
        .order_by(ConversationReview.created_at.desc()).limit(limit)))


def for_turn(user_id: uuid.UUID) -> tuple[str | None, str | None]:
    """(her notes on the owner for the standing prompt, the owner's watch lines for this turn's moment)."""
    from app.services import people

    with SessionLocal() as db:
        notes = [_view(r) for r in people.note_rows(db, user_id, _linked(db, user_id, user_id), C.KINDS)]
        return C.notes_text(notes), C.watch_text(current_watch(db, user_id))


def forget(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID) -> None:
    """Someone she's forgetting (in the caller's transaction): out of every review that covered them; a phone look
    back that covered only them goes. Their watch lines go with their row (cascade)."""
    for row in db.scalars(select(ConversationReview).where(
            ConversationReview.user_id == user_id, ConversationReview.people.any(entity_id)).with_for_update()):
        row.people = [p for p in row.people if p != entity_id]
        if row.source == "phone" and not row.people:
            db.delete(row)
