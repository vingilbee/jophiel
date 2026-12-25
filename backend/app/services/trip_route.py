"""The turns of a trip she's guiding (services/guidance.py), as facts beside what Maps' notification shows, which on
foot is often a bare street name with no left or right: Google's route from where they stand to where the trip goes.

- Where it goes comes from her own ``navigate_to`` (``going``), and only for the Maps trip that followed it
  (``reported``, from the phone's navigation reports). A trip they started in Maps themselves has no known
  destination, and that's what she reads: never a guess.
- The route is read (``keep``, a background thread of workers/guidance.py) when the trip starts, for a new
  destination, and when a step that stayed doesn't fit the route there is (a reroute). Never on every report.
- It can differ from the one Maps is on. Each Maps step is matched to one of its steps by Maps' words
  (``match``: Google's own field for the turn is kept beside them, no reading of words for a left or right). With no
  single fit both are shown and said to differ.
- One step fits at a time and only forward, so the same street twice on a route is two steps.

- On foot the route's own line is kept with its steps and served to the phone (``for_phone``), which places itself on
  it by its GPS (PLAN_GPS_GUIDANCE.md). Only the phone knows where on it they are.

Redis only, short-lived and wiped with the trip. Where they stood isn't kept as such, but the route's line begins there.
Nothing here is logged but numbers. A slow or failed position or route holds nothing up: she reads that it isn't there.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timezone

import redis

from app.ai import bearing
from app.db.models import GuidedTrip
from app.db.session import SessionLocal
from app.services import google_maps, presence

log = logging.getLogger(__name__)

TTL_SECONDS = 2 * 3600  # from the last thing heard of the trip
TOOK_OVER_SECONDS = 30  # Maps was on another trip when she sent it here: a step this soon after is the new trip's
GONE_SECONDS = 60  # no trip shown for longer: a later one is another trip (a shorter gap is a reroute's blink)
WINDOW = 3  # how many of the route's coming steps a Maps step is looked for in
AHEAD = 4  # steps shown to her: the one Maps is at and what follows, or the first ones
LEAST_LETTERS = 3  # Maps' words shorter than this say too little to find a step by
FOLLOWED = ("walk",)  # the ways of going whose line the phone gets (the owner's order: walking first)
MOVING = {"walk": "walking", "drive": "driving", "two_wheeler": "two-wheeler", "bicycle": "cycling",
          "transit": "transit"}


def _to_key(user_id) -> str:
    return f"guidance:to:{user_id}"


def _route_key(user_id) -> str:
    return f"guidance:route:{user_id}"


def _get(client, key: str) -> dict | None:
    raw = client.get(key) if client is not None else None
    return json.loads(raw) if raw else None


def _edit(client, key: str, change) -> None:
    """Read, change and write one record in a transaction: a report and her ``navigate_to`` can land together.
    ``change`` returns the new record, or None to remove it."""
    for _ in range(5):
        with client.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.get(key)
                new = change(json.loads(raw) if raw else None)
                pipe.multi()
                if new is None:
                    pipe.delete(key)
                else:
                    pipe.set(key, json.dumps(new), ex=TTL_SECONDS)
                pipe.execute()
                return
            except redis.WatchError:
                continue


# --------------------------------------------------------------------------- #
# Where the trip goes
# --------------------------------------------------------------------------- #

def _same_place(a: dict, b: dict) -> bool:
    return all(a.get(k) == b.get(k) for k in ("name", "place_id", "point", "address", "mode"))


def going(user_id: uuid.UUID, *, name: str, mode: str, at: float, over: bool, place_id: str | None = None,
          point: tuple[float, float] | None = None, address: str | None = None) -> dict | None:
    """She is about to send Maps there. ``over``: it reported a trip already. Returns what was known before, for
    ``restore`` when it didn't open. Never raises."""
    client = presence._client()
    to = {"name": name, "mode": mode, "at": at, "over": over, "place_id": place_id,
          "point": list(point) if point else None, "address": address}
    was: list[dict | None] = [None]

    def change(old):
        was[0] = old
        if old is not None and _known(old, at) and _same_place(old, to):
            return {**to, "over": False, "seen_at": at}  # the same trip again: Maps has nothing new to report
        return to
    try:
        if client is not None:
            _edit(client, _to_key(user_id), change)
    except redis.RedisError:
        log.warning("trip_route: a destination couldn't be kept")
    return was[0]


def restore(user_id: uuid.UUID, was: dict | None) -> None:
    """Maps didn't open after all: the trip there was goes where it went."""
    client = presence._client()
    try:
        if client is not None:
            _edit(client, _to_key(user_id), lambda _: was)
    except redis.RedisError:
        log.warning("trip_route: a destination couldn't be put back")


def reported(user_id: uuid.UUID | str, navigation, at: float, client) -> None:
    """The phone reported another step, or no trip: whether the trip there is still the one she sent Maps on."""
    def change(to):
        if to is None or at < to["at"]:
            return to
        if not isinstance(navigation, dict) or not navigation.get("next_step"):
            if to.get("seen_at") is None:
                return {**to, "over": False}  # the trip before it closed; this one hasn't begun
            return {**to, "gone_at": to.get("gone_at") or at}
        if _gone(to, at):
            return None  # another trip, and not one of hers
        return {**to, "seen_at": to.get("seen_at") or at, "gone_at": None}
    if client is not None and client.exists(_to_key(user_id)):
        _edit(client, _to_key(user_id), change)


def _gone(to: dict, now: float) -> bool:
    return to.get("gone_at") is not None and now - to["gone_at"] > GONE_SECONDS


def _known(to: dict | None, now: float) -> bool:
    """The Maps trip there is now is the one she sent it on."""
    return (to is not None and to.get("seen_at") is not None and not _gone(to, now)
            and (not to["over"] or to["seen_at"] <= to["at"] + TOOK_OVER_SECONDS))


def wipe(user_id: uuid.UUID, *, trip_over: bool) -> None:
    """She isn't guiding any more. ``trip_over``: the Maps trip is gone too (else it goes on, and she may be asked
    to guide it again)."""
    client = presence._client()
    try:
        if client is not None:
            client.delete(_route_key(user_id), *([_to_key(user_id)] if trip_over else []))
    except redis.RedisError:
        log.warning("trip_route: a trip's route couldn't be wiped (it goes by itself)")


# --------------------------------------------------------------------------- #
# Which of the route's steps Maps is at
# --------------------------------------------------------------------------- #

def _words(text: str | None) -> list[str]:
    return "".join(c if c.isalnum() else " " for c in (text or "").casefold()).split()


def _fits(maps: str | None, ours: str | None) -> bool:
    """One's words are in the other's, whole and in order ("Elm St" in "Turn left onto Elm St")."""
    a, b = sorted((_words(maps), _words(ours)), key=len)
    if len("".join(a)) < LEAST_LETTERS:
        return False
    return any(b[i:i + len(a)] == a for i in range(len(b) - len(a) + 1))


def match(steps: list[dict], text: str | None, after: int = -1) -> int | None:
    """The one coming step of the route that Maps' words fit, or None: none does, or more than one."""
    near = range(after + 1, min(after + 1 + WINDOW, len(steps)))
    found = [i for i in near if _fits(text, steps[i]["main"])]
    if len(found) > 1 and found[0] == 0:
        found = found[1:]  # the way out ("Head north towards Elm St") names what comes next: Maps shows that one
    if len(found) > 1:
        found = [i for i in found if _words(text) == _words(steps[i]["main"])] or found
    return found[0] if len(found) == 1 else None


def _at(route: dict, seq: int, text: str | None) -> int | None:
    """Where on the route a step of the trip is: as kept when it stayed, else looked for past the ones before."""
    placed = {int(k): v for k, v in route["at"].items()}
    if seq in placed:
        return placed[seq]
    return match(route["steps"], text, max((i for s, i in placed.items() if s < seq), default=-1))


def _arriving(to: dict, text: str | None) -> bool:
    return _fits(text, to["name"])


# --------------------------------------------------------------------------- #
# Reading the route
# --------------------------------------------------------------------------- #

def wanted(user_id: uuid.UUID) -> bool:
    """A known destination that has no route yet: read at once, not when the step has stayed."""
    client = presence._client()
    try:
        to, route = _get(client, _to_key(user_id)), _get(client, _route_key(user_id))
    except redis.RedisError:
        return False
    return _known(to, time.time()) and (route is None or route["to_at"] != to["at"])


def keep(trip_id: uuid.UUID) -> None:
    """Bring the route up to the step the trip is at: placed on it, or read again when it doesn't fit. Blocking
    (the phone's position, then Google's): twice at most, for a trip that moved on meanwhile."""
    try:
        for _ in range(2):
            if not _keep(trip_id):
                return
    except redis.RedisError:
        log.warning("trip_route: a trip's route couldn't be kept")


def _keep(trip_id: uuid.UUID) -> bool:
    """True when a route was read (the trip may be somewhere else by now)."""
    from app.services import guidance

    client = presence._client()
    with SessionLocal() as db:
        trip = db.get(GuidedTrip, trip_id)
        if client is None or trip is None or trip.status != "on" or trip.step_text is None:
            return False
        user_id, conversation_id, seq, text = trip.user_id, trip.conversation_id, trip.step_seq, trip.step_text
    to, route = _get(client, _to_key(user_id)), _get(client, _route_key(user_id))
    if not _known(to, time.time()):
        return False
    if route is not None and route["to_at"] == to["at"]:
        here = _at(route, seq, text)
        if here is not None:
            if str(seq) not in route["at"]:
                _edit(client, _route_key(user_id), lambda r: r and (
                    {**r, "at": {**r["at"], str(seq): here}} if r["read_at"] == route["read_at"] else r))
            return False
        if route["step"] == seq or _arriving(to, text):
            return False
    read = _read(user_id, conversation_id, trip_id, seq, to)
    with SessionLocal() as db:
        trip = db.get(GuidedTrip, trip_id)
        if trip is None or trip.status != "on":
            return False  # over while it was read: nothing is kept
        revision = trip.revision
    if (now_to := _get(client, _to_key(user_id))) is None or now_to["at"] != to["at"]:
        return True
    here = match(read["steps"], text)
    if here is not None:
        read["at"][str(seq)] = here
    client.set(_route_key(user_id), json.dumps(read), ex=TTL_SECONDS)
    guidance.tell_phone(user_id, trip_id, revision)  # the line it follows is another one, or gone
    return True


def _read(user_id: uuid.UUID, conversation_id: uuid.UUID, trip_id: uuid.UUID, seq: int, to: dict) -> dict:
    from app.services import guidance, phone_actions

    began = time.time()
    read = {"id": uuid.uuid4().hex, "to_at": to["at"], "read_at": began, "step": seq, "steps": [], "at": {}, "why": None, "way_out": None,
            "metres": None, "seconds": None}
    here = phone_actions.act(user_id, conversation_id, "get_position", {}, quiet=True)
    placed_at = time.time()
    if here.point is None:
        read["why"] = here.text
    else:
        # Said once per trip in the chat, not at every step it's read for.
        phone_actions.record_line(user_id, conversation_id, uuid.uuid5(trip_id, "position"),
                                  "Used your location to guide your trip")
        read["read_at"] = placed_at
        try:
            route = google_maps.route(google_maps.Waypoint(point=here.point), google_maps.Waypoint(
                address=to["address"], place_id=to["place_id"], point=tuple(to["point"]) if to["point"] else None),
                to["mode"], steps=True)
        except google_maps.MapsUnavailable:
            route, read["why"] = None, "Google's directions are unavailable right now"
        if route is not None:
            read.update(metres=route.distance_m, seconds=route.duration_s, steps=[
                {"words": s.instruction, "main": s.main or s.instruction, "turn": s.maneuver, "metres": s.distance_m,
                 **({"points": s.points} if route.mode in FOLLOWED else {})}
                for s in route.steps])
            if route.start_bearing is not None:
                read["way_out"] = (bearing.relative(here.heading, route.start_bearing) if here.heading is not None
                                   else bearing.compass_name(route.start_bearing))
        if not read["steps"] and read["why"] is None:
            read["why"] = "Google gave no route with steps from there"
    guidance.note({"op": "route", "trip": str(trip_id), "step": seq, "ok": bool(read["steps"]),
                   "steps": len(read["steps"]), "position_ms": round((placed_at - began) * 1000),
                   "route_ms": round((time.time() - placed_at) * 1000)})
    return read


# --------------------------------------------------------------------------- #
# What the phone follows
# --------------------------------------------------------------------------- #

def for_phone(user_id: uuid.UUID) -> dict | None:
    """The route of the trip there is now, with its line. None: there's none, it isn't on foot, or its trip isn't the
    one she sent Maps on (any more)."""
    client = presence._client()
    try:
        to, route = _get(client, _to_key(user_id)), _get(client, _route_key(user_id))
    except redis.RedisError:
        return None
    if not _known(to, time.time()) or route is None or route["to_at"] != to["at"]:
        return None
    if sum(len(s.get("points") or ()) for s in route["steps"]) < 2:
        return None
    return {"id": route["id"], "steps": [{k: s[k] for k in ("words", "turn", "metres", "points")}
                                         for s in route["steps"]]}


# --------------------------------------------------------------------------- #
# What she reads
# --------------------------------------------------------------------------- #

def _step_line(steps: list[dict], i: int) -> str:
    step = steps[i]
    turn = f" [{step['turn']}]" if step["turn"] else ""
    after = f", then {step['metres']} m" if step["metres"] else ""
    return f"{i + 1}. {step['words']}{turn}{after}"


def facts(trip: GuidedTrip, clock) -> list[str]:
    """Where the trip goes and its turns, as lines for "Now", each with where it's from. ``clock``: a time in their
    zone. Unreadable is left out, never guessed."""
    try:
        client = presence._client()
        to, route = _get(client, _to_key(trip.user_id)), _get(client, _route_key(trip.user_id))
    except redis.RedisError:
        return []

    def at(when: float) -> str:
        return clock(datetime.fromtimestamp(when, timezone.utc))

    now = time.time()
    if trip.step_text is None:
        return [f"- You sent Maps to {to['name']} at {at(to['at'])}."] if to is not None and not _gone(to, now) else []
    if not _known(to, now):
        if to is not None and not _gone(to, now):
            return [f"- You sent Maps to {to['name']} at {at(to['at'])}, but it went on with the trip it had. Where "
                    "that one goes isn't known here, so there are no directions of Google's for it."]
        return ["- Where this trip goes isn't known here (there's no record of you sending Maps there), so "
                "there are no directions of Google's for it: only what Maps shows."]
    out = [f"- It goes to {to['name']}, {MOVING.get(to['mode'], to['mode'])} (you sent Maps there at {at(to['at'])})."]
    if route is None or route["to_at"] != to["at"]:
        return [*out, "- Google's directions for it haven't come yet."]
    if not route["steps"]:
        return [*out, f"- Google's directions for it couldn't be read at {at(route['read_at'])}: {route['why']}."]
    steps, here = route["steps"], _at(route, trip.step_seq, trip.step_text)
    from_where = f"Google's directions, read at {at(route['read_at'])} from where they stood"
    if route["way_out"] and route["step"] == trip.step_seq:
        from_where += f" (from there the route sets off {route['way_out']})"
    if here is not None:
        out.append(f"- {from_where}. The step Maps is at is number {here + 1} of these:")
        first = here
    elif _arriving(to, trip.step_text):
        out.append(f"- {from_where}. Maps' step now is the destination itself; the last of these is:")
        first = len(steps) - 1
    else:
        out.append(f'- {from_where}. They differ from what Maps shows: no single one of them is Maps\' step '
                   f'"{trip.step_text}", so which way that one turns isn\'t known from these:')
        first = max((i for i in route["at"].values()), default=-1) + 1
        first = min(first, len(steps) - 1)
    shown = range(first, min(first + AHEAD, len(steps)))
    out += [f"  - {_step_line(steps, i)}" for i in shown]
    if left := len(steps) - (shown[-1] + 1):
        out.append(f"  - and {left} more after {'it' if len(shown) == 1 else 'those'}.")
    return out
