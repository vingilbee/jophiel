"""Her conversation reviewer, the service side (PLAN_CONVERSATION_LEARNING.md; the contract is
app/ai/conversation_review.py).

- **The stretch.** The messages of one conversation after its newest review row's ``through_sequence``. Due once
  the conversation has been quiet ``conversation_review_quiet_seconds``, or once it holds
  ``conversation_review_max_messages`` unreviewed messages. Claimed by inserting its review row first (unique per
  conversation and ``through_sequence``), so two workers never review the same stretch; a stretch whose review fails
  is lost, the way a practice stretch is (what she does is unaffected).
- **The review** (``run_once``, on the ``conversation-review`` worker thread). One model call over the stretch (with
  her record of each turn and her notes), ``app/ai/conversation_review.check`` keeps what the stretch can carry, a
  check model reads every new or rewritten note against a written policy (fails closed: nothing new is kept when it
  can't answer), and the notes change in one transaction with the review row.
- **Her questions** from it become thoughts of hers (``mind_thoughts``, trigger ``look_back``, conclusion
  ``question``) handed to memory as a hard thought's are (``thought_concluded``): services/thought_memory.py files
  them against her open questions, services/open_questions.py follows them, and may bring one up while they're quiet.
- **What she reads** (``for_turn``): her notes and her watch lines, from the newest review.
- Trace: ``var/conversation_reviews.jsonl`` (what it read in counts, what it changed, what was dropped and why).
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai import conversation_review as C
from app.core.config import get_settings
from app.db.models import (ChatMessage, Conversation, ConversationReview, MindEvaluation, MindThought, PracticeNote,
                           WorkingItem)
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

TRACE_PATH = "var/conversation_reviews.jsonl"
HISTORY_KEPT = 5
CANDIDATES = 20  # conversations with unreviewed messages looked at per run


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(when: datetime | None) -> datetime | None:
    """Message times are stored without a zone (UTC): every comparison and label uses aware UTC."""
    if when is None:
        return None
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)


def _at(when: datetime | None) -> str:
    return _aware(when).strftime("%b %d %H:%M UTC") if when else "?"


# --------------------------------------------------------------------------- #
# What's due, and claiming it
# --------------------------------------------------------------------------- #


def _reviewed_through(db: Session, conversation_id: uuid.UUID) -> int:
    return db.scalar(select(func.coalesce(func.max(ConversationReview.through_sequence), 0))
                     .where(ConversationReview.conversation_id == conversation_id)) or 0


def due(db: Session, now: datetime | None = None) -> list[tuple[Conversation, int]]:
    """Conversations with a stretch due for review, oldest first: (conversation, reviewed through)."""
    now = now or _now()
    settings = get_settings()
    done = (select(ConversationReview.conversation_id,
                   func.max(ConversationReview.through_sequence).label("through"))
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
    row = ConversationReview(user_id=conversation.user_id, conversation_id=conversation.id,
                             from_sequence=through + 1, through_sequence=conversation.last_message_sequence,
                             outcome="running")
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


def stretch_for(db: Session, user_id: uuid.UUID, conversation_id: uuid.UUID, start: int, end: int) -> C.Stretch:
    messages = db.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == conversation_id, ChatMessage.conversation_sequence >= start,
        ChatMessage.conversation_sequence <= end).order_by(ChatMessage.conversation_sequence)).all()
    skipped = max(0, len(messages) - C.STRETCH_SHOWN)
    messages = messages[skipped:]
    before = db.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == conversation_id, ChatMessage.conversation_sequence < start)
        .order_by(ChatMessage.conversation_sequence.desc()).limit(C.BEFORE_SHOWN)).all()[::-1]
    lines: list[C.Line] = []
    if messages:
        records = _records(db, conversation_id, _aware(messages[0].created_at), _aware(messages[-1].created_at))
        silences = [(_aware(at), text) for at, text in records["silences"]]
        for i, m in enumerate(messages, 1):
            while silences and silences[0][0] < _aware(m.created_at):
                at, text = silences.pop(0)
                lines.append(C.Line(None, _at(at), "record", text))
            lines.append(C.Line(f"m{i}", _at(m.created_at), "they" if m.role == "user" else "you", _heard(m),
                                str(m.id)))
            if m.id in records["by_reply"]:
                lines.append(C.Line(None, _at(m.created_at), "record", records["by_reply"][m.id]))
        lines += [C.Line(None, _at(at), "record", text) for at, text in silences]
    return C.Stretch(before=[C.Line(None, _at(m.created_at), "they" if m.role == "user" else "you", _heard(m))
                             for m in before],
                     lines=lines, skipped=skipped,
                     notes=[_view(r, linked=r.person_id != user_id) for r in _note_rows(db, user_id)],
                     past=_past(db, user_id), watch=current_watch(db, user_id),
                     open_questions=_open_questions(db, user_id))


def _note_rows(db: Session, user_id: uuid.UUID) -> list[PracticeNote]:
    """Her notes on the owner (their row in the people table, services/people.py) and everyone linked to them."""
    from app.services import people

    return people.note_rows(db, user_id, people.linked(db, user_id, user_id), C.KINDS)  # owner's id = user_id


def _view(row: PracticeNote, *, linked: bool = False) -> C.Note:
    return C.Note(id=str(row.id), kind=row.kind, status=row.status, text=row.text, source=row.source,
                  pinned=row.pinned, evidence=row.evidence, revision=row.revision, history=list(row.history or []),
                  updated=row.updated_at.date().isoformat() if row.updated_at else None, linked=linked)


def _past(db: Session, user_id: uuid.UUID) -> list[C.Past]:
    rows = db.scalars(select(ConversationReview).where(
        ConversationReview.user_id == user_id, ConversationReview.outcome == "reviewed")
        .order_by(ConversationReview.created_at.desc()).limit(C.PAST_SHOWN)).all()
    return [C.Past(_at(r.created_at), r.summary or "", r.looking_back) for r in rows]


def current_watch(db: Session, user_id: uuid.UUID) -> list[str]:
    """What she watches for now: the newest review's lines."""
    row = db.scalars(select(ConversationReview).where(
        ConversationReview.user_id == user_id, ConversationReview.outcome == "reviewed")
        .order_by(ConversationReview.created_at.desc()).limit(1)).first()
    return [str(line) for line in (row.watch if row else []) if line]


def _open_questions(db: Session, user_id: uuid.UUID) -> list[str]:
    return list(db.scalars(select(WorkingItem.text).where(
        WorkingItem.user_id == user_id, WorkingItem.kind == "question", WorkingItem.owner == "columbina",
        WorkingItem.closed_at.is_(None)).order_by(WorkingItem.created_at.desc()).limit(20)))


# --------------------------------------------------------------------------- #
# The models
# --------------------------------------------------------------------------- #


def _judge(text: str) -> C.Review:
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.ai.agent import get_chat_model, invoke_private
    settings = get_settings()
    model = get_chat_model(settings.conversation_review_model, settings.conversation_review_reasoning_effort,
                           settings.conversation_review_max_tokens)
    return invoke_private(model.with_structured_output(C.Review),
                          [SystemMessage(C.system_prompt()), HumanMessage(content=text)])


def _policy(notes: list[dict], *, policy: str = C.POLICY) -> C.Verdicts:
    from app.services.long_term_memory import _client
    settings = get_settings()
    response = _client().responses.parse(
        model=settings.conversation_review_check_model or settings.memory_thought_model or settings.subagent_model,
        input=[{"role": "system", "content": policy},
               {"role": "user", "content": json.dumps({"notes": notes}, ensure_ascii=False)}],
        text_format=C.Verdicts)
    if response.output_parsed is None:
        raise ValueError("no verdicts")
    return response.output_parsed


def _passing(kept: list[C.Checked], policy) -> tuple[list[C.Checked], list[str]]:
    """The policy check over every new or rewritten note; fails closed (none of them kept when it can't answer)."""
    texts = [c for c in kept if c.action != "remove"]
    if not texts:
        return kept, []
    asked = [{"id": str(i), "kind": c.kind, "text": c.text} for i, c in enumerate(texts)]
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


def _apply_notes(db: Session, user_id: uuid.UUID, kept: list[C.Checked], *, rows: dict | None = None,
                 surface: str = C.SURFACE, place=lambda c: C.PLACE) -> list[dict]:
    """Keep what passed. ``rows``, ``surface`` and ``place`` are for notes kept elsewhere (services/phone_review.py:
    one place per person)."""
    rows = rows if rows is not None else {str(r.id): r for r in _note_rows(db, user_id)}
    changed = []
    for c in kept:
        if c.action == "create":
            row = PracticeNote(user_id=user_id, surface=surface, place=place(c), kind=c.kind, status=c.status,
                               source="practice", text=c.text, evidence=c.evidence or None)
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
                        "evidence": c.evidence, **({"about": c.about} if c.about else {})})
    return changed


def _hand_questions(db: Session, user_id: uuid.UUID, conversation_id: uuid.UUID, review_id: uuid.UUID,
                    questions: list[tuple[str, str, list[str]]]) -> list[dict]:
    """Each question a thought of hers, handed to memory like a hard thought's conclusion."""
    from app.services import memory_manager, observation

    out = []
    when = _now()
    for i, (question, why, message_ids) in enumerate(questions):
        reason = f"From looking back over your conversation ({_at(when)}): {why}"
        thought = MindThought(user_id=user_id, level="hard", text=question[:1000], status="done", trigger="look_back",
                              conclusion_kind="question", question=question, thinking=reason,
                              source="conversation", activity_id=conversation_id)
        db.add(thought)
        db.flush()
        context = memory_manager.thought_context(db, user_id, "conversation", None)
        observation.record(db, observation.Report(
            user_id=user_id, source="mind", source_instance=f"conversation:{conversation_id}",
            source_event_key=f"look_back:{review_id}:{i}", kind="thought_concluded",
            payload={"thought_id": str(thought.id), "conclusion_kind": "question", "conclusion": question,
                     "question": question, "reason": reason, "trigger": "look_back", "topic": None,
                     "basis": {"messages": message_ids[-40:], "memories": [], "observations": []}},
            occurred_at=when, context_id=context.id, thought_id=thought.id))
        out.append({"question": question, "why": why, "thought": str(thought.id)})
    return out


def review(db: Session, row: ConversationReview, *, judge=_judge, policy=_policy, apply: bool = True) -> dict:
    """Review the stretch a claimed row covers and keep what passes (``apply=False``: nothing kept, for trying it on
    an old stretch). Returns the trace record."""
    stretch = stretch_for(db, row.user_id, row.conversation_id, row.from_sequence, row.through_sequence)
    trace: dict = {"at": _now().isoformat(), "user_id": str(row.user_id), "conversation_id": str(row.conversation_id),
                   "from": row.from_sequence, "through": row.through_sequence,
                   "messages": sum(1 for line in stretch.lines if line.ref), "notes": len(stretch.notes),
                   "past": len(stretch.past), "applied": apply}
    if not any(line.who == "they" for line in stretch.lines):
        trace["outcome"] = "nothing"
        row.outcome = "nothing"
        return trace
    db.commit()  # nothing held while the model thinks (the claimed row is already committed)
    result = judge(C.render_stretch(stretch))
    kept, dropped = C.check(result, stretch)
    from app.services import people
    kept, linked = people.own_changes(kept, {str(r.id): r for r in _note_rows(db, row.user_id)}, {row.user_id})
    kept, refused = _passing(kept, policy)
    dropped += linked
    watch = C.check_watch(result, stretch)
    questions, unasked = C.check_questions(result, stretch)
    trace.update(outcome="reviewed", summary=result.summary, reading=result.reading,
                 looking_back=result.looking_back, watch=watch,
                 dropped=dropped + refused + unasked)
    if not apply:
        trace.update(changes=[c.__dict__ for c in kept], questions=[{"question": q, "why": w} for q, w, _ in questions])
        return trace
    changed = _apply_notes(db, row.user_id, kept)
    asked = _hand_questions(db, row.user_id, row.conversation_id, row.id, questions)
    # Her reading goes with the summary: the next look back reads what she understood, not only what happened.
    summary = result.summary + (f" {result.reading}" if result.reading else "")
    row.outcome, row.summary, row.looking_back = "reviewed", summary, result.looking_back or None
    row.watch, row.changes, row.questions = watch, changed, asked
    trace.update(changes=changed, questions=asked)
    return trace


def _trace(record: dict) -> None:
    try:
        os.makedirs(os.path.dirname(TRACE_PATH), exist_ok=True)
        with open(TRACE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        log.warning("conversation review: the trace couldn't be written")


def run_once(*, now: datetime | None = None, judge=_judge, policy=_policy) -> bool:
    """Review one due stretch. True when one was claimed."""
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
                db.rollback()
                failed = db.get(ConversationReview, row.id)
                if failed is not None:
                    failed.outcome = "failed"
                    db.commit()
                record = {"at": _now().isoformat(), "conversation_id": str(conversation.id),
                          "outcome": f"failed: {type(exc).__name__}: {str(exc)[:200]}"}
            _trace(record)
            log.info("conversation review: %s", {k: record.get(k) for k in ("conversation_id", "messages", "outcome")})
            return True
    return False


# --------------------------------------------------------------------------- #
# What she reads
# --------------------------------------------------------------------------- #


def for_turn(user_id: uuid.UUID) -> tuple[str | None, str | None]:
    """(her notes for the standing prompt, her watch lines for this turn's moment)."""
    with SessionLocal() as db:
        notes = [_view(r) for r in _note_rows(db, user_id)]
        return C.notes_text(notes), C.watch_text(current_watch(db, user_id))
