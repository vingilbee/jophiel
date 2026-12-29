"""What she learns about her own tools from a talk (app/ai/tool_lessons.py, services/tool_lessons.py): the third step
of looking back on a chat, apart from what she understands of people. Real PostgreSQL; scripted models."""
from __future__ import annotations

import uuid
from datetime import timedelta

import httpx
import openai
from sqlalchemy import select

from app.ai import conversation_review as C
from app.ai import memory_writer as W
from app.ai import tool_lessons as T
from app.db.models import MemoryWrite, MindEvaluation, PracticeNote
from app.services import chat_look_back, look_back, practice, tool_lessons
from tests.db_support import database, db_env  # noqa: F401
from tests.look_back_support import keep_all
from tests.test_look_back import LATER, traces  # noqa: F401 - a fixture, used by every test there and here
from tests.test_memory_writer import NOW, _conversation, _say, _user


def _talk(db, *actions: dict, at=NOW, user=None, conversation=None):
    """They ask, she answers, her tools between: one stretch."""
    user = user or _user(db)
    conversation = conversation or _conversation(db, user)
    _say(db, conversation, "user", "stop the music please", at)
    reply = _say(db, conversation, "assistant", "Done.", at + timedelta(seconds=4))
    db.add(MindEvaluation(user_id=user.id, conversation_id=conversation.id, turn_id=uuid.uuid4(), reason="user_message",
                          outcome="said", delivery="delivered", assistant_message_id=reply.id, actions=list(actions),
                          started_at=at + timedelta(seconds=1), finished_at=at + timedelta(seconds=4)))
    db.commit()
    return user, conversation


PAUSE = {"tool": "phone_action", "args": "action=media_control, command=pause", "result": "Pressed pause."}
CREATE = T.Change(action="create", app="Radio", tool="phone_action", calls=["a1"], why="it kept playing",
                  text="Pause only stops the app in front; the radio plays on until it's stopped in its own app.")


class Lessons:
    def __init__(self, *answers):
        self.answers, self.shown = list(answers), []

    def __call__(self, text: str) -> T.Lessons:
        self.shown.append(text)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return T.Lessons(looking="", changes=answer)


def _look(lessons, now=LATER) -> bool:
    return chat_look_back.run_once(now=now, model=lambda t, *, phone: W.Writing(), policy=keep_all, lessons=lessons,
                                   judge=lambda t: C.Review(summary="a talk"))


def test_a_talk_where_she_used_a_tool_leaves_a_lesson_she_reads(database) -> None:
    with database() as db:
        user, _ = _talk(db, PAUSE, {"tool": "stay_silent", "result": "Silent."})
    lessons = Lessons([CREATE])
    assert _look(lessons)
    assert "They: stop the music please" in lessons.shown[0]
    assert "a1 phone_action(action=media_control, command=pause) -> Pressed pause." in lessons.shown[0]
    assert "stay_silent" not in lessons.shown[0]
    with database() as db:
        [note] = db.scalars(select(PracticeNote))
        assert (note.surface, note.place, note.tool, note.status) == ("tools", "Radio", "phone_action", "to_try")
        assert practice.for_place(user.id, "Radio") == []  # her hands' notes are another reviewer's
        assert db.scalar(select(MemoryWrite.steps))["used"]["status"] == "written"
    assert "(to try, Radio, phone_action) Pause only stops the app in front" in tool_lessons.for_turn(user.id)


def test_no_model_is_asked_when_she_used_none_of_them(database) -> None:
    with database() as db:
        user, _ = _talk(db, {"tool": "phone_tap", "result": "Tapped."})
    lessons = Lessons()
    assert _look(lessons)
    assert lessons.shown == [] and tool_lessons.for_turn(user.id) is None
    with database() as db:
        assert db.scalar(select(MemoryWrite.steps))["used"]["status"] == "nothing"


def test_holding_again_keeps_the_words_and_only_another_day_makes_it_known(database) -> None:
    with database() as db:
        user, conversation = _talk(db, PAUSE)
    assert _look(Lessons([CREATE]))
    for at, status in ((NOW + timedelta(hours=2), "to_try"), (NOW + timedelta(days=1), "known")):
        with database() as db:
            [note] = db.scalars(select(PracticeNote))
            _talk(db, PAUSE, at=at, user=user, conversation=conversation)
        held = T.Change(action="holds", lesson=str(note.id), text="Other words.", calls=["a1"], why="again")
        assert _look(Lessons([held]), now=at + timedelta(hours=1))
        with database() as db:
            [note] = db.scalars(select(PracticeNote))
            assert (note.text, note.status, note.revision) == (CREATE.text, status, 1)


def test_a_lesson_the_owner_changed_meanwhile_stands(database) -> None:
    with database() as db:
        user, conversation = _talk(db, PAUSE)
    assert _look(Lessons([CREATE]))
    with database() as db:
        [note] = db.scalars(select(PracticeNote))
        _talk(db, PAUSE, at=NOW + timedelta(days=1), user=user, conversation=conversation)

    def edits(text):
        with database() as db:
            practice.edit_note(db, user.id, note.id, text="Mine now.")
            db.commit()
        return T.Lessons(looking="", changes=[T.Change(action="rewrite", lesson=str(note.id), text="Hers.",
                                                       calls=["a1"], why="x")])

    assert _look(edits, now=NOW + timedelta(days=1, hours=1))
    with database() as db:
        assert [n.text for n in db.scalars(select(PracticeNote))] == ["Mine now."]


def test_what_the_check_refuses() -> None:
    mine = [T.Lesson(id=f"l{i}", app="Maps", tool=None, status="known", text=f"{i}", fixed=i == 0)
            for i in range(T.LESSONS)]
    seen = T.Talk(lines=[], calls={"a1": "phone_action"}, lessons=mine)

    def why(**kw) -> list[str]:
        change = CREATE.model_copy(update=kw)
        return T.check(T.Lessons(looking="", changes=[change]), seen)[1]

    assert why(calls=["a9"]) == ["create: no call of this talk behind it"]
    assert why(tool="get_route") == ["create: no app, or 'get_route' isn't the tool of its calls"]
    assert why() == [f"create: already {T.LESSONS} lessons"]
    assert why(action="rewrite", lesson="l0") == ["rewrite: l0 is the user's or pinned"]
    assert why(action="holds", lesson="gone") == ["holds: no lesson 'gone' to change"]
    room = T.Change(action="remove", lesson="l1", calls=["a1"], why="not so")
    kept, dropped = T.check(T.Lessons(looking="", changes=[CREATE, room]), seen)
    assert [c.action for c in kept] == ["create", "remove"] and dropped == []


def _no_credit() -> openai.RateLimitError:
    body = {"code": "credit_balance_exhausted", "type": "insufficient_quota", "message": "no credits"}
    return openai.RateLimitError("no credits", body=body, response=httpx.Response(
        429, request=httpx.Request("POST", "https://example.test")))


def test_running_out_of_credit_never_costs_a_talk(database) -> None:
    with database() as db:
        user, _ = _talk(db, PAUSE)
    at = LATER
    for _ in range(look_back.MAX_ATTEMPTS + 3):
        assert _look(Lessons(_no_credit()), now=at)
        at += look_back.NO_CREDIT
        with database() as db:
            row = db.scalar(select(MemoryWrite))
            assert (row.status, row.step, row.attempts) == ("pending", "used", 0)
    assert _look(Lessons([CREATE]), now=at)
    with database() as db:
        assert db.scalar(select(MemoryWrite.status)) == "written"
    wrapped = RuntimeError("the call failed")
    wrapped.__cause__ = _no_credit()
    assert look_back._no_credit(wrapped) and not look_back._no_credit(RuntimeError("model down"))
