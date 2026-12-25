"""The turns of a trip she's guiding (services/guidance.py), as facts beside what Maps' notification shows, which on
foot is often a bare street name with no left or right: Google's route from where they stand to where the trip goes.

- Where it goes comes from her own ``navigate_to`` (``going``), and only for the Maps trip that followed it
  (``reported``, from the phone's navigation reports). A trip they started in Maps themselves has no known
  destination, and that's what she reads: never a guess.
- The route is read (``keep``, a background thread of workers/guidance.py) when the trip starts and for a new
  destination. One the phone follows by its own GPS stays, whatever Maps shows, until the phone says they've left it
  (``GuidancePlace.left``: away from its line, or walking back along it): then another one is read from where they are,
  and it says so to her (``left``). Couldn't it be read, the one there was stays and it's tried again while they're off
  it. On any other trip it's read again when a step that stayed doesn't fit it (a reroute).
- It can differ from the one Maps is on. Each Maps step is matched to one of its steps by Maps' words
  (``match``: Google's own field for the turn is kept beside them, no reading of words for a left or right). With no
  single fit both are shown and said to differ.
- One step fits at a time and only forward, so the same street twice on a route is two steps.
- On foot the route's own line is kept with its steps and served to the phone (``for_phone``), which places itself on
  it by its GPS (PLAN_GPS_GUIDANCE.md) and times her lines by that. Only the phone knows where they are: it says which
  step they're on, and when its GPS can't tell (``placed``). ``way`` is which of the two a trip goes by now.
- It also says how far the next turn is and which way they go along the route (``GuidanceWhere``); she reads that as
  facts, with how old and how exact it is (``_where``). Ahead and behind are by the way they last walked, measured
  against the route's line. The compass says where the phone points, so on a guided trip it's never used for them.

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
from app.services import google_maps, phone_state, presence

log = logging.getLogger(__name__)

TTL_SECONDS = 2 * 3600  # from the last thing heard of the trip
TOOK_OVER_SECONDS = 30  # Maps was on another trip when she sent it here: a step this soon after is the new trip's
COMING_SECONDS = 30  # a route still being read holds Maps' words back this long at most (the slowest reading there is)
GONE_SECONDS = 60  # no trip shown for longer: a later one is another trip (a shorter gap is a reroute's blink)
WINDOW = 3  # how many of the route's coming steps a Maps step is looked for in
AHEAD = 4  # steps shown to her: the one Maps is at and what follows, or the first ones
LEAST_LETTERS = 3  # Maps' words shorter than this say too little to find a step by
OLD_SECONDS = 30  # a place on the route older than this (some 40 m of walking) says nothing of where they are now
ROUGH_M = 50  # a position that may be further out than this could begin the route on another street
ROUGH_WAIT_SECONDS = 12  # a better one is asked for this long; then the best there was is used all the same
ROUGH_PAUSE_SECONDS = 1.5
AGAIN_SECONDS = (5, 10, 20, 40)  # another route that couldn't be read is tried again after this long, while they're off it
FOLLOWED = ("walk",)  # the ways of going whose line the phone gets (the owner's order: walking first)
MOVING = {"walk": "walking", "drive": "driving", "two_wheeler": "two-wheeler", "bicycle": "cycling",
          "transit": "transit"}


def _to_key(user_id) -> str:
    return f"guidance:to:{user_id}"


def _route_key(user_id) -> str:
    return f"guidance:route:{user_id}"


def _place_key(user_id) -> str:
    return f"guidance:place:{user_id}"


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
            client.delete(_route_key(user_id), _place_key(user_id), *([_to_key(user_id)] if trip_over else []))
    except redis.RedisError:
        log.warning("trip_route: a trip's route couldn't be wiped (it goes by itself)")


# --------------------------------------------------------------------------- #
# Whether the phone follows the route, and where on it
# --------------------------------------------------------------------------- #

def _lined(route: dict) -> bool:
    return sum(len(s.get("points") or ()) for s in route["steps"]) >= 2


def _can_follow(to: dict, state: phone_state.PhoneState | None) -> bool:
    return to["mode"] in FOLLOWED and state is not None and state.get("follows_routes") is True


def way(user_id: uuid.UUID, state: phone_state.PhoneState | None, since: float) -> tuple[str, str | None]:
    """What a guided trip goes by now, and the route her lines are for: ``("route", id)`` the phone's own place on it;
    ``("maps", id)`` what Maps shows, while the phone can't place itself on it; ``("coming", None)`` it's being read;
    ``("maps", None)`` there's none to follow. ``since``: when she began guiding. Raises when Redis can't be read."""
    client, now = presence._client(), time.time()
    to, route = _get(client, _to_key(user_id)), _get(client, _route_key(user_id))
    if to is None or not _can_follow(to, state):
        return "maps", None
    if not _known(to, now):
        # Just sent there: what Maps still shows is the trip before.
        return ("coming" if to.get("seen_at") is None and now - to["at"] <= TOOK_OVER_SECONDS else "maps"), None
    if route is None or route["to_at"] != to["at"]:
        return ("coming" if now - max(to["seen_at"], since) <= COMING_SECONDS else "maps"), None
    if not _lined(route):
        return "maps", None
    place = _get(client, _place_key(user_id))
    lost = place is not None and place["route"] == route["id"] and place["by"] == "maps"
    return "maps" if lost else "route", route["id"]


def placed(user_id: uuid.UUID, *, route: str, step: int, by: str, where: dict | None = None,
           left: str | None = None) -> bool:
    """The phone's own word on where on the route they are (``where``: schemas ``GuidanceWhere``; the last one stays
    while its GPS can't tell), and that they've left it. True when what the trip goes by changed, or is to."""
    client = presence._client()
    try:
        if client is None:
            return False
        was, now = _get(client, _place_key(user_id)), time.time()
        place = {"route": route, "step": step, "by": by, "at": now}
        if where is not None:
            place["where"] = {**where, "step": step, "at": now - where["age_s"]}
        elif was is not None and was["route"] == route and "where" in was:
            place["where"] = was["where"]
        before = was if was is not None and was["route"] == route else {}
        if left is not None:
            place["left"] = {"why": left, "at": (before.get("left") or {}).get("at", now)}
        client.set(_place_key(user_id), json.dumps(place), ex=TTL_SECONDS)
    except redis.RedisError:
        log.warning("trip_route: a place on the route couldn't be kept")
        return False
    return by != before.get("by", "gps") or (left is not None and "left" not in before)


def _place(client, user_id: uuid.UUID, route: dict) -> dict | None:
    place = _get(client, _place_key(user_id))
    return place if place is not None and place["route"] == route["id"] else None


def steps(user_id: uuid.UUID, route_id: str) -> tuple[list[str], int] | None:
    """What each step of that route is (the destination last), and the one they were last on. None: it isn't there."""
    client = presence._client()
    try:
        to, route = _get(client, _to_key(user_id)), _get(client, _route_key(user_id))
        if to is None or route is None or route["id"] != route_id:
            return None
        place = _place(client, user_id, route)
    except redis.RedisError:
        return None
    return [*(s["main"] for s in route["steps"]), to["name"]], place["step"] if place else 0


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


def _at(route: dict, seq: int, text: str | None, place: dict | None = None) -> int | None:
    """Where on the route a step of the trip is: as kept when it stayed, else looked for past the ones before, and
    not behind where the phone last placed them."""
    kept = {int(k): v for k, v in route["at"].items()}
    if seq in kept:
        return kept[seq]
    after = max((i for s, i in kept.items() if s < seq), default=-1)
    return match(route["steps"], text, max(after, place["step"] - 1 if place else -1))


def here(user_id: uuid.UUID, route_id: str, seq: int, text: str | None) -> int | None:
    """The step of the route that the Maps step a trip is at stands for (the destination: one past the last), kept so
    the next ones are looked for past it."""
    client = presence._client()
    try:
        to, route = _get(client, _to_key(user_id)), _get(client, _route_key(user_id))
        if to is None or route is None or route["id"] != route_id:
            return None
        found = _at(route, seq, text, _place(client, user_id, route))
        if found is None:
            return len(route["steps"]) if _arriving(to, text) else None
        _keep_at(client, user_id, route, seq, found)
    except redis.RedisError:
        return None
    return found


def _keep_at(client, user_id: uuid.UUID, route: dict, seq: int, found: int) -> None:
    if str(seq) not in route["at"]:
        _edit(client, _route_key(user_id), lambda r: r and (
            {**r, "at": {**r["at"], str(seq): found}} if r["read_at"] == route["read_at"] else r))


def _arriving(to: dict, text: str | None) -> bool:
    return _fits(text, to["name"])


# --------------------------------------------------------------------------- #
# Reading the route
# --------------------------------------------------------------------------- #

def wanted(user_id: uuid.UUID) -> bool:
    """A known destination that has no route yet, or whose route they've left: read at once, not when the step has
    stayed."""
    client, now = presence._client(), time.time()
    try:
        to, route = _get(client, _to_key(user_id)), _get(client, _route_key(user_id))
        if not _known(to, now):
            return False
        return route is None or route["to_at"] != to["at"] or _left(client, user_id, route, now) is not None
    except redis.RedisError:
        return False


def _left(client, user_id: uuid.UUID, route: dict, now: float) -> dict | None:
    """The phone's word that they've left this route, when another one is to be read now."""
    place, failed = _place(client, user_id, route), route.get("failed")
    if place is None or "left" not in place or place["by"] != "gps" or now - place["at"] > OLD_SECONDS:
        return None
    if failed and now < failed["at"] + AGAIN_SECONDS[min(failed["tries"], len(AGAIN_SECONDS)) - 1]:
        return None
    return {"off_m": place["where"]["off_m"] if "where" in place else None, **place["left"]}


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
    left = None
    if route is not None and route["to_at"] == to["at"]:
        left = _left(client, user_id, route, time.time())
    if left is None and route is not None and route["to_at"] == to["at"]:
        found = _at(route, seq, text, _place(client, user_id, route))
        if found is not None:
            _keep_at(client, user_id, route, seq, found)
            return False
        if route["step"] == seq or _arriving(to, text):
            return False
        if _lined(route) and _can_follow(to, phone_state.read(user_id)):
            return False  # the phone follows this one: Maps' words don't take it away
    read = _read(user_id, conversation_id, trip_id, seq, to, left)
    with SessionLocal() as db:
        trip = db.get(GuidedTrip, trip_id)
        if trip is None or trip.status != "on":
            return False  # over while it was read: nothing is kept
        revision = trip.revision
    if (now_to := _get(client, _to_key(user_id))) is None or now_to["at"] != to["at"]:
        return True
    if left is not None and not _lined(read):
        # The one they left is still the best there is: they may come back to it.
        tries = (route.get("failed") or {}).get("tries", 0) + 1
        _edit(client, _route_key(user_id), lambda r: r and (
            {**r, "failed": {"at": time.time(), "tries": tries, "why": read["why"] or "Google gave no line to follow"}}
            if r["id"] == route["id"] else r))
        return False
    found = match(read["steps"], text)
    if found is not None:
        read["at"][str(seq)] = found
    client.set(_route_key(user_id), json.dumps(read), ex=TTL_SECONDS)
    guidance.tell_phone(user_id, trip_id, revision)  # the line it follows is another one, or gone
    guidance.wake()  # her lines for it are written now
    return True


def _position(user_id: uuid.UUID, conversation_id: uuid.UUID):
    """Where they stand, for a route to begin at. The first position after a pause can be 100 m out, with a good one
    seconds behind it (a real walk, 2026-12-25): a rough one is asked for again."""
    from app.services import phone_actions

    until = time.monotonic() + ROUGH_WAIT_SECONDS
    best = None
    while True:
        here = phone_actions.act(user_id, conversation_id, "get_position", {}, quiet=True)
        if here.point is None:
            return best or here
        if best is None or (here.accuracy_m or 0) <= (best.accuracy_m or 0):
            best = here
        if (best.accuracy_m or 0) <= ROUGH_M or time.monotonic() + ROUGH_PAUSE_SECONDS >= until:
            return best
        time.sleep(ROUGH_PAUSE_SECONDS)


def _read(user_id: uuid.UUID, conversation_id: uuid.UUID, trip_id: uuid.UUID, seq: int, to: dict,
          left: dict | None = None) -> dict:
    """``left``: they left the route before this one, and how."""
    from app.services import guidance, phone_actions

    began = time.time()
    read = {"id": uuid.uuid4().hex, "to_at": to["at"], "read_at": began, "step": seq, "steps": [], "at": {}, "why": None, "way_out": None,
            "metres": None, "seconds": None, "left": left}
    here = _position(user_id, conversation_id)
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
                facing = bearing.walked(here.heading)
                read["way_out"] = (bearing.relative(facing, route.start_bearing) if facing is not None
                                   else bearing.compass_name(route.start_bearing))
        if not read["steps"] and read["why"] is None:
            read["why"] = "Google gave no route with steps from there"
    guidance.note({"op": "route", "trip": str(trip_id), "step": seq, "ok": bool(read["steps"]),
                   "left": left and left["why"], "steps": len(read["steps"]), "position_ms": round((placed_at - began) * 1000),
                   "accuracy_m": here.accuracy_m and round(here.accuracy_m),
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
    if not _lined(route):
        return None
    return {"id": route["id"], "steps": [{k: s[k] for k in ("words", "turn", "metres", "points")}
                                         for s in route["steps"]]}


# --------------------------------------------------------------------------- #
# What she reads
# --------------------------------------------------------------------------- #

def _step_line(steps: list[dict], i: int) -> str:
    step = steps[i]
    turn = f" [{step['turn']}]" if step["turn"] else ""
    after = f", then {step['metres']} m from there to the next" if step["metres"] else ""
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
    steps, found = route["steps"], _at(route, trip.step_seq, trip.step_text)
    from_where = f"Google's directions, read at {at(route['read_at'])} from where they stood"
    if route["way_out"] and route["step"] == trip.step_seq:
        from_where += f" (from there the route sets off {route['way_out']})"
    if found is not None:
        out.append(f"- {from_where}. The step Maps is at is number {found + 1} of these:")
        first = found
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


def _where(route: dict, to: dict, place: dict, clock) -> str | None:
    """Where they are along the route and which way they go, by the phone's last word on it; once that's old
    (``OLD_SECONDS``: GPS too poor since, or the phone not heard from), only that it isn't known, and which turn was
    next then. None: it hasn't said."""
    where, steps = place.get("where"), route["steps"]
    if where is None or not 0 <= where["step"] < len(steps):
        return None
    ago = max(0, round(time.time() - where["at"]))
    on, metres = where["step"], where["to_turn_m"]
    if on + 1 < len(steps):
        ahead = steps[on + 1]
        target = f"step {on + 2} ({ahead['main']}" + (f" [{ahead['turn']}])" if ahead["turn"] else ")")
    else:
        target = f"the destination ({to['name']})"
    at = clock(datetime.fromtimestamp(where["at"], timezone.utc))
    if ago > OLD_SECONDS:
        return (f"their place on the route now isn't known: the last good GPS position from their phone is from {at}, {ago} s ago. "
                f"What came next on the route then was {target}; they may have passed it since.")
    when = f"At {at} ({ago} s ago"
    when += ("; its last good position, GPS is too poor since)" if place["by"] == "maps"
             else f"; good to about {where['accuracy_m']} m)")
    # By Maps' distance (GPS too poor) her lines go on whatever this says.
    by_gps = place["by"] == "gps"
    # The way out's line is said wherever they are.
    unsaid = "None of your lines but step 1's is said" if on == 0 else "None of your lines is said"
    if not where["on_route"]:
        return (f"{when} their phone's GPS had them off the route, about {where['off_m']} m from its line. Which way "
                "they go there isn't known." + (f" {unsaid} until they're back on it." if by_gps else "")
                + _being_read(route, place, clock))
    made = f"; the turn of step {on + 1} was {where['since_turn_m']} m behind them" if on else ""
    late = " A stop or turning round shows in this only 20 s to a minute later."
    if where["going"] == "with":
        return (f"{when} their phone's GPS had them walking along the route the right way: {target} was {metres} m "
                f"ahead of them{made}.{late}")
    if where["going"] == "against":
        return (f"{when} their phone's GPS had them walking back along the route, the wrong way: {target} was {metres} m "
                "behind them (its left or right is for someone coming along the route)."
                + (f" {unsaid} while they walk back." if by_gps else "") + late + _being_read(route, place, clock))
    out = (f"{when} their phone's GPS had them standing still, for at least {where['still_s']} s by then."
           if where["going"] == "stopped" and where["still_s"] is not None
           else f"{when} their phone's GPS couldn't tell whether they walk or stand.")
    if where["walked"] == "with":
        return f"{out} They last walked along the route the right way; going on that way, {target} is {metres} m ahead{made}."
    if where["walked"] == "against":
        return (f"{out} They last walked back along the route, the wrong way; from the way they walked, {target} is "
                f"{metres} m behind them.")
    return (f"{out} Along the route, {target} is {metres} m on{made}. Which of their directions that is, ahead, behind, "
            "left or right, isn't known until they've walked some 15 s.")


def _being_read(route: dict, place: dict, clock) -> str:
    """What's done about it, once the phone says they've left the route."""
    if "left" not in place or place["by"] != "gps":
        return ""
    if (failed := route.get("failed")) is not None:
        at = clock(datetime.fromtimestamp(failed["at"], timezone.utc))
        return (f" New directions from where they are couldn't be read at {at}: {failed['why']}. It's tried again while "
                "they're off this way.")
    return " New directions from where they are are being read now; the lines for those are written when they're here."


def _after(route: dict, clock) -> str | None:
    """How they left the route before this one."""
    if (left := route.get("left")) is None:
        return None
    at = clock(datetime.fromtimestamp(left["at"], timezone.utc))
    if left["why"] == "against":
        return f"at {at} their phone's GPS had them turned round on it, walking back the way they'd come"
    far = f", about {left['off_m']} m from its line" if left["off_m"] is not None else ""
    return f"at {at} their phone's GPS had them off it{far}"


def left_before(user_id: uuid.UUID, route_id: str, clock) -> str | None:
    """How they left the way they were on when this route was read. None: it's the trip's first, or it isn't there."""
    try:
        route = _get(presence._client(), _route_key(user_id))
    except redis.RedisError:
        return None
    return _after(route, clock) if route is not None and route["id"] == route_id else None


def whereabouts(trip: GuidedTrip, clock) -> list[str]:
    """The same by itself, for her tools' answers. Empty: this trip has no route they're followed on, or it isn't
    known."""
    try:
        client = presence._client()
        to, route = _get(client, _to_key(trip.user_id)), _get(client, _route_key(trip.user_id))
        if to is None or route is None or route["id"] != trip.route_id:
            return []
        place = _place(client, trip.user_id, route)
    except redis.RedisError:
        return []
    line = _where(route, to, place, clock) if place is not None else None
    return [f"On the trip you're guiding: {line}"] if line else []


def directions(trip: GuidedTrip, clock, lines: dict[int, list[str]], waiting: set[int], *,
               whole: bool) -> list[str] | None:
    """The same for a trip whose route her lines are for: its steps by number, each with her ``lines`` on it.
    ``whole``: every step, for writing them; else from the one they're on. ``waiting``: steps with a line still to be
    said. None: the route can't be read."""
    try:
        client = presence._client()
        to, route = _get(client, _to_key(trip.user_id)), _get(client, _route_key(trip.user_id))
        if to is None or route is None or route["id"] != trip.route_id:
            return None
        place = _place(client, trip.user_id, route)
    except redis.RedisError:
        return None

    def at(when: float) -> str:
        return clock(datetime.fromtimestamp(when, timezone.utc))

    steps, on = route["steps"], place["step"] if place else 0
    way_out = f" (it sets off {route['way_out']}" if route["way_out"] and on == 0 else ""
    if way_out:
        way_out += ")" if route["way_out"] in bearing.COMPASS else ", seen from the way they were walking then)"
    after = f". They'd left the way before this one: {left}" if (left := _after(route, clock)) else ""
    told = _where(route, to, place, clock) if place is not None else None
    if told:
        where = "The way itself"
    elif place is None:
        where = "It hasn't said yet which step they're on"
    elif on == 0:
        where = f"At {at(place['at'])} it had them on step 1"
    else:
        where = f"At {at(place['at'])} it had them past the turn of step {on + 1}"
    if not told and place is not None and on + 1 < len(steps):
        where += f", with step {on + 2} next"
    follows = ("Their phone follows these by its own GPS and says each of your lines at its distance from that step"
               if trip.guided_by == "route" else
               "Their phone's GPS is too poor to follow these right now: until it can again, your lines go by the "
               "step and the distance Maps shows, and Maps' own words stand in for a step without one")
    out = [f"- It goes to {to['name']}, {MOVING.get(to['mode'], to['mode'])} (you sent Maps there at {at(to['at'])}).",
           *([f"- Where they are: {told}"] if told else []),
           f"- Google's directions, read at {at(route['read_at'])} from where they stood{after}. {follows}. {where}:"]
    end = len(steps)  # the destination, numbered after the last step
    shown = range(end + 1) if whole else range(min(on, end), min(on + AHEAD, end + 1))
    for i in shown:
        out.append((f"  - {_step_line(steps, i)}" if i < end else f"  - {end + 1}. {to['name']}: where it ends")
                   + (way_out if i == 0 else "") + (" (behind them)" if i < on else ""))
        out += [f"    - {line}" for line in lines.get(i, ())]
    if left := end - shown[-1]:
        kept = sum(i > shown[-1] for i in waiting)
        out.append(f"  - and {left} more after {'it' if len(shown) == 1 else 'those'}"
                   + (f", {kept} of them with a line of yours waiting." if kept else "."))
    return out
