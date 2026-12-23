"""Her wakes don't block the owner's voice (PLAN_VOICE_OUTSIDE step 6): someone's message is claimed before any
wake job, a spoken one first, the reply slot never takes a wake, and a trip wake (``come_back_to(on="navigation")``)
comes when the Maps trip moves on, not on a clock."""
from __future__ import annotations

import asyncio
import contextvars
import uuid
from datetime import datetime, timedelta, timezone

from app.db.models import ChatMessage, Conversation, CoordinatorWork
from app.services import chat as chat_service, coordinator, navigation_wakes, promise_conditions
from app.workers import chat as chat_worker
from test_coordinator import env  # noqa: F401  (fixture)
from db_support import db_env, database  # noqa: F401


def _conversation(db, user):
    row = Conversation(user_id=user.id, title="another chat")
    db.add(row)
    db.commit()
    return row


def _wake_job(db, user, conversation):
    return chat_service.enqueue_job(db, user_id=user.id, conversation=conversation, turn_id=uuid.uuid4(),
                                    payload={"phase": "follow_up", "content": "", "work_id": str(uuid.uuid4()),
                                             "request_id": str(uuid.uuid4())})


def _message_job(db, user, conversation, *, voice):
    message = chat_service.add_message(db, conversation=conversation, role="user", content="hi")
    return chat_service.enqueue_job(db, user_id=user.id, conversation=conversation, turn_id=uuid.uuid4(),
                                    payload={"content": "hi", "voice": voice}, user_message_id=message.id)


def _claim(env, **kw):
    with env.db() as db:
        return chat_service.claim_next_job(db, lease_seconds=60, **kw)


def test_a_message_is_claimed_before_an_older_wake_and_a_spoken_one_first(env):
    with env.db() as db:
        wake = _wake_job(db, env.user, _conversation(db, env.user))
        typed = _message_job(db, env.user, _conversation(db, env.user), voice=False)
        spoken = _message_job(db, env.user, _conversation(db, env.user), voice=True)
        ids = (wake.id, typed.id, spoken.id)
    assert [_claim(env).id for _ in range(3)] == [ids[2], ids[1], ids[0]]


def test_the_reply_slot_never_takes_a_wake(env):
    with env.db() as db:
        wake = _wake_job(db, env.user, _conversation(db, env.user))
        wake_id = wake.id
    assert _claim(env, messages_only=True) is None
    assert _claim(env).id == wake_id


def test_a_conversations_messages_keep_their_order(env):
    with env.db() as db:
        conversation = _conversation(db, env.user)
        typed = _message_job(db, env.user, conversation, voice=False)
        _message_job(db, env.user, conversation, voice=True)
        typed_id = typed.id
    first = _claim(env)
    assert first.id == typed_id
    assert _claim(env) is None  # the spoken one waits for the typed one in the same conversation
    with env.db() as db:
        chat_service.finish_job(db, first.id, "completed", claim_token=first.claim_token)
    assert _claim(env) is not None


def test_a_message_waits_while_its_conversation_runs_a_wake(env):
    with env.db() as db:
        conversation = _conversation(db, env.user)
        _wake_job(db, env.user, conversation)
    assert _claim(env) is not None
    with env.db() as db:
        _message_job(db, env.user, db.get(Conversation, conversation.id), voice=True)
    assert _claim(env) is None  # one at a time per conversation, as before


def test_ending_one_job_leaves_the_other_jobs_tasks_running():
    async def main():
        other_started = asyncio.Event()
        other_done = asyncio.Event()

        async def other_work():
            other_started.set()
            await asyncio.sleep(0.05)
            other_done.set()

        async def other_job():
            chat_worker._JOB.set("other")
            asyncio.create_task(other_work())
            await other_done.wait()

        running = asyncio.create_task(other_job(), context=contextvars.Context())
        await other_started.wait()

        class Job:
            id = "mine"

        async def quick(job):
            return None

        real, chat_worker._generate = chat_worker._generate, quick
        try:
            await chat_worker._run_job(Job())
        finally:
            chat_worker._generate = real
        await asyncio.wait_for(running, 1)
        return other_done.is_set()

    assert asyncio.run(main())


# --- a trip wake ------------------------------------------------------------------------------------------------


def _trip_wake(env, monkeypatch, step):
    monkeypatch.setattr(navigation_wakes, "now_trip", lambda user_id: {"step": step})
    with env.db() as db:
        row = coordinator.schedule_wake(db, user_id=env.user.id, conversation_id=env.conversation.id,
                                        about="tell them when to get off", on="navigation",
                                        due_at=datetime.now(timezone.utc) + timedelta(minutes=30))
        db.commit()
        return row.id


def test_a_trip_wake_comes_when_the_next_step_changes_not_the_distance(env, monkeypatch):
    monkeypatch.setattr(promise_conditions, "own_change", lambda *a, **k: False)
    work_id = _trip_wake(env, monkeypatch, "Take the 41 towards Centraal")
    with env.db() as db:
        assert db.get(CoordinatorWork, work_id).input["trip"] == {"step": "Take the 41 towards Centraal"}
    assert navigation_wakes.changed(env.user.id, {"next_step": "Take the 41 towards Centraal",
                                                  "distance_text": "120 m", "eta_text": "12 min"}) == 0
    assert navigation_wakes.changed(env.user.id, {"next_step": "Get off at Dam", "distance_text": None,
                                                  "eta_text": "8 min"}) == 1
    with env.db() as db:
        row = db.get(CoordinatorWork, work_id)
        assert row.next_attempt_at <= datetime.now(timezone.utc)
        line = coordinator.render_wake({"reason": "due", "input": row.input, "work_id": str(row.id)})
    assert 'now next step "Get off at Dam"' in line and 'was next step "Take the 41 towards Centraal"' in line


def test_a_trip_ending_wakes_it_and_her_own_navigation_does_not(env, monkeypatch):
    work_id = _trip_wake(env, monkeypatch, "Turn left")
    monkeypatch.setattr(promise_conditions, "own_change", lambda *a, **k: True)
    assert navigation_wakes.changed(env.user.id, None) == 0  # she started or changed it: she saw its answer
    monkeypatch.setattr(promise_conditions, "own_change", lambda *a, **k: False)
    assert navigation_wakes.changed(env.user.id, None) == 1
    with env.db() as db:
        assert db.get(CoordinatorWork, work_id).input["trip_changed"]["now"] == {"step": None}


def test_a_trip_wake_that_came_at_its_time_says_no_change_was_reported(env, monkeypatch):
    work_id = _trip_wake(env, monkeypatch, None)
    with env.db() as db:
        row = db.get(CoordinatorWork, work_id)
        line = coordinator.render_wake({"reason": "due", "input": row.input, "work_id": str(row.id)})
    assert "No change to their Maps trip was reported before this time (when you set it: no trip)" in line


def test_navigate_to_marks_the_trip_as_hers():
    assert promise_conditions.OWN_FIELDS["navigate_to"] == ("navigation",)
