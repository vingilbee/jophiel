"""Her come-backs to their phone (services/phone_look.py, PLAN_RELIABLE_HANDS.md): code never schedules a look, a
turn whose hands acted leaves only a fact for her next moments, her own come-backs about the owner's request have the
reply turn's hands, and a wake someone else's words caused never does."""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.ai import chat as ai_chat
from app.ai.context import AgentRuntimeContext
from app.ai.tools import phone_control as control_tools
from app.core.config import get_settings
from app.db.models import ChatMessage, CoordinatorWork
from app.services import coordinator, phone_actions, phone_control, phone_look
from db_support import create_conversation, create_user, database  # noqa: F401


# --------------------------------------------------------------------------- #
# The end of a turn
# --------------------------------------------------------------------------- #


@pytest.fixture
def ended(monkeypatch):
    """Finish a turn's control synchronously, with the phone and the store faked; returns where she left it."""
    left, state = [], {"superseded": False}
    monkeypatch.setattr(phone_actions, "record_line", lambda *args, **kwargs: None)
    monkeypatch.setattr(phone_actions, "act", lambda *args, **kwargs: None)
    monkeypatch.setattr(phone_control, "superseded", lambda *args, **kwargs: state["superseded"])
    monkeypatch.setattr(phone_control, "left", lambda *args, **kwargs: left.append(args))

    def finish(**fields):
        control = control_tools.PhoneControl(uuid.uuid4(), uuid.uuid4(), str(uuid.uuid4()),
                                             asked=fields.pop("asked", uuid.uuid4()), zone="America/Vancouver",
                                             steps=3, **fields)
        control.place = "Spotify"
        control._finish()
        return control

    return left, state, finish


def test_a_turn_whose_hands_acted_schedules_nothing_and_notes_where_she_left_it(ended):
    left, _, finish = ended
    control = finish(acted=True, ended=False, answered=True)
    assert left == [(control.user_id, control.turn, "Spotify")]
    assert not hasattr(phone_look, "schedule")  # code's look is gone: only her own come_back_to brings her back


@pytest.mark.parametrize("why", ["only_read", "taken_over", "superseded", "stopped"])
def test_nothing_noted_after_reading_only_a_takeover_or_their_next_words(ended, why):
    left, state, finish = ended
    state["superseded"] = why == "superseded"
    finish(acted=why != "only_read", taken_over=why == "taken_over", ended=False, answered=why != "stopped")
    assert left == []


def test_where_she_left_it_is_a_fact_for_her_next_moments(monkeypatch):
    user, turn = uuid.uuid4(), str(uuid.uuid4())
    monkeypatch.setattr(phone_control, "_epoch", lambda *args, **kwargs: 0)
    monkeypatch.setattr(phone_control, "_control_off", lambda *args, **kwargs: False)
    phone_control.left(user, turn, "Spotify", now=datetime(2026, 12, 21, 22, 33, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(phone_control.time, "time",
                        lambda: datetime(2026, 12, 21, 22, 34, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(phone_look, "come_back_set", lambda *args: False)
    line = phone_look.left_line(user, "UTC")
    assert line.startswith("You left their phone at") and "22:33" in line and "in Spotify" in line
    assert line.endswith("nothing is scheduled to bring you back to it.")
    monkeypatch.setattr(phone_look, "come_back_set", lambda *args: True)
    assert phone_look.left_line(user, "UTC") is None


# --------------------------------------------------------------------------- #
# Her hands on the wake
# --------------------------------------------------------------------------- #


def _registered(monkeypatch):
    settings = get_settings().model_copy(update={"redis_url": "redis://unused"})
    monkeypatch.setattr(ai_chat, "get_settings", lambda: settings)
    monkeypatch.setattr(ai_chat, "build_server_config", lambda connections: {})
    monkeypatch.setattr(ai_chat, "build_agent", lambda tools, **kwargs: {tool.name for tool in tools})
    monkeypatch.setattr(ai_chat, "get_agent", lambda *args: set())
    monkeypatch.setattr(phone_control, "begin_turn", lambda *args, **kwargs: None)
    monkeypatch.setattr(control_tools.PhoneControl, "finish", lambda self: None)

    async def registered(context):
        async with ai_chat._orchestrator_for(context) as (names, _):
            return names

    return lambda context: asyncio.run(registered(context))


def test_a_come_back_about_their_request_has_her_hands(monkeypatch):
    registered = _registered(monkeypatch)
    asked = uuid.uuid4()
    look = AgentRuntimeContext(uuid.uuid4(), conversation_id=uuid.uuid4(), turn_id=uuid.uuid4(),
                               phone="Notifications: shared", wake="came due", phone_hands=True, phone_look=asked)
    assert set(control_tools.TOOL_NAMES) <= registered(look)
    assert look.phone_control.asked == asked and look.phone_control.on_wake
    # Without their message known it still has them (the screen is for their request, not for that message).
    beyond = replace(look, phone_look=None, phone_control=None)
    assert set(control_tools.TOOL_NAMES) <= registered(beyond) and beyond.phone_control.asked is None
    # Not on any other wake, one someone else's words caused, or without a phone.
    for other in (replace(look, phone_hands=False, phone_control=None),
                  replace(look, third_party=True, phone_control=None),
                  replace(look, phone=None, phone_control=None)):
        assert not set(control_tools.TOOL_NAMES) & registered(other)


def test_which_wakes_are_come_backs_about_their_request():
    due = {"kind": "wake", "input": {"asked_by": "user"}}
    assert phone_look.hands(due)
    assert phone_look.hands({"kind": "wake", "input": {"asked_by": "mind", "item": str(uuid.uuid4())}})
    assert phone_look.hands({"kind": "wake", "input": {"asked_by": "mind", "look": {"own": True}}})
    assert phone_look.hands({"kind": "mind", "input": {"autonomous": True, "wake": "condition"}})
    assert not phone_look.hands({"kind": "wake", "input": {"asked_by": "mind"}})  # her own idea, nothing owed
    assert not phone_look.hands({"kind": "mind", "input": {"autonomous": True, "wake": "thought"}})
    assert not phone_look.hands({"kind": "wake", "input": {"asked_by": "user", "third_party": True}})
    assert not phone_look.hands({"kind": "wake", "input": {"asked_by": "user", "phone_follow_up": {"p": 1}}})


def test_a_reply_turns_control_carries_the_users_message(monkeypatch):
    registered = _registered(monkeypatch)
    reply = AgentRuntimeContext(uuid.uuid4(), conversation_id=uuid.uuid4(), source_message_id=uuid.uuid4(),
                                turn_id=uuid.uuid4(), phone="Notifications: shared", zone="Europe/Paris")
    registered(reply)
    assert reply.phone_control.asked == reply.source_message_id and reply.phone_control.zone == "Europe/Paris"


def test_her_look_reads_her_note_first_then_where_it_started(monkeypatch):
    monkeypatch.setattr(phone_look, "screen_for", lambda info: uuid.uuid4())
    monkeypatch.setattr(phone_look, "_did", lambda turn: "phone_press ×2, last: Pressed previous" if turn else None)
    ended_at = (datetime.now(timezone.utc) - timedelta(seconds=12)).isoformat()
    info = {"work_id": str(uuid.uuid4()), "reason": "due",
            "input": {"about": "See whether the song after this one is bye X.",
                      "look": {"own": True, "turn": "t", "text": "after this one play bye X", "ended_at": ended_at}}}
    text = coordinator.render_wake(info)
    note = text.index("What's left, as you wrote it: See whether the song after this one is bye X.")
    assert note < text.index('Where it started, their message: "after this one play bye X"')
    assert "What you already did on the turn that set it: phone_press ×2, last: Pressed previous" in text
    assert "carry on" not in text and "nobody asked" not in text
    assert phone_look.asked_of({"look": {"own": True, "asked": "nope"}}) is None
    assert phone_look.asked_of({"origin": "phone_look:t", "look": {"asked": str(uuid.uuid4())}}) is None


# --------------------------------------------------------------------------- #
# Her own looks (real PostgreSQL)
# --------------------------------------------------------------------------- #


@pytest.fixture
def talk(database):  # noqa: F811
    with database() as db:
        user = create_user(db)
        conversation = create_conversation(db, user)
        message = ChatMessage(conversation_id=conversation.id, role="user", content="Okay, so, try to attack.")
        db.add(message)
        db.commit()
        return type("Talk", (), {"db": database, "user": user.id, "conversation": conversation.id,
                                 "message": message.id, "at": message.created_at})


# --------------------------------------------------------------------------- #
# Her own looks: come_back_to(on="phone") on a turn that has their screen
# --------------------------------------------------------------------------- #


def _her_wake(talk, db, seconds, moves=None):
    return coordinator.schedule_wake(
        db, user_id=talk.user, conversation_id=talk.conversation, about="Check the battle near its end.",
        due_at=datetime.now(timezone.utc) + timedelta(seconds=seconds), origin="turn:x", asked_by="mind",
        on="phone", moves=moves, reason="the battle runs longer" if moves is not None else None)


def test_her_own_come_back_to_the_phone_is_a_look_in_the_window(talk):
    with talk.db() as db:
        row = _her_wake(talk, db, 100)
        db.flush()
        assert phone_look.own_look(db, row, asked=talk.message, turn="t")
        db.commit()
        work_id = row.id
    with talk.db() as db:
        work = db.get(CoordinatorWork, work_id)
        assert work.status == "queued" and phone_look.is_own(work.input) and phone_look.valid(db, work)
        info = {"work_id": str(work_id), "input": work.input, "reason": "due"}
        assert phone_look.screen_for(info) == talk.message
        text = phone_look.render(info)
        assert "you chose to come back to their phone" in text
        assert "What's left, as you wrote it: Check the battle near its end." in text
        # Moving it keeps it a look.
        moved = _her_wake(talk, db, 60, moves=work)
        db.commit()
        assert phone_look.is_own(moved.input)


def test_her_own_look_past_the_window_or_after_their_words_comes_back_without_the_screen(talk):
    with talk.db() as db:
        late = _her_wake(talk, db, phone_look.WINDOW_SECONDS + 60)
        db.flush()
        assert not phone_look.own_look(db, late, asked=talk.message, turn="t")
        assert not phone_look.is_look(late.input)
        row = _her_wake(talk, db, 100)
        db.flush()
        assert phone_look.own_look(db, row, asked=talk.message, turn="t")
        db.add(ChatMessage(conversation_id=talk.conversation, role="user", content="Never mind."))
        db.commit()
        info = {"work_id": str(row.id), "input": row.input, "reason": "due"}
    assert phone_look.screen_for(info) is None
    assert "their latest word stands over it" in phone_look.render(info)


def test_a_come_back_set_by_a_turn_is_found(talk):
    with talk.db() as db:
        _her_wake(talk, db, 100)
        db.commit()
    assert phone_look.come_back_set(talk.user, "x")
    assert not phone_look.come_back_set(talk.user, "y")
