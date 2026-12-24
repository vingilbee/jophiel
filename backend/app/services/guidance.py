"""Live guidance: she guides a Maps trip in her own words, each line written before it's due.

She turns it on and off herself (``guide_trip``, app/ai/tools/guidance.py). While it's on, every new Maps step starts one
line-writing evaluation of her mind (workers/guidance.py), beside whatever reply she's in; there she keeps lines with
``say_at``: the words, how far before the step's point, and whether it's a heads-up (waits for a pause) or the turn
itself (cuts in, in its own wording). The backend makes the audio at once in her current voice; the phone fetches it
ahead, follows Maps' distance, plays each line once and says what became of it. What to say and how early is hers: no
navigation rule here or in her prompt.

Code keeps the facts:

- The step is the phone's own report (``phone_state``, read by the worker every second and on each report), never an
  event that could be missed: a step that changes while she's thinking, or as she turns guidance on, is still seen.
- Each step starts with Maps' own instruction as its line (``source`` ``maps``, ``BACKUP_M`` before the point), served
  until hers is ready and always recorded as Maps' words. One line per step and moment is ever served, and none once the
  phone has settled one: a turn is said once.
- A line is said only when the phone says so. One whose step passed is ``passed``, never "said".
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
from app.services import navigation_wakes, phone_state, presence

log = logging.getLogger(__name__)
BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

QUEUE = "macrovision:guidance:wakeups"
BACKUP_M = 15  # where Maps' own instruction is said, on foot (the owner's decision; driving isn't decided yet)
GONE_SECONDS = 60  # Maps' notification can go and come back (a reroute): only this long without one ends the trip
WAITING_SECONDS = 15 * 60  # turned on before any trip shows (transit starts when Start is pressed)
LOST_SECONDS = 45 * 60  # the phone hasn't been heard from: nothing can be said there
REROUTE_SECONDS = 30  # a step reported this soon after she sent Maps elsewhere is the new trip's
RECENT_SECONDS = 30 * 60  # a trip that ended this lately is still in what she reads
AUDIO_TTL = 3 * 3600
AUDIO_RETRY_SECONDS = 60  # audio claimed this long ago and not made (a worker died) is made again
MAX_DISTANCE_M = 5000
MAX_CHARS = 300

UNSAID = ("making", "ready", "failed")  # may still be said
SETTLED = ("played", "cut", "dropped", "notified")  # the phone said what became of it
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
    if state.reported_at is not None and now.timestamp() - state.reported_at > LOST_SECONDS:
        end(db, trip, "phone_lost", now)
        return True
    navigation = state.get("navigation")
    step = navigation_wakes.snapshot(navigation)["step"]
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
    if step == trip.step_text and not elsewhere:
        return False
    if elsewhere:
        trip.rerouted_at = None
    _new_step(db, trip, step, max(seen, trip.started_at), new_route=elsewhere)  # a trip already under way
    return True


def _new_step(db, trip: GuidedTrip, step: str, at: datetime, *, new_route: bool) -> None:
    trip.step_seq += 1
    trip.step_text, trip.step_at = step, at
    trip.revision += 1
    ahead = 0
    for line in _lines(db, trip):
        if line.status not in UNSAID:
            # Written ahead and already said: the phone sees a step before its report gets here.
            if line.status in SETTLED and line.step_seq is None and not new_route and _same(line.step_text, step):
                line.step_seq = trip.step_seq
            continue
        if line.step_seq is None and not new_route:
            if _same(line.step_text, step):  # written ahead, for this step
                line.step_seq = trip.step_seq
                ahead += 1
            continue
        line.status = "passed"
    db.add(GuidedTripLine(id=uuid.uuid4(), trip_id=trip.id, step_seq=trip.step_seq, step_text=step, source="maps",
                          moment="now", distance_m=BACKUP_M, words=step))
    note({"op": "step", "trip": str(trip.id), "step": trip.step_seq, "written_ahead": ahead, "new_route": new_route,
          "seen_after_ms": round((_now() - at).total_seconds() * 1000)})


def end(db, trip: GuidedTrip, reason: str, now: datetime | None = None) -> None:
    trip.status, trip.end_reason, trip.ended_at = "ended", reason, now or _now()
    trip.revision += 1
    db.execute(update(GuidedTripLine).where(GuidedTripLine.trip_id == trip.id, GuidedTripLine.status.in_(UNSAID))
               .values(status="passed"))
    note({"op": "end", "trip": str(trip.id), "reason": reason, "steps": trip.step_seq})


def sync_all() -> None:
    """Every trip she's guiding, against its phone's last report; the phones whose trip changed are told."""
    changed = []
    with SessionLocal() as db:
        trips = list(db.scalars(select(GuidedTrip).where(GuidedTrip.status == "on")
                                .with_for_update(skip_locked=True)))
        if not trips:
            return
        now = _now()
        for trip in trips:
            if sync(db, trip, phone_state.read(trip.user_id), now):
                changed.append((trip.user_id, trip.id, trip.revision))
        db.commit()
    for told in changed:
        tell_phone(*told)


def claim_steps() -> list[tuple[uuid.UUID, int]]:
    """Trips at a step her line-writing hasn't been started for, each claimed once: ``(trip, step)``. A run that
    fails isn't repeated (Maps' own line stands in); the next step starts a new one."""
    with SessionLocal() as db:
        trips = list(db.scalars(select(GuidedTrip).where(
            GuidedTrip.status == "on", GuidedTrip.step_seq > GuidedTrip.written_seq)
            .with_for_update(skip_locked=True)))
        for trip in trips:
            trip.written_seq = trip.step_seq
        db.commit()
        return [(trip.id, trip.step_seq) for trip in trips]


# --------------------------------------------------------------------------- #
# What she does with it (her tools)
# --------------------------------------------------------------------------- #

def _step_words(trip: GuidedTrip) -> str:
    return f'"{trip.step_text}"' + (f" ({trip.distance_text} at the last report)" if trip.distance_text else "")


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
        ended = trip.status != "on"
        db.commit()
    if moved:
        tell_phone(*told)
    wake()
    if ended:
        return "Not started: the phone hasn't been heard from for a while."
    if already:
        return "You're already guiding this trip" + (f": it's at {step}." if step else "; no step reported yet.")
    if step is None:
        return ("On, but the phone reports no Maps trip yet: it begins with the trip's first step, and turns itself "
                f"off if none starts in {WAITING_SECONDS // 60} min.")
    return (f"On: you're guiding their trip, now at {step}. Its lines are being written beside this evaluation, and "
            "again at every new step.")


def stop(user_id: uuid.UUID) -> str:
    with SessionLocal() as db:
        trip = active(db, user_id, lock=True)
        if trip is None:
            return "Not done: you aren't guiding a trip."
        end(db, trip, "stopped")
        told = (trip.user_id, trip.id, trip.revision)
        db.commit()
    tell_phone(*told)
    return "Off: nothing more is said on this trip, and Maps keeps running."


def say_at(user_id: uuid.UUID, *, words: str, cutting_in: str | None, metres: int, moment: str,
           step: str | None, seen: int | None) -> str:
    """Keep one line of hers. ``seen``: the step she had in front of her; a line for "the current step" isn't kept
    for another one. One heads-up and one turn line per step: a new one takes the place of hers still unsaid."""
    words = " ".join((words or "").split())
    cutting_in = " ".join((cutting_in or "").split()) or None
    if not words:
        return "Not kept: give the words to say."
    if moment == "now" and cutting_in is None:
        return ("Not kept: a line for the turn itself can land while one of you is talking, so it also needs "
                "cutting_in, its wording for then.")
    if len(words) > MAX_CHARS or len(cutting_in or "") > MAX_CHARS:
        return f"Not kept: at most {MAX_CHARS} characters, each wording."
    if not 0 <= metres <= MAX_DISTANCE_M:
        return f"Not kept: the distance is from 0 to {MAX_DISTANCE_M} metres."
    with SessionLocal() as db:
        trip = active(db, user_id, lock=True)
        if trip is None:
            return "Not kept: you aren't guiding a trip any more."
        named = " ".join((step or "").split()) or None
        if named is None and trip.step_text is None:
            return "Not kept: no step has been reported yet; name the one it's for."
        if named is None and seen is not None and seen != trip.step_seq:
            return (f"Not kept: their trip has moved on since; it's now at {_step_words(trip)}, and lines for that "
                    "step are being written.")
        here = named is None or _same(named, trip.step_text)
        seq = trip.step_seq if here else None
        rows = [r for r in _lines(db, trip) if r.moment == moment
                and (r.step_seq == seq if here else r.step_seq is None and _same(r.step_text, named))]
        said = next((r for r in rows if r.status in SETTLED), None)
        if said is not None:
            whose = "Maps' own words" if said.source == "maps" else "your line"
            return (f"Not kept: the {_MOMENT[moment]} for this step is already settled ({whose}: "
                    f"{_became(said, trip.zone)}).")
        replaced = [r for r in rows if r.source == "her" and r.status in UNSAID]
        for row in replaced:
            row.status = "replaced"
        line = GuidedTripLine(id=uuid.uuid4(), trip_id=trip.id, step_seq=seq,
                              step_text=trip.step_text if here else named, source="her", moment=moment,
                              distance_m=metres, words=words, cut_in_words=cutting_in)
        db.add(line)
        trip.revision += 1
        db.commit()
        kept = (f"Kept {_ref(line)}: the {_MOMENT[moment]}, {metres} m before "
                + ("this step's point." if here else "that step's point, if Maps gives a step in those words."))
        if replaced:
            kept += f" It takes the place of {', '.join(_ref(r) for r in replaced)}."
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


def _became(line: GuidedTripLine, zone: str | None) -> str:
    """What became of a line, from the phone's own word."""
    from app.services.heard import heard_text

    at = _clock(line.settled_at, zone)
    said = line.cut_in_words if line.version == "cut_in" and line.cut_in_words else line.words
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
    return f"{_ref(line)} {whose} at {line.distance_m} m:{words} {_became(line, zone)}"


def _shown(lines: list[GuidedTripLine]) -> list[GuidedTripLine]:
    """Without what was replaced, and without a Maps line that wasn't needed."""
    return [r for r in lines if r.status != "replaced" and not (r.source == "maps" and r.status == "passed")]


def describe(db, user_id: uuid.UUID, now: datetime) -> tuple[list[str], int | None]:
    """The trip she's guiding, or one that just ended, as lines for "Now"; and the step she sees there (None: not
    guiding). Every line is from a record."""
    trip = active(db, user_id)
    if trip is None:
        trip = db.scalar(select(GuidedTrip).where(
            GuidedTrip.user_id == user_id, GuidedTrip.ended_at >= now - timedelta(seconds=RECENT_SECONDS))
            .order_by(GuidedTrip.ended_at.desc()).limit(1))
        if trip is None:
            return [], None
    lines = _shown(_lines(db, trip))
    zone = trip.zone
    on = trip.status == "on"
    out = [f"THE TRIP YOU'RE GUIDING (since {_clock(trip.started_at, zone)})" if on else
           f"A TRIP YOU GUIDED ({_clock(trip.started_at, zone)} to {_clock(trip.ended_at, zone)}; it ended: "
           f"{_ENDED.get(trip.end_reason or '', trip.end_reason)})"]
    if on:
        if trip.step_text is None:
            out.append("- No Maps step reported yet.")
        else:
            left = f"; {trip.eta_text}" if trip.eta_text else ""
            out.append(f"- Now at step {trip.step_seq}: {_step_words(trip)}, since {_clock(trip.step_at, zone)}{left}.")
        if trip.missing_since is not None:
            out.append(f"- Maps has shown no trip since {_clock(trip.missing_since, zone)}.")
        out += [f"  - {_line_words(r, zone)}" for r in lines if r.step_seq == trip.step_seq]
        ahead = [r for r in lines if r.step_seq is None and r.status in UNSAID]
        out += [f'  - For a later step, "{r.step_text}": {_line_words(r, zone)}' for r in ahead]
    before = [r for r in lines if r.step_seq is not None and (not on or r.step_seq < trip.step_seq)]
    if before:
        out.append("- Earlier on it:" if on else "- Its last lines:")
        out += [f'  - Step {r.step_seq}, "{r.step_text}": {_line_words(r, zone)}' for r in before[-4:]]
    return out, trip.step_seq if on else None


# --------------------------------------------------------------------------- #
# The phone's side
# --------------------------------------------------------------------------- #

def _serve(lines: list[GuidedTripLine]) -> list[GuidedTripLine]:
    """At most one line per step and moment: hers once its audio is there, Maps' until then; words without audio only
    when neither has any (the phone can still show them). None once the phone settled one."""
    groups: dict[tuple, list[GuidedTripLine]] = {}
    for line in lines:
        key = (line.step_seq, "" if line.step_seq is not None else line.step_text.casefold(), line.moment)
        groups.setdefault(key, []).append(line)
    out = []
    for rows in groups.values():
        if any(r.status in SETTLED for r in rows):
            continue
        waiting = [r for r in rows if r.status in UNSAID]
        if waiting:
            out.append(min(waiting, key=lambda r: (r.status != "ready", r.source != "her")))
    return out


def for_phone(user_id: uuid.UUID) -> dict:
    """Everything the phone needs to say this trip's lines by itself."""
    with SessionLocal() as db:
        trip = active(db, user_id)
        if trip is None:
            return {"trip": None}
        return {"trip": {
            "id": trip.id, "revision": trip.revision, "step": trip.step_seq, "step_text": trip.step_text,
            "lines": [{
                "id": r.id, "step": r.step_seq, "step_text": r.step_text, "source": r.source, "when": r.moment,
                "distance_m": r.distance_m, "text": r.words, "cut_in_text": r.cut_in_words,
                "audio": [v for v in VERSIONS if v in (r.audio or {})], "sample_rate": r.sample_rate,
            } for r in _serve(_lines(db, trip))]}}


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
              "when": line.moment, "status": status, "version": line.version, "cut_in_on": cut_in_on,
              "planned_m": line.distance_m, "at_m": distance_m, "during_reply": replying,
              "after_step_ms": round((line.settled_at - trip.step_at).total_seconds() * 1000)
              if trip.step_at is not None and line.step_seq == trip.step_seq else None})
        db.commit()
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

def claim_audio() -> list[tuple[uuid.UUID, dict[str, str]]]:
    """Lines whose audio is to be made now, each with its wordings."""
    now = _now()
    with SessionLocal() as db:
        rows = list(db.scalars(select(GuidedTripLine).where(
            GuidedTripLine.status == "making",
            GuidedTripLine.claimed_at.is_(None)
            | (GuidedTripLine.claimed_at < now - timedelta(seconds=AUDIO_RETRY_SECONDS)))
            .order_by(GuidedTripLine.created_at).with_for_update(skip_locked=True).limit(20)))
        out = []
        for row in rows:
            row.claimed_at = now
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
