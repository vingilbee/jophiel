"""A promise's condition met wakes her once, and never on a change of her own (services/promise_conditions.py,
PLAN_RELIABLE_HANDS.md step 3; the four Nexts in 13 s of 2026-12-21 came from follow-through, now gone)."""
from __future__ import annotations

import os
import time
import uuid

import pytest
import redis
from sqlalchemy import select

from app.db.models import CoordinatorWork, WorkingItem
from app.services import coordinator, memory_manager, mind_phone, phone_state, promise_conditions
from db_support import create_conversation, create_user, database  # noqa: F401


@pytest.fixture
def bus(monkeypatch):
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("Set TEST_REDIS_URL to exercise real Redis")
    with redis.from_url(url) as client:
        monkeypatch.setattr(promise_conditions, "_client", lambda: client)
        yield client


@pytest.fixture
def promise(database):  # noqa: F811
    with database() as db:
        user = create_user(db)
        create_conversation(db, user)
        entry = memory_manager.note_commitment(db, user.id, "Play bye X after this song",
                                               trigger={"kind": "event", "text": "when the current song ends"})
        timed = memory_manager.note_commitment(db, user.id, "Ask how the call went",
                                               due_at=coordinator._now().replace(year=2030))
        db.commit()
        return type("Promise", (), {"db": database, "user": user.id, "item": entry.id, "timed": timed.id})


def _ask(p, db, *, own=False, item=None):
    return promise_conditions.request(
        db, user_id=p.user, source="phone", activity_id=mind_phone.activity_of(p.user), item=str(item or p.item)[:8],
        act="the song ended", reasons=["light: the song ended"], own=own)


def _wakes(db, user):
    return list(db.scalars(select(CoordinatorWork).where(CoordinatorWork.user_id == user,
                                                         CoordinatorWork.kind == "mind")))


def test_a_condition_met_wakes_her_once(promise):
    with promise.db() as db:
        assert _ask(promise, db).startswith("Proposed")
        db.commit()
        entry = db.get(WorkingItem, promise.item)
        assert entry.trigger_met_at is not None and entry.closed_at is None
        [work] = _wakes(db, promise.user)
        assert work.input["wake"] == "condition" and work.input["extra"]["item"] == str(promise.item)
        # The song ending again, or her own Next changing it: no second wake.
        assert _ask(promise, db).startswith("Already")
        assert len(_wakes(db, promise.user)) == 1
        info = {"work_id": str(work.id), "kind": "mind", "input": dict(work.input), "result": work.result}
        text = promise_conditions.render(db, info)
        assert "Play bye X after this song" in text and "This wakes you once for it" in text
        assert "cancel it (update_item)" in text and "come_back_to" in text
        assert coordinator.render_wake({**info, "condition": text}) == text


def test_her_own_change_never_meets_it(promise):
    with promise.db() as db:
        assert _ask(promise, db, own=True).startswith("Rejected")
        assert db.get(WorkingItem, promise.item).trigger_met_at is None and not _wakes(db, promise.user)


def test_a_timed_promise_is_woken_by_its_own_time(promise):
    with promise.db() as db:
        assert _ask(promise, db, item=promise.timed).startswith("Rejected")


def test_what_shes_waiting_for_says_which_condition_already_happened(promise):
    with promise.db() as db:
        lines = promise_conditions.waiting_lines(db, promise.user)
        assert any("(when: when the current song ends)" in line for line in lines)
        assert any("Ask how the call went (at a time" in line for line in lines)
        assert promise_conditions.watching(db, promise.user)
        _ask(promise, db)
        db.commit()
        lines = promise_conditions.waiting_lines(db, promise.user)
        assert any("that has happened already, so it won't wake you again" in line for line in lines)
        assert not promise_conditions.watching(db, promise.user)


def test_a_change_right_after_her_own_action_is_hers(bus):
    user, now = uuid.uuid4(), time.time()
    promise_conditions.mark_own(user, "media_control", at=now)
    assert promise_conditions.own_change(user, {"media": now + 2})
    assert not promise_conditions.own_change(user, {"media": now + 30})  # the song ending later is not hers
    assert not promise_conditions.own_change(user, {"media": now + 2, "dnd": now + 2})  # she didn't touch DND
    assert not promise_conditions.own_change(user, {})
    other = uuid.uuid4()
    promise_conditions.mark_own(other, "tap", control=True, at=now)  # her hands on the screen: anything
    assert promise_conditions.own_change(other, {"media": now + 1, "dnd": now + 3})
    promise_conditions.mark_own(other, "set_alarm", at=now)  # nothing an alarm sets shows in a report


def test_the_phone_moment_marks_her_own_change(bus):
    user, now = uuid.uuid4(), time.time()
    state = phone_state.PhoneState(values={"media": phone_state.Value({"state": "playing"}, now + 1, now + 1)})
    assert not mind_phone.own(user, state, ["media", "part_of_day"])
    promise_conditions.mark_own(user, "media_control", at=now)
    assert mind_phone.own(user, state, ["media", "part_of_day"])
