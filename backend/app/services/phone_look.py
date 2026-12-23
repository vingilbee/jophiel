"""Her come-backs to their phone (2026-12-21, PLAN_RELIABLE_HANDS.md steps 2 and 4).

She comes back only through her own ``come_back_to``, with her own note of what's left (``about``). Code never
schedules a look (code's 10 s look after every acting turn, 2026-11-25, is gone: it quoted their request and she
did it again). If nothing's left, nothing wakes her.

- **Her own looks** (2026-11-29): ``come_back_to(on="phone")`` on a turn that has their screen for their message is
  a look (``own_look``): the same message, its window (``WINDOW_SECONDS``), checked when she sets it and again when
  it comes due (``screen_for``). Past the window or after a newer message of theirs it still wakes her, as a plain
  come-back.
- **Her hands on a come-back** (``hands``): a come-back of hers about the owner's own request (a wake she chose,
  asked by them or tied to one of her promises, or what a promise of hers waited for happening) has the same phone
  tools as a reply turn: the screen, quick presses, media keys, ``phone_action``. Never on a wake someone else's
  words caused (``third_party``) or a follow-up with someone on the phone, and nothing at all while the Jophiel app is
  in front (app/ai/tools/phone.py, phone_control.py).
- **What it shows** (``render``): her note first, their message only as where it started, and what she already did
  on the turn that set it (its tool calls, app/ai/tool_record.py).
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.db.models import ChatMessage, CoordinatorWork, MindEvaluation
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

WINDOW_SECONDS = 600.0  # from the user's message: how long her looks keep it as what they asked
ASKED_CHARS = 400


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _asked(db, message_id: uuid.UUID) -> ChatMessage | None:
    message = db.get(ChatMessage, message_id)
    return message if message is not None and message.role == "user" else None


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def _still_theirs(db, conversation_id: uuid.UUID, message: ChatMessage, now: datetime, *, ahead: float = 0.0) -> bool:
    """The window from their message is still open ``ahead`` seconds from now, and they haven't written since."""
    if message.conversation_id != conversation_id:
        return False
    if (now + timedelta(seconds=ahead) - _aware(message.created_at)).total_seconds() > WINDOW_SECONDS:
        return False
    if message.conversation_sequence is None:
        return False
    newer = db.scalar(select(ChatMessage.id).where(
        ChatMessage.conversation_id == conversation_id, ChatMessage.role == "user",
        ChatMessage.conversation_sequence > message.conversation_sequence).limit(1))
    return newer is None


def is_own(inp: dict | None) -> bool:
    """A look of hers (come_back_to on the phone, on a turn that had their screen)."""
    return bool(((inp or {}).get("look") or {}).get("own"))


is_look = is_own


def own_look(db, work: CoordinatorWork, *, asked: uuid.UUID, turn: str | None,
             now: datetime | None = None) -> bool:
    """She chose to come back to their phone on a turn that has their screen for ``asked``: the wake carries that
    message as a look of her own, if its window is still open when it comes due and they haven't written since.
    True when it does (the caller tells her either way)."""
    now = now or _now()
    message = _asked(db, asked)
    due = (work.input or {}).get("due_at")
    try:
        ahead = max(0.0, (datetime.fromisoformat(due) - now).total_seconds()) if due else 0.0
    except (TypeError, ValueError):
        ahead = 0.0
    if message is None or (work.input or {}).get("third_party") or (work.input or {}).get("phone_follow_up") \
            or not _still_theirs(db, work.conversation_id, message, now, ahead=ahead):
        if is_own(work.input):  # moved past the window: it comes back as a plain come-back
            work.input = {k: v for k, v in (work.input or {}).items() if k != "look"}
        return False
    work.input = {**(work.input or {}), "look": {
        "asked": str(asked), "turn": turn, "own": True, "ended_at": now.isoformat(),
        "text": " ".join((message.content or "").split())[:ASKED_CHARS]}}
    return True


def asked_of(inp: dict | None) -> uuid.UUID | None:
    """The user's message a look of hers follows (None: not a look)."""
    if not is_own(inp):
        return None
    try:
        return uuid.UUID(str(((inp or {}).get("look") or {}).get("asked")))
    except (TypeError, ValueError):
        return None


def valid(db, work: CoordinatorWork, *, now: datetime | None = None) -> bool:
    """Still a look about the user's own message, in its window, with nothing newer from them, and nothing of
    someone else's in it."""
    inp = dict(work.input or {})
    asked = asked_of(inp)
    if asked is None or inp.get("third_party") or inp.get("phone_follow_up"):
        return False
    message = _asked(db, asked)
    return message is not None and _still_theirs(db, work.conversation_id, message, now or _now())


def screen_for(info: dict | None) -> uuid.UUID | None:
    """The user's message a look of hers still follows as it comes due (its window open, nothing newer from them).
    None: not a look, or no longer one."""
    inp = (info or {}).get("input")
    asked = asked_of(inp)
    if asked is None:
        return None
    try:
        with SessionLocal() as db:
            work = db.get(CoordinatorWork, uuid.UUID(str((info or {}).get("work_id"))))
            return asked if work is not None and valid(db, work) else None
    except (TypeError, ValueError):
        return None


def hands(info: dict | None) -> bool:
    """Whether this wake is a come-back of hers about the owner's own request, with the reply turn's phone tools:
    a wake she chose that they asked for, that's tied to a promise of hers, or that is a look; or what a promise of
    hers waited for happening. Never someone else's (``third_party``, a follow-up with someone on the phone)."""
    info = info or {}
    inp = info.get("input") or {}
    if inp.get("third_party") or inp.get("phone_follow_up"):
        return False
    if info.get("kind") == "wake":
        return inp.get("asked_by") == "user" or bool(inp.get("item")) or is_own(inp)
    return bool(inp.get("autonomous") and inp.get("wake") == "condition")


def asked_for(info: dict | None) -> uuid.UUID | None:
    """The user's message a come-back with her hands answers, as far as it's known: a look's, else the message that
    started it (None when it wasn't one)."""
    if (look := screen_for(info)) is not None:
        return look
    raw = ((info or {}).get("input") or {}).get("origin_message")
    try:
        return uuid.UUID(str(raw)) if raw else None
    except ValueError:
        return None


def come_back_set(user_id: uuid.UUID, turn: str) -> bool:
    """Whether the turn ``turn`` scheduled a come-back of hers that's still to come."""
    from app.services import coordinator

    with SessionLocal() as db:
        return db.scalar(select(CoordinatorWork.id).where(
            CoordinatorWork.user_id == user_id, CoordinatorWork.kind == "wake",
            CoordinatorWork.status.in_(coordinator.ACTIVE),
            CoordinatorWork.input["scheduled_by"].astext == f"turn:{turn}").limit(1)) is not None


def left_line(user_id: uuid.UUID, zone: str | None = None) -> str | None:
    """The safety net, a fact only: a turn whose hands acted ended with nothing scheduled to bring her back."""
    from app.ai.mind import when as W
    from app.services import phone_control

    left = phone_control.left_at(user_id)
    if left is None or come_back_set(user_id, left[2]):
        return None
    at = W.describe(datetime.fromtimestamp(left[0], timezone.utc), zone)
    return (f"You left their phone at {at}" + (f" in {left[1]}" if left[1] else "")
            + "; nothing is scheduled to bring you back to it.")


def _did(turn: str | None) -> str | None:
    """What her tools did on the turn that set it (its evaluation's record)."""
    from app.ai import tool_record

    try:
        turn_id = uuid.UUID(str(turn))
    except (TypeError, ValueError):
        return None
    try:
        with SessionLocal() as db:
            actions = db.scalar(select(MindEvaluation.actions).where(MindEvaluation.turn_id == turn_id))
    except Exception:  # noqa: BLE001 - the wake reads without it
        log.exception("phone_look: reading what she did")
        return None
    return tool_record.line(actions) or None


def render(info: dict) -> str:
    """A look of hers as she reads it: her note first, where it started, what she already did. The screen isn't
    here: she reads it herself."""
    inp = info.get("input") or {}
    look = inp.get("look") or {}
    head = f"[wake:{str(info.get('work_id') or '')[:8]}]"
    try:
        ago = max(0, int((_now() - datetime.fromisoformat(look["ended_at"])).total_seconds()))
        when = f"{ago} s ago"
    except (KeyError, TypeError, ValueError):
        when = "a moment ago"
    lines = [f"{head} came due: you chose to come back to their phone (set {when}).",
             f"What's left, as you wrote it: {inp.get('about')}",
             f"Where it started, their message: \"{look.get('text') or '(not kept)'}\""]
    if did := _did(look.get("turn")):
        lines.append(f"What you already did on the turn that set it: {did}")
    if screen_for(info) is None:
        lines.append("They wrote since, or it's past "
                     f"{int(WINDOW_SECONDS // 60)} min from their message: their latest word stands over it.")
    lines.append("Your last message above is the last they heard from you. They're looking at the same screen: what "
                 "happens on it, they see as it happens. Their touch or their next words take the phone back at once.")
    return "\n".join(lines)
