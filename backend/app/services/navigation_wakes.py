"""Coming back on a trip (PLAN_VOICE_OUTSIDE step 6): ``come_back_to(on="navigation")`` wakes her when the phone's
Maps trip moves on (a new next step, the trip ending or one starting), not on a clock; the time she gives is the
latest it waits.

Only execution facts: the wake keeps the trip as it was when she set it (``input.trip``); a navigation report that
differs from that brings the wake forward to now, with what changed (``input.trip_changed``). The distance to the
next step and the time left change all the time and wake nothing. A change her own device action caused
(``navigate_to``, her screen hands: ``promise_conditions.own_change``) wakes nothing either: she saw its answer.
What a woken trip calls for is hers.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from app.db.models import CoordinatorWork
from app.db.session import SessionLocal

log = logging.getLogger(__name__)

ON = "navigation"


def snapshot(navigation) -> dict:
    """What of a trip counts: its next step, or no trip. ``repeat``: how many steps in the same words came right
    before it (the phone's count), only when there were."""
    if not isinstance(navigation, dict):
        return {"step": None}
    step = " ".join(str(navigation.get("next_step") or "").split()) or None
    repeat = navigation.get("step_repeat") or 0
    return {"step": step, "repeat": repeat} if step and repeat else {"step": step}


def now_trip(user_id: uuid.UUID | str) -> dict:
    from app.services import phone_state
    try:
        state = phone_state.read(user_id)
    except Exception:  # noqa: BLE001 - unknown: no trip known
        log.exception("navigation_wakes: phone state unreadable")
        return {"step": None}
    return snapshot(state.get("navigation") if state is not None else None)


def describe(trip: dict | None) -> str:
    step = (trip or {}).get("step")
    return f'next step "{step}"' if step else "no trip"


def changed(user_id: uuid.UUID | str, navigation, *, since: float | None = None, client=None) -> int:
    """A navigation report changed the stored trip: bring forward every waiting wake of hers on the trip whose kept
    trip differs. ``since``: when the phone saw the change (for her own change). Returns how many came forward."""
    from app.services import promise_conditions
    if promise_conditions.own_change(user_id, {ON: since}, client=client):
        return 0
    now_seen = snapshot(navigation)
    now = datetime.now(timezone.utc)
    moved = 0
    try:
        with SessionLocal() as db:
            rows = db.scalars(select(CoordinatorWork).where(
                CoordinatorWork.user_id == uuid.UUID(str(user_id)), CoordinatorWork.kind == "wake",
                CoordinatorWork.status == "queued", CoordinatorWork.input["on"].astext == ON,
                CoordinatorWork.next_attempt_at > now).with_for_update(skip_locked=True)).all()
            for row in rows:
                inp = dict(row.input or {})
                was = inp.get("trip") or {"step": None}
                if snapshot_equal(was, now_seen):
                    continue
                row.next_attempt_at = now
                row.input = {**inp, "trip_changed": {"was": was, "now": now_seen, "at": now.isoformat()}}
                moved += 1
            db.commit()
    except Exception:  # noqa: BLE001 - it still comes at the time she gave
        log.exception("navigation_wakes: couldn't bring a trip wake forward")
        return 0
    if moved:
        from app.services import coordinator
        coordinator._log({"op": "wake_on_trip", "user": str(user_id), "woken": moved})
        coordinator._wake()
    return moved


def snapshot_equal(was: dict, now: dict) -> bool:
    """The same step still. The same words with a higher count are the next one (a lower count only means the
    phone's reader started over)."""
    was, now = was or {}, now or {}
    return was.get("step") == now.get("step") and (now.get("repeat") or 0) <= (was.get("repeat") or 0)


def woke_line(inp: dict) -> str:
    """Why a trip wake came, as she reads it (facts only)."""
    change = inp.get("trip_changed")
    if change:
        was, now = change.get("was") or {}, change.get("now") or {}
        if now.get("step") and was.get("step") == now["step"]:
            return f"Their Maps trip moved on: past {describe(was)}, to another one in the same words."
        return (f"Their Maps trip moved on: it was {describe(change.get('was'))} when you set this, "
                f"now {describe(change.get('now'))}.")
    return (f"No change to their Maps trip was reported before this time (when you set it: "
            f"{describe(inp.get('trip'))}).")
