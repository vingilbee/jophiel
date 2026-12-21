"""What she understands after a talk, the service side: the second step of looking back on a chat
(services/chat_look_back.py finds the stretch, claims it, retries it and reads it; the contract is
app/ai/conversation_review.py).

- **The review.** One model call, ``app/ai/conversation_review.check`` keeps what the stretch can carry (each note
  about one person, caps per person), a check model reads every new or rewritten note against the one written
  policy (fails closed), and the notes, the watch lines and the ``conversation_reviews`` row change in one
  transaction. A phone row holds no message text.
- **Per person.** Notes are the understanding part of that person's page (services/pages.py). Watch lines in
  ``person_watch``, replaced only for the people a review covered and only for those she talks with there (the
  owner, and anyone she has written to in that chat). Past reviews read by person (``people`` overlap).
- **Her questions** become thoughts of hers (``mind_thoughts``, trigger ``look_back``) handed to memory as a hard
  thought's are (``thought_concluded``), with who they're about (and, for someone on the phone, their conversation):
  services/thought_memory.py keeps them as that person's, services/open_questions.py may bring one up.
- **What she reads** (``for_turn``: the owner's page and watch lines; ``note_lines`` / ``watch_lines``: anyone's).
- Trace: ``var/conversation_reviews.jsonl`` (``source``; for the phone counts and changes, never the messages).
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.ai import conversation_review as C
from app.core.config import get_settings
from app.db.models import (ConversationReview, MindEvaluation, MindThought, PageLine, PersonWatch, User,
                           WorkingItem)
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

TRACE_PATH = "var/conversation_reviews.jsonl"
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
# What the reviewer reads
# --------------------------------------------------------------------------- #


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


def _linked(db: Session, user_id: uuid.UUID, entity: uuid.UUID) -> set[uuid.UUID]:
    """Everyone this person is: the owner with everyone linked to them; anyone else never through the owner's side
    (services/people.py)."""
    from app.services import people

    return people.linked(db, user_id, entity, owner_side=entity == user_id)


def _fill(db: Session, user_id: uuid.UUID, stretch: C.Stretch) -> None:
    """Her notes on the people here (and everyone linked to them: read only), her past looks back at conversations
    with them, their watch lines and her open questions about them."""
    from app.services import pages, people

    if stretch.owner is not None:
        people.owner_entity(db, user_id)  # their row in the people table, made on first need
    own = {uuid.UUID(e) for e in stretch.people.values()}
    label_of: dict[uuid.UUID, str] = {}
    for label, entity in stretch.people.items():
        for e in _linked(db, user_id, uuid.UUID(entity)):
            label_of.setdefault(e, label)
    # Each person's own notes under their own label, even when two here are linked: each one's caps are their own.
    label_of.update({uuid.UUID(e): label for label, e in stretch.people.items()})
    stretch.notes = [_view(r, about=label_of.get(r.entity_id), linked=r.entity_id not in own)
                     for r in pages.notes(db, user_id, set(label_of), C.KINDS)]
    stretch.past = _past(db, user_id, own)
    for label, entity in stretch.people.items():
        if label not in stretch.close:
            continue
        stretch.watch[label] = watch_of(db, user_id, uuid.UUID(entity))
        stretch.open_questions[label] = _open_questions(db, user_id, _linked(db, user_id, uuid.UUID(entity)))


def _view(row: PageLine, *, about: str | None = None, linked: bool = False) -> C.Note:
    return C.Note(id=str(row.id), kind=row.kind, status=row.status, text=row.content,
                  source="user" if row.source == "user" else "practice", pinned=row.pinned, evidence=row.evidence,
                  revision=row.revision,
                  history=[{"text": h["content"], "status": h.get("status"), "at": (h.get("replaced_at") or "")[:10]}
                           for h in row.history or []],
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
        log.error("conversation review: the policy check failed (%s)", type(exc).__name__)  # its text may quote notes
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
                 rows: dict[str, PageLine]) -> list[dict]:
    """Keep what passed: understanding on that person's page, each line with the messages it rests on and who sent
    them (so erasing someone takes what she understood only from their words)."""
    from app.services import pages

    refs = stretch.refs()

    def sender(line: C.Line) -> uuid.UUID | None:
        label = (line.name or "").rpartition("(")[2].rstrip(")")
        return uuid.UUID(stretch.people[label]) if line.who == "they" and label in stretch.people else None

    changed = []
    for c in kept:
        cited = [refs[r] for r in c.refs if r in refs]
        sources = [pages.cited(line.source, sender(line)) for line in cited if line.source]
        said_at = max((_aware(line.said_at) for line in cited if line.said_at), default=None)
        if c.action == "create":
            note = str(pages.add_note(db, user_id, entity_id=uuid.UUID(stretch.people[c.about]), kind=c.kind,
                                      status=c.status, text=c.text, evidence=c.evidence, sources=sources,
                                      said_at=said_at).id)
        elif c.action == "rewrite":
            if not pages.rewrite_note(db, rows[c.note], status=c.status, text=c.text, evidence=c.evidence,
                                      sources=sources, said_at=said_at):
                continue
            note = c.note
        else:
            if not pages.remove_note(db, rows.pop(c.note)):
                continue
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


def review(db: Session, row: ConversationReview, stretch: C.Stretch, *, judge=None, policy=None, still=None) -> dict:
    """Review a stretch and keep what passes, in ``row`` (it joins the session only then; the caller commits).
    ``still``: called once the models have answered and before anything is kept; it raises when what was read no
    longer holds. Returns the trace record (``phone_trace`` takes the narrative out of a phone stretch's)."""
    owner = _owner_name(db, row.user_id)
    own = [uuid.UUID(e) for e in stretch.people.values()]
    trace: dict = {"at": _now().isoformat(), "source": row.source, "user_id": str(row.user_id),
                   "conversation_id": str(row.conversation_id) if row.conversation_id else None,
                   "phone_conversation": row.phone_conversation_id,
                   "from": row.from_sequence, "through": row.through_sequence,
                   "messages": sum(1 for line in stretch.lines if line.ref), "people": len(stretch.people),
                   "notes": len(stretch.notes), "past": len(stretch.past)}
    row.people = own
    if not any(line.who == "they" for line in stretch.lines):
        trace["outcome"] = "nothing"
        row.outcome = "nothing"
        return trace
    db.commit()  # nothing held while the model thinks (the claim is already committed)
    shown = C.render_stretch(stretch, owner=owner)
    result = judge(shown) if judge else _judge(shown, system=C.system_prompt(phone=stretch.phone, owner=owner))
    kept, dropped = C.check(result, stretch)
    if stretch.phone:  # what's kept of a chat on the phone holds none of its text, wherever it's kept
        said = [line.text for line in stretch.lines if line.ref]

        def keep(text):
            return C.scrub(text, said) or ""

        result = result.model_copy(update={k: keep(getattr(result, k)) for k in ("summary", "reading",
                                                                                  "looking_back")})
        kept = [dataclasses.replace(c, text=keep(c.text), evidence=keep(c.evidence)) for c in kept]
    from app.services import pages, people
    rows = {str(r.id): r for r in pages.notes(
        db, row.user_id, {e for p in own for e in _linked(db, row.user_id, p)}, C.KINDS)}
    kept, linked = people.own_changes(kept, rows, set(own))
    kept, refused = _passing(kept, policy or _policy, stretch.names)
    dropped += linked
    watch = C.check_watch(result, stretch)
    questions, unasked = C.check_questions(result, stretch)
    if stretch.phone:
        watch = {label: [keep(line) for line in lines] for label, lines in watch.items()}
        questions = [(label, keep(q), keep(why), ids) for label, q, why, ids in questions]
    trace.update(outcome="reviewed", summary=result.summary, reading=result.reading,
                 looking_back=result.looking_back, watch={stretch.people[k]: v for k, v in watch.items()},
                 dropped=dropped + refused + unasked)
    if still is not None:
        still()
    db.add(row)
    db.flush()  # the watch lines and questions point at it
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


def phone_trace(base: dict, record: dict) -> dict:
    """The phone's trace is counts and what changed, never narrative: everything written stays in the database,
    scrubbed, where the owner can read and erase it."""
    return {**base, **{k: record.get(k) for k in ("outcome", "notes", "past")},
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
    from app.services import pages

    if entity_id is None:
        return []
    rows = pages.notes(db, user_id, _linked(db, user_id, entity_id), C.KINDS)
    return [C.note_line(_view(r))[2:] for r in rows]


def watch_lines(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID | None) -> list[str]:
    """What she's still trying to understand about one person."""
    return watch_of(db, user_id, entity_id) if entity_id is not None else []


def reviews_of(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID, *, limit: int = 20) -> list[ConversationReview]:
    """Her looks back that covered this person, newest first (the System page)."""
    return list(db.scalars(select(ConversationReview).where(
        ConversationReview.user_id == user_id, ConversationReview.people.any(entity_id))
        .order_by(ConversationReview.created_at.desc()).limit(limit)))


def shown_lines(db: Session, user_id: uuid.UUID) -> frozenset[uuid.UUID]:
    """The lines ``for_turn`` puts in her standing prompt."""
    from app.services import pages

    them = _linked(db, user_id, user_id)
    return frozenset(line.id for line in [*pages.basics(db, user_id, them), *pages.notes(db, user_id, them, C.KINDS)])


def for_turn(user_id: uuid.UUID) -> tuple[str | None, str | None]:
    """(the owner's page for the standing prompt: their basics, then what she understands of them; the owner's watch
    lines for this turn's moment)."""
    from app.services import pages

    with SessionLocal() as db:
        them = _linked(db, user_id, user_id)
        shown = pages.basics(db, user_id, them)
        basics = C.basics_text([pages.text(db, line) for line in shown], pages.count(db, user_id, them) - len(shown))
        notes = C.notes_text([_view(r) for r in pages.notes(db, user_id, them, C.KINDS)])
        return "\n\n".join(p for p in (basics, notes) if p) or None, C.watch_text(current_watch(db, user_id))


def forget(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID) -> None:
    """Someone she's forgetting (in the caller's transaction): out of every review that covered them; a phone look
    back that covered only them goes. Their watch lines go with their row (cascade)."""
    for row in db.scalars(select(ConversationReview).where(
            ConversationReview.user_id == user_id, ConversationReview.people.any(entity_id)).with_for_update()):
        row.people = [p for p in row.people if p != entity_id]
        if row.source == "phone" and not row.people:
            db.delete(row)
