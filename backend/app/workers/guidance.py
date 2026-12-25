"""The guidance worker (services/guidance.py): follows every trip she's guiding and runs the evaluations of her mind
that only write its lines, beside any reply she's in (the owner's decision, 2026-12-23: only these run alongside;
everything else stays one job at a time per conversation): one for the whole route on a trip that goes by Google's
(again for another one, read when they leave it), else one for each new step Maps stayed on. It also makes the lines'
audio, the nearest first.

``run_once`` never waits for a model: it brings the trips up to the phone's last report, then starts what's due on
the chat worker's turn loop (its connections are warm). A step that passes while its lines are being written stops
that evaluation once the new one's starts: lines she already kept are kept.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import time
import uuid

from sqlalchemy import select

from app.ai import AgentRuntimeContext, prompts, stream_chat
from app.db.models import ChatJob, Conversation, GuidedTrip, User
from app.db.session import SessionLocal
from app.services import chat as chat_service
from app.services import guidance, memory_manager, mind_turn, trip_route
from app.services import tts as tts_service
from app.workers import chat as chat_worker

logger = logging.getLogger(__name__)

WRITE_SECONDS = 60.0  # an evaluation still going after this is stopped: Maps' own line stands in
AUDIO_SECONDS = 30.0
AUDIO_AT_ONCE = 4  # lines whose audio is being made: a whole route's come at once, and the first turn's goes first
ROUTE_WAIT_SECONDS = 2.0  # how long a step's lines wait for its directions: slower ones are there for the next read

_writing: dict[uuid.UUID, concurrent.futures.Future] = {}  # the line-writing under way, per trip
_making: set[concurrent.futures.Future] = set()  # the lines' audio being made
_routes: dict[uuid.UUID, asyncio.Task] = {}  # the directions being read, per trip (touched on the turn loop only)


def run_once() -> bool:
    for trip_id, user_id in guidance.sync_all():
        if trip_route.wanted(user_id):
            _start(read_route(trip_id, wait=0))  # a new destination: not when its step has stayed
    # The writing first: a line's audio, once made, holds the trip's row a moment, and a claim skips a held one.
    for trip_id, route in guidance.claim_routes():
        _write(trip_id, write_lines(trip_id, route=route))
    for trip_id, step in guidance.claim_steps():
        _write(trip_id, write_lines(trip_id, step))
    _making.difference_update([one for one in _making if one.done()])
    if free := AUDIO_AT_ONCE - len(_making):
        for line_id, wordings in guidance.claim_audio(free):
            making = _start(make_audio(line_id, wordings))
            _making.add(making)
            making.add_done_callback(lambda _: guidance.wake())  # the next one's turn
    for trip_id in [t for t, running in _writing.items() if running.done()]:
        _writing.pop(trip_id)
    return False  # everything started runs on its own: wait for the next report or second


def _write(trip_id: uuid.UUID, work) -> None:
    if (before := _writing.pop(trip_id, None)) is not None:
        before.cancel()  # its step has passed, or its route is another one by now
    _writing[trip_id] = _start(work)


def _start(work) -> concurrent.futures.Future:
    future = asyncio.run_coroutine_threadsafe(work, chat_worker._turn_loop())
    future.add_done_callback(_ended)
    return future


def _ended(future: concurrent.futures.Future) -> None:
    if not future.cancelled() and (error := future.exception()) is not None:
        logger.error("guidance: a line or its audio failed", exc_info=error)


# --------------------------------------------------------------------------- #
# Writing a step's lines
# --------------------------------------------------------------------------- #

def _prepare(trip_id: uuid.UUID, step: int | None, route: str | None):
    """What this evaluation reads (blocking), or None when the trip, the step or the route is over already."""
    with SessionLocal() as db:
        trip = db.get(GuidedTrip, trip_id)
        if trip is None or trip.status != "on" or (
                trip.step_seq != step if route is None else trip.route_id != route):
            return None
        conversation = db.get(Conversation, trip.conversation_id)
        user = db.get(User, trip.user_id)
        if conversation is None or user is None:
            return None
        history = chat_service.get_history(db, conversation=conversation, records=True, zone=trip.zone)
        replying = db.scalar(select(ChatJob.turn_id).where(
            ChatJob.conversation_id == trip.conversation_id, ChatJob.status == "processing",
            ChatJob.user_message_id.is_not(None)).order_by(ChatJob.created_at.desc()).limit(1))
        user_id, conversation_id, zone, name = trip.user_id, trip.conversation_id, trip.zone, user.name
        came = trip.step_at.timestamp() if trip.step_at is not None and route is None else None
        # A step Maps flickered back to can be written for again, and so can a route whose run failed.
        run = f"step:{step}:{trip.revision}" if route is None else f"route:{route}:{trip.route_tries}"
        seq = trip.step_seq
    left = trip_route.left_before(user_id, route, lambda at: guidance._clock(at, zone)) if route is not None else None
    ev = mind_turn.prepare_guidance(user_id=user_id, conversation_id=conversation_id, zone=zone, user_name=name,
                                    turn_id=uuid.uuid5(trip_id, run), route=route)
    now = ev.situation()
    if route is not None and ev.trip_route is None:
        raise RuntimeError("the route couldn't be read")  # nothing to write from: tried again soon
    if ev.trip_step is None:  # the trip couldn't be read for "Now": her lines are still for the step she's woken for
        ev.trip_step = seq
    notes, watch = chat_worker._talk_learning(user_id)
    context = AgentRuntimeContext(
        user_id=user_id, user_name=name, personality=chat_worker._personality(), talk_notes=notes, talk_watch=watch,
        working_memory=memory_manager.view_for(user_id, user_name=name), now=now,
        turn_boundary=ev.boundary(), mind=ev, guidance=_why(replying, route, left), zone=zone, turn_id=ev.request_id,
        conversation_id=conversation_id)
    return ev, [*history, {"role": "user", "content": prompts.WAKE_TRIGGER}], context, came


def _why(replying: uuid.UUID | None, route: str | None, left: str | None = None) -> str:
    """Why she's awake, as facts: what this evaluation is, and the reply she's giving beside it. ``left``: how they left
    the way before this one."""
    lines = [((f"They've left the way you were guiding them on: {left}. No line of yours has told them. New directions "
               "from where they were then are here" if left else "The directions for the trip you're guiding are here")
              + " (under Now: every step of the way, the lines waiting "
              "and what was said so far). You're woken for them this once: their phone follows the way by its own GPS "
              "and says what you keep now, step by step, until they arrive. They're on their way already, and lines "
              "reach their phone when the answer you give them in ends: the first steps' own, in a short answer "
              "before the rest, are there sooner. " if route is not None else
              "The trip you're guiding is at a new step (under Now, with its directions, the lines waiting and "
              "what was said so far). ")
             + "This evaluation is only for its lines: it runs beside your replies, so it answers none of their "
             "messages, and only what you keep with say_at reaches them. Anything you write here as a reply is seen "
             "by nobody."]
    if replying is not None:
        so_far = " ".join(chat_worker.said_so_far(replying).split())
        lines.append("Beside this you're answering their latest message right now; that reply so far: "
                     + (f'"{so_far[-600:]}"' if so_far else "(no words yet)."))
    return "\n\n".join(lines)


async def read_route(trip_id: uuid.UUID, wait: float) -> None:
    """The trip's directions brought up to its step (services/trip_route.py), waited for this long at most: it goes
    on in the background, one at a time per trip."""
    running = _routes.get(trip_id)
    if running is None:
        running = _routes[trip_id] = asyncio.create_task(asyncio.to_thread(trip_route.keep, trip_id))
        running.add_done_callback(lambda done: (_routes.pop(trip_id, None), done.cancelled() or done.exception() and
                                                logger.error("guidance: directions failed", exc_info=done.exception())))
    if wait:
        await asyncio.wait({running}, timeout=wait)


async def write_lines(trip_id: uuid.UUID, step: int | None = None, *, route: str | None = None) -> None:
    """One line-writing evaluation: for a Maps ``step``, or for a whole ``route``, which is told how it went (run
    again when it failed)."""
    if route is None:
        await _write_lines(trip_id, step, None)
        return
    ok = False
    try:
        ok = await _write_lines(trip_id, None, route)
    finally:  # one stopped for another route says so for its own, which isn't the trip's any more
        await asyncio.shield(asyncio.to_thread(guidance.route_written, trip_id, route, ok=ok))


async def _write_lines(trip_id: uuid.UUID, step: int | None, route: str | None) -> bool:
    began = time.time()
    if route is None:
        await read_route(trip_id, ROUTE_WAIT_SECONDS)
    routed = time.time()
    prepared = await asyncio.to_thread(_prepare, trip_id, step, route)
    if prepared is None:
        return False
    ev, messages, context, came = prepared
    came = came or began
    marks: dict[str, float] = {}
    spent = {"calls": 0, "input": 0, "cached": 0, "output": 0}

    def mark(stage: str, **dims) -> None:
        if stage == "loop_tool_end" and dims.get("tool") == "say_at":
            marks.setdefault("first_line", time.time())
        elif stage == "loop_model_end":
            spent["calls"] += 1
            for key in ("input", "cached", "output"):
                spent[key] += dims.get(f"{key}_tokens") or 0

    prepared_at = time.time()
    outcome, error = "silent", None
    try:
        async with asyncio.timeout(WRITE_SECONDS if route is None else guidance.ROUTE_WRITE_SECONDS), contextlib.aclosing(
                stream_chat(messages=messages, context=context, on_stage=mark)) as events:
            async for _ in events:
                pass  # her words here go nowhere: what counts is what she kept (say_at)
    except asyncio.CancelledError:
        outcome = "cancelled"  # the step passed
        raise
    except Exception as exc:  # noqa: BLE001 - Maps' own line stands in
        outcome, error = "failed", f"{type(exc).__name__}: {exc}"[:300]
        logger.exception("guidance: writing the lines of %s failed", "a route" if route else f"step {step}")
    finally:
        def record() -> None:
            mind_turn.finish(ev, outcome=outcome, reply="", assistant_message_id=None, error=error)
            guidance.note({
                "op": "written", "trip": str(trip_id), "step": step, "route": route is not None, "outcome": outcome,
                "model": ev.model,
                "kept": sum(1 for a in ev.actions if a.get("tool") == "say_at"
                            and str(a.get("result") or "").startswith("Kept")),
                "started_after_step_ms": round((began - came) * 1000),
                "route_wait_ms": round((routed - began) * 1000),
                "prepare_ms": round((prepared_at - routed) * 1000),
                "first_line_after_step_ms": round((marks["first_line"] - came) * 1000) if marks else None,
                "took_ms": round((time.time() - began) * 1000), **spent})
        await asyncio.shield(asyncio.to_thread(record))
    return outcome == "silent"


# --------------------------------------------------------------------------- #
# Their audio
# --------------------------------------------------------------------------- #

async def make_audio(line_id: uuid.UUID, wordings: dict[str, str]) -> None:
    """Every wording of a line, whole, in her current voice."""
    made = await asyncio.gather(*(_speech(words) for words in wordings.values()))
    await asyncio.to_thread(guidance.keep_audio, line_id, dict(zip(wordings, made)), tts_service.sample_rate())


async def _speech(words: str) -> bytes:
    """Empty when it couldn't be made whole: half an instruction is worse than a notification."""
    report = tts_service.SpeechReport()
    pcm = bytearray()
    try:
        async with asyncio.timeout(AUDIO_SECONDS), contextlib.aclosing(
                tts_service.synthesize(words, report)) as chunks:
            async for chunk in chunks:
                pcm += chunk
    except TimeoutError:
        return b""
    return b"" if report.failed else bytes(pcm)
