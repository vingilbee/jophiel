"""A promise's condition met wakes her once (2026-12-21, PLAN_RELIABLE_HANDS.md step 3; replaced follow-through).

A promise of hers is what she said she'd do and when she'll check (``due_at`` and its wake), or a condition
(``trigger`` ``event``: "when this song ends"). Her background mind (services/mind.py) still notices that a condition
has happened: a quick thought that finds it in WHAT YOU'RE WAITING FOR names the item (``act``). Then, only the first
time (``trigger_met_at`` still empty), ``request`` marks the condition met and wakes her mind once with the item
(``wake="condition"``, autonomous_speech.submit). After that, only her own ``come_back_to`` brings her back to it.

A change her own device action caused never meets a condition: a phone field that changed within ``OWN_SECONDS`` of
an action of hers that can change it is hers (``mark_own`` / ``own_change``; her screen hands can change anything).
Her own Next never wakes her to press Next again.

No attempt records stand between her and the device: the device's own answer and the phone's reports are the facts
she reads. When she comes back and the promise can't be kept, she cancels it herself (``update_item``).
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone

import redis
from sqlalchemy import String, func, select

from app.core.config import get_settings
from app.db.models import WorkingItem

log = logging.getLogger(__name__)

ITEMS_SHOWN = 6
WAKE_TTL_SECONDS = 180
OWN_SECONDS = 8.0  # a change reported this soon after her own action on that field is hers
OWN_TTL_SECONDS = 120
# What one of her device actions can change, by the phone field it shows up in; "*" for anything (her hands on the
# screen can press anything there).
OWN_FIELDS = {"media_control": ("media",), "set_ringer": ("ringer",), "set_dnd": ("dnd",),
              "navigate_to": ("navigation",)}
ANY = "*"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _short(value) -> str:
    return str(value)[:8]


# --------------------------------------------------------------------------- #
# What she's waiting for, as a moment shows it
# --------------------------------------------------------------------------- #

def _waiting(db, user_id: uuid.UUID, limit: int = ITEMS_SHOWN) -> list[WorkingItem]:
    return list(db.scalars(select(WorkingItem).where(
        WorkingItem.user_id == user_id, WorkingItem.closed_at.is_(None), WorkingItem.owner == "columbina",
        WorkingItem.kind.in_(("commitment", "intention")))
        .order_by(WorkingItem.created_at.desc()).limit(limit)))


def _unmet(entry: WorkingItem) -> bool:
    return (entry.trigger or {}).get("kind") == "event" and entry.trigger_met_at is None


def watching(db, user_id: uuid.UUID) -> bool:
    """She has a promise open whose condition (an event, not a time or her own background work) hasn't happened."""
    return db.scalar(select(WorkingItem.id).where(
        WorkingItem.user_id == user_id, WorkingItem.closed_at.is_(None), WorkingItem.owner == "columbina",
        WorkingItem.kind.in_(("commitment", "intention")), WorkingItem.trigger_met_at.is_(None),
        WorkingItem.trigger["kind"].astext == "event").limit(1)) is not None


def waiting_lines(db, user_id: uuid.UUID, now: datetime | None = None) -> list[str]:
    """Her open promises and intentions with their ids and what each waits for: what a quick thought needs to see
    that a condition has happened (``act``). Only an unmet condition can wake her; the rest are there to read."""
    out = []
    for row in _waiting(db, user_id):
        what = "You promised" if row.kind == "commitment" else "You meant to"
        line = f"- [{_short(row.id)}] {what}: {' '.join(row.text.split())[:200]}"
        text = (row.trigger or {}).get("text")
        if text and _unmet(row):
            line += f" (when: {text})"
        elif text:
            line += f" (when: {text}; that has happened already, so it won't wake you again)"
        elif row.due_at is not None:
            line += " (at a time: your own wake for it comes then)"
        out.append(line)
    return out


# --------------------------------------------------------------------------- #
# Her own actions
# --------------------------------------------------------------------------- #

def _client() -> redis.Redis | None:
    url = get_settings().redis_url
    if not url:
        return None
    try:
        return redis.from_url(url)
    except Exception:  # noqa: BLE001
        return None


def _own_key(user_id: uuid.UUID | str, field: str) -> str:
    return f"phone:own:{user_id}:{field}"


def mark_own(user_id: uuid.UUID | str, action: str, *, control: bool = False, at: float | None = None,
             client: redis.Redis | None = None) -> None:
    """One of her device actions just went to the phone: what it can change is hers for a few seconds."""
    fields = (ANY,) if control else OWN_FIELDS.get(action, ())
    if not fields:
        return
    client = client or _client()
    if client is None:
        return
    at = time.time() if at is None else at
    try:
        for field in fields:
            client.set(_own_key(user_id, field), repr(at), ex=OWN_TTL_SECONDS)
    except redis.RedisError:
        log.warning("promise_conditions: her own action couldn't be marked")


def _own_at(user_id, field: str, client) -> float | None:
    try:
        times = [client.get(_own_key(user_id, f)) for f in (field, ANY)]
    except redis.RedisError:
        return None
    found = [float(t) for t in times if t]
    return max(found) if found else None


def own_change(user_id: uuid.UUID | str, changed: dict[str, float | None], *,
               client: redis.Redis | None = None) -> bool:
    """Whether every field that changed (name -> when the phone saw it change) changed within ``OWN_SECONDS`` after
    an action of hers that can change it: then the change is hers, and meets no condition."""
    if not changed:
        return False
    client = client or _client()
    if client is None:
        return False
    for field, since in changed.items():
        mine = _own_at(user_id, field, client)
        if mine is None or since is None or not (mine - 1.0 <= since <= mine + OWN_SECONDS):
            return False
    return True


# --------------------------------------------------------------------------- #
# A condition met: one wake of her mind
# --------------------------------------------------------------------------- #

def open_item(db, user_id: uuid.UUID, key: str | uuid.UUID) -> WorkingItem | None:
    """An open promise or intention of hers by id or its short id."""
    ref = str(key or "").strip().strip("[]").split(":")[-1].strip()
    if not ref:
        return None
    entry = None
    try:
        entry = db.get(WorkingItem, uuid.UUID(ref))
    except ValueError:
        if len(ref) >= 6:
            found = list(db.scalars(select(WorkingItem.id).where(
                WorkingItem.user_id == user_id, func.cast(WorkingItem.id, String).like(f"{ref}%")).limit(2)))
            if len(found) == 1:
                entry = db.get(WorkingItem, found[0])
    if entry is None or entry.user_id != user_id:
        return None
    if entry.closed_at is not None or entry.owner != "columbina" or entry.kind not in ("commitment", "intention"):
        return None
    return entry


def request(db, *, user_id: uuid.UUID, source: str, activity_id: uuid.UUID, item: str, act: str,
            reasons: list[str], own: bool = False, speaking: dict | None = None,
            ttl: float = WAKE_TTL_SECONDS, say: str | None = None) -> str:
    """Her background mind saw a promise's condition happen: wake her once with it. ``own``: the change was her
    own action's (never meets it). Returns what happened, for the log."""
    from app.services import autonomous_speech, memory_manager

    entry = open_item(db, user_id, item)
    if entry is None:
        return "Rejected: no open promise or intention of hers with that id."
    if (entry.trigger or {}).get("kind") != "event":
        return "Rejected: it waits on a time or her own work, not on something happening."
    if entry.trigger_met_at is not None:
        return "Already: its condition was met once; only her own come_back_to brings her back to it."
    if own:
        return "Rejected: the change was her own action's."
    words = " ".join((act or "").split())[:300]

    def admitted(db) -> None:
        entry.trigger_met_at = _now()
        memory_manager.record_event(
            db, user_id, kind="item_changed", text=f"What your promise waited for happened: {entry.text}",
            epistemic="inferred", context_id=entry.context_id, item_id=entry.id,
            dedupe_key=f"promise:{entry.id}:condition:{entry.revision}")

    return autonomous_speech.submit(
        db, user_id=user_id, activity_id=activity_id, source=source, event_id=f"condition:{entry.id}:{entry.revision}", text=words,
        reasons=reasons, ttl=max(ttl, WAKE_TTL_SECONDS), premise={"item": entry.id}, wake="condition",
        extra={"item": str(entry.id), **({"say": " ".join(say.split())[:300]} if say else {})},
        admitted=admitted, **({"commentary_mode": "occasional"} | (speaking or {})))


def item_of(info: dict | None) -> uuid.UUID | None:
    """The item a condition wake is about (its wake info), or None for any other wake."""
    inp = (info or {}).get("input") or {}
    if not (inp.get("autonomous") and inp.get("wake") == "condition"):
        return None
    try:
        return uuid.UUID(str((inp.get("extra") or {}).get("item")))
    except (TypeError, ValueError):
        return None


def render(db, info: dict) -> str:
    """Why she's awake, for a condition met (``coordinator.render_wake``): every line from a record."""
    inp = info.get("input") or {}
    item_id = item_of(info)
    entry = db.get(WorkingItem, item_id) if item_id is not None else None
    head = f"[wake:{str(info.get('work_id') or '')[:8]}]"
    if entry is None:
        return f"{head} What a promise of yours waited for happened, but it can no longer be read: nothing to do."
    kind = "promise" if entry.kind == "commitment" else "intention"
    when = (entry.trigger or {}).get("text") or "what it waited for"
    lines = [f"{head} What your {kind} [{_short(entry.id)}] waited for happened, as your background mind saw it "
             f"(not a request of theirs): \"{entry.text}\" (when: {when}); "
             + ("still open." if entry.closed_at is None else f"now {entry.status}."),
             f"What it saw: {(info.get('result') or {}).get('conclusion') or '(not kept)'}"]
    if say := (inp.get("extra") or {}).get("say"):
        lines.append(f"A line it thought of saying (yours to use or not): {say}")
    lines.append("This wakes you once for it. Their latest word stands over the promise; if it's already as they "
                 "want, nothing is needed. If it can't be kept any more, cancel it (update_item) and tell them. If "
                 "you need to check again later, come_back_to is what brings you back.")
    return "\n".join(lines)
