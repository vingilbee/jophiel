"""She looks at the phone again after a turn of hers that used its screen (phase 9 follow-up, 2026-11-25).

A reply turn that acted on the user's phone screen ends when she answers, but what's on the screen keeps going (a
battle, a timer, a page loading). Her background mind can't see the screen, so it can't tell that something is
still under way. Instead, the end of such a turn schedules one wake of her mind ``LOOK_SECONDS`` later (a durable
``coordinator_work`` wake, origin ``phone_look:<turn>``), and that wake has her hands on the screen: she reads it
herself and decides to carry on, say something, or stay silent. Code decides when she looks, never whether anything
is left: that's hers.

The exception to "reply turns only" (frontend-phone/PLAN_PHASE_9.md rule 7, the owner's decision 2026-11-25) is
kept narrow:

- Only after a turn whose hands acted (not one that only read), that wasn't taken over (their touch, Stop, or their
  next words), in the conversation that turn was in.
- Only about what the user's own message asked (``asked``): the window is ``WINDOW_SECONDS`` from that message, and
  any newer message of theirs in the conversation drops the look (it no longer answers anything: their new turn
  holds the phone). A look that acted schedules the next one, the same message and the same window, so a battle can
  be followed through; a look that didn't act ends the chain.
- Never on a wake someone else's words caused (``third_party``): those never reach a reply turn's phone either.
- The phone's own refusals still stand (locked, screen off, her own app), and the newest turn wins on both sides,
  so the user's words or touch stop her at once.

Her own looks (2026-11-29, the owner's decision): code's look comes 10 s after a turn whose hands acted, and none
after one that only read (a battle with nothing left to deploy). When she chooses the time herself with
``come_back_to(on="phone")`` on a turn that has their screen for their message, that wake is a look too (``own``):
the same message, the same window, the same checks, made when she sets it and again when it comes due. Past the
window or after a newer message of theirs it still wakes her, without the screen (``screen_for``). Code's next look
never replaces hers.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.db.models import ChatMessage, CoordinatorWork
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

ORIGIN = "phone_look"
LOOK_SECONDS = 10.0  # after the turn ends: long enough to read her answer, short enough to catch a battle
WINDOW_SECONDS = 600.0  # from the user's message: how long her looks can follow what it asked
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


def is_look(inp: dict | None) -> bool:
    return str((inp or {}).get("origin") or "").startswith(f"{ORIGIN}:") or is_own(inp)


def is_own(inp: dict | None) -> bool:
    """A look whose time she chose (come_back_to on the phone), not code's."""
    return bool(((inp or {}).get("look") or {}).get("own"))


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
        if is_own(work.input):  # moved past the window: it comes back without the screen
            work.input = {k: v for k, v in (work.input or {}).items() if k != "look"}
        return False
    work.input = {**(work.input or {}), "look": {
        "asked": str(asked), "turn": turn, "own": True, "ended_at": now.isoformat(),
        "text": " ".join((message.content or "").split())[:ASKED_CHARS]}}
    return True


def screen_for(info: dict | None) -> uuid.UUID | None:
    """The user's message a wake may use their screen for: code's look (checked at dispatch) or hers, checked here
    as it comes due. None: no screen."""
    inp = (info or {}).get("input")
    asked = asked_of(inp)
    if asked is None or not is_own(inp):
        return asked
    try:
        with SessionLocal() as db:
            work = db.get(CoordinatorWork, uuid.UUID(str((info or {}).get("work_id"))))
            return asked if work is not None and valid(db, work) else None
    except (TypeError, ValueError):
        return None


def schedule(*, user_id: uuid.UUID, conversation_id: uuid.UUID, turn: str, asked: uuid.UUID,
             zone: str | None = None, now: datetime | None = None) -> uuid.UUID | None:
    """A turn whose hands acted on the phone just ended: wake her to look again in ``LOOK_SECONDS``, if their
    message's window is still open then and they haven't written since. One look at a time per user: a pending one
    is replaced. Returns the wake's id, or None when no look is due."""
    from app.services import coordinator

    now = now or _now()
    with SessionLocal() as db:
        message = _asked(db, asked)
        if message is None or not _still_theirs(db, conversation_id, message, now, ahead=LOOK_SECONDS):
            return None
        db.execute(update(CoordinatorWork).where(
            CoordinatorWork.user_id == user_id, CoordinatorWork.kind == "wake",
            CoordinatorWork.status.in_(coordinator.ACTIVE),
            CoordinatorWork.input["origin"].astext.startswith(f"{ORIGIN}:"),
        ).values(status="cancelled", error_code="replaced_by_newer_look",
                 cancellation_generation=CoordinatorWork.cancellation_generation + 1))
        work = coordinator.schedule_wake(
            db, user_id=user_id, conversation_id=conversation_id, zone=zone, asked_by="mind",
            about="Look at their phone again, where you left it.",
            due_at=now + timedelta(seconds=LOOK_SECONDS), origin=f"{ORIGIN}:{turn}", origin_message=asked)
        work.input = {**work.input, "look": {"asked": str(asked), "turn": turn, "ended_at": now.isoformat(),
                                             "text": " ".join((message.content or "").split())[:ASKED_CHARS]}}
        db.commit()
        log.info("phone_look: scheduled %s after turn %s", work.id, turn)
        return work.id


def asked_of(inp: dict | None) -> uuid.UUID | None:
    """The user's message a look wake follows (None: not a look)."""
    if not is_look(inp):
        return None
    try:
        return uuid.UUID(str(((inp or {}).get("look") or {}).get("asked")))
    except (TypeError, ValueError):
        return None


def valid(db, work: CoordinatorWork, *, now: datetime | None = None) -> bool:
    """Right before she's woken (and when deciding whether the wake gets the screen): still a look about the
    user's own message, in its window, with nothing newer from them, and nothing of someone else's in it."""
    inp = dict(work.input or {})
    asked = asked_of(inp)
    if asked is None or inp.get("third_party") or inp.get("phone_follow_up"):
        return False
    message = _asked(db, asked)
    return message is not None and _still_theirs(db, work.conversation_id, message, now or _now())


def render(info: dict) -> str:
    """The wake as she reads it. The screen isn't here: she reads it herself."""
    inp = info.get("input") or {}
    look = inp.get("look") or {}
    try:
        ago = max(0, int((_now() - datetime.fromisoformat(look["ended_at"])).total_seconds()))
        when = f"{ago} s ago"
    except (KeyError, TypeError, ValueError):
        when = "a moment ago"
    if look.get("own"):
        if screen_for(info) is None:
            head = [f"[wake:{str(info.get('work_id') or '')[:8]}] came due: something you chose to come back to.",
                    f"What you wrote when you set it: {inp.get('about')}",
                    f"What they asked: \"{look.get('text') or '(not kept)'}\"",
                    "Their screen isn't yours in this turn: they wrote since, or it's past "
                    f"{int(WINDOW_SECONDS // 60)} min from what they asked."]
            return "\n".join(head)
        lines = [f"[wake:{str(info.get('work_id') or '')[:8]}] came due: you chose to come back to their phone "
                 f"(set {when}).", f"What you wrote when you set it: {inp.get('about')}"]
    else:
        lines = [f"[wake:{str(info.get('work_id') or '')[:8]}] You were on their phone until {when}; code woke "
                 "you to look again (nobody asked)."]
    lines += [f"It started from their message: \"{look.get('text') or '(not kept)'}\"",
              "Your last message above is the last they heard from you: what's in it, they know. You can use "
              "their screen in this turn for that same thing: read_phone_screen shows it as it is now, and if "
              "you're in the middle of it, you can carry on. They're looking at the same screen: what happens "
              "on it, they see as it happens. Staying silent (stay_silent) loses nothing. Their touch or their "
              "next words take the phone back at once."]
    return "\n".join(lines)
