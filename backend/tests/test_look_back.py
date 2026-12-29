"""One look back for chats (PLAN_MEMORY_SIMPLE.md, step 1): one claim, two steps (services/look_back.py,
services/chat_look_back.py), in the app and on the phone, and its migration. Real PostgreSQL and Redis
(``TEST_DATABASE_URL``, ``TEST_REDIS_URL``); scripted models."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url

from app.ai import conversation_review as C
from app.ai import memory_writer as W
from app.ai.tools.mind import build_mind_tools
from app.db.models import (
    ChatMessage, ConversationReview, MemoryLetGoRequest, MemoryWrite, MindEvaluation, PhoneOutbound,
    PageLine, User,
)
from app.services import chat_look_back, conversation_review, look_back, memory_writer, mind_turn, pages, people, phone_people, phone_review
from tests.db_support import database, db_env  # noqa: F401
from tests.test_memory_writer import (  # noqa: F401 - trail is a fixture there
    NOW, _conversation, _fact, _m, _memory, _person, _post, _say, _theo_and_maya, _user, trail,
)

LATER = NOW + timedelta(hours=1)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def traces(tmp_path, monkeypatch):
    paths = {"happened": tmp_path / "memory_writer.jsonl", "understood": tmp_path / "conversation_reviews.jsonl"}
    monkeypatch.setattr(memory_writer, "TRACE_PATH", str(paths["happened"]))
    monkeypatch.setattr(conversation_review, "TRACE_PATH", str(paths["understood"]))
    monkeypatch.setattr(phone_review, "_client", lambda: None)

    def read(step: str) -> list[dict]:
        return [json.loads(x) for x in paths[step].read_text().splitlines()] if paths[step].exists() else []

    return read


class Models:
    """Both steps' models, scripted: what each was shown, and what each answers (a value, an error, a function)."""

    def __init__(self, writing=None, review=None):
        self.writing, self.review = writing or W.Writing(), review or C.Review(summary="a talk")
        self.calls: list[str] = []
        self.shown: dict[str, list[str]] = {"happened": [], "understood": []}

    def _answer(self, step, answer, shown):
        self.calls.append(step)
        self.shown[step].append(shown)
        answer = answer() if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        return answer

    def run(self, now=LATER, **kw) -> bool:
        return chat_look_back.run_once(
            now=now, model=lambda t, *, phone: self._answer("happened", self.writing, t),
            judge=lambda t: self._answer("understood", self.review, t),
            policy=lambda notes: C.Verdicts(verdicts=[C.Verdict(id=n["id"], keep=True) for n in notes]), **kw)


def _note(about="user", refs="m1", text_="They bring their friends' news to me.") -> C.NoteChange:
    return C.NoteChange(action="create", kind="person", about=about, text=text_, evidence=refs)


def _claims(db) -> list[MemoryWrite]:
    return list(db.scalars(select(MemoryWrite).order_by(MemoryWrite.created_at, MemoryWrite.from_sequence)))


def _notes(db) -> list[str]:
    return list(db.scalars(select(PageLine.content).where(PageLine.part == "understanding")))


# --------------------------------------------------------------------------- #
# The app chat
# --------------------------------------------------------------------------- #


def test_a_quiet_chat_is_one_claim_and_both_steps_in_order(database, traces) -> None:
    with database() as db:
        user, conversation, maya, _ = _theo_and_maya(db)
    models = Models(W.Writing(memories=[_memory(refs=["m1"]), _memory(refs=["m1"], about="nobody", key="x:dropped",
                                                                     content="Never kept.")]),
                    C.Review(summary="news of Maya", changes=[_note()]))
    assert models.run(now=NOW + timedelta(minutes=2)) is False  # not quiet yet
    assert models.run() is True
    assert models.calls == ["happened", "understood"]
    happened, understood = models.shown["happened"][0], models.shown["understood"][0]
    # The same message and the same person, in both.
    assert "m1 [Sat 05 Dec 2026, 19:00] Vincent (user): my friend Maya" in happened
    assert "m1 [Dec 05 18:00 UTC] Vincent (user): my friend Maya" in understood
    # Exactly what was kept, by whom it's about; nothing a check dropped.
    assert "What you just wrote down about this (already remembered):\n- about their friend Maya: " \
           "Maya's mom lives in Toronto." in understood
    assert "Never kept." not in understood
    with database() as db:
        [claim] = _claims(db)
        assert (claim.status, claim.from_sequence, claim.through_sequence) == ("written", 1, 3)
        assert {k: (s["status"], s["attempts"]) for k, s in claim.steps.items()} == {
            "happened": ("written", 1), "understood": ("written", 1), "used": ("nothing", 1)}
        assert "Toronto" not in json.dumps(claim.steps)  # ids and counts only
        review = db.scalar(select(ConversationReview))
        assert (review.write_id, review.outcome, review.from_sequence, review.through_sequence) == (
            claim.id, "reviewed", 1, 3)
        assert _notes(db) == ["They bring their friends' news to me."]
    assert [r["outcome"] for r in traces("happened")] == ["written"]
    assert [r["outcome"] for r in traces("understood")] == ["reviewed"]
    assert models.run() is False  # nothing new


def test_her_record_of_each_turn_is_still_shown_and_empty_messages_take_no_ref(database) -> None:
    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        _say(db, conversation, "user", "you there?", NOW)
        db.add(MindEvaluation(user_id=user.id, conversation_id=conversation.id, turn_id=uuid.uuid4(), reason="user_message", outcome="silent", delivery="none",
                              silence_reason="they said goodnight", started_at=NOW + timedelta(seconds=5),
                              finished_at=NOW + timedelta(seconds=6)))
        _say(db, conversation, "user", "", NOW + timedelta(seconds=10))
        reply = _say(db, conversation, "assistant", "I was thinking about the lake and the boats", NOW + timedelta(seconds=20))
        reply.heard_chars, reply.status = 14, "cancelled"
        db.commit()
    models = Models()
    assert models.run()
    for step in ("happened", "understood"):
        assert "m2 [" in models.shown[step][0] and "m3 [" not in models.shown[step][0]
    shown = models.shown["understood"][0]
    assert "(you chose silence: they said goodnight)" in shown
    assert "[they cut you off here] [cancelled]" in shown and "the boats" not in shown


def test_only_the_second_step_is_retried_when_it_fails(database, traces) -> None:
    from app.services import system_parts

    with database() as db:
        user, *_ = _theo_and_maya(db)
    models = Models(W.Writing(memories=[_memory(refs=["m1"])]), RuntimeError("model down"))
    assert models.run()
    with database() as db:
        [claim] = _claims(db)
        assert (claim.status, claim.step, claim.attempts) == ("pending", "understood", 1)
        assert "understood: RuntimeError: model down" in claim.last_error
        assert any("model down" in (e["text"] or "") for e in system_parts.errors(db, user.id))
        retry_at = claim.next_attempt_at
    assert models.run() is False  # waits for its backoff
    models.review = C.Review(summary="ok", changes=[_note()])
    assert models.run(now=retry_at)
    assert models.calls == ["happened", "understood", "understood"]
    assert "Maya's mom lives in Toronto." in models.shown["understood"][1]  # read from the stored records
    with database() as db:
        assert db.scalar(select(func.count()).select_from(PageLine).where(
            PageLine.content == "Maya's mom lives in Toronto.")) == 1
        [claim] = _claims(db)
        assert (claim.status, claim.last_error, claim.steps["understood"]["attempts"]) == ("written", None, 2)
    assert [r["outcome"] for r in traces("understood")] == ["pending: RuntimeError: model down", "reviewed"]


def test_the_second_step_still_runs_when_the_first_fails_for_good(database) -> None:
    from app.services import system_parts

    with database() as db:
        _theo_and_maya(db)
    models, at = Models(RuntimeError("down"), C.Review(summary="ok", changes=[_note()])), LATER
    for _ in range(look_back.MAX_ATTEMPTS):
        assert models.run(now=at)
        at += timedelta(hours=2)
    assert models.calls == ["happened"] * look_back.MAX_ATTEMPTS + ["understood"]
    assert "What you just wrote down" not in models.shown["understood"][0]
    with database() as db:
        [claim] = _claims(db)
        assert claim.status == "failed" and claim.last_error == "happened: RuntimeError: down"
        shown = {e["id"]: e["text"] for e in system_parts.errors(db, claim.user_id)}
        assert shown[f"memory-write:{claim.id}"] == claim.last_error
        assert claim.steps["understood"]["status"] == "written"
        assert _notes(db) == ["They bring their friends' news to me."]


def test_a_long_chat_is_read_whole_in_order_in_two_parts(database) -> None:
    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        for i in range(1, 101):
            _say(db, conversation, "user" if i % 2 else "assistant", f"line number {i}.", NOW + timedelta(seconds=i))
        db.commit()
    models = Models(review=RuntimeError("down"))
    assert models.run()
    # The first part isn't done: the second waits, so her notes are never written out of order.
    assert models.run() is False
    models.review = C.Review(summary="ok")
    assert models.run(now=LATER + timedelta(hours=1)) and models.run(now=LATER + timedelta(hours=1))
    assert models.run(now=LATER + timedelta(hours=1)) is False
    for step, shown in (("happened", models.shown["happened"]), ("understood", models.shown["understood"][1:])):
        assert len(shown) == 2, step
        stretches = [s.split("This stretch (")[1] for s in shown]
        assert [f"line number {i}." in stretches[0] for i in (1, 80, 81)] == [True, True, False]
        assert [f"line number {i}." in stretches[1] for i in (80, 81, 100)] == [False, True, True]
    with database() as db:
        assert [(c.from_sequence, c.through_sequence) for c in _claims(db)] == [(1, 80), (81, 100)]


def test_forty_messages_are_due_without_waiting_for_quiet(database) -> None:
    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        for i in range(39):
            _say(db, conversation, "user", f"line {i}", NOW)
        db.commit()
        assert chat_look_back.due(db, NOW) == []
        _say(db, conversation, "user", "line 39", NOW)
        db.commit()
        [claim] = chat_look_back.due(db, NOW)
        assert (claim.from_sequence, claim.through_sequence) == (1, 40)


def test_two_workers_never_take_the_same_stretch(database) -> None:
    with database() as db:
        user, conversation, *_ = _theo_and_maya(db)
    with database() as one, database() as two:
        [mine], [theirs] = chat_look_back.due(one, LATER), chat_look_back.due(two, LATER)
        theirs.through_sequence = 2  # even when they saw it end elsewhere
        assert look_back.claim(one, mine, LATER) is not None
        assert look_back.claim(two, theirs, LATER) is None
        # Nor the same step: while one attempt holds its lease, no one else gets it; after it, its result is refused.
        row, token = look_back._lease(one, mine.id, LATER)
        assert look_back._lease(two, row.id, LATER) is None
        assert look_back._lease(two, row.id, LATER + look_back.LEASE) is not None


def test_a_result_that_lost_its_lease_is_never_kept(database) -> None:
    with database() as db:
        _theo_and_maya(db)

    def slow():
        with database() as db:  # it took too long: another worker has it now
            db.execute(text("UPDATE memory_writes SET claim_token = 'other'"))
            db.commit()
        return W.Writing(memories=[_memory(refs=["m1"])])

    assert Models(slow).run() is False
    with database() as db:
        assert "Maya's mom lives in Toronto." not in set(db.scalars(select(PageLine.content)))


def test_a_stretch_only_she_spoke_in_writes_nothing(database) -> None:
    with database() as db:
        user = _user(db)
        _say(db, _conversation(db, user), "assistant", "Thinking of you.", NOW)
        db.commit()
    models = Models()
    assert models.run() and models.calls == []
    with database() as db:
        [claim] = _claims(db)
        assert claim.status == "nothing" and list(claim.steps) == ["happened"]
        assert db.scalar(select(ConversationReview)) is None


def test_what_was_let_go_corrected_or_erased_before_the_second_step_is_read_as_it_stands(database) -> None:
    with database() as db:
        user, conversation, maya, theo = _theo_and_maya(db)
    models = Models(W.Writing(memories=[
        _memory(refs=["m1"]), _memory(refs=["m3"], key="hobby:pottery", content="Maya does pottery."),
        _memory(refs=["m3"], key="person:theo_x", about="user", content="The user knows her schedule.")]),
        RuntimeError("down"))
    assert models.run()
    with database() as db:
        by = {f.content: f for f in db.scalars(select(PageLine))}
        by["Maya's mom lives in Toronto."].let_go_at = LATER
        by["Maya does pottery."].content = "Maya does ceramics."
        db.commit()
    models.review = C.Review(summary="ok")
    assert models.run(now=LATER + timedelta(hours=1))
    shown = models.shown["understood"][1]
    assert "Toronto." not in shown.split("What you just wrote down")[1]
    assert "Maya does ceramics." in shown and "Maya does pottery." not in shown


def test_a_request_to_let_go_made_while_the_first_step_thinks_starts_it_over(database) -> None:
    with database() as db:
        user, *_ = _theo_and_maya(db)

    def asked():
        with database() as db:
            if db.scalar(select(MemoryLetGoRequest.id)) is None:
                db.add(MemoryLetGoRequest(user_id=user.id, asked_by=user.id, words="forget what I said about Maya's mom",
                                          about="Maya's mom", source={"app": str(uuid.uuid4())}))
                db.commit()
                return W.Writing(memories=[_memory(refs=["m1"])])
        return W.Writing(memories=[_memory(refs=["m1"], covered_by="r1")])

    models = Models(asked)
    assert models.run()
    with database() as db:
        [claim] = _claims(db)
        assert claim.status == "pending" and claim.last_error.startswith("happened: Changed")
        assert "Maya's mom lives in Toronto." not in set(db.scalars(select(PageLine.content)))
    assert models.run(now=LATER + timedelta(hours=1))
    assert "Maya's mom lives in Toronto." not in models.shown["understood"][0]  # kept as let go: not shown
    with database() as db:
        assert db.scalar(select(PageLine.let_go_at).where(
            PageLine.content == "Maya's mom lives in Toronto.")) is not None


def test_the_second_step_is_told_what_they_asked_to_let_go(database) -> None:
    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        _say(db, conversation, "user", "my test came back fine. forget I said that", NOW)
        db.commit()
    models = Models(W.Writing(let_go=[W.LetGo(asked_by="user", about="their test result", words="forget I said that",
                                              refs=["m1"])]))
    assert models.run()
    assert "What they asked you to let go:\n- their test result" in models.shown["understood"][0]


def test_a_correction_made_while_either_step_thinks_is_honoured(database) -> None:
    with database() as db:
        user, conversation, maya, _ = _theo_and_maya(db)
        said = db.scalar(select(ChatMessage.id).where(ChatMessage.conversation_sequence == 3))

    def corrected():
        with database() as db:
            line = _fact(db, db.get(User, user.id), "Maya's mom lives in Toronto.", entity_id=maya.id)
            pages.settle(db, line, "Maya's mom lives in Vancouver.", told_by=user.id,
                         sources=[pages.cited({"app": str(said)}, user.id)], said_at=NOW, reason="correction",
                         was="Toronto", now="Vancouver", words="since last month")
            db.commit()
        return W.Writing(memories=[_memory(refs=["m1"], value="Toronto"),
                                   _memory(refs=["m3"], key="hobby:pottery", content="Maya does pottery.")])

    def reworded():
        with database() as db:
            fact = db.scalar(select(PageLine).where(PageLine.normalized_key == "hobby:pottery"))
            fact.content = "Maya does ceramics."
            db.commit()
        return C.Review(summary="ok", changes=[_note(text_="They follow Maya's pottery.")])

    models = Models(corrected, reworded)
    assert models.run()
    with database() as db:
        assert "Maya's mom lives in Toronto." not in set(db.scalars(select(PageLine.content)))
        assert _notes(db) == []  # the second step read something that changed: it starts over
        assert _claims(db)[0].last_error.startswith("understood: Changed")
    models.review = C.Review(summary="ok", changes=[_note()])
    assert models.run(now=LATER + timedelta(hours=1))
    assert "Maya does ceramics." in models.shown["understood"][1]


# --------------------------------------------------------------------------- #
# A chat on the phone
# --------------------------------------------------------------------------- #


def _soon() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=2)


def _theo_writes(trail, *events, ago=7200) -> None:
    _post(trail, "c_theo", *[_m(e, "Theo", "s_theo", t) for e, t in events], now=time.time() - ago)


def test_a_phone_chats_messages_stay_until_both_steps_are_done(trail, traces, monkeypatch) -> None:
    monkeypatch.setattr(phone_review, "_client", lambda: trail.bus)
    _theo_writes(trail, ("e1", "my mom moved to Lyon"))
    models = Models(W.Writing(memories=[_memory(about="p1", refs=["m1"], content="Theo's mom moved to Lyon.")]),
                    RuntimeError("my mom moved to Lyon"))  # an error repeating what it was handed
    assert models.run(now=_soon())
    assert len(phone_review.entries(trail.bus, trail.user, "c_theo")) == 1
    with trail.db() as db:
        [claim] = _claims(db)
        assert claim.last_error == "understood: RuntimeError"

    def arriving():
        _theo_writes(trail, ("e1", "my mom moved to Lyon"), ("e2", "she loves it"), ago=0)
        return C.Review(summary="news: my mom moved to Lyon, he said", changes=[_note("p1", text_="He tells me news.")])

    models.review = arriving
    assert models.run(now=_soon() + timedelta(hours=1))
    assert "about Theo: Theo's mom moved to Lyon." in models.shown["understood"][1]
    assert "she loves it" not in models.shown["understood"][1]
    assert [e["event"] for e in phone_review.entries(trail.bus, trail.user, "c_theo")] == ["e2"]
    models.review, models.writing = C.Review(summary="ok"), W.Writing()
    assert models.run(now=_soon() + timedelta(hours=2))  # the next stretch's alone
    assert "she loves it" in models.shown["understood"][2] and "moved to Lyon" not in models.shown["happened"][1].split(
        "This stretch")[1].split("What you remember")[0]
    assert phone_review.entries(trail.bus, trail.user, "c_theo") == []
    with trail.db() as db:
        first = db.scalar(select(ConversationReview).order_by(ConversationReview.created_at).limit(1))
        assert first.source == "phone" and "moved to Lyon" not in first.summary
        assert "Lyon" not in json.dumps([c.steps for c in _claims(db)])
    assert "Lyon" not in json.dumps(traces("understood"))


def test_a_trail_gone_before_a_retry_ends_the_step_as_failed(trail, monkeypatch) -> None:
    monkeypatch.setattr(phone_review, "_client", lambda: trail.bus)
    _theo_writes(trail, ("e1", "hey"))
    models = Models(review=RuntimeError("down"))
    assert models.run(now=_soon())
    phone_review.wipe(trail.user)
    assert models.run(now=_soon() + timedelta(hours=1))
    with trail.db() as db:
        [claim] = _claims(db)
        assert claim.status == "failed" and claim.steps["happened"]["status"] == "written"
        assert "the trail is gone" in claim.steps["understood"]["error"]


def test_a_chat_wiped_or_someone_erased_while_it_thinks_keeps_nothing(trail, monkeypatch) -> None:
    from app.services import phone_people

    monkeypatch.setattr(phone_review, "_client", lambda: trail.bus)
    _theo_writes(trail, ("e1", "hey"))
    with trail.db() as db:
        theo = phone_people.resolve(db, trail.user, "Theo")[0].entity_id

    def erased():
        with trail.db() as db:
            assert people.forget(db, trail.user, theo)
            db.commit()
        return C.Review(summary="ok", changes=[_note("p1")])

    models = Models(review=erased)
    assert models.run(now=_soon())
    with trail.db() as db:
        assert _notes(db) == [] and db.scalar(select(ConversationReview)) is None


def test_a_reworded_memory_is_left_out_on_the_phone(trail, monkeypatch) -> None:
    """Its new words may come from the owner's own side."""
    monkeypatch.setattr(phone_review, "_client", lambda: trail.bus)
    _theo_writes(trail, ("e1", "my mom moved to Lyon"))
    models = Models(W.Writing(memories=[_memory(about="p1", refs=["m1"], content="Theo's mom moved to Lyon.")]),
                    RuntimeError("down"))
    assert models.run(now=_soon())
    with trail.db() as db:
        db.scalar(select(PageLine)).content = "Theo's mom is in hospital, Vincent told me."
        db.commit()
    models.review = C.Review(summary="ok")
    assert models.run(now=_soon() + timedelta(hours=1))
    assert "hospital" not in models.shown["understood"][1]


def test_her_own_sends_belong_to_one_stretch(trail, monkeypatch) -> None:
    monkeypatch.setattr(phone_review, "_client", lambda: trail.bus)
    monkeypatch.setattr(chat_look_back, "STRETCH_MAX", 2)
    start = datetime.now(timezone.utc) - timedelta(hours=2)
    _post(trail, "c_theo", *[{**_m(f"e{i}", "Theo", "s_theo", f"line {i}"), "at": (start + timedelta(seconds=10 * i)).isoformat()}
                             for i in range(4)], now=time.time() - 7200)
    with trail.db() as db:
        for n, seconds in enumerate((5, 15, 25)):
            db.add(PhoneOutbound(id=uuid.uuid4(), user_id=trail.user, conversation_id="c_theo", text=f"reply {n}",
                                 notification_key="n", asked_by="her", status="sent",
                                 created_at=start + timedelta(seconds=seconds)))
        db.commit()
    models = Models()
    assert models.run(now=_soon()) and models.run(now=_soon())
    for step in ("happened", "understood"):
        first, second = (s.split("This stretch (")[1] for s in models.shown[step])
        assert [f"reply {n}" in first for n in range(3)] == [True, True, False]
        assert [f"reply {n}" in second for n in range(3)] == [False, False, True]


# --------------------------------------------------------------------------- #
# When (step 1b): something ended, too much to hold, nothing for a while
# --------------------------------------------------------------------------- #


def _was(db, user_id, conversation_id, at, *, phone=None, reason="user_message", ended=None, how="over") -> None:
    """One evaluation of hers, as recorded."""
    db.add(MindEvaluation(user_id=user_id, conversation_id=conversation_id, turn_id=uuid.uuid4(), reason=reason,
                          outcome="said", delivery="delivered", phone_conversation_id=phone, ended_through=ended, ended=how if ended else None,
                          started_at=at, finished_at=at))


def _answers(db, user, conversation, said: str, reply: str | None, *, how, outcome="completed") -> MindEvaluation:
    """Their message and her evaluation of it, through the real record (``mind_turn.finish``)."""
    asked = _say(db, conversation, "user", said, NOW)
    ev = mind_turn.Evaluation(user.id, conversation.id, uuid.uuid4(), "user_message", trigger_message_id=asked.id)
    db.commit()
    tools = {t.name: t for t in build_mind_tools(ev)}
    if how:
        assert asyncio.run(tools["talk_ended"].ainvoke({"how": how})).startswith("Marked")
    stored = _say(db, conversation, "assistant", reply, NOW) if reply is not None else None
    db.commit()
    mind_turn.finish(ev, outcome=outcome, reply=reply or "", assistant_message_id=stored.id if stored else None)
    return db.scalar(select(MindEvaluation).where(MindEvaluation.turn_id == ev.request_id))


@pytest.fixture
def quietly(tmp_path, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "mind_turn_log_path", str(tmp_path / "turns.jsonl"))


def test_a_goodbye_she_marks_is_looked_back_on_once_they_stay_away(database, quietly) -> None:
    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        row = _answers(db, user, conversation, "ok heading to bed", "sleep well", how="over")
        assert row.ended_through == 2  # her goodbye is part of it
        row.finished_at = NOW
        _say(db, conversation, "user", "oh wait, one thing", NOW + timedelta(minutes=6))
        db.commit()
        assert chat_look_back.due(db, NOW + timedelta(minutes=4)) == []
        [claim] = chat_look_back.due(db, NOW + timedelta(minutes=7))
        assert (claim.from_sequence, claim.through_sequence) == (1, 2)
        claim.status = "written"
        db.add(claim)
        db.commit()
        assert chat_look_back.due(db, NOW + timedelta(minutes=7)) == []  # what came after is a talk of its own
        [rest] = chat_look_back.due(db, NOW + timedelta(hours=1))
        assert (rest.from_sequence, rest.through_sequence) == (3, 3)


def test_someone_who_writes_again_soon_hadnt_left(database, quietly) -> None:
    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        _answers(db, user, conversation, "brb, door", "go get it", how="over").finished_at = NOW
        _say(db, conversation, "user", "back. it was a parcel", NOW + timedelta(minutes=3))
        db.commit()
        assert chat_look_back.due(db, NOW + timedelta(minutes=10)) == []
        _answers(db, user, conversation, "ok night", "sleep well", how="over").finished_at = NOW + timedelta(minutes=10)
        db.commit()
        [claim] = chat_look_back.due(db, NOW + timedelta(minutes=16))  # the real goodbye: the whole talk
        assert (claim.from_sequence, claim.through_sequence) == (1, 5)


def test_a_new_subject_ends_the_talk_before_the_messages_that_opened_it(database, quietly) -> None:
    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        _say(db, conversation, "user", "the lake was cold", NOW)
        _say(db, conversation, "assistant", "you still went in though", NOW)
        _say(db, conversation, "user", "anyway. my sister", NOW)
        _say(db, conversation, "assistant", "", NOW).status = "cancelled"  # they went on before she said a word
        row = _answers(db, user, conversation, "she got the job!", "she did?!", how="new_subject")
        assert row.ended_through == 2
        [claim] = chat_look_back.due(db, _now() + timedelta(minutes=2))
        assert (claim.from_sequence, claim.through_sequence) == (1, 2)


@pytest.mark.parametrize("how, outcome, reply", [
    ("over", "partial", "sleep w"),  # they cut off her goodbye: the talk goes on
    ("over", "cancelled", None), ("over", "failed", None),
    ("new_subject", "completed", "hey"),  # nothing came before it
    (None, "completed", "hey")])
def test_no_end_is_kept_when_there_was_none(database, quietly, how, outcome, reply) -> None:
    with database() as db:
        user = _user(db)
        assert _answers(db, user, _conversation(db, user), "hi", reply, how=how, outcome=outcome).ended_through is None


def test_silence_can_end_a_talk_and_a_wake_can_turn_to_something_else(database, quietly) -> None:
    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        assert _answers(db, user, conversation, "night", None, how="over", outcome="silent").ended_through == 1
        ev = mind_turn.Evaluation(user.id, conversation.id, uuid.uuid4(), "thought", wake={"kind": "mind"},
                                  conversation_sequence=1, ended="new_subject")
        stored = _say(db, conversation, "assistant", "I kept thinking about the boats", NOW)
        db.commit()
        mind_turn.finish(ev, outcome="completed", reply="I kept", assistant_message_id=stored.id)
        assert db.scalar(select(MindEvaluation.ended_through).where(MindEvaluation.turn_id == ev.request_id)) == 1


def test_a_chat_she_left_for_someone_else_waits_less(database) -> None:
    with database() as db:
        user = _user(db)
        here, there = _conversation(db, user), _conversation(db, user)
        _say(db, here, "user", "my friend Maya called", NOW)
        _was(db, user.id, here.id, NOW + timedelta(seconds=1))  # still here
        _was(db, user.id, there.id, NOW + timedelta(seconds=2), reason="thought")  # only thinking on her own
        _was(db, user.id, here.id, NOW - timedelta(seconds=5), phone="c_theo")  # before it
        db.commit()
        six = NOW + timedelta(minutes=6)
        assert chat_look_back.due(db, six) == []
        _was(db, user.id, here.id, NOW + timedelta(seconds=30), phone="c_theo", reason="thought")  # with Theo
        db.commit()
        assert chat_look_back.due(db, NOW + timedelta(minutes=3)) == []
        assert len(chat_look_back.due(db, six)) == 1


def test_a_phone_chat_ends_where_she_marked_it(trail, monkeypatch) -> None:
    monkeypatch.setattr(phone_review, "_client", lambda: trail.bus)
    now = time.time()
    _post(trail, "c_theo", *[_m(e, "Theo", "s_theo", t) for e, t in (("e1", "see you sunday"), ("e2", "bye"))], now=now - 490)
    with trail.db() as db:
        conversation = _conversation(db, db.get(User, trail.user))
        db.commit()
        target = {"conversation_id": "c_theo", "event_id": "e2"}

        def wake(how, at):
            ev = mind_turn.Evaluation(trail.user, conversation.id, uuid.uuid4(), "thought", ended=how, wake={
                "kind": "mind", "input": {"autonomous": True, "third_party": True, "reply_targets": [target]}},
                started_at=datetime.fromtimestamp(at, timezone.utc))
            return mind_turn._ended_through(db, ev, "silent", None)

        seqs = sorted(e["seq"] for e in phone_review.entries(trail.bus, trail.user, "c_theo"))
        assert seqs[0] < wake("new_subject", now - 485) < seqs[1]
        over = wake("over", now - 485)
        _was(db, trail.user, conversation.id, datetime.fromtimestamp(now - 480, timezone.utc), phone="c_theo", ended=over)
        db.commit()
        _post(trail, "c_theo", {**_m("e0", "Vincent", "s_theo", "see you!"), "sender_id": phone_people.OWNER_SENDER},
              now=now - 478)  # her own reply, echoed: nobody wrote again
        _post(trail, "c_theo", _m("e3", "Theo", "s_theo", "also, the keys"), now=now - 5)
        [claim] = chat_look_back.due_phone(db, datetime.now(timezone.utc))
        assert claim.events == ["e1", "e2"]
        claim.status = "written"
        db.add(claim)
        db.commit()
        assert chat_look_back.due_phone(db, datetime.now(timezone.utc)) == []


# --------------------------------------------------------------------------- #
# The migration
# --------------------------------------------------------------------------- #


def test_migration_counts_everything_so_far_as_done() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run the migration")
    name = "look_back_" + uuid.uuid4().hex[:12]
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    target = make_url(url).set(database=name).render_as_string(hide_password=False)
    backend = Path(__file__).resolve().parents[1]

    def alembic(*args: str) -> None:
        subprocess.run([sys.executable, "-m", "alembic", *args], cwd=backend, check=True, capture_output=True,
                       env={**os.environ, "DATABASE_URL": target, "PYTHONPATH": str(backend)})

    engine = create_engine(target)
    u, written, behind, untouched = (uuid.uuid4() for _ in range(4))
    try:
        alembic("upgrade", "b4f8d2e6a9c1")
        with engine.begin() as c:
            c.execute(text("INSERT INTO users (id, name, email, hashed_password) VALUES (:u, 'V', 'a@x', 'x')"), {"u": u})
            for conversation in (written, behind, untouched):
                c.execute(text("INSERT INTO conversations (id, user_id) VALUES (:c, :u)"), {"c": conversation, "u": u})
                for _ in range(3):
                    c.execute(text("INSERT INTO chat_messages (id, conversation_id, role, content) VALUES "
                                   "(gen_random_uuid(), :c, 'user', 'hi')"), {"c": conversation})
            for conversation, start, through, status in (
                    (written, 1, 3, "written"), (behind, 1, 1, "written"), (behind, 2, 2, "pending")):
                c.execute(text("INSERT INTO memory_writes (id, user_id, conversation_id, from_sequence, through_sequence, "
                               "status) VALUES (gen_random_uuid(), :u, :c, :f, :t, :s)"),
                          {"u": u, "c": conversation, "f": start, "t": through, "s": status})
            c.execute(text("INSERT INTO conversation_reviews (id, user_id, source, phone_conversation_id, claim_key, "
                           "outcome) VALUES (gen_random_uuid(), :u, 'phone', 'c1', 'k', 'reviewed')"), {"u": u})
        for _ in range(2):  # and again after going back
            alembic("upgrade", "d5e1b9c7a3f8")
            with engine.begin() as c:
                through = dict(c.execute(text("SELECT conversation_id, max(through_sequence) FROM memory_writes "
                                              "GROUP BY conversation_id")).all())
                assert through == {written: 3, behind: 3, untouched: 3}
                assert c.execute(text("SELECT count(*) FROM memory_writes WHERE status IN ('pending', 'running')")
                                 ).scalar() == 0
                assert c.execute(text("SELECT write_id FROM conversation_reviews")).all() == [(None,)]
            alembic("downgrade", "b4f8d2e6a9c1")
        alembic("upgrade", "head")
    finally:
        engine.dispose()
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
