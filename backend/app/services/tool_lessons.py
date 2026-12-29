"""What she learns about her own tools from a talk, the service side (contract: app/ai/tool_lessons.py): the third step
of looking back on a chat (services/chat_look_back.py claims, retries and commits it).

- **When it runs.** Only on a stretch of the app chat in which she used one of its tools: no model is asked otherwise,
  and never for a chat on the phone (she has no such tools there).
- **What it keeps.** ``practice_notes`` of surface ``tools`` (place = the app), apart from her hands' notes (surface
  ``phone``), which another reviewer keeps. ``to_try`` until a later day bears it out.
- **What she reads.** ``for_turn``: all of them, in her standing prompt.
- Trace: ``var/tool_lessons.jsonl`` (counts and changes, never the talk).
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai import memory_writer as W
from app.ai import tool_lessons as T
from app.core.config import get_settings
from app.db.models import MemoryWrite, MindEvaluation, PracticeNote
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

SURFACE = "tools"
TRACE_PATH = "var/tool_lessons.jsonl"


def _aware(when: datetime) -> datetime:
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)


def _rows(db: Session, user_id: uuid.UUID) -> list[PracticeNote]:
    return list(db.scalars(select(PracticeNote).where(
        PracticeNote.user_id == user_id, PracticeNote.surface == SURFACE, PracticeNote.kind == "tool")
        .order_by(func.lower(PracticeNote.place), PracticeNote.created_at)))


def _view(row: PracticeNote) -> T.Lesson:
    return T.Lesson(id=str(row.id), app=row.place, tool=row.tool, status=row.status, text=row.text,
                    fixed=row.pinned or row.source == "user")


def talk(db: Session, row: MemoryWrite, messages: list[W.Message]) -> T.Talk | None:
    """The stretch with her calls between its messages, each where the turn that made it began; None without any."""
    if row.conversation_id is None or not messages:
        return None
    start, end = messages[0].at, messages[-1].at
    turns = db.scalars(select(MindEvaluation).where(
        MindEvaluation.conversation_id == row.conversation_id, MindEvaluation.phone_conversation_id.is_(None),
        MindEvaluation.started_at >= start - timedelta(seconds=5), MindEvaluation.started_at <= end)
        .order_by(MindEvaluation.started_at)).all()
    out = T.Talk(lines=[])
    shown: list[tuple[datetime, int, str]] = [
        (_aware(m.at), 0, f"[{_aware(m.at):%b %d %H:%M}] {'You' if m.who is None else 'They'}: {T._cut(m.text, 600)}")
        for m in messages if m.text]
    for e in turns:
        for a in e.actions or []:
            if a.get("tool") not in T.TOOLS:
                continue
            ref = f"a{len(out.calls) + 1}"
            out.calls[ref] = a["tool"]
            shown.append((_aware(e.started_at), 1, f"   {ref} {a['tool']}({a.get('args') or ''}) -> "
                                                   f"{a.get('result') or '(no answer kept)'}"))
    if not out.calls:
        return None
    out.lines = [line for _, _, line in sorted(shown, key=lambda s: s[:2])]
    out.lessons = [_view(r) for r in _rows(db, row.user_id)]
    return out


def _model(text: str) -> T.Lessons:
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.ai.agent import get_chat_model, invoke_private
    settings = get_settings()
    model = get_chat_model(settings.conversation_review_model, settings.conversation_review_reasoning_effort,
                           settings.conversation_review_max_tokens)
    return invoke_private(model.with_structured_output(T.Lessons),
                          [SystemMessage(T.system_prompt()), HumanMessage(content=text)])


def review(db: Session, user_id: uuid.UUID, seen: T.Talk, day: datetime, *, model=None) -> dict:
    """One look at her calls, kept in the caller's transaction. ``day``: when the talk was. Returns the trace record."""
    db.commit()  # nothing held while the model thinks (the claim is already committed)
    result = (model or _model)(T.render(seen))
    kept, dropped = T.check(result, seen)
    # What the owner changed or removed on the System page meanwhile stands.
    rows = {str(r.id): r for r in db.scalars(select(PracticeNote).where(
        PracticeNote.user_id == user_id, PracticeNote.surface == SURFACE).with_for_update()
        .execution_options(populate_existing=True))}
    before = {x.id: x for x in seen.lessons}
    changed = []
    for c in kept:
        if c.action == "create":
            same = next((r.place for r in rows.values() if r.place.lower() == c.app.lower()), c.app)
            row = PracticeNote(id=uuid.uuid4(), user_id=user_id, surface=SURFACE, place=same, tool=c.tool,
                               status="to_try", source="practice", text=c.text, evidence=c.why, created_at=_aware(day))
            db.add(row)
            rows[str(row.id)] = row
        else:
            row = rows.get(c.lesson)
            if row is None or _view(row) != before[c.lesson]:
                dropped.append(f"{c.action}: {c.lesson} changed while she was thinking")
                continue
            if c.action == "remove":
                db.delete(row)
            else:
                if c.action == "rewrite":
                    from app.services.practice import _remember

                    _remember(row)
                    row.text, row.evidence, row.revision = c.text, c.why, row.revision + 1
                if _aware(row.created_at).date() < _aware(day).date():
                    row.status = "known"
        changed.append({"action": c.action, "lesson": str(row.id), "app": row.place, "tool": row.tool,
                        "status": row.status, "text": row.text})
    db.flush()
    return {"at": datetime.now(timezone.utc).isoformat(), "user_id": str(user_id), "calls": len(seen.calls),
            "lessons": len(seen.lessons), "changes": changed, "dropped": dropped}


def for_turn(user_id: uuid.UUID) -> str | None:
    """Her lessons, for the standing prompt."""
    with SessionLocal() as db:
        return T.lessons_text([_view(r) for r in _rows(db, user_id)])


def _trace(record: dict) -> None:
    try:
        os.makedirs(os.path.dirname(TRACE_PATH), exist_ok=True)
        with open(TRACE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        log.warning("tool lessons: the trace couldn't be written")
