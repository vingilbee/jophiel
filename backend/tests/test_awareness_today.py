"""What's going on today reaches her (the owner's awareness plan, step 2): the whole day in her history, a focus that
runs out, recall that hears the talk around a message, and no lines that say nothing."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from langchain_core.messages import HumanMessage
from sqlalchemy import select

from app.ai import chat as agent_chat
from app.ai.recall.contracts import AROUND_LIMIT, RecallRequest
from app.core.config import get_settings
from app.db.models import ChatMessage, MemoryContext, MemoryEvent, MemoryManagerState
from app.services import awareness, chat as chat_service
from app.services import memory_manager, mind_turn, recall
from db_support import create_conversation, create_user, database, db_env  # noqa: F401

NOON = datetime(2026, 12, 24, 20, 0, tzinfo=timezone.utc)  # 13:00 in Phoenix
ZONE = "America/Phoenix"


def _stop_clock(monkeypatch, module, at):
    class Stopped(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz else at.replace(tzinfo=None)

    monkeypatch.setattr(module, "datetime", Stopped)


@pytest.fixture
def day(db_env, monkeypatch):
    with db_env.db() as db:
        user = create_user(db)
        conversation = create_conversation(db, user)
        db.commit()
        _stop_clock(monkeypatch, chat_service, NOON)

        def say(content, at, role="user", **more):
            message = chat_service.add_message(db, conversation=conversation, role=role, content=content,
                                               turn_id=uuid.uuid4())
            message.created_at = at.astimezone(timezone.utc).replace(tzinfo=None)
            for name, value in more.items():
                setattr(message, name, value)
            db.commit()
            return message

        def fill(n, start, step=timedelta(minutes=1), text="line"):
            return [say(f"{text} {i}", start + i * step, role="user" if i % 2 == 0 else "assistant")
                    for i in range(n)]

        def history(**kw):
            return chat_service.get_history(db, conversation=conversation, records=True, zone=ZONE,
                                            **{"day": True, **kw})

        yield type("Day", (), {"db": db, "user": user, "conversation": conversation, "say": staticmethod(say),
                               "fill": staticmethod(fill), "history": staticmethod(history)})


def _words(history, earlier=None):
    return [t["content"] for t in history if t["role"] != "record"
            and (earlier is None or bool(t.get("earlier")) is earlier)]


# --- the day in her history ------------------------------------------------------------------


def test_what_they_said_this_morning_is_still_there_in_the_afternoon(day):
    day.say("I'm at the pottery class until four", NOON - timedelta(hours=5))
    day.say("Oh, the pottery class.", NOON - timedelta(hours=5) + timedelta(seconds=5), role="assistant")
    day.fill(60, NOON - timedelta(hours=1))
    history = day.history()
    assert _words(history)[:2] == ["I'm at the pottery class until four", "Oh, the pottery class."]
    assert len(_words(history)) == 62
    # The newest keep their own lines; the earlier ones are words, with when it was after a quiet stretch.
    assert all(t.get("marker") for t in history if t["role"] != "record" and not t.get("earlier"))
    assert not any(t.get("marker") for t in history if t.get("earlier"))
    records = [t["content"] for t in history if t["role"] == "record"]
    assert "Earlier today, from 08:00:00" in records[0] and "12:00:00" in records[1]
    # Only her mind asks for the day.
    assert "I'm at the pottery class until four" not in _words(day.history(day=False))


def test_yesterday_stays_out_and_the_night_still_belongs_to_the_evening(day, monkeypatch):
    late = datetime(2026, 12, 25, 7, 30, tzinfo=timezone.utc)  # 00:30 local, the 25th
    day.say("yesterday's news", late - timedelta(hours=24))
    day.say("this evening's plan", late - timedelta(hours=4))
    day.fill(50, late - timedelta(hours=1))
    _stop_clock(monkeypatch, chat_service, late)
    words = _words(day.history())
    assert "this evening's plan" in words and "yesterday's news" not in words


def test_a_short_day_still_has_the_messages_from_before_it(day):
    day.fill(30, NOON - timedelta(days=1), text="yesterday")
    day.say("good morning", NOON)
    history = day.history()
    assert len(_words(history)) >= get_settings().short_term_memory_messages
    assert not _words(history, earlier=True)


def test_the_earlier_part_only_grows_so_the_cache_can_serve_it(day):
    day.fill(70, NOON - timedelta(hours=3))
    before = [t for t in day.history() if t.get("earlier")][:-1]  # without its closing line
    day.fill(chat_service.HISTORY_STEP * 2, NOON - timedelta(hours=1), text="new")
    after = [t for t in day.history() if t.get("earlier")]
    assert len(after) > len(before) + 1 and after[:len(before)] == before


def test_over_its_size_the_oldest_go_in_steps(day, monkeypatch):
    settings = get_settings().model_copy(update={"day_history_chars": 3000})
    monkeypatch.setattr(chat_service, "get_settings", lambda: settings)
    starts = []
    messages = day.fill(150, NOON - timedelta(hours=5), text="x" * 40)
    for _ in range(12):
        messages += day.fill(4, NOON - timedelta(hours=1), text="y" * 40)
        earlier = _words(day.history(), earlier=True)
        assert sum(map(len, earlier)) <= 3000
        starts.append(earlier[0])
    assert len(set(starts)) <= 3  # 48 new messages: not a new beginning with every turn


def test_a_cut_off_reply_and_a_silence_read_right_in_the_earlier_part(day):
    day.say("tell me", NOON - timedelta(hours=4))
    day.say("The lifts close at half past three today.", NOON - timedelta(hours=4), role="assistant", heard_chars=9)
    day.say("", NOON - timedelta(hours=4), role="assistant", status="cancelled")
    day.fill(50, NOON - timedelta(hours=1))
    earlier = _words(day.history(), earlier=True)
    assert earlier[1].startswith("The lifts") and "half past three" not in earlier[1].split("[interrupted")[0]
    assert "" not in earlier


def test_the_earlier_part_has_a_cache_point_of_its_own(day):
    from app.ai.context import AgentRuntimeContext

    day.fill(70, NOON - timedelta(hours=2))
    history = day.history()
    context = AgentRuntimeContext(user_id=day.user.id)
    messages = agent_chat._build_inputs(history, context, ())["messages"]
    marked = [m for m in messages if isinstance(m.content, list)
              and any("prompt_cache_breakpoint" in b for b in m.content if isinstance(b, dict))]
    assert len(marked) == 3  # with OpenAI's own at the message it answers: the four a request may write
    points = [m.content[0]["text"] for m in marked if isinstance(m, HumanMessage)]
    assert points[0] == [t for t in history if t.get("earlier") and t["role"] == "user"][-1]["content"]


# --- the focus runs out ----------------------------------------------------------------------


def _turned(db, user, label, at):
    context, _ = memory_manager.switch(db, user.id, label=label)
    db.execute(MemoryEvent.__table__.update().where(MemoryEvent.kind == "context_switched")
               .values(occurred_at=at))
    db.commit()
    return context


def test_a_focus_nobody_returned_to_runs_out_even_when_things_were_noted_in_it(day):
    now = datetime.now(timezone.utc)
    clash = _turned(day.db, day.user, "Clash of Clans", now - timedelta(days=28))
    # What kept it alive for a month: every note goes to the focus.
    memory_manager.add_item(day.db, day.user.id, kind="question", text_="What did he mean by the beginner area?",
                            owner="columbina", epistemic="inferred", context_id=clash.id)
    day.db.commit()
    assert memory_manager.focused(day.db, day.user.id).kind == "general"
    shown = memory_manager.view(day.db, day.user.id)
    assert shown.startswith("Focus: General") and "Clash of Clans (last active" in shown
    # Once in the record, as of when it ran out, however often it's read.
    faded = list(day.db.scalars(select(MemoryEvent).where(MemoryEvent.text.like("Turned to General%"))))
    assert len(faded) == 1
    assert abs((now - timedelta(days=28) + timedelta(hours=4) - faded[0].occurred_at).total_seconds()) < 5
    assert memory_manager.focus_at(day.db, day.user.id, now - timedelta(days=28) + timedelta(hours=1)).id == clash.id
    assert memory_manager.focus_at(day.db, day.user.id, now).kind == "general"


def test_a_focus_she_turns_to_again_holds(day):
    now = datetime.now(timezone.utc)
    context = _turned(day.db, day.user, "Exam prep", now - timedelta(hours=3))
    assert memory_manager.focused(day.db, day.user.id).id == context.id
    memory_manager.switch(day.db, day.user.id, label="Exam prep")
    day.db.execute(MemoryContext.__table__.update().values(created_at=now - timedelta(days=9)))
    day.db.commit()
    assert memory_manager._faded(day.db, day.user.id, context.id) is None
    latest = day.db.scalar(select(MemoryEvent.occurred_at).where(MemoryEvent.kind == "context_switched")
                           .order_by(MemoryEvent.id.desc()).limit(1))
    assert now - latest < timedelta(minutes=1)


def test_recall_searches_from_the_focus_that_holds_now(day):
    from app.services import recall_references

    assert recall_references._focus(day.db, uuid.uuid4()) is None
    _turned(day.db, day.user, "Clash of Clans", datetime.now(timezone.utc) - timedelta(days=2))
    general = memory_manager.ensure_general(day.db, day.user.id)
    assert recall_references._focus(day.db, day.user.id) == general.id
    assert day.db.get(MemoryManagerState, day.user.id).focus_context_id == general.id


# --- lines that say nothing ------------------------------------------------------------------


def test_her_view_leaves_out_replies_that_were_cut_off(day):
    memory_manager.record_event(day.db, day.user.id, kind="reply_interrupted", text="cut off your spoken reply",
                                epistemic="reported")
    memory_manager.record_event(day.db, day.user.id, kind="web_read", text="You read online for lift hours",
                                epistemic="reported")
    shown = memory_manager.view(day.db, day.user.id)
    assert "lift hours" in shown and "cut off" not in shown


def test_a_diary_never_used_is_not_a_line():
    def state(days):
        return awareness.AwarenessState(
            now=NOON, zone_name="UTC", part_of_day="afternoon", session_seconds=60, since_last_message_seconds=5,
            calories_today=0, entries_today=0, days_since_last_log=days, senses=awareness.SenseReport()).describe()

    assert "diary" not in state(None) and "ogged" not in state(None)
    assert "Nothing logged yet today" in state(2)


# --- recall hears the talk around a message ----------------------------------------------------


def test_what_was_said_just_before_counts_half(monkeypatch):
    asked = []

    def embed(text):
        asked.append(text)
        return [1.0, 0.0] if text == "is it open?" else [0.0, 1.0]

    monkeypatch.setattr(recall, "embed", embed)
    s = recall._Search.__new__(recall._Search)
    s.coverage, s._vector, s._talk_vector, s._vector_tried = {}, None, None, False
    s.req = RecallRequest(user_id=uuid.uuid4(), query="is it open?", purpose="reply", now=NOON,
                          around="guide me to the noodle place")
    assert s.similarity([0.0, 1.0]) == pytest.approx(0.5) and s.similarity([1.0, 0.0]) == pytest.approx(0.5)
    assert sorted(asked) == ["guide me to the noodle place\nis it open?", "is it open?"]  # each once, for every memory
    s.req, s._vector_tried, s._talk_vector = s.req.__class__(**{**s.req.__dict__, "around": ""}), False, None
    assert s.similarity([1.0, 0.0]) == pytest.approx(1.0)


def test_the_talk_before_a_message_is_recent_short_and_never_the_message(day):
    day.say("an hour ago", NOON - timedelta(hours=1))
    day.fill(8, NOON - timedelta(minutes=10), text="just now")
    current = day.say("is it open?", NOON)
    ev = mind_turn.Evaluation(user_id=day.user.id, conversation_id=day.conversation.id, request_id=uuid.uuid4(),
                              reason="user_message", trigger_message_id=current.id, message="is it open?")
    said = mind_turn._said_before(ev).split("\n")
    assert said == [f"just now {i}" for i in range(2, 8)]
    bounded = RecallRequest(user_id=day.user.id, query="q", purpose="reply", now=NOON, around="a" * 5000).bounded()
    assert len(bounded.around) == AROUND_LIMIT


def test_the_talk_around_never_brings_up_something_let_go_or_names_a_context(day, monkeypatch):
    monkeypatch.setattr(recall, "embed", lambda text: None)
    _turned(day.db, day.user, "Pottery circle", datetime.now(timezone.utc))
    s = recall._Search(day.db, RecallRequest(user_id=day.user.id, query="is it open?", purpose="reply", now=NOON,
                                             around="my sister's Pottery circle"))
    assert not recall._named_contexts(s.req, s) and not s.pointers and "pottery" not in s.query_words
    assert day.db.scalar(select(ChatMessage.id).limit(1)) is None
