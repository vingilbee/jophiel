"""Live guidance: she guides a Maps trip in her own words, each line written before it's due.

She turns it on and off herself (``guide_trip``, app/ai/tools/guidance.py). While it's on, every new Maps step starts one
line-writing evaluation of her mind (workers/guidance.py), beside whatever reply she's in; there she keeps lines with
``say_at``: the words, how far before the step's point, and whether it's a heads-up (waits for a pause) or the turn
itself (cuts in, in its own wording). The backend makes the audio at once in her current voice; the phone fetches it
ahead, follows Maps' distance, plays each line once and says what became of it. What to say and how early is hers: no
navigation rule here or in her prompt.

A trip goes by one of two things (``guided_by``, kept by ``_go_by``):

- **Google's route**, on foot to a place she sent Maps to, on a phone that places itself on it by GPS
  (services/trip_route.py). One evaluation writes the lines for the whole route when it arrives, each for a step by its
  number, and the phone says them by its own measured distance. Maps' words are never said, and nothing Maps shows
  starts anything. While the phone can't place itself (``GuidancePlace`` "maps") the same lines go by the Maps step
  they fit (``_served_now``). ``coming``: that route is being read, so Maps' words wait. When the phone says they've
  left the route, another one is read from where they are and its lines are written the same way: the new way out's is
  what tells them.
- **What Maps shows**, on every other trip: as follows.

Code keeps the facts:

- The step is the phone's own report (``phone_state``, read by the worker every second and on each report), never an
  event that could be missed: a step that changes while she's thinking, or as she turns guidance on, is still seen.
  The same words are the same step unless the phone counted another one (``step_repeat``: it sees the distance).
- Maps flips through several steps as a trip starts. Her writing starts for one that stayed ``HOLD_SECONDS``; a step
  back within ``FLICKER_SECONDS`` is the same step again, with its lines as they were.
- Each step starts with Maps' own instruction as its line (``source`` ``maps``, ``BACKUP_M`` before the point), served
  until hers is ready and always recorded as Maps' words. One line per step and moment is ever served, and none once the
  phone has settled one: a turn is said once.
- Maps' words are often a bare street name. Google's directions for the same trip, with each turn, are read beside
  them (services/trip_route.py).
- A line is said only when the phone says so. One whose step passed is ``passed``, never "said".
- In the chat a trip is one entry where it began, updated there and opening to the lines that reached them
  (``entries``), not a message per line; in her history it's one record where it ended (``records``), and while it's
  on, "Now" has it (``describe``).
- It ends when she stops it, when Maps shows no trip for ``GONE_SECONDS`` (arrived, or closed), when none ever starts,
  or when the phone hasn't been heard from for ``LOST_SECONDS``.

The phone's side: a ``{"type": "guidance"}`` frame (or push) only says something changed; it reads the whole
state (``GET /api/phone/guidance``), fetches audio per line and posts each outcome, so a lost frame loses nothing.

``GUIDANCE_LOG_PATH`` holds numbers only: times, distances and outcomes, never a street or her words.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import redis
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.config import get_settings
from app.db.models import ChatJob, GuidedTrip, GuidedTripLine
from app.db.session import SessionLocal
from app.schemas.chat import ChatMessageOut, TripLineOut, TripOut
from app.services import navigation_wakes, phone_state, presence, trip_route

log = logging.getLogger(__name__)
BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

QUEUE = "macrovision:guidance:wakeups"
BACKUP_M = 15  # where Maps' own instruction is said, on foot (the owner's decision; driving isn't decided yet)
GONE_SECONDS = 60  # Maps' notification can go and come back (a reroute): only this long without one ends the trip
WAITING_SECONDS = 15 * 60  # turned on before any trip shows (transit starts when Start is pressed)
LOST_SECONDS = 45 * 60  # the phone hasn't been heard from: nothing can be said there
HOLD_SECONDS = 2  # Maps has shown a step this long: her line-writing starts for it
FLICKER_SECONDS = 5  # another step for less than this and then the same one: nothing changed (the phone's own limit)
REROUTE_SECONDS = 30  # a step reported this soon after she sent Maps elsewhere is the new trip's
AUDIO_TTL = 3 * 3600
AUDIO_RETRY_SECONDS = 60  # audio claimed this long ago and not made (a worker died) is made again
MAX_DISTANCE_M = 5000
MAX_CHARS = 300

ROUTE_TRIES = 5  # writing a route's lines is started this often at most
ROUTE_WRITE_SECONDS = 180  # a whole route's lines
ROUTE_AGAIN_SECONDS = (3, 10, 30, 60)  # after a run that failed: nothing else says those turns

UNSAID = ("making", "ready", "failed")  # may still be said
SETTLED = ("played", "cut", "dropped", "notified")  # the phone said what became of it
REACHED = ("played", "cut", "notified")  # of those, the ones that reached them
RECORD_LINES = 12  # of hers, in a finished trip's record in her history
VERSIONS = ("plain", "cut_in")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _same(a: str | None, b: str | None) -> bool:
    return " ".join((a or "").split()).casefold() == " ".join((b or "").split()).casefold()


def _ref(line: GuidedTripLine) -> str:
    return f"[line:{str(line.id)[:8]}]"


def active(db, user_id: uuid.UUID, *, lock: bool = False) -> GuidedTrip | None:
    query = select(GuidedTrip).where(GuidedTrip.user_id == user_id, GuidedTrip.status == "on")
    return db.scalar(query.with_for_update() if lock else query)


def _lines(db, trip: GuidedTrip) -> list[GuidedTripLine]:
    return list(db.scalars(select(GuidedTripLine).where(GuidedTripLine.trip_id == trip.id)
                           .order_by(GuidedTripLine.created_at, GuidedTripLine.id)))


# --------------------------------------------------------------------------- #
# The trip, kept in step with what the phone reports
# --------------------------------------------------------------------------- #

def sync(db, trip: GuidedTrip, state: phone_state.PhoneState | None, now: datetime) -> bool:
    """Bring a trip (its row locked) up to what the phone last reported. True when something changed the phone or
    she should know of. The caller commits."""
    if state is None:
        return False  # unknown, never "no trip"
    moved = _sync_step(db, trip, state, now)
    if trip.status != "on":
        return True
    other = _go_by(db, trip, state, now)
    if trip.guided_by != "maps":
        return other  # another Maps step is nothing to the phone then
    return _stand_in(db, trip) or moved or other


def _go_by(db, trip: GuidedTrip, state: phone_state.PhoneState, now: datetime) -> bool:
    """What the trip goes by now, and another route's lines in place of the last one's. True when that changed."""
    try:
        by, route_id = trip_route.way(trip.user_id, state, trip.started_at.timestamp())
    except redis.RedisError:
        return False
    if by == "coming":
        route_id = trip.route_id  # its lines wait: Maps may not have opened, and then it's still this one
    if (by, route_id) == (trip.guided_by, trip.route_id):
        return False
    if route_id != trip.route_id:
        for line in _lines(db, trip):
            if line.route_id is not None and line.status in UNSAID:
                line.status = "passed"
        trip.route_id, trip.route_tries = route_id, 0
        trip.route_write_at = now if route_id is not None else None
    trip.guided_by = by
    trip.revision += 1
    note({"op": "by", "trip": str(trip.id), "by": by, "route": route_id is not None})
    return True


def _stand_in(db, trip: GuidedTrip) -> bool:
    """Maps' own instruction as the line of the step it shows, until there's one of hers."""
    if trip.step_text is None:
        return False
    lines = _lines(db, trip)
    if any(r.source == "maps" and r.step_seq == trip.step_seq for r in lines):
        return False
    here = _route_step_here(trip)
    if any(_is_route(r, trip, here) and r.moment == "now" and r.status in ("ready", *SETTLED) for r in lines):
        return False  # hers for that turn is there, or it's said
    db.add(GuidedTripLine(id=uuid.uuid4(), trip_id=trip.id, step_seq=trip.step_seq, step_text=trip.step_text,
                          source="maps", moment="now", distance_m=BACKUP_M, words=trip.step_text))
    trip.revision += 1
    return True


def _route_step_here(trip: GuidedTrip) -> int | None:
    """The step of the route her lines are for that Maps' present step stands for."""
    if trip.route_id is None or trip.step_text is None:
        return None
    return trip_route.here(trip.user_id, trip.route_id, trip.step_seq, trip.step_text)


def _is_route(line: GuidedTripLine, trip: GuidedTrip, step: int | None) -> bool:
    return step is not None and line.route_id == trip.route_id and line.route_step == step


def _sync_step(db, trip: GuidedTrip, state: phone_state.PhoneState, now: datetime) -> bool:
    """The step Maps shows, and the trip's end."""
    if state.reported_at is not None and now.timestamp() - state.reported_at > LOST_SECONDS:
        end(db, trip, "phone_lost", now)
        return True
    navigation = state.get("navigation")
    shown = navigation_wakes.snapshot(navigation)
    step, repeat = shown["step"], shown.get("repeat", 0)
    if step is None:
        if trip.step_text is None:
            if (now - trip.started_at).total_seconds() > WAITING_SECONDS:
                end(db, trip, "no_trip", now)
                return True
            return False
        if trip.missing_since is None:
            trip.missing_since = now
        elif (now - trip.missing_since).total_seconds() > GONE_SECONDS:
            end(db, trip, "trip_over", now)
            return True
        return False
    trip.missing_since = None
    trip.distance_text = (navigation.get("distance_text") or "")[:40] or None
    trip.eta_text = (navigation.get("eta_text") or "")[:80] or None
    since = state.since("navigation")
    seen = min(datetime.fromtimestamp(since, timezone.utc), now) if since is not None else now
    # She sent Maps elsewhere: what it reports next is the new trip, even when its first step reads the same.
    elsewhere = (trip.rerouted_at is not None
                 and trip.rerouted_at <= seen <= trip.rerouted_at + timedelta(seconds=REROUTE_SECONDS))
    if step == trip.step_text and not elsewhere and repeat <= trip.step_repeat:
        if repeat == trip.step_repeat:
            return False
        trip.step_repeat = repeat  # the phone's reader started over: the same step, by its new count
        trip.revision += 1
        return True
    if elsewhere:
        trip.rerouted_at = trip.before = None
    was = trip.before
    if (was is not None and was["text"] == step and was["repeat"] == repeat
            and (seen - datetime.fromisoformat(was["left_at"])).total_seconds() < FLICKER_SECONDS):
        _step_back(db, trip, was, seen)
        return True
    _new_step(db, trip, step, repeat, seen, new_route=elsewhere)
    return True


def _leave(trip: GuidedTrip, at: datetime) -> None:
    """Maps shows another step than the current one, which it may still go back to."""
    trip.before = {"seq": trip.step_seq, "text": trip.step_text, "repeat": trip.step_repeat,
                   "step_at": trip.step_at.isoformat(), "left_at": at.isoformat()} if trip.step_text else None


def _found_step(trip: GuidedTrip, lines: list[GuidedTripLine]) -> int:
    """Lines written ahead for the step the trip is at now, in Maps' words, become that step's. One already said too:
    the phone sees a step before its report gets here. How many are still to be said."""
    found = [r for r in lines if r.step_seq is None and r.route_id is None and r.status in (*UNSAID, *SETTLED)
             and _same(r.step_text, trip.step_text)]
    for line in found:
        line.step_seq = trip.step_seq
    return sum(r.status in UNSAID for r in found)


def _new_step(db, trip: GuidedTrip, step: str, repeat: int, seen: datetime, *, new_route: bool) -> None:
    lines = _lines(db, trip)
    if not new_route:
        _leave(trip, seen)
    # Past every step there was: after a step back, the highest isn't the current one.
    trip.step_seq = max([trip.step_seq, *(r.step_seq or 0 for r in lines)]) + 1
    trip.step_text, trip.step_repeat = step, repeat
    trip.step_at = at = max(seen, trip.started_at)  # a trip already under way
    trip.write_at = seen + timedelta(seconds=HOLD_SECONDS)
    trip.revision += 1
    for line in lines:
        if line.status in UNSAID and line.route_id is None and (line.step_seq is not None or new_route):
            line.status = "passed"
    ahead = 0 if new_route else _found_step(trip, lines)
    note({"op": "step", "trip": str(trip.id), "step": trip.step_seq, "written_ahead": ahead, "new_route": new_route,
          "repeat": repeat, "seen_after_ms": round((_now() - at).total_seconds() * 1000)})


def _step_back(db, trip: GuidedTrip, was: dict, at: datetime) -> None:
    """Maps flickered: the step it showed a moment ago is the one again, as it was."""
    lines, flicker, shown_at = _lines(db, trip), trip.step_seq, trip.step_at
    _leave(trip, at)
    trip.step_seq, trip.step_text, trip.step_repeat = was["seq"], was["text"], was["repeat"]
    trip.step_at = datetime.fromisoformat(was["step_at"])
    trip.revision += 1
    for line in lines:
        if line.step_seq == flicker and line.status in UNSAID:
            if line.source == "her" and line.created_at < shown_at:
                line.step_seq = None  # written ahead: still right when that step really comes
            else:
                line.status = "passed"  # for the step in front of her then ("Rerouting"), not for a later one
        elif line.step_seq == trip.step_seq and line.status == "passed":
            line.status = "ready" if line.audio else "failed" if line.ready_at is not None else "making"
            line.claimed_at = None  # audio made while it was passed wasn't kept
    _found_step(trip, lines)
    if trip.written_seq >= flicker and not any(r.step_seq == trip.step_seq and r.source == "her" for r in lines):
        # The flicker lasted long enough to be written for, which stopped the writing for this one.
        trip.written_seq = trip.step_seq - 1
        trip.write_at = at + timedelta(seconds=HOLD_SECONDS)
    note({"op": "step_back", "trip": str(trip.id), "step": trip.step_seq, "from": flicker})


def end(db, trip: GuidedTrip, reason: str, now: datetime | None = None) -> None:
    trip.status, trip.end_reason, trip.ended_at = "ended", reason, now or _now()
    trip.revision += 1
    db.execute(update(GuidedTripLine).where(GuidedTripLine.trip_id == trip.id, GuidedTripLine.status.in_(UNSAID))
               .values(status="passed"))
    trip_route.wipe(trip.user_id, trip_over=reason != "stopped")
    note({"op": "end", "trip": str(trip.id), "reason": reason, "steps": trip.step_seq})


def sync_all() -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Every trip she's guiding, against its phone's last report; the phones whose trip changed are told. Returns the
    ones at a step: ``(trip, user)``."""
    changed = []
    with SessionLocal() as db:
        trips = list(db.scalars(select(GuidedTrip).where(GuidedTrip.status == "on")
                                .with_for_update(skip_locked=True)))
        if not trips:
            return []
        now = _now()
        for trip in trips:
            if sync(db, trip, phone_state.read(trip.user_id), now):
                changed.append((trip.user_id, trip.id, trip.revision))
        over = {trip.id for trip in trips if trip.status != "on"}
        under_way = [(trip.id, trip.user_id) for trip in trips if trip.status == "on" and trip.step_text]
        db.commit()
    for told in changed:
        tell_phone(*told)
        if told[1] in over:
            _show(*told[:2])
    return under_way


def claim_steps() -> list[tuple[uuid.UUID, int]]:
    """Trips at a step her line-writing hasn't been started for, each claimed once: ``(trip, step)``, and only once
    it has stayed (``write_at``): Maps flips through several as a trip starts. A run that fails isn't repeated
    (Maps' own line stands in); the next step starts a new one. None on a trip that goes by its route, while that
    route's lines are being written, or for a step whose turn already has one of those."""
    with SessionLocal() as db:
        trips = list(db.scalars(select(GuidedTrip).where(
            GuidedTrip.status == "on", GuidedTrip.guided_by == "maps", GuidedTrip.route_write_at.is_(None),
            GuidedTrip.step_seq > GuidedTrip.written_seq,
            GuidedTrip.write_at.is_(None) | (GuidedTrip.write_at <= _now()))
            .with_for_update(skip_locked=True)))
        out = []
        for trip in trips:
            trip.written_seq = trip.step_seq
            here = _route_step_here(trip)
            if here is None or not any(_is_route(r, trip, here) and r.moment == "now"
                                       and r.status in (*UNSAID, *SETTLED) for r in _lines(db, trip)):
                out.append((trip.id, trip.step_seq))
        db.commit()
        return out


def claim_routes() -> list[tuple[uuid.UUID, str]]:
    """Trips whose route has no lines yet, each claimed for one run: ``(trip, route)``. A run that never answers
    (the worker went down) is started again after its time."""
    now = _now()
    with SessionLocal() as db:
        trips = list(db.scalars(select(GuidedTrip).where(
            GuidedTrip.status == "on", GuidedTrip.guided_by != "coming", GuidedTrip.route_id.is_not(None),
            GuidedTrip.route_write_at <= now).with_for_update(skip_locked=True)))
        out = []
        for trip in trips:
            if trip.route_tries >= ROUTE_TRIES:
                trip.route_write_at = None
                continue
            trip.route_tries += 1
            trip.route_write_at = now + timedelta(seconds=ROUTE_WRITE_SECONDS + 10)
            out.append((trip.id, trip.route_id))
        db.commit()
        return out


def route_written(trip_id: uuid.UUID, route_id: str, *, ok: bool) -> None:
    """A run for a route's lines is over. Again soon when it failed, or left the route without a single line: nothing
    else says those turns."""
    with SessionLocal() as db:
        trip = db.scalar(select(GuidedTrip).where(GuidedTrip.id == trip_id).with_for_update())
        if trip is None or trip.status != "on" or trip.route_id != route_id:
            return
        done = ok and any(r.route_id == route_id for r in _lines(db, trip))
        again = ROUTE_AGAIN_SECONDS[min(trip.route_tries, len(ROUTE_AGAIN_SECONDS)) - 1]
        trip.route_write_at = (None if done or trip.route_tries >= ROUTE_TRIES
                               else _now() + timedelta(seconds=again))
        db.commit()


def placed(user_id: uuid.UUID, *, route: str, step: int, by: str, where: dict | None = None,
           left: str | None = None) -> None:
    """Where on the route the phone is, by its own GPS. The worker looks at once when that changes what it goes by,
    and when they've left it: another one is read then."""
    if trip_route.placed(user_id, route=route, step=step, by=by, where=where, left=left):
        wake()


# --------------------------------------------------------------------------- #
# What she does with it (her tools)
# --------------------------------------------------------------------------- #

def _step_words(trip: GuidedTrip) -> str:
    return f'"{trip.step_text}"' + (f" ({trip.distance_text} at the last report)" if trip.distance_text
                                    else " (Maps gives no distance to it now)")


def start(user_id: uuid.UUID, conversation_id: uuid.UUID, zone: str | None) -> str:
    state = phone_state.read(user_id)
    if state is None or state.get("says_lines") is not True:
        return ("Not started: their phone hasn't said it can speak lines on a trip (an older app, or it hasn't "
                "reported since it was updated), so nothing you wrote for it would be said.")
    with SessionLocal() as db:
        trip = active(db, user_id, lock=True)
        already = trip is not None
        if trip is None:
            trip = GuidedTrip(id=uuid.uuid4(), user_id=user_id, conversation_id=conversation_id, zone=zone,
                              started_at=_now(), step_seq=0, written_seq=0, revision=0, status="on")
            try:
                with db.begin_nested():
                    db.add(trip)
            except IntegrityError:  # turned on by another evaluation just now
                trip, already = active(db, user_id, lock=True), True
                if trip is None:
                    return "Not started: it was turned on and off again just now. Try again."
        trip.conversation_id = conversation_id
        moved = sync(db, trip, state, _now())
        told = (trip.user_id, trip.id, trip.revision)
        step = _step_words(trip) if trip.step_text else None
        ended, by = trip.status != "on", trip.guided_by
        db.commit()
    if moved:
        tell_phone(*told)
    if ended or not already:
        _show(*told[:2])
    wake()
    if ended:
        return "Not started: the phone hasn't been heard from for a while."
    if already:
        return "You're already guiding this trip" + (f": it's at {step}." if step else "; no step reported yet.")
    if step is None:
        return ("On, but the phone reports no Maps trip yet: it begins with the trip's first step, and turns itself "
                f"off if none starts in {WAITING_SECONDS // 60} min.")
    on = f"On: you're guiding their trip, now at {step}. "
    if by == "maps":
        return on + "Its lines are being written beside this evaluation, and again at every new step."
    return on + ("Google's directions for it are being read; its lines are written from those as soon as they're here, "
                 "beside this evaluation, once for the whole way." if by == "coming" else
                 "Its lines are being written beside this evaluation, once for the whole way.")


def stop(user_id: uuid.UUID) -> str:
    with SessionLocal() as db:
        trip = active(db, user_id, lock=True)
        if trip is None:
            return "Not done: you aren't guiding a trip."
        end(db, trip, "stopped")
        told = (trip.user_id, trip.id, trip.revision)
        db.commit()
    tell_phone(*told)
    _show(*told[:2])
    return "Off: nothing more is said on this trip, and Maps keeps running."


def _wrong(words: str, cutting_in: str | None, metres: int, moment: str) -> str | None:
    """What a line still needs, whatever it's for."""
    if not words:
        return "Not kept: give the words to say."
    if moment == "now" and cutting_in is None:
        return ("Not kept: a line for the turn itself can land while one of you is talking, so it also needs "
                "cutting_in, its wording for then.")
    if len(words) > MAX_CHARS or len(cutting_in or "") > MAX_CHARS:
        return f"Not kept: at most {MAX_CHARS} characters, each wording."
    if not 0 <= metres <= MAX_DISTANCE_M:
        return f"Not kept: the distance is from 0 to {MAX_DISTANCE_M} metres."
    return None


def _settled_already(rows: list[GuidedTripLine], trip: GuidedTrip) -> str | None:
    said = next((r for r in rows if r.status in SETTLED), None)
    if said is None:
        return None
    whose = "Maps' own words" if said.source == "maps" else "your line"
    return (f"Not kept: the {_MOMENT[said.moment]} for this step is already settled ({whose}: "
            f"{_became(said, trip.zone)}).")


def _replace(rows: list[GuidedTripLine]) -> str:
    """Hers still unsaid give way to the one just kept."""
    replaced = [r for r in rows if r.source == "her" and r.status in UNSAID]
    for row in replaced:
        row.status = "replaced"
    return f" It takes the place of {', '.join(_ref(r) for r in replaced)}." if replaced else ""


def say_on_route(user_id: uuid.UUID, *, words: str, cutting_in: str | None, metres: int, moment: str, step: int,
                 route: str) -> str:
    """Keep one line of hers for a step of Google's route, by its number in what she read (from 1; the destination
    last). ``route``: the one she had in front of her. One heads-up and one turn line per step."""
    words = " ".join((words or "").split())
    cutting_in = " ".join((cutting_in or "").split()) or None
    if (wrong := _wrong(words, cutting_in, metres, moment)) is not None:
        return wrong
    with SessionLocal() as db:
        trip = active(db, user_id, lock=True)
        if trip is None:
            return "Not kept: you aren't guiding a trip any more."
        known = trip_route.steps(user_id, route) if trip.route_id == route else None
        if known is None:
            return ("Not kept: the trip has other directions by now than the ones you had; its lines are written from "
                    "those.")
        names, on = known
        if not 1 <= step <= len(names):
            return f"Not kept: the directions under Now go from 1 to {len(names)} (the destination)."
        if step - 1 < on:
            return f"Not kept: step {step} is behind them (they're past the turn of step {on + 1})."
        rows = [r for r in _lines(db, trip) if r.route_id == route and r.route_step == step - 1 and r.moment == moment]
        if (said := _settled_already(rows, trip)) is not None:
            return said
        given_way = _replace(rows)
        line = GuidedTripLine(id=uuid.uuid4(), trip_id=trip.id, route_id=route, route_step=step - 1,
                              step_text=names[step - 1], source="her", moment=moment, distance_m=metres, words=words,
                              cut_in_words=cutting_in)
        db.add(line)
        trip.revision += 1
        db.commit()
        kept = f"Kept {_ref(line)}: the {_MOMENT[moment]} for step {step}, {metres} m before it.{given_way}"
    wake()  # its audio is made at once
    return kept


def say_at(user_id: uuid.UUID, *, words: str, cutting_in: str | None, metres: int, moment: str,
           step: str | None, seen: int | None) -> str:
    """Keep one line of hers on a trip that goes by what Maps shows. ``seen``: the step she had in front of her; a line
    for "the current step" isn't kept for another one. One heads-up and one turn line per step: a new one takes the
    place of hers still unsaid."""
    words = " ".join((words or "").split())
    cutting_in = " ".join((cutting_in or "").split()) or None
    if (wrong := _wrong(words, cutting_in, metres, moment)) is not None:
        return wrong
    with SessionLocal() as db:
        trip = active(db, user_id, lock=True)
        if trip is None:
            return "Not kept: you aren't guiding a trip any more."
        if trip.guided_by != "maps":
            return ("Not kept: this trip goes by Google's directions now, step by step, not by what Maps shows; its "
                    "lines are written from those as soon as they're here.")
        named = " ".join((step or "").split()) or None
        if named is None and trip.step_text is None:
            return "Not kept: no step has been reported yet; name the one it's for."
        moved = seen is not None and seen != trip.step_seq
        # The step she had in front of her, by its name: a line for that moment, not for when Maps next says those words.
        front = moved and named is not None and any(
            r.step_seq == seen and _same(r.step_text, named) for r in _lines(db, trip))
        if moved and (named is None or front):
            return (f"Not kept: their trip has moved on since; it's now at {_step_words(trip)}, and lines for that "
                    "step are being written.")
        here = named is None or _same(named, trip.step_text)
        seq = trip.step_seq if here else None
        on_route = _route_step_here(trip) if here else None
        rows = [r for r in _lines(db, trip) if r.moment == moment
                and (r.step_seq == seq or _is_route(r, trip, on_route) if here
                     else r.step_seq is None and r.route_id is None and _same(r.step_text, named))]
        if (said := _settled_already(rows, trip)) is not None:
            return said
        given_way = _replace(rows)
        line = GuidedTripLine(id=uuid.uuid4(), trip_id=trip.id, step_seq=seq,
                              step_text=trip.step_text if here else named, source="her", moment=moment,
                              distance_m=metres, words=words, cut_in_words=cutting_in)
        db.add(line)
        trip.revision += 1
        db.commit()
        kept = (f"Kept {_ref(line)}: the {_MOMENT[moment]}, {metres} m before "
                + ("this step's point." if here else "that step's point, if Maps gives a step in those words."))
        kept += given_way
    wake()  # its audio is made at once
    return kept


def rerouting(user_id: uuid.UUID, at: float | None) -> None:
    """She is about to send Maps somewhere else (``at``), or it didn't open after all (None). Never raises: the
    trip is then simply followed as reported."""
    try:
        with SessionLocal() as db:
            db.execute(update(GuidedTrip).where(GuidedTrip.user_id == user_id, GuidedTrip.status == "on").values(
                rerouted_at=datetime.fromtimestamp(at, timezone.utc) if at is not None else None))
            db.commit()
    except SQLAlchemyError:
        log.warning("guidance: a new destination couldn't be noted for user %s", user_id)


# --------------------------------------------------------------------------- #
# What she reads: the same words for her replies and her line-writing
# --------------------------------------------------------------------------- #

_MOMENT = {"soon": "heads-up", "now": "turn line"}
_ENDED = {"stopped": "you stopped it", "trip_over": "Maps shows no trip any more: they arrived or closed it",
          "no_trip": "no Maps trip ever started", "phone_lost": "their phone wasn't heard from any more"}


def _said(line: GuidedTripLine) -> str:
    """The wording that was said."""
    return line.cut_in_words if line.version == "cut_in" and line.cut_in_words else line.words


def _became(line: GuidedTripLine, zone: str | None) -> str:
    """What became of a line, from the phone's own word."""
    from app.services.heard import heard_text

    at = _clock(line.settled_at, zone)
    said = _said(line)
    onto = {"user": ", cutting in on them", "her": ", cutting in on your reply"}.get(line.cut_in_on or "", "")
    if line.status == "played":
        return f"said at {at}{onto}, heard whole" + (f': "{said}"' if said != line.words else "")
    if line.status == "cut":
        return f'cut off at {at}{onto}; they heard: "{heard_text(said, line.heard_chars or 0)}"'
    if line.status == "notified":
        return f"shown as a notification at {at} (no call was on)"
    if line.status == "dropped":
        return "not said (its moment passed while someone was talking)"
    if line.status == "passed":
        return "not said (the step passed)"
    if line.status == "failed":
        return "waiting, without audio (making it failed)"
    return "waiting, on their phone" if line.status == "ready" else "waiting, its audio being made"


def _clock(at: datetime | None, zone: str | None) -> str:
    from app.ai.mind import when as W

    if at is None:
        return "an unrecorded time"
    tz = W.zone_of(zone)
    return f"{at.astimezone(tz or timezone.utc):%H:%M:%S}" + ("" if tz is not None else " UTC")


def _line_words(line: GuidedTripLine, zone: str | None) -> str:
    whose = "Maps' own instruction in your voice" if line.source == "maps" else f"your {_MOMENT[line.moment]}"
    words = "" if line.source == "maps" else f' "{line.words}"'
    if line.cut_in_words and line.status in UNSAID:
        words += f' (cutting in: "{line.cut_in_words}")'
    # When it's said, never how far they are: "at 15 m" was read as their distance.
    return f"{_ref(line)} {whose}, for when they're {line.distance_m} m before it:{words} {_became(line, zone)}"


def _shown(lines: list[GuidedTripLine]) -> list[GuidedTripLine]:
    """Without what was replaced, and without a Maps line that wasn't needed."""
    return [r for r in lines if r.status != "replaced" and not (r.source == "maps" and r.status == "passed")]


def describe(db, user_id: uuid.UUID, now: datetime, *,
             whole: bool = False) -> tuple[list[str], int | None, str | None]:
    """The trip she's guiding, as lines for "Now"; the Maps step she sees there (None: not guiding); and the route whose
    steps she can give lines for (None: she gives them for Maps' steps). ``whole``: every step of that route, for
    writing its lines. One that ended is in her history (``records``). Every line is from a record."""
    trip = active(db, user_id)
    if trip is None:
        return [], None, None
    lines, zone = _shown(_lines(db, trip)), trip.zone

    def clock(at: datetime) -> str:
        return _clock(at, zone)

    out = [f"THE TRIP YOU'RE GUIDING (since {clock(trip.started_at)})"]
    of_route = [r for r in lines if trip.route_id is not None and r.route_id == trip.route_id]
    steps = None
    if trip.route_id is not None and trip.guided_by != "coming":
        on_step: dict[int, list[str]] = {}
        for r in of_route if whole else [r for r in of_route if r.status not in SETTLED]:
            on_step.setdefault(r.route_step, []).append(_line_words(r, zone))
        steps = trip_route.directions(trip, clock, on_step, {r.route_step for r in of_route if r.status in UNSAID},
                                      whole=whole)
    by_route = steps is not None and trip.guided_by == "route"
    if trip.step_text is None:
        out.append("- No Maps step reported yet.")
    else:
        left = f"; {trip.eta_text}" if trip.eta_text else ""
        at = "Maps shows" if by_route else f"Now at step {trip.step_seq}:"
        out.append(f"- {at} {_step_words(trip)}, since {clock(trip.step_at)}{left}.")
    out += steps if steps is not None else trip_route.facts(trip, clock)
    if trip.missing_since is not None:
        out.append(f"- Maps has shown no trip since {clock(trip.missing_since)}.")
    by_maps = [r for r in lines if r.route_id is None]
    if not by_route:
        head = "- On the step Maps shows:" if steps is not None else None
        here = [f"  - {_line_words(r, zone)}" for r in by_maps if r.step_seq == trip.step_seq]
        out += [head, *here] if head and here else here
        out += [f'  - For a later step, "{r.step_text}": {_line_words(r, zone)}'
                for r in by_maps if r.step_seq is None and r.status in UNSAID]
    # What became of the ones before: for writing a whole route, its own are beside their steps instead.
    before = [r for r in lines if (r.route_id is not None and r.status in SETTLED
                                   and not (whole and r.route_id == trip.route_id))
              or (r.step_seq is not None and (by_route or r.step_seq != trip.step_seq)
                  and not (by_route and r.status in UNSAID))]
    before.sort(key=lambda r: r.settled_at or r.created_at)
    if before:
        out.append("- Earlier on it:")
        out += [f'  - {"" if r.step_seq is None else f"Step {r.step_seq}, "}"{r.step_text}": {_line_words(r, zone)}'
                for r in before[-4:]]
    return out, trip.step_seq, trip.route_id if steps is not None and (whole or by_route) else None


def whereabouts(user_id: uuid.UUID) -> list[str] | None:
    """Where they are on the way she's guiding them on, by the phone's last word, for her tools' answers (empty: not
    known). None: she isn't guiding a trip. Never raises."""
    try:
        with SessionLocal() as db:
            trip = active(db, user_id)
            if trip is None:
                return None
            return trip_route.whereabouts(trip, lambda at: _clock(at, trip.zone))
    except SQLAlchemyError:
        log.warning("guidance: whether user %s is on a guided trip couldn't be read", user_id)
        return None


def _reached(db, trips: list[GuidedTrip]) -> dict[uuid.UUID, list[GuidedTripLine]]:
    """Each trip's lines that reached them, in the order they did."""
    out: dict[uuid.UUID, list[GuidedTripLine]] = {trip.id: [] for trip in trips}
    if trips:
        for line in db.scalars(select(GuidedTripLine).where(
                GuidedTripLine.trip_id.in_(list(out)), GuidedTripLine.status.in_(REACHED))
                .order_by(GuidedTripLine.settled_at, GuidedTripLine.id)):
            out[line.trip_id].append(line)
    return out


def records(db, conversation_id: uuid.UUID, since: datetime, until: datetime,
            zone: str | None) -> list[tuple[datetime, str]]:
    """The trips she guided that ended in this stretch of a conversation, one compact record each and when it ended,
    for her history. What was said is from the phone's word alone, and Maps' words are never hers."""
    trips = list(db.scalars(select(GuidedTrip).where(
        GuidedTrip.conversation_id == conversation_id, GuidedTrip.ended_at >= since, GuidedTrip.ended_at <= until)
        .order_by(GuidedTrip.ended_at)))
    reached = _reached(db, trips)
    return [(trip.ended_at, _record(trip, reached[trip.id], zone or trip.zone)) for trip in trips]


def _record(trip: GuidedTrip, lines: list[GuidedTripLine], zone: str | None) -> str:
    from app.services.heard import heard_cut

    out = (f"the Maps trip you guided them on since {_clock(trip.started_at, zone)} ended "
           f"({_ENDED.get(trip.end_reason or '', trip.end_reason)})")
    hers = [r for r in lines if r.source == "her"]
    said = []
    for line in hers[-RECORD_LINES:]:
        if line.status == "cut":
            heard = _said(line)[:heard_cut(_said(line), line.heard_chars or 0)].rstrip()
            said.append(f'"{heard}" (cut off there)' if heard else "one cut off as it began")
        else:
            said.append(f'"{_said(line)}"' + (" (as a notification)" if line.status == "notified" else ""))
    if said:
        earlier = f"{len(hers) - len(said)} earlier ones, then " if len(hers) > len(said) else ""
        out += f"; your lines that reached them: {earlier}{', '.join(said)}"
    if maps := len(lines) - len(hers):
        out += f"; Maps' own instruction stood in for yours {maps} time{'s' * (maps != 1)}"
    return out + ("" if lines else "; no line reached them")


# --------------------------------------------------------------------------- #
# Its entry in the chat
# --------------------------------------------------------------------------- #

def entries(db, conversation_id: uuid.UUID) -> list[ChatMessageOut]:
    """The trips she guided in a conversation, for the phone's chat: each one entry, where it began."""
    trips = list(db.scalars(select(GuidedTrip).where(GuidedTrip.conversation_id == conversation_id)
                            .order_by(GuidedTrip.started_at)))
    reached = _reached(db, trips)
    return [_entry(trip, reached[trip.id]) for trip in trips]


def _entry(trip: GuidedTrip, lines: list[GuidedTripLine]) -> ChatMessageOut:
    on = trip.status == "on"
    return ChatMessageOut(
        id=trip.id, role="assistant", kind="trip", source_channel="system",
        content="Guiding your trip" if on else "Guided your trip",
        created_at=trip.started_at.astimezone(timezone.utc).replace(tzinfo=None),  # as messages are stored
        trip=TripOut(on=on, started_at=trip.started_at, ended_at=trip.ended_at, lines=[
            TripLineOut(id=r.id, text=_said(r), source=r.source, status=r.status, at=r.settled_at,
                        heard_chars=r.heard_chars if r.status == "cut" else None) for r in lines]))


def _show(user_id: uuid.UUID, trip_id: uuid.UUID) -> None:
    """The entry changed (the trip began, a line reached them, it ended): the phone puts it where it stands. Best
    effort: the chat's history has it."""
    from app.services import agent_say

    client = presence._client()
    if client is None:
        return
    try:
        with SessionLocal() as db:
            trip = db.get(GuidedTrip, trip_id)
            if trip is None:
                return
            entry = _entry(trip, _reached(db, [trip])[trip.id])
            conversation_id = trip.conversation_id
        client.publish(agent_say.channel(user_id), json.dumps({
            "kind": "trip", "conversation_id": str(conversation_id), "message_id": str(trip_id),
            "text": entry.content, "created_at": entry.created_at.isoformat(),
            "trip": entry.trip.model_dump(mode="json")}))
    except (redis.RedisError, SQLAlchemyError):
        log.warning("guidance: the chat entry of user %s's trip couldn't be announced", user_id)


# --------------------------------------------------------------------------- #
# The phone's side
# --------------------------------------------------------------------------- #

def _served_now(trip: GuidedTrip, lines: list[GuidedTripLine]) -> tuple[list[GuidedTripLine], int | None]:
    """The lines of what the trip goes by now; and, by Maps, the step of the route its present one stands for: her
    lines for that one are that Maps step's."""
    if trip.guided_by == "coming":
        return [], None
    if trip.guided_by == "route":
        return [r for r in lines if r.route_id == trip.route_id], None
    here = _route_step_here(trip)
    return [r for r in lines if r.route_id is None or _is_route(r, trip, here)], here


def _serve(trip: GuidedTrip, lines: list[GuidedTripLine], here: int | None) -> list[GuidedTripLine]:
    """At most one line per step and moment: hers once its audio is there, Maps' until then; words without audio only
    when neither has any (the phone can still show them). None once the phone settled one."""
    groups: dict[tuple, list[GuidedTripLine]] = {}
    for line in lines:
        if line.route_id is not None:
            step = trip.step_seq if here is not None else f"route {line.route_step}"
        else:
            step = line.step_seq if line.step_seq is not None else line.step_text.casefold()
        groups.setdefault((step, line.moment), []).append(line)
    out = []
    for rows in groups.values():
        if any(r.status in SETTLED for r in rows):
            continue
        waiting = [r for r in rows if r.status in UNSAID]
        if waiting:
            out.append(min(waiting, key=lambda r: (r.status != "ready", r.source != "her")))
    return out


def for_phone(user_id: uuid.UUID) -> dict:
    """Everything the phone needs to say this trip's lines by itself, and the route it follows by its own GPS."""
    with SessionLocal() as db:
        trip = active(db, user_id)
        if trip is None:
            return {"trip": None}
        lines, here = _served_now(trip, _lines(db, trip))

        def step_of(line: GuidedTripLine) -> dict:
            if line.route_id is None:
                return {"step": line.step_seq, "step_text": line.step_text, "route_step": None}
            if here is not None:
                return {"step": trip.step_seq, "step_text": trip.step_text, "route_step": None}
            return {"step": None, "step_text": line.step_text, "route_step": line.route_step}

        return {"trip": {
            "id": trip.id, "revision": trip.revision, "step": trip.step_seq, "step_text": trip.step_text,
            "step_repeat": trip.step_repeat, "by": trip.guided_by, "route": trip_route.for_phone(user_id), "lines": [{
                "id": r.id, **step_of(r), "source": r.source, "when": r.moment,
                "distance_m": r.distance_m, "text": r.words, "cut_in_text": r.cut_in_words,
                "audio": [v for v in VERSIONS if v in (r.audio or {})], "sample_rate": r.sample_rate,
            } for r in _serve(trip, lines, here)]}}


def _trip_of(db, line_id: uuid.UUID) -> GuidedTrip | None:
    """A line's trip, locked: always the trip's row first, so a step moving on never crosses with an outcome."""
    return db.scalar(select(GuidedTrip).join(GuidedTripLine, GuidedTripLine.trip_id == GuidedTrip.id)
                     .where(GuidedTripLine.id == line_id).with_for_update(of=GuidedTrip))


def settle(user_id: uuid.UUID, line_id: uuid.UUID, *, status: str, version: str | None, heard_chars: int | None,
           cut_in_on: str | None, distance_m: float | None, at: datetime | None) -> bool:
    """What became of a line, from the phone: the first answer stands. It can come after the step passed (the turn
    was made while it was said). False when the line isn't this user's."""
    now = _now()
    with SessionLocal() as db:
        trip = _trip_of(db, line_id)
        if trip is None or trip.user_id != user_id:
            return False
        line = db.get(GuidedTripLine, line_id)
        if line.status in SETTLED:
            return True
        when = at if at is not None and at.tzinfo is not None else now
        line.status, line.settled_at = status, min(when, now)
        if status in ("played", "cut"):
            line.version, line.cut_in_on = version or "plain", cut_in_on
            line.heard_chars = heard_chars if status == "cut" else None
        # How often a line is said while a reply is still being written (counted only: nothing acts on it yet).
        replying = db.scalar(select(ChatJob.id).where(
            ChatJob.conversation_id == trip.conversation_id, ChatJob.status == "processing",
            ChatJob.user_message_id.is_not(None), ChatJob.lease_expires_at > now).limit(1)) is not None
        note({"op": "outcome", "trip": str(trip.id), "step": line.step_seq, "source": line.source,
              "when": line.moment, "status": status, "by": trip.guided_by, "route_step": line.route_step, "version": line.version, "cut_in_on": cut_in_on,
              "planned_m": line.distance_m, "at_m": distance_m, "during_reply": replying,
              "after_step_ms": round((line.settled_at - trip.step_at).total_seconds() * 1000)
              if trip.step_at is not None and line.step_seq == trip.step_seq else None})
        trip_id = trip.id
        db.commit()
    if status in REACHED:
        _show(user_id, trip_id)
    return True


def _audio_key(line_id: uuid.UUID, version: str) -> str:
    return f"guidance:audio:{line_id}:{version}"


def audio(user_id: uuid.UUID, line_id: uuid.UUID, version: str) -> tuple[bytes, int] | None:
    """One wording's PCM (16-bit mono) and its rate, or None when there's none (any more)."""
    with SessionLocal() as db:
        line = db.scalar(select(GuidedTripLine).join(GuidedTrip, GuidedTrip.id == GuidedTripLine.trip_id).where(
            GuidedTripLine.id == line_id, GuidedTrip.user_id == user_id))
        if line is None or line.sample_rate is None or version not in (line.audio or {}):
            return None
        rate = line.sample_rate
    client = presence._client()
    try:
        pcm = client.get(_audio_key(line_id, version)) if client is not None else None
    except redis.RedisError:
        return None
    return (pcm, rate) if pcm else None


# --------------------------------------------------------------------------- #
# Their audio (made by workers/guidance.py)
# --------------------------------------------------------------------------- #

def claim_audio(most: int = 20) -> list[tuple[uuid.UUID, dict[str, str]]]:
    """Lines whose audio is to be made now, each with its wordings: the step Maps shows first, then along the route,
    as a whole route's come at once. One for a route's step that couldn't be made is tried again: nothing else says
    that turn."""
    now = _now()
    before = now - timedelta(seconds=AUDIO_RETRY_SECONDS)
    with SessionLocal() as db:
        rows = list(db.scalars(select(GuidedTripLine).where(
            (GuidedTripLine.status == "making") & (GuidedTripLine.claimed_at.is_(None)
                                                   | (GuidedTripLine.claimed_at < before))
            | (GuidedTripLine.status == "failed") & GuidedTripLine.route_id.is_not(None)
            & (GuidedTripLine.claimed_at < before))
            .order_by(GuidedTripLine.route_step.asc().nulls_first(), GuidedTripLine.created_at)
            .with_for_update(skip_locked=True).limit(max(most, 0))))
        out = []
        for row in rows:
            row.status, row.claimed_at = "making", now
            out.append((row.id, {"plain": row.words, **({"cut_in": row.cut_in_words} if row.cut_in_words else {})}))
        db.commit()
        return out


def keep_audio(line_id: uuid.UUID, made: dict[str, bytes], rate: int) -> None:
    """A line's audio is made (the plain wording at least: without it the line has none). Not kept for a line whose
    moment is over by now."""
    client = presence._client()
    stored: dict[str, float] = {}
    if client is not None and made.get("plain"):
        try:
            for version, pcm in made.items():
                if pcm:
                    client.set(_audio_key(line_id, version), pcm, ex=AUDIO_TTL)
                    stored[version] = round(len(pcm) / 2 / rate, 2)
        except redis.RedisError:
            stored = {}
    now = _now()
    with SessionLocal() as db:
        trip = _trip_of(db, line_id)
        line = db.get(GuidedTripLine, line_id)
        if trip is None or line is None or line.status != "making":
            return
        line.status = "ready" if stored else "failed"
        line.audio, line.sample_rate, line.ready_at = stored, rate if stored else None, now
        trip.revision += 1
        note({"op": "audio", "trip": str(trip.id), "step": line.step_seq, "source": line.source, "when": line.moment,
              "ok": bool(stored), "seconds": stored,
              "after_written_ms": round((now - line.created_at).total_seconds() * 1000),
              "after_step_ms": round((now - trip.step_at).total_seconds() * 1000)
              if trip.step_at is not None and line.step_seq == trip.step_seq else None})
        told = (trip.user_id, trip.id, trip.revision)
        db.commit()
    tell_phone(*told)


# --------------------------------------------------------------------------- #
# Signals
# --------------------------------------------------------------------------- #

def tell_phone(user_id: uuid.UUID, trip_id: uuid.UUID, revision: int) -> None:
    """Something changed: the phone reads the state again. Its socket when one is open, else a push. Best effort:
    it also reads the state when it connects and at each step it sees itself."""
    from app.services import fcm, phone_actions, phone_devices

    client = presence._client()
    if client is None:
        return
    try:
        target = phone_actions.target_for(user_id)
        if target is None:
            return
        session_hash, socket_id = target
        frame = {"type": "guidance", "trip_id": str(trip_id), "revision": revision}
        if socket_id and client.publish(phone_actions.socket_channel(socket_id), json.dumps(frame)):
            return
        with SessionLocal() as db:
            device = phone_devices.action_device(db, user_id, session_hash)
            token = device.fcm_token if device else None
        if token:
            fcm.send(token, {**frame, "revision": str(revision)}, ttl_seconds=60)
    except (redis.RedisError, SQLAlchemyError):
        log.warning("guidance: the phone of user %s couldn't be told", user_id)


def wake(client: redis.Redis | None = None) -> None:
    """The worker looks now, not at its next second."""
    client = client or presence._client()
    if client is None:
        return
    try:
        client.rpush(QUEUE, "1")
        client.ltrim(QUEUE, -1, -1)
    except redis.RedisError:
        pass  # it looks every second anyway


def note(entry: dict) -> None:
    """One line of numbers for the first walks (``GUIDANCE_LOG_PATH``). Never raises."""
    path = get_settings().guidance_log_path
    if not path:
        return
    try:
        path = path if os.path.isabs(path) else os.path.join(BACKEND, path)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps({"at": time.time(), **entry}) + "\n")
    except Exception:  # noqa: BLE001
        pass
