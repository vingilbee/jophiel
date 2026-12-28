"""Her picture of what's going on, the service side (PLAN_AWARENESS.md step 3; the contract is app/ai/scene.py).

One picture per user, kept in ``scenes`` and ``scene_lines``. **Nothing of hers reads it yet** (step 4): it runs, and
the System page shows it with why each line changed, so a wrong line can't mislead her while it's being watched.

- **When** (``run_once``, the ``scene`` worker, polling): something new and settled (``due``): what the two of them said,
  a few seconds after her reply; a change on the phone that stood ``PHONE_SETTLES``; a game, a trip or her hands'
  app starting or ending; a line's own time coming. Nothing in a turn waits for it.
- **What it reads** (``_gather``): the picture, her own part, the phone's readings now, the new messages with a few before
  them, and what they asked her to let go. Not read: notifications, and what she said on a wake about someone else's
  message (``_theirs``): other people's words don't steer what she believes is happening.
- **One small model call** answers with edits; ``app/ai/scene.apply`` checks them. An update made while the picture
  changed under it (something let go, a line run out) is dropped and made again. A failed call loses nothing: what was
  new stays new, and is tried again with a growing wait.
- **Her own part** (``her_part``) is code's, from records in this process (her hands' steps live in the worker's memory),
  so it's kept in the row for whoever reads the picture elsewhere.
- **Where she is** (``surroundings``) comes after it, read live each time and never kept in the row nor shown to the
  updater: it changes by the second, and what comes from the phone's screen goes with her screens' wipe. So far an app
  on their phone (``place_memory``) and what she's thinking over; Minecraft and her desktop are to follow.
- **Running out**: ``lapse`` ends lines past ``scene.ends_at``; ended lines are deleted after ``ENDED_KEPT``.
- **Letting go and forgetting**: ``memory_let_go`` finds lines like any memory and deletes them; ``people.forget`` deletes
  those naming the person; ``memory_reset`` (scope ``working``) clears the picture.

Traced to ``var/scene.jsonl``: when, what caused it, counts, tokens and seconds; never a line's or a message's words.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.ai import scene as S
from app.core.config import get_settings
from app.db.models import (
    DESKTOP_TERMINAL_STATES, ChatJob, ChatMessage, Conversation, CoordinatorWork, DesktopSession, MemoryLetGoRequest,
    MindEvaluation, Scene, SceneLine, User,
)
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

TRACE_PATH = "var/scene.jsonl"
TALK_SETTLES = 4.0  # after her reply; without one yet, REPLY_WAITS after their message
REPLY_WAITS = 12.0
TALK_WAITS_MOST = 30.0  # a talk that doesn't pause is read this often
PHONE_SETTLES = 30.0  # a change on the phone that didn't stand this long didn't happen for the picture
PHONE_WAITS_MOST = 180.0  # ...unless it keeps changing: then what it says by now
MESSAGES_READ = 40
BEFORE_READ = 10
FIRST_LOOK = timedelta(hours=6)  # how far back the first picture of someone reads
ACTIVE_WITHIN = timedelta(days=1)
MESSAGE_CHARS = 700
LET_GO_WITHIN = timedelta(days=2)
ENDED_KEPT = timedelta(days=7)
CHANGES_KEPT = 30  # per line
RETRY_BASE, RETRY_MOST = 30.0, 900.0
HANDS_ON = 60.0  # her hands are where they acted last for this long

# What on the phone is news here (services/mind_phone.snapshot's names): what says something of what they're doing.
PHONE_NEWS = ("motion", "place", "navigating", "media", "headphones")


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _naive(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)  # chat times are kept without a zone, in UTC


# --------------------------------------------------------------------------- #
# What isn't in the chat: the phone, and herself
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Senses:
    """The moment outside the chat. ``phone``: what counts as news there (None: nothing known); ``changes(before)``:
    what changed since, as (when, field, words); ``doing``: what she herself is doing."""

    readings: tuple[str, ...] = ()
    phone: dict | None = None
    changes: Callable[[dict], list[tuple[datetime, str, str]]] = lambda before: []
    her: tuple[str, ...] = ()
    doing: dict = field(default_factory=dict)
    zone: str | None = None


def her_part(db: Session, user_id: uuid.UUID, state, now: datetime, zone, name: str | None
             ) -> tuple[tuple[str, ...], dict]:
    """Her own part of the picture, from records, and the same as facts to compare (what starting or ending is
    news)."""
    from app.services import desktop_sessions, guidance, phone_control, presence

    who = name or "them"
    app = state.app if state is not None else None
    if (state is not None and state.voice) or presence.voice_live(user_id, now=now.timestamp()):
        company = f"You're on a voice call with {who}"
    elif app == "open" or presence.present(user_id, now=now.timestamp()):
        company = f"No call is on; the Jophiel app is open in front of {who}"
    else:
        company = f"No call is on, and the Jophiel app isn't in front of {who}"
    lines = [f"{company}. You have no body out in the world and aren't where they are: what their phone says about "
             "moving, places and sound is about them."]
    doing: dict[str, Any] = {}
    for game in db.scalars(select(DesktopSession).where(
            DesktopSession.owner_user_id == user_id, DesktopSession.state.not_in(DESKTOP_TERMINAL_STATES))
            .order_by(DesktopSession.started_at)):
        try:
            title = desktop_sessions.get_profile(game.profile_id).display_name
        except Exception:  # noqa: BLE001 - its id says enough
            title = game.profile_id
        doing["game"] = title
        lines.append(f"You're playing {title} on your computer since {S.clock(_utc(game.started_at), zone, now)}"
                     + ("." if game.state == "running" else f" (now {game.state}).")
                     + " What happens in it happens to you.")
    trip = guidance.active(db, user_id)
    if trip is not None:
        doing["trip"] = True
        lines.append(f"You're guiding {who} on a Maps trip since {S.clock(_utc(trip.started_at), zone, now)}.")
    step = phone_control.last_step(user_id, now=now.timestamp())
    if step is not None:
        at, place = datetime.fromtimestamp(step[0], timezone.utc), step[1]
        where = f", in {place}" if place else ""
        if (now - at).total_seconds() < HANDS_ON:
            doing["hands"] = place or "their phone"
            lines.append(f"Your hands are on their phone{where}.")
        else:
            lines.append(f"Your hands were last on their phone at {S.clock(at, zone, now)}{where}.")
    if not doing:
        lines.append("Nothing else of yours is running: no game, no trip you guide, your hands are off their phone.")
    return tuple(lines), doing


def _phone_here(user_id: uuid.UUID, now: datetime) -> S.Here | None:
    """The app her hands are in now, any app, from what she keeps of it while she uses it."""
    from app.services import place_memory, strategy

    seen = place_memory.latest(user_id, within=HANDS_ON, now=now.timestamp())
    if seen is None:
        return None
    plan = strategy.current(user_id)
    return S.Here(
        place=f"{seen.place} on their phone" + (f", in {seen.world}" if seen.world else ""), doing=seen.doing,
        aim=plan.goal if plan is not None and plan.place.casefold() == seen.place.casefold() else "",
        where=seen.where, near=tuple(entry.text for entry in seen.sitting),
        at=datetime.fromtimestamp(seen.now_at, timezone.utc) if seen.now_at else None)


def surroundings(db: Session, user_id: uuid.UUID, now: datetime, zone) -> list[str]:
    """Where she is now and what she's thinking over, read live."""
    from app.services import coordinator

    here = _phone_here(user_id, now)
    lines = S.here_lines(here, zone=zone, now=now) if here is not None else []
    for work in db.scalars(select(CoordinatorWork).where(
            CoordinatorWork.user_id == user_id, CoordinatorWork.kind == "mind",
            CoordinatorWork.status.in_(coordinator.ACTIVE), CoordinatorWork.deadline_at > now,
            CoordinatorWork.input["autonomous"].astext.is_distinct_from("true"))
            .order_by(CoordinatorWork.created_at.desc()).limit(2)):
        if about := S.cut(work.input.get("think_about") or work.input.get("message"), 160):
            lines.append(f"You're thinking something over in the background: {about}")
    return lines


def _doing_news(before: dict, now: dict) -> list[str]:
    out = []
    for key, began, ended in (("game", "Jophiel started playing {}", "Jophiel stopped playing {}"),
                              ("trip", "Jophiel began guiding their Maps trip", "The trip Jophiel guided ended"),
                              ("hands", "Jophiel is using their phone, in {}", "Jophiel's hands left their phone ({})")):
        was, is_ = before.get(key), now.get(key)
        if was == is_:
            continue
        out.append(began.format(is_) if is_ else ended.format(was))
    return out


def _phone_now(state) -> dict | None:
    from app.services import mind_phone

    if state is None:
        return None
    seen = mind_phone.snapshot(state)
    # As the row gives it back (a tuple is a list there), so the two compare.
    return json.loads(json.dumps({key: seen.get(key) for key in PHONE_NEWS}))


def _phone_changes(state, now: datetime) -> Callable[[dict], list[tuple[datetime, str, str]]]:
    from app.services import mind_phone

    def changes(before: dict) -> list[tuple[datetime, str, str]]:
        current, out = _phone_now(state) or {}, []
        for key in PHONE_NEWS:
            if current.get(key) == before.get(key):
                continue
            since = state.since(mind_phone.FIELD_OF.get(key, key))
            at = datetime.fromtimestamp(since, timezone.utc) if since else now
            out += [(min(at, now), key, words)
                    for words in mind_phone.news({**before, key: current.get(key)}, before, state)]
        return out

    return changes


def senses(db: Session, user_id: uuid.UUID, now: datetime, name: str | None) -> Senses:
    """The moment as it is, read live."""
    from app.services import phone_state

    state = phone_state.read(user_id, now=now.timestamp())
    zone = _zone_name(db, user_id, state.zone if state is not None else None)
    her, doing = her_part(db, user_id, state, now, _zone(zone), name)
    readings = tuple(line.removeprefix("- ") for line in phone_state.lines(state, now.timestamp())
                     if not line.startswith("- The Jophiel app")) if state else ()  # that one is in her own part
    return Senses(readings, _phone_now(state), _phone_changes(state, now) if state else lambda before: [], her, doing,
                  zone)


def _zone_name(db: Session, user_id: uuid.UUID, phone: str | None) -> str | None:
    """Their time zone: the phone's, else the newest turn's that said one."""
    return phone or db.scalar(select(ChatJob.payload["zone"].astext).where(
        ChatJob.user_id == user_id, ChatJob.payload["zone"].astext.is_not(None))
        .order_by(ChatJob.created_at.desc()).limit(1))


def _zone(name: str | None):
    from app.services import awareness

    return awareness._zone(name)


# --------------------------------------------------------------------------- #
# What's new
# --------------------------------------------------------------------------- #


def _theirs(db: Session, turn_ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[bool, str]]:
    """Per turn of hers: whether it was about someone else's message on the phone, and its tools as one line."""
    from app.ai import tool_record

    return {turn: (phone is not None, tool_record.line(actions)) for turn, phone, actions in db.execute(
        select(MindEvaluation.turn_id, MindEvaluation.phone_conversation_id, MindEvaluation.actions)
        .where(MindEvaluation.turn_id.in_(turn_ids)))} if turn_ids else {}


def _refs(db: Session, rows: list[ChatMessage], start: int) -> list[S.Ref]:
    """Messages as the updater reads them, numbered from ``start``."""
    from app.services import memory_text, photos

    turns = [m.turn_id for m in rows if m.turn_id is not None]
    hers = _theirs(db, turns)
    spoken = set(db.scalars(select(ChatJob.turn_id).where(
        ChatJob.turn_id.in_(turns), ChatJob.payload["voice"].astext == "true"))) if turns else set()
    out = []
    for m in rows:
        about_others, tools = hers.get(m.turn_id, (False, "")) if m.role == "assistant" else (False, "")
        text = S.cut(memory_text.heard(m.content, m.heard_chars, m.role), MESSAGE_CHARS)
        shown = photos.described(m) if m.role == "user" and m.photo_notes else ""
        text = " ".join(filter(None, (text, S.cut(shown, MESSAGE_CHARS))))
        if about_others or not text:
            continue
        kind = "theirs" if m.role == "user" else "looked_up" if tools else "hers"
        if m.role == "user" and m.turn_id in spoken:
            text = f"(spoken) {text}"
        if tools:
            text += f" [her tools: {tools}]"
        out.append(S.Ref(f"m{start + len(out)}", kind, _utc(m.created_at), text, {"message": str(m.id)}))
    return out


def _unread(db: Session, user_id: uuid.UUID, read: dict, now: datetime) -> list[ChatMessage]:
    """Messages after what was read, oldest first (the newest MESSAGES_READ). A conversation never read before is
    read from ``FIRST_LOOK`` ago."""
    talks = db.execute(select(Conversation.id).where(
        Conversation.user_id == user_id, Conversation.updated_at >= _naive(now - ACTIVE_WITHIN))).scalars().all()
    new = [(ChatMessage.conversation_id == c) & (
        ChatMessage.conversation_sequence > int(read[str(c)]) if str(c) in read
        else ChatMessage.created_at >= _naive(now - FIRST_LOOK)) for c in talks]
    if not new:
        return []
    rows = db.scalars(select(ChatMessage).where(or_(*new), ChatMessage.created_at <= _naive(now))
                      .order_by(ChatMessage.created_at.desc(), ChatMessage.conversation_sequence.desc())
                      .limit(MESSAGES_READ))
    return list(rows)[::-1]


def _before(db: Session, rows: list[ChatMessage], user_id: uuid.UUID, now: datetime) -> list[ChatMessage]:
    """The few said just before the new ones, in the conversation the newest of them is in."""
    query = select(ChatMessage).join(Conversation, Conversation.id == ChatMessage.conversation_id).where(
        Conversation.user_id == user_id, ChatMessage.created_at >= _naive(now - FIRST_LOOK),
        ChatMessage.created_at <= _naive(now))
    if rows:
        first = min((m for m in rows if m.conversation_id == rows[-1].conversation_id),
                    key=lambda m: m.conversation_sequence)
        query = query.where(ChatMessage.conversation_id == first.conversation_id,
                            ChatMessage.conversation_sequence < first.conversation_sequence)
    return list(db.scalars(query.order_by(ChatMessage.created_at.desc(), ChatMessage.conversation_sequence.desc())
                           .limit(BEFORE_READ)))[::-1]


def talk_due(rows: list[ChatMessage], now: datetime) -> bool:
    if not rows:
        return False
    quiet = (now - _utc(rows[-1].created_at)).total_seconds()
    waited = (now - _utc(rows[0].created_at)).total_seconds()
    return quiet >= (TALK_SETTLES if rows[-1].role == "assistant" else REPLY_WAITS) or waited >= TALK_WAITS_MOST


@dataclass
class _Standing:
    """How long a change outside the chat has stood (this process's memory: after a restart it stands anew)."""

    what: str
    since: float
    first: float


_standing: dict[uuid.UUID, _Standing] = {}
_failed: dict[uuid.UUID, tuple[int, float]] = {}


def senses_due(user_id: uuid.UUID, scene: Scene, felt: Senses, now: datetime) -> bool:
    if (scene.phone is None or felt.phone is None or felt.phone == scene.phone) and felt.doing == scene.doing:
        _standing.pop(user_id, None)
        return False
    what, at = json.dumps([felt.phone, felt.doing], sort_keys=True), now.timestamp()
    held = _standing.get(user_id)
    if held is None:
        held = _standing[user_id] = _Standing(what, at, at)
    elif held.what != what:
        held.what, held.since = what, at
    return at - held.since >= PHONE_SETTLES or at - held.first >= PHONE_WAITS_MOST


# --------------------------------------------------------------------------- #
# The lines
# --------------------------------------------------------------------------- #


def _open(db: Session, user_id: uuid.UUID) -> list[SceneLine]:
    return list(db.scalars(select(SceneLine).where(SceneLine.user_id == user_id, SceneLine.ended_at.is_(None))
                           .order_by(SceneLine.number)))


def _line(row: SceneLine) -> S.Line:
    return S.Line(id=f"s{row.number}", part=row.part, text=row.text, how=row.how, since=_utc(row.since),
                  seen_at=_utc(row.seen_at), until=_utc(row.until) if row.until else None, doubt=row.doubt,
                  doubted_at=_utc(row.doubted_at) if row.doubted_at else None)


def _record(row: SceneLine, op: str, why: str, at: datetime, **more: Any) -> None:
    entry = {"op": op, "why": why, "at": at.isoformat(), **{k: v for k, v in more.items() if v}}
    row.changes = [*(row.changes or []), entry][-CHANGES_KEPT:]  # a new list: the JSONB change is seen


def _end(row: SceneLine, op: str, why: str, at: datetime, **more: Any) -> None:
    row.ended_at, row.ended_why = at, why
    _record(row, op, why, at, **more)


def lapse(db: Session, scene: Scene, now: datetime) -> int:
    """End the lines that ran out. Returns how many."""
    gone = 0
    for row in _open(db, scene.user_id):
        line = _line(row)
        ends = S.ends_at(line)
        if ends > now:
            continue
        if line.until is not None and ends == line.until:
            _end(row, "time came", "its time came", now)
        else:
            _end(row, "faded", "in doubt, and nothing more came of it" if line.doubted_at is not None
                 else f"nothing showed it again since {line.seen_at.astimezone(_zone(scene.zone)):%H:%M}", now)
        gone += 1
    if gone:
        scene.revision += 1
    return gone


def _times_come(db: Session, scene: Scene) -> list[SceneLine]:
    """Lines whose own time came since the last update: what happens at that time is worth a look."""
    if scene.updated_at is None:
        return []
    return [row for row in db.scalars(select(SceneLine).where(
        SceneLine.user_id == scene.user_id, SceneLine.ended_at > scene.updated_at).order_by(SceneLine.ended_at))
        if row.changes and row.changes[-1]["op"] == "time came"]


# --------------------------------------------------------------------------- #
# One update
# --------------------------------------------------------------------------- #


@dataclass
class _Work:
    user_id: uuid.UUID
    revision: int
    lines: list[S.Line]
    next_number: int
    name: str | None
    zone: str | None
    text: str
    refs: dict[str, S.Ref]
    read: dict
    phone: dict | None
    doing: dict
    cause: list[str]


def _let_go(db: Session, user_id: uuid.UUID, now: datetime) -> list[str]:
    return list(db.scalars(select(MemoryLetGoRequest.about).where(
        MemoryLetGoRequest.user_id == user_id, MemoryLetGoRequest.created_at >= now - LET_GO_WITHIN,
        MemoryLetGoRequest.created_at <= now).order_by(MemoryLetGoRequest.created_at.desc()).limit(10)))


def _look(db: Session, user_id: uuid.UUID, now: datetime,
          sense: Callable[[Session, uuid.UUID, datetime, str | None], Senses]) -> _Work | None:
    """What an update would read now, or None when nothing is due. Keeps her own part and ends what ran out."""
    if db.get(User, user_id) is None:
        return None
    name = _name(db, user_id)
    scene = db.get(Scene, user_id, with_for_update=True)
    felt = sense(db, user_id, now, name)
    if scene is None:
        scene = Scene(user_id=user_id, read={}, phone=felt.phone, doing=felt.doing, her=[], next_number=1, revision=0)
        db.add(scene)
    if scene.phone is None and felt.phone is not None:
        scene.phone = felt.phone  # the first the phone says is where it stands, not a change
    if list(felt.her) != scene.her:
        scene.her = list(felt.her)
    if felt.zone and felt.zone != scene.zone:
        scene.zone = felt.zone
    lapse(db, scene, now)
    db.flush()
    rows, came = _unread(db, user_id, scene.read, now), _times_come(db, scene)
    talk, moved = talk_due(rows, now), senses_due(user_id, scene, felt, now)
    if not (talk or moved or came):
        return None
    # One is due: everything new comes along, so it isn't read alone a moment later.
    before = _refs(db, _before(db, rows, user_id, now), 1)
    said = _refs(db, rows, len(before) + 1)
    new = list(said)
    if scene.phone is not None and felt.phone is not None:
        new += [S.Ref(f"p{n}", "phone", at, f"the phone: {words}", {"phone": key})
                for n, (at, key, words) in enumerate(felt.changes(scene.phone), 1)]
    new += [S.Ref(f"h{n}", "her", now, words, {"her": True})
            for n, words in enumerate(_doing_news(scene.doing, felt.doing), 1)]
    new += [S.Ref(f"t{n}", "time", _utc(row.until or row.ended_at), f"the time came of: {row.text}",
                  {"line": row.number}) for n, row in enumerate(came, 1)]
    new.sort(key=lambda ref: ref.at)
    read = dict(scene.read)
    for m in rows:
        read[str(m.conversation_id)] = max(int(read.get(str(m.conversation_id), 0)), m.conversation_sequence)
    readings = [S.Ref(f"r{n}", "phone", now, words, {"phone": "reading"}) for n, words in enumerate(felt.readings, 1)]
    lines = [_line(row) for row in _open(db, user_id)]
    zone = _zone(scene.zone)
    return _Work(
        user_id=user_id, revision=scene.revision, lines=lines, next_number=scene.next_number, name=name,
        zone=scene.zone, refs={r.id: r for r in (*before, *new, *readings)}, read=read, phone=felt.phone,
        doing=felt.doing, cause=[c for c, on in (("talk", talk), ("senses", moved), ("time", bool(came))) if on],
        text=S.update_text(lines, her=list(felt.her), readings=readings, before=before, new=new,
                           let_go=_let_go(db, user_id, now), name=name, zone=zone, now=now) if new else "")


def _model(name: str | None, text: str) -> tuple[S.Update, dict]:
    """The updater's answer and its tokens."""
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.ai.agent import get_chat_model, invoke_private

    settings = get_settings()
    model = get_chat_model(settings.scene_model, settings.scene_reasoning_effort)
    answer = invoke_private(model.with_structured_output(S.Update, include_raw=True),
                            [SystemMessage(S.system_prompt(name)), HumanMessage(text)])
    if answer["parsed"] is None:
        raise ValueError("no answer")
    usage = getattr(answer["raw"], "usage_metadata", None) or {}
    return answer["parsed"], {"input": usage.get("input_tokens"), "output": usage.get("output_tokens")}


def _save(db: Session, work: _Work, update: S.Update | None, now: datetime) -> S.Applied | None:
    """The checked edits, in one transaction with what was read. None: the picture changed meanwhile."""
    scene = db.get(Scene, work.user_id, with_for_update=True, populate_existing=True)
    if scene is None or scene.revision != work.revision:
        return None
    applied = S.apply(work.lines, update or S.Update(edits=[]), work.refs, now=now, zone=_zone(work.zone),
                      next_number=scene.next_number)
    rows = {f"s{row.number}": row for row in _open(db, work.user_id)}
    for change in applied.changes:
        line, row = change.line, rows.get(change.line.id)
        if change.op == "add":
            row = rows[line.id] = SceneLine(user_id=work.user_id, number=int(line.id[1:]), part=line.part, changes=[])
            db.add(row)
        if change.op == "end":
            _end(row, "end", change.why, now, sources=list(change.sources))
            continue
        row.text, row.how, row.since, row.seen_at = line.text, line.how, line.since, line.seen_at
        row.until, row.doubt, row.doubted_at = line.until, line.doubt, line.doubted_at
        _record(row, change.op, change.why, now, was=change.was, how=line.how, sources=list(change.sources))
    scene.read, scene.phone, scene.doing = work.read, work.phone or scene.phone, work.doing
    scene.next_number, scene.updated_at = applied.next_number, now
    scene.revision += 1
    return applied


def update(user_id: uuid.UUID, *, now: datetime | None = None, model=_model, sense=senses) -> bool:
    """Bring one user's picture up to date when something new has settled. True when it did."""
    at = now or datetime.now(timezone.utc)
    tries, again = _failed.get(user_id, (0, 0.0))
    with SessionLocal() as db:
        work = _look(db, user_id, at, sense) if at.timestamp() >= again else None
        db.commit()
    if work is None:
        return False
    began = time.monotonic()
    trace: dict[str, Any] = {"at": at.isoformat(), "user_id": str(user_id), "cause": work.cause,
                             "new": sum(r[0] in "mpht" for r in work.refs), "lines": len(work.lines)}
    try:
        answer, usage = model(work.name, work.text) if work.text else (None, {})
        with SessionLocal() as db:
            applied = _save(db, work, answer, now or datetime.now(timezone.utc))
            db.commit()
    except Exception as exc:  # noqa: BLE001 - what was new stays new; the picture stays as it was
        wait = min(RETRY_MOST, RETRY_BASE * 2 ** tries)
        _failed[user_id] = (tries + 1, at.timestamp() + wait)
        log.warning("scene: an update failed (%s); again in %.0f s", type(exc).__name__, wait)
        _trace({**trace, "outcome": f"failed: {type(exc).__name__}"})
        return False
    _failed.pop(user_id, None)
    if applied is None:
        _trace({**trace, "outcome": "dropped: the picture changed meanwhile"})
        return True
    _standing.pop(user_id, None)
    ops: dict[str, int] = {}
    for change in applied.changes:
        ops[change.op] = ops.get(change.op, 0) + 1
    _trace({**trace, "outcome": "updated", "ops": ops, "refused": applied.refused, **usage,
            "ms": int((time.monotonic() - began) * 1000)})
    return True


def _trace(record: dict) -> None:
    try:
        os.makedirs(os.path.dirname(TRACE_PATH), exist_ok=True)
        with open(TRACE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        log.warning("scene: trace not written")


def users(db: Session, now: datetime) -> list[uuid.UUID]:
    """Whoever wrote with her in the last day, whose phone is in touch, or whose picture still has lines."""
    from app.services import phone_state

    talked = db.scalars(select(Conversation.user_id).where(
        Conversation.updated_at >= _naive(now - ACTIVE_WITHIN)).distinct())
    kept = db.scalars(select(SceneLine.user_id).where(SceneLine.ended_at.is_(None)).distinct())
    return list(dict.fromkeys([*talked, *kept, *phone_state.users(now=now.timestamp())]))


_pruned = 0.0


def run_once() -> bool:
    """The ``scene`` worker: everyone's picture, one after the other."""
    global _pruned
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        if time.monotonic() - _pruned >= 3600 or not _pruned:
            _pruned = time.monotonic()
            db.execute(delete(SceneLine).where(SceneLine.ended_at < now - ENDED_KEPT))
        found = users(db, now)
        db.commit()
    worked = False
    for user_id in found:
        worked = update(user_id) or worked
    return worked


# --------------------------------------------------------------------------- #
# Reading, letting go, forgetting
# --------------------------------------------------------------------------- #


def read(db: Session, user_id: uuid.UUID, now: datetime) -> str | None:
    """The picture as she'd read it (step 4 puts it in front of her; until then the replay and tests read it)."""
    scene = db.get(Scene, user_id)
    if scene is None:
        return None
    zone = _zone(scene.zone)
    return S.for_her([_line(row) for row in _open(db, user_id)], [*scene.her, *surroundings(db, user_id, now, zone)],
                     name=_name(db, user_id), zone=zone, now=now)


def _name(db: Session, user_id: uuid.UUID) -> str | None:
    user = db.get(User, user_id)
    return ((user.name if user is not None else None) or "").strip() or None


def view(db: Session, user_id: uuid.UUID, *, ended: int = 20) -> dict[str, Any] | None:
    """The picture for the System page: her part, the lines with their record, and the ones that ended lately."""
    scene = db.get(Scene, user_id)
    if scene is None:
        return None

    def out(row: SceneLine) -> dict[str, Any]:
        return {"id": str(row.id), "part": row.part, "text": row.text, "how": row.how, "since": row.since.isoformat(),
                "seen_at": row.seen_at.isoformat(), "until": row.until.isoformat() if row.until else None,
                "doubt": row.doubt, "ended_at": row.ended_at.isoformat() if row.ended_at else None,
                "ended_why": row.ended_why,
                "changes": [{"op": c["op"], "why": c["why"], "at": c["at"], "was": c.get("was"), "how": c.get("how")}
                            for c in reversed(row.changes or [])]}

    gone = db.scalars(select(SceneLine).where(SceneLine.user_id == user_id, SceneLine.ended_at.is_not(None))
                      .order_by(SceneLine.ended_at.desc(), SceneLine.number.desc()).limit(ended))
    order = {part: n for n, part in enumerate(S.PARTS)}
    return {"updated_at": scene.updated_at.isoformat() if scene.updated_at else None, "name": _name(db, user_id),
            "her": [*scene.her, *surroundings(db, user_id, datetime.now(timezone.utc), _zone(scene.zone))],
            "lines": [out(row) for row in sorted(_open(db, user_id), key=lambda r: (order[r.part], r.number))],
            "ended": [out(row) for row in gone]}


def remove(db: Session, row: SceneLine) -> None:
    """Take a line out whole (let go, or about someone forgotten), in the caller's transaction. An update under way is
    dropped with it: it may rest on the same thing."""
    scene = db.get(Scene, row.user_id, with_for_update=True)
    if scene is not None:
        scene.revision += 1
    db.delete(row)


def forget_named(db: Session, user_id: uuid.UUID, names: set[str]) -> int:
    """Delete every line, open or ended, that names someone being forgotten, in its words or its record."""
    names = {n.casefold() for n in names if n and n.strip()}
    if not names:
        return 0
    found = 0
    for row in db.scalars(select(SceneLine).where(SceneLine.user_id == user_id)):
        kept = json.dumps([row.text, row.doubt, row.ended_why, row.changes], ensure_ascii=False).casefold()
        if any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", kept) for name in names):
            remove(db, row)
            found += 1
    return found


__all__ = ["Senses", "senses", "update", "run_once", "read", "view", "remove", "forget_named", "lapse"]
