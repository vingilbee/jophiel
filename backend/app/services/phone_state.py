"""What the user's phone says about itself, kept as its latest value (docs/MIND_ARCHITECTURE.md, "Her phone").

The phone reports what it knows (screen, battery, charging, headphones, network, do not disturb, ringer, motion, a
named place) in its ``sense`` frames while the app is open and over ``PUT /api/phone/state`` when it isn't. Each
report is partial: only the fields it sends change. Kept in Redis per user, one hash field per state field, with
when its value began (``since``) and when it was last confirmed (``as_of``): latest values only, never a history
(transitions worth remembering are memory's, not this store's).

Two readers, one state: her phone source (services/mind_phone.py) ticks her background mind from it, and the "Now"
of every evaluation of her mind (services/mind_turn.py) shows it. Whether the app is open comes from presence
(services/presence.py), read at the same time.

Facts the phone reports about itself: descriptive only. Nothing here authorizes anything or decides what she does.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import redis

from app.core.config import get_settings
from app.services import presence

log = logging.getLogger(__name__)

FIELDS = ("screen", "locked", "battery", "charging", "headphones", "network", "wifi_name", "dnd", "ringer",
          "motion", "place", "media", "navigation", "messages_on", "control_on", "says_lines",
          "follows_routes")
USERS_KEY = "phone_state:users"
MIND_WAKEUPS = "macrovision:mind:wakeups"  # the mind worker's queue (workers/runner.py): a change ticks at once
WRITE_TRIES = 5  # a report's compare-and-write, retried when another report changed the hash under it
CONVERSATION = "_conversation"  # the conversation the phone app is in (where her lines go)
# Where in the track what's playing was (``position_ms`` / ``duration_ms`` with when it was observed): kept beside
# ``media``, never in it, so a position moving never changes what's playing, its ``since`` or a change's key.
POSITION = "_media_position"
POSITION_KEYS = ("position_ms", "duration_ms")
ZONE = "_zone"  # the IANA time zone the phone app reported
AWAY = "away"  # ``place``: the phone confirmed they're at none of their named places (None: where isn't known)


def _key(user_id: uuid.UUID | str) -> str:
    return f"phone_state:{user_id}"


def _client() -> redis.Redis | None:
    return presence._client()


@dataclass
class Value:
    value: Any
    since: float  # when it became this value
    as_of: float  # when the phone last confirmed it


@dataclass
class PhoneState:
    """One user's phone as last reported. ``reported_at``: the newest report; ``app``/``voice``: from presence
    (``app`` None: unknown)."""

    values: dict[str, Value] = field(default_factory=dict)
    # Where in the track (``position_ms``, ``duration_ms``, ``at``: when observed), from the latest media report
    # that had it; None when it didn't (or nothing plays).
    media_position: dict | None = None
    reported_at: float | None = None
    conversation_id: uuid.UUID | None = None
    zone: str | None = None
    app: str | None = None
    voice: bool = False

    def get(self, name: str) -> Any:
        entry = self.values.get(name)
        return entry.value if entry is not None else None

    def since(self, name: str) -> float | None:
        entry = self.values.get(name)
        return entry.since if entry is not None else None


def _observed(observed_at: datetime | None, now: float) -> float:
    """When the phone saw it. A time in the future (a clock ahead) is taken as now; a late one keeps its own time,
    however late, so the ordering check still sees it as older than what's already in."""
    if observed_at is None:
        return now
    at = observed_at.timestamp() if observed_at.tzinfo else observed_at.replace(tzinfo=timezone.utc).timestamp()
    return min(at, now)


def _merge(stored: dict, fields: dict, at: float, confirm: frozenset[str] = frozenset(),
           confirm_at: float = 0.0, position: dict | None = None) -> tuple[dict, list[str]]:
    """The hash fields to write for one report over what's stored, and the state fields whose value changed.
    ``confirm``: fields the phone is watching live (it sends only changes), so what it didn't send this time still
    holds as of ``confirm_at``. ``position``: where in the track, from a media report (``_split_position``)."""
    updates, changed = {}, []
    for name, value in fields.items():
        if name not in FIELDS:
            continue
        old = _load(stored.get(name))
        if old is not None and old.value == value:
            updates[name] = json.dumps({"value": value, "since": old.since, "as_of": max(old.as_of, at)})
            continue
        if old is not None and at < old.as_of:
            continue  # an older observation arriving after a newer one: the newer stands
        updates[name] = json.dumps({"value": value, "since": at, "as_of": at})
        changed.append(name)
    for name in confirm:
        if name in FIELDS:
            old = _load(stored.get(name))
            if name not in updates and old is not None and old.as_of < confirm_at:
                updates[name] = json.dumps({"value": old.value, "since": old.since, "as_of": confirm_at})
    if position is not None:
        # A media report: its position replaces the last one (none in it: no position known), unless it's older.
        old = _position(stored.get(POSITION))
        if old is None or at >= old["at"]:
            updates[POSITION] = json.dumps({**position, "at": at} if position else None)
    return updates, changed


def _split_position(fields: dict) -> tuple[dict, dict | None]:
    """A report's fields with the position taken out of what's playing, and that position (``{}``: a media report
    without one; None: no media in this report)."""
    if "media" not in fields:
        return fields, None
    media = fields["media"]
    if not isinstance(media, dict):
        return fields, {}
    position = {k: media[k] for k in POSITION_KEYS if media.get(k) is not None}
    rest = {k: v for k, v in media.items() if k not in POSITION_KEYS}
    return {**fields, "media": rest}, position


def _position(raw) -> dict | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("at"), (int, float)):
        return None
    return data


def _write(client: redis.Redis, key: str, fields: dict, at: float, extra: dict,
           confirm: frozenset[str], confirm_at: float) -> list[str]:
    """Compare and write in one transaction: two reports at once (the socket and the REST endpoint) can't both read
    the same state and then land in the wrong order. Retried when the hash changed under it."""
    fields, position = _split_position(fields)
    for _ in range(WRITE_TRIES):
        with client.pipeline() as pipe:
            try:
                pipe.watch(key)
                updates, changed = _merge(_decoded(pipe.hgetall(key) or {}), fields, at, confirm, confirm_at,
                                          position)
                pipe.multi()
                pipe.hset(key, mapping={**updates, **extra})
                pipe.expire(key, int(get_settings().phone_state_keep_hours * 3600 * 7))
                pipe.execute()
                return changed
            except redis.WatchError:
                continue
    raise redis.WatchError(f"{key} kept changing")


def report(user_id: uuid.UUID | str, fields: dict, *, conversation_id: uuid.UUID | None = None,
           zone: str | None = None, observed_at: datetime | None = None,
           confirm: frozenset[str] = frozenset(), now: float | None = None) -> list[str]:
    """Record what the phone reported (only the fields given; unknown names ignored). Returns the fields whose
    value changed. A change wakes the mind worker so her phone source ticks now, not at its next heartbeat. No Redis:
    nothing is kept, and nothing changed.

    ``confirm``: the fields the phone has sent over this socket since the app last went live (on screen or a
    call), which it now watches and sends only when they change; each is confirmed as of now, even by a frame that
    carries none. Only those: a field stored from before (yesterday's place, when the phone came back without a
    location reading) stays as old as it is. A background report confirms only the fields it sends. ``_reported_at`` is
    only when the phone was last in touch, never how current a reading is: that's each field's ``as_of``."""
    client = _client()
    if client is None:
        return []
    now = time.time() if now is None else now
    at = _observed(observed_at, now)
    extra = {"_reported_at": json.dumps(now)}
    if conversation_id is not None:
        extra[CONVERSATION] = json.dumps(str(conversation_id))
    if zone:
        extra[ZONE] = json.dumps(zone)
    try:
        changed = _write(client, _key(user_id), fields, at, extra, confirm, now)
        client.hset(USERS_KEY, str(user_id), json.dumps(now))
        if "control_on" in changed and fields.get("control_on") is False:
            # Phase 9: the master switch or Phone control went off: her short-term screen memory goes at once.
            from app.services import phone_control
            phone_control.wipe(user_id, client=client)
        if "navigation" in changed:
            # Her wakes on the trip (come_back_to on="navigation") come when it moves on, not on a clock.
            from app.services import navigation_wakes
            navigation_wakes.changed(user_id, fields.get("navigation"), since=at, client=client)
            # A trip she's guiding: its worker reads this state at once (services/guidance.py).
            from app.services import guidance, trip_route
            trip_route.reported(user_id, fields.get("navigation"), at, client)
            guidance.wake(client)
        if changed:
            client.rpush(MIND_WAKEUPS, "phone")
            client.ltrim(MIND_WAKEUPS, -100, -1)
    except redis.RedisError:
        log.warning("phone_state: could not record a report for user %s", user_id)
        return []
    return changed


def _decoded(stored: dict) -> dict:
    return {k.decode() if isinstance(k, bytes) else k: v for k, v in stored.items()}


def _load(raw) -> Value | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return Value(data["value"], float(data["since"]), float(data["as_of"]))
    except (TypeError, ValueError, KeyError):
        return None


def read(user_id: uuid.UUID | str, *, now: float | None = None) -> PhoneState | None:
    """The phone as last reported, with the app's state from presence. None when nothing was ever reported (or
    Redis can't be read: unknown, not "nothing")."""
    client = _client()
    if client is None:
        return None
    try:
        stored = client.hgetall(_key(user_id)) or {}
    except redis.RedisError:
        return None
    stored = _decoded(stored)
    if not stored:
        return None
    state = PhoneState()
    for name in FIELDS:
        entry = _load(stored.get(name))
        if entry is not None:
            state.values[name] = entry
    if isinstance(state.get("media"), dict):
        state.media_position = _position(stored.get(POSITION))
    try:
        state.reported_at = float(json.loads(stored["_reported_at"])) if "_reported_at" in stored else None
        state.conversation_id = uuid.UUID(json.loads(stored[CONVERSATION])) if CONVERSATION in stored else None
        state.zone = json.loads(stored[ZONE]) if ZONE in stored else None
    except (TypeError, ValueError):
        pass
    app = presence.phone_app(user_id, now=now)
    if app is not None:
        state.app, state.voice = app["app"], app["voice"]
    return state


def users(*, now: float | None = None) -> list[uuid.UUID]:
    """Users whose phone reported within PHONE_STATE_KEEP_HOURS (the ones her phone source ticks for)."""
    client = _client()
    if client is None:
        return []
    now = time.time() if now is None else now
    keep = get_settings().phone_state_keep_hours * 3600
    try:
        rows = client.hgetall(USERS_KEY) or {}
    except redis.RedisError:
        return []
    out = []
    for raw_id, raw_at in rows.items():
        try:
            user_id = uuid.UUID(raw_id.decode() if isinstance(raw_id, bytes) else raw_id)
            if now - float(json.loads(raw_at)) <= keep:
                out.append(user_id)
        except (TypeError, ValueError):
            continue
    return out


# --------------------------------------------------------------------------- #
# How it reads: the same words for her ticks and her "Now".
# --------------------------------------------------------------------------- #

def span(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    hours, minutes = divmod(seconds // 60, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes and hours < 6 else f"{hours} h"
    return f"{hours // 24} d"


def battery_band(level: int | None, charging: bool | None) -> str | None:
    """The battery as news reads it: a change of band is news, a percent is not."""
    if level is None:
        return None
    if level >= 100 or (charging and level >= 95):
        return "full"
    if level <= 5:
        return "almost empty"
    if level <= 10:
        return "very low"
    if level <= 20:
        return "low"
    return "ok"


_APP = {"open": "open on their screen", "background": "in the background (connected, not on screen)",
        "closed": "closed"}
_MOTION = {"still": "still", "walking": "walking", "running": "running", "cycling": "cycling",
           "vehicle": "in a vehicle"}


STALE_SECONDS = 30 * 60  # a reading the phone hasn't confirmed for this long is said to be old


def lines(state: PhoneState, now: float) -> list[str]:
    """What the phone says now, a line per thing known, each with how long it's been so, and when the phone hasn't
    confirmed it for STALE_SECONDS, how old it is (never an old reading as if it were now)."""
    out = []

    def line(text: str, *names: str) -> None:
        confirmed = [state.values[n].as_of for n in names if n in state.values]
        age = now - min(confirmed) if confirmed else 0
        suffix = (f"; last confirmed {span(age)} ago, may no longer be true" if age >= STALE_SECONDS else "")
        out.append(f"{text}{suffix}.")

    if state.app is not None:
        out.append(f"- The Jophiel app: {_APP.get(state.app, state.app)}"
                   + ("; a voice call with you is on." if state.voice else "."))

    def held(name: str) -> str:
        since = state.since(name)
        return f" (for {span(now - since)})" if since is not None else ""

    screen, locked = state.get("screen"), state.get("locked")
    if screen is not None or locked is not None:
        parts = []
        if screen is not None:
            parts.append(f"screen {screen}{held('screen')}")
        if locked is not None:
            parts.append(("locked" if locked else "unlocked") + held("locked"))
        line(f"- Phone: {', '.join(parts)}", "screen", "locked")
    level, charging = state.get("battery"), state.get("charging")
    if level is not None or charging is not None:
        text = f"- Battery: {level}%" if level is not None else "- Battery: level unknown"
        if charging is not None:
            text += (", charging" if charging else ", not charging") + held("charging")
        line(text, "battery", "charging")
    if state.get("headphones") is not None:
        line("- Headphones: " + ("connected" if state.get("headphones") else "none") + held("headphones"), "headphones")
    network = state.get("network")
    if network is not None:
        name = state.get("wifi_name")
        what = {"wifi": f'Wi-Fi "{name}"' if name else "Wi-Fi", "cellular": "mobile data", "none": "no network"}
        line(f"- Network: {what.get(network, network)}{held('network')}",
             *(("network", "wifi_name") if network == "wifi" and name else ("network",)))
    if state.get("dnd") is not None or state.get("ringer") is not None:
        parts = []
        if state.get("dnd") is not None:
            parts.append("Do Not Disturb " + ("on" if state.get("dnd") else "off"))
        if state.get("ringer") is not None:
            parts.append(f"ringer {state.get('ringer')}")
        line(f"- {', '.join(parts)}", "dnd", "ringer")
    if "motion" in state.values:
        motion = state.get("motion")
        line(f"- Moving: {_MOTION.get(motion, motion) if motion else 'unknown'}{held('motion')}", "motion")
    if "place" in state.values:
        place = state.get("place")
        what = "unknown" if place is None else "none of their named places" if place == AWAY else place
        line(f"- Place: {what}{held('place')}", "place")
    media = state.get("media")
    if isinstance(media, dict):
        line(f"- Media: {now_playing(media, state.media_position, now)}{held('media')}", "media")
    navigation = state.get("navigation")
    if isinstance(navigation, dict):
        line(f"- Maps trip under way{held('navigation')}: {trip(navigation)}", "navigation")
    if state.get("messages_on") is False:
        line("- Their Messages switch is off: your replies and drafts to other people are paused", "messages_on")
    if state.get("control_on") is False:
        line("- Phone control is switched off: you can't use their phone's screen", "control_on")
    return out


def _short(value: Any, limit: int = 80) -> str:
    words = " ".join(str(value or "").split())
    return words if len(words) <= limit else words[: limit - 1] + "…"


def now_playing(media: dict, position: dict | None = None, now: float | None = None) -> str:
    """What's playing, in words ("playing 'Song' by Artist on Spotify"), and where in the track it was when the
    phone reported it, when the report said ("at 0:03 of 2:45, reported 5 s ago"): as reported, never extrapolated."""
    title, artist, app = _short(media.get("title")), _short(media.get("artist")), _short(media.get("app"), 40)
    what = f'"{title}"' if title else "something"
    if artist:
        what += f" by {artist}"
    if app:
        what += f" on {app}"
    text = f"{media.get('state') or 'playing'} {what}"
    if position and position.get("position_ms") is not None:
        text += f", at {_clock(position['position_ms'])}"
        if position.get("duration_ms"):
            text += f" of {_clock(position['duration_ms'])}"
        if now is not None:
            text += f", reported {span(max(0.0, now - position['at']))} ago"
    return text


def _clock(ms: int) -> str:
    seconds = int(ms // 1000)
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def trip(navigation: dict) -> str:
    """The next Maps step and time left, in words."""
    parts = []
    if navigation.get("next_step"):
        step = _short(navigation["next_step"], 160)
        parts.append(f"next, {step}" + (f" ({_short(navigation['distance_text'], 30)})"
                                         if navigation.get("distance_text") else ""))
    if navigation.get("eta_text"):
        parts.append(_short(navigation["eta_text"], 60))
    return "; ".join(parts) or "no step known"


def describe(state: PhoneState | None, now: float) -> list[str]:
    """Her phone as a section of text: what it says, each reading with how old it is (never stale data as if it were
    now), and when the phone was last in touch (contact, not freshness: a frame with no readings says nothing new
    about them)."""
    if state is None:
        return []
    out = lines(state, now)
    if state.reported_at is not None:
        age = now - state.reported_at
        out.insert(0, f"- Last heard from the phone {span(age)} ago." if age >= 60
                   else "- Last heard from the phone just now.")
    return out
