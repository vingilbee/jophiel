"""A user message stops a wake being evaluated in its conversation, so it's answered next.

Seen live 2026-11-24 in a game: "follow me" waited 11 s and another message 14 s in the queue behind her thought
wakes (one conversation's jobs run one at a time). On a walk 2026-12-25 three waited 4 minutes behind a check she had
scheduled. A scheduled one comes due again; a result she waits for, and a follow-up with someone on the phone, run on."""

import uuid
from datetime import datetime, timedelta, timezone

from app.db.models import ChatJob, ChatMessage, Conversation, CoordinatorWork
from app.services import chat as chat_service
from app.workers import chat as chat_worker
from tests.db_support import database  # noqa: F401  (fixture)
from tests.test_desktop_sessions import _user, alice, db  # noqa: F401  (fixtures)


def _wake(db, user, conversation, *, kind: str = "mind", **inp) -> ChatJob:
    work = CoordinatorWork(request_id=uuid.uuid4(), user_id=user.id, conversation_id=conversation.id,
                           kind=kind, status="completed", input=inp,
                           deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                           idempotency_key=str(uuid.uuid4()))
    db.add(work)
    db.flush()
    job = ChatJob(turn_id=uuid.uuid4(), user_id=user.id, conversation_id=conversation.id, status="processing",
                  payload={"phase": "follow_up", "work_id": str(work.id), "request_id": str(work.request_id)})
    db.add(job)
    db.commit()
    return job


def test_a_user_message_stops_her_own_wakes_but_not_what_is_waited_for(db, alice, monkeypatch):
    cancelled: list = []
    monkeypatch.setattr(chat_worker, "request_cancel", lambda turn_id: cancelled.append(turn_id))
    monkeypatch.setattr(chat_service, "wake_chat_worker", lambda job_id: None)
    conversation = Conversation(user_id=alice.id)
    db.add(conversation)
    db.commit()
    thought = _wake(db, alice, conversation, autonomous=True)
    scheduled = _wake(db, alice, conversation, kind="wake", about="how the walk is going")
    result = _wake(db, alice, conversation, autonomous=False)
    with_someone = _wake(db, alice, conversation, kind="wake", phone_follow_up={"person_id": "p"})
    message = ChatMessage(conversation_id=conversation.id, role="user", content="follow me")
    db.add(message)
    db.commit()
    chat_service.enqueue_job(db, user_id=alice.id, conversation=conversation, turn_id=uuid.uuid4(),
                             user_message_id=message.id, payload={"content": "follow me"})
    assert set(cancelled) == {thought.turn_id, scheduled.turn_id}
    assert not {result.turn_id, with_someone.turn_id} & set(cancelled)
    # A wake's own job (no user message) stops nothing.
    cancelled.clear()
    chat_service.enqueue_job(db, user_id=alice.id, conversation=conversation, turn_id=uuid.uuid4(),
                             payload={"phase": "follow_up"})
    assert cancelled == []
