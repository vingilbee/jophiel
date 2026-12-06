"""Memory per person, phase 2 (PLAN_PEOPLE_P2.md): a speaker on every message, memories keyed by person with who told
her, the stretch writer keeping her memories since the switch (app/ai/memory_writer.py, services/memory_writer.py), the phone trail waiting for
it, erasing a person, and the migration. Real PostgreSQL and Redis (``TEST_DATABASE_URL``, ``TEST_REDIS_URL``);
scripted models."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.ai import memory_writer as W
from app.db.models import (
    ChatJob, ChatMessage, Conversation, EpisodicMemory, MemoryCorrection, MemoryEntity, MemoryLetGoRequest,
    MemoryWrite, SemanticMemory, User, WorkingItem,
)
from app.schemas.long_term_memory import TimeReading
from app.services import memory_writer, people, phone_review
from tests.db_support import database, db_env  # noqa: F401

NOW = datetime(2026, 12, 5, 18, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _trace(tmp_path, monkeypatch):
    path = tmp_path / "memory_writer.jsonl"
    monkeypatch.setattr(memory_writer, "TRACE_PATH", str(path))
    monkeypatch.setattr(phone_review, "_client", lambda: None)  # no trail unless a test gives its own Redis
    return path


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _user(db, name: str = "Vincent") -> User:
    user = User(name=name, email=f"{uuid.uuid4().hex}@x.test", hashed_password="x")
    db.add(user)
    db.flush()
    return user


def _conversation(db, user: User) -> Conversation:
    conversation = Conversation(user_id=user.id)
    db.add(conversation)
    db.flush()
    return conversation


def _say(db, conversation: Conversation, role: str, content: str, at: datetime, zone: str | None = None):
    turn = uuid.uuid4()
    message = ChatMessage(conversation_id=conversation.id, role=role, content=content, turn_id=turn,
                          created_at=at.replace(tzinfo=None))
    db.add(message)
    db.flush()
    if zone is not None:
        db.add(ChatJob(turn_id=turn, user_id=conversation.user_id, conversation_id=conversation.id,
                       user_message_id=message.id if role == "user" else None, payload={"zone": zone}))
        db.flush()
    return message


def _fact(db, user: User, content: str, *, key: str | None = None, **kw) -> SemanticMemory:
    fact = SemanticMemory(user_id=user.id, kind="fact", content=content, normalized_key=key or uuid.uuid4().hex,
                          importance=0.5, confidence=1.0, status="active", **kw)
    db.add(fact)
    db.flush()
    return fact


def _person(db, user: User, name: str, relation: str | None = None) -> MemoryEntity:
    entity = MemoryEntity(user_id=user.id, kind="person", name=name, relation=relation)
    db.add(entity)
    db.flush()
    return entity


def _msg(ref, who, text, at=NOW, zone=None, source=None) -> W.Message:
    return W.Message(ref=ref, at=at, label=at.strftime("%a %d %b %Y, %H:%M"), who=who, text=text, zone=zone,
                     source=source or {"app": ref})


def _stretch(messages, *, phone=False, known=(), requests=(), corrections=()) -> W.Stretch:
    spoke = {m.who for m in messages if m.who}
    people_ = [W.Person("user", "owner-id", "Vincent", "talked", "user" in spoke),
               W.Person("p1", "theo-id", "Theo, on their phone", "talked", "p1" in spoke),
               W.Person("h1", "maya-id", "their friend Maya", "heard", "h1" in spoke)]
    return W.Stretch(where="here", messages=list(messages), people=people_, phone=phone, known=list(known),
                     requests=list(requests), corrections=list(corrections))


def _memory(**kw) -> W.Memory:
    values = dict(about="h1", refs=["m1"], basis="told", kind="fact", key="relationship:mom_location",
                  content="Maya's mom lives in Toronto.", importance=0.6, confidence=0.9)
    values.update(kw)
    return W.Memory(**values)


# --------------------------------------------------------------------------- #
# The contract's checks (pure)
# --------------------------------------------------------------------------- #


def test_refs_outside_the_stretch_are_dropped_and_who_told_her_comes_from_the_data():
    stretch = _stretch([_msg("m1", "user", "Maya's mom lives in Toronto"), _msg("m2", None, "oh nice")])
    writing = W.Writing(memories=[
        _memory(refs=["m9"]),
        _memory(refs=["m1"], basis="said"),  # the model says Maya told her: the message is the user's
        _memory(refs=["m2"], key="x:only_hers", content="Something she said."),
    ])
    checked = W.check(writing, stretch)
    assert [(k.about, k.told_by, k.basis) for k in checked.kept] == [("h1", "user", "told")]
    assert any("no message of this stretch" in d for d in checked.dropped)
    assert any("only her own words" in d for d in checked.dropped)
    assert any("kept as told" in a for a in checked.adjusted)


def test_saw_only_for_someone_who_was_in_the_conversation():
    stretch = _stretch([_msg("m1", "p1", "coffee thursday then?"), _msg("m2", None, "yes, 10am"),
                        _msg("m3", "p1", "and Maya is coming too")])
    writing = W.Writing(memories=[
        _memory(about="p1", refs=["m1", "m2"], basis="saw", kind="plan", key="plan:coffee",
                content="Theo and I set up coffee on Thursday.", whose="shared"),
        _memory(about="h1", refs=["m3"], basis="saw", key="plan:maya_coffee", content="Maya is coming to coffee."),
    ])
    checked = W.check(writing, stretch)
    assert [(k.about, k.basis, k.told_by) for k in checked.kept] == [("p1", "said", "p1"), ("h1", "told", "p1")]
    # Theo said it himself (said wins over saw for the one who said it); Maya wasn't here.
    assert any("wasn't in the conversation" in a for a in checked.adjusted)


def test_a_phone_memory_about_the_owner_is_refused_in_code():
    stretch = _stretch([_msg("m1", "p1", "is Vincent still sick?")], phone=True)
    checked = W.check(W.Writing(memories=[_memory(about="user", refs=["m1"], content="Vincent is sick.")]), stretch)
    assert checked.kept == [] and "about the user" in checked.dropped[0]


def test_let_go_memories_are_never_written_again():
    known = [W.Known("k1", "h1", "fact", "Maya's mom lives in Toronto.", "id1", key="relationship:mom_location",
                     told_by="user", let_go=True)]
    stretch = _stretch([_msg("m1", "user", "Maya's mom is still in Toronto")], known=known)
    writing = W.Writing(memories=[_memory(), _memory(key="relationship:mom_city", updates="k1")])
    checked = W.check(writing, stretch)
    assert checked.kept == [] and all("let go" in d for d in checked.dropped)


def test_a_corrected_value_is_never_written_back_even_one_made_while_it_ran():
    stretch = _stretch([_msg("m1", "user", "Nora lives in Lisbon"), _msg("m2", "user", "no wait, Porto")])
    writing = W.Writing(memories=[_memory(about="h1", content="Nora lives in Lisbon.", value="Lisbon",
                                          key="relationship:lives_in")])
    assert len(W.check(writing, stretch).kept) == 1  # nothing known yet corrects it
    late = [W.Correction("c1", "Nora", "Lisbon", "Porto", "no wait, Porto", "05 Dec 2026 18:01 UTC")]
    checked = W.check(writing, stretch, corrections=late)
    assert checked.kept == [] and "correction c1" in checked.dropped[0]


def test_quoted_and_time_words_are_checked_against_the_cited_message():
    stretch = _stretch([_msg("m1", "h1", "class is on thursdays at 7pm", at=NOW - timedelta(days=3)),
                        _msg("m2", "user", "cool")])
    time_ = TimeReading(words="thursdays at 7pm", precision="repeating", repeats="weekly", weekdays=["thu"],
                        local_time="19:00")
    checked = W.check(W.Writing(memories=[_memory(
        refs=["m2", "m1"], kind="plan", key="plan:class", content="Maya's class is on Thursdays at 7pm.",
        time=time_, words="not in any message")]), stretch)
    [kept] = checked.kept
    assert kept.grounded_on == "m1" and kept.told_by == "h1" and kept.basis == "said" and kept.words is None


def test_her_own_promises_are_her_minds_and_conflicts_need_two_messages():
    stretch = _stretch([_msg("m1", "user", "my sister is in Lisbon"), _msg("m2", "user", "she lives in Porto")])
    writing = W.Writing(
        memories=[_memory(kind="plan", whose="yours", key="plan:send_link", content="I'll send Vincent the link.",
                          about="user")],
        conflicts=[W.Disagreement(about="h1", refs=["m1", "m2"], stated="Lisbon, then Porto"),
                   W.Disagreement(about="h1", refs=["m2"], stated="Porto")])
    checked = W.check(writing, stretch)
    assert checked.kept == [] and "promise of hers" in checked.dropped[0]
    assert [c["refs"] for c in checked.conflicts] == [["m1", "m2"]]


def test_a_let_go_request_must_be_in_the_askers_own_words():
    stretch = _stretch([_msg("m1", "p1", "forget I said that about the party"), _msg("m2", "user", "forget it")])
    writing = W.Writing(let_go=[
        W.LetGo(asked_by="p1", about="the party", words="forget I said that about the party", refs=["m1"]),
        W.LetGo(asked_by="p1", about="the party", words="forget it", refs=["m2"])])
    checked = W.check(writing, stretch)
    assert [r["said_in"] for r in checked.let_go] == ["m1"] and len(checked.dropped) == 1


def test_the_prompt_says_whose_side_it_is_on_and_renders_the_stretch():
    assert "{" not in W.system_prompt() and "never anything about the user" in W.system_prompt(phone=True)
    known = [W.Known("k1", "h1", "fact", "Maya's mom lives in Toronto.", "id1", told_by="user", let_go=True)]
    out = W.render(_stretch([_msg("m1", "p1", "hi")], known=known))
    assert "m1 [" in out and "Theo, on their phone (p1): hi" in out and "[let go:" in out
    assert "h1 = their friend Maya (you've only heard of them)" in out


# --------------------------------------------------------------------------- #
# 2a: the schema
# --------------------------------------------------------------------------- #


def test_a_user_message_names_the_owner_as_its_speaker_and_hers_no_one(database) -> None:
    from app.services import chat as chat_service

    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        theirs = chat_service.add_message(db, conversation=conversation, role="user", content="hi")
        hers = chat_service.add_message(db, conversation=conversation, role="assistant", content="hello")
        bare = ChatMessage(conversation_id=conversation.id, role="user", content="raw insert")
        db.add(bare)
        db.flush()
        assert theirs.speaker_entity_id == bare.speaker_entity_id == user.id and hers.speaker_entity_id is None
        assert db.get(MemoryEntity, user.id).is_owner


def test_memories_say_who_told_her_and_keys_are_per_person(database) -> None:
    from app.services import long_term_memory

    with database() as db:
        user = _user(db)
        theo, maya = _person(db, user, "Theo"), _person(db, user, "Maya")
        conversation = _conversation(db, user)
        said = _say(db, conversation, "user", "my mom moved", NOW)
        own = _fact(db, user, "The user's mom moved.", key="relationship:mom_location", source_message_id=said.id)
        assert (own.entity_id, own.told_by_entity_id, own.basis, own.sources) == (
            user.id, user.id, "said", [{"app": str(said.id)}])
        a = _fact(db, user, "Theo's mom lives in Lyon.", key="relationship:mom_location", entity_id=theo.id)
        b = _fact(db, user, "Maya's mom lives in Toronto.", key="relationship:mom_location", entity_id=maya.id)
        assert a.basis == b.basis == "told"
        assert long_term_memory.by_key(db, user.id, "relationship:mom_location", maya.id).id == b.id
        assert long_term_memory.by_key(db, user.id, "relationship:mom_location", None).id == own.id
        game = EpisodicMemory(user_id=user.id, summary="We built a house.", context={"source": "game"})
        told = EpisodicMemory(user_id=user.id, summary="Theo's trip.", entity_id=theo.id, source_message_ids=[str(said.id)])
        db.add_all([game, told])
        db.flush()
        assert (game.entity_id, game.basis, game.told_by_entity_id) == (user.id, "saw", None)
        assert (told.basis, told.told_by_entity_id, told.sources) == ("told", user.id, [{"app": str(said.id)}])
        db.add(SemanticMemory(user_id=user.id, kind="fact", content="again", normalized_key="relationship:mom_location",
                              entity_id=maya.id, importance=0.5, confidence=1.0, status="active"))
        with pytest.raises(IntegrityError):
            db.flush()


def test_how_she_knows_someone_is_read_from_what_points_at_them(database) -> None:
    from app.services import phone_people

    with database() as db:
        user = _user(db)
        nora = _person(db, user, "Nora", "sister")
        rina = phone_people._person_for(db, user.id, {"sender_id": "r1", "sender": "Rina", "identity": "name"}, NOW)
        assert people.known_how(db, user.id, [user.id, nora.id, rina.entity_id]) == {
            user.id: "talked", nora.id: "heard", rina.entity_id: "talked"}


# --------------------------------------------------------------------------- #
# 2b / 2c: the writer, saving
# --------------------------------------------------------------------------- #


def _theo_and_maya(db):
    user = _user(db)
    conversation = _conversation(db, user)
    maya = _person(db, user, "Maya", "friend")
    theo = _person(db, user, "Theo", "coworker")
    _fact(db, user, "Theo's mom lives in Lyon.", key="relationship:mom_location", entity_id=theo.id)
    _fact(db, user, "The user likes rain.", key="preference:weather")
    _say(db, conversation, "user", "my friend Maya says her mom is in Toronto now", NOW, zone="Europe/Paris")
    _say(db, conversation, "assistant", "Oh, since when?", NOW + timedelta(seconds=10), zone=None)
    _say(db, conversation, "user", "since last month. she has a pottery class thursdays at 7pm",
         NOW + timedelta(minutes=1), zone="Europe/Paris")
    db.commit()
    return user, conversation, maya, theo


def _scripted(writing: W.Writing | Exception, seen: dict | None = None):
    def model(text, *, phone):
        if seen is not None:
            seen.setdefault("texts", []).append(text)
            seen["phone"] = phone
        if isinstance(writing, Exception):
            raise writing
        return writing

    return model


def _due_all(db, now):
    return memory_writer.due_app(db, now)


def test_the_writer_keeps_a_quiet_stretch_about_its_people(database, _trace) -> None:
    with database() as db:
        user, conversation, maya, theo = _theo_and_maya(db)
        facts_before = db.scalar(select(text("count(*)")).select_from(SemanticMemory))
    seen: dict = {}
    writing = W.Writing(memories=[
        _memory(about="h1", refs=["m1", "m3"], content="Maya's mom lives in Toronto.", value="Toronto",
                time=TimeReading(words="since last month", start="2026-11-01", end="2026-11-30", precision="month")),
        _memory(about="h1", refs=["m3"], kind="plan", key="plan:pottery", content="Maya has pottery on Thursdays.",
                time=TimeReading(words="thursdays at 7pm", precision="repeating", repeats="weekly", weekdays=["thu"],
                                 local_time="19:00"), words="pottery class thursdays at 7pm")])
    assert memory_writer.run_once(now=NOW + timedelta(minutes=2), model=_scripted(writing, seen)) is False  # not quiet
    later = NOW + timedelta(hours=1)
    assert memory_writer.run_once(now=later, model=_scripted(writing, seen)) is True
    text_ = seen["texts"][0]
    assert "h1 = their friend Maya (you've only heard of them)" in text_ and seen["phone"] is False
    assert "Theo" not in text_  # per person: only the people of this stretch
    assert "The user likes rain." in text_  # what she remembers of the owner, who's here
    assert "m1 [Sat 05 Dec 2026, 19:00] Vincent (user):" in text_  # their clock (Europe/Paris)
    assert "- user = Vincent (the user) (you talk with them, wrote here)" in text_
    [record] = _records(_trace)
    assert record["outcome"] == "written" and record["shadow"] is False
    assert str(maya.id) in record["entities"] and str(theo.id) not in record["entities"]
    first, plan = record["memories"]
    assert (first["about_entity"], first["told_by_entity"], first["basis"]) == (str(maya.id), str(user.id), "told")
    assert first["grounded_on"]["app"] and first["time"]["time_words"] == "since last month"
    assert first["time"]["time_zone"] == "Europe/Paris" and first["time"]["time_start"].startswith("2026-11-0")
    assert plan["words"] == "pottery class thursdays at 7pm" and plan["time"]["time_precision"] == "repeating"
    with database() as db:
        row = db.scalar(select(MemoryWrite).where(MemoryWrite.conversation_id == conversation.id))
        assert (row.status, row.from_sequence, row.through_sequence, row.result["memories"]) == ("written", 1, 3, 2)
        assert row.result["kept"]["facts"] == 1 and row.result["kept"]["plans"] == 1
        # Kept: about Maya, told by the user, citing both messages; the plan as a working item with her in it.
        assert db.scalar(select(text("count(*)")).select_from(SemanticMemory)) == facts_before + 1
        fact = db.scalar(select(SemanticMemory).where(SemanticMemory.content == "Maya's mom lives in Toronto."))
        assert (fact.entity_id, fact.told_by_entity_id, fact.basis) == (maya.id, user.id, "told")
        assert len(fact.sources) == 2 and all("app" in s_ for s_ in fact.sources)
        theirs = db.scalar(select(SemanticMemory).where(SemanticMemory.entity_id == theo.id))
        assert theirs.content == "Theo's mom lives in Lyon."  # the same key, another person: untouched
        [plan] = db.scalars(select(WorkingItem).where(WorkingItem.kind == "plan")).all()
        assert plan.user_words == "pottery class thursdays at 7pm"
    assert memory_writer.run_once(now=later, model=_scripted(writing)) is False  # nothing new


def test_a_stretch_only_she_spoke_in_is_claimed_as_nothing(database, _trace) -> None:
    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        _say(db, conversation, "assistant", "Thinking of you.", NOW)
        db.commit()
    model = _scripted(RuntimeError("never called"))
    assert memory_writer.run_once(now=NOW + timedelta(hours=1), model=model)
    with database() as db:
        assert db.scalar(select(MemoryWrite.status)) == "nothing"


def test_a_failed_write_is_retried_then_failed_and_shown(database, _trace, monkeypatch) -> None:
    from app.services import system_parts

    with database() as db:
        user, conversation, *_ = _theo_and_maya(db)
    later = NOW + timedelta(hours=1)
    assert memory_writer.run_once(now=later, model=_scripted(RuntimeError("model down")))
    with database() as db:
        row = db.scalar(select(MemoryWrite))
        assert (row.status, row.attempts, "model down" in row.last_error) == ("pending", 1, True)
        retry_at = row.next_attempt_at
    assert memory_writer.run_once(now=later, model=_scripted(W.Writing())) is False  # waits for its backoff
    assert memory_writer.run_once(now=retry_at, model=_scripted(W.Writing())) is True
    with database() as db:
        assert db.scalar(select(MemoryWrite.status)) == "written"
    # A stretch that keeps failing ends failed, with its error, on the System page.
    with database() as db:
        _say(db, conversation, "user", "one more thing", later + timedelta(minutes=1))
        db.commit()
    at = later + timedelta(hours=2)
    for _ in range(memory_writer.MAX_ATTEMPTS):
        assert memory_writer.run_once(now=at, model=_scripted(RuntimeError("still down")))
        at += timedelta(hours=2)
    with database() as db:
        failed = db.scalar(select(MemoryWrite).where(MemoryWrite.status == "failed"))
        assert failed.attempts == memory_writer.MAX_ATTEMPTS and "still down" in failed.last_error
        errors = system_parts.errors(db, user.id)
        assert any(e["id"] == f"memory-write:{failed.id}" and "still down" in e["text"] for e in errors)


def test_when_to_write_is_one_replaceable_function(database, _trace) -> None:
    """A stub trigger drives the writer: any stretch, any size, for any reason."""
    with database() as db:
        user, conversation, *_ = _theo_and_maya(db)

    def stub(db, now):
        return [memory_writer.Due(user_id=user.id, conversation_id=conversation.id, from_sequence=3,
                                  through_sequence=3)]

    seen: dict = {}
    assert memory_writer.run_once(now=NOW + timedelta(minutes=2), due=stub, model=_scripted(W.Writing(), seen))
    assert "This stretch (1 messages)" in seen["texts"][0] and "pottery class" in seen["texts"][0]
    assert "Before this stretch" in seen["texts"][0]


def test_a_correction_applied_while_it_ran_is_honoured(database, _trace) -> None:
    with database() as db:
        user, conversation, maya, _ = _theo_and_maya(db)
        said = db.scalar(select(ChatMessage).where(ChatMessage.conversation_id == conversation.id,
                                                   ChatMessage.conversation_sequence == 3))

    def model(text_, *, phone):
        with database() as db:  # the per-turn pass applies a correction meanwhile
            db.add(MemoryCorrection(user_id=user.id, source_message_id=said.id, subject="Maya's mom",
                                    previous_value="Toronto", new_value="Vancouver", kind="mistaken",
                                    user_words="since last month", said_at=NOW + timedelta(minutes=1),
                                    fingerprint=uuid.uuid4().hex[:32]))
            db.commit()
        return W.Writing(memories=[_memory(refs=["m1"], content="Maya's mom lives in Toronto.", value="Toronto")])

    assert memory_writer.run_once(now=NOW + timedelta(hours=1), model=model)
    [record] = _records(_trace)
    assert record["memories"] == [] and "correction" in record["dropped"][0]


def test_a_let_go_request_made_before_the_writer_ran_is_given_to_it(database, _trace) -> None:
    with database() as db:
        user, conversation, maya, _ = _theo_and_maya(db)
        request = MemoryLetGoRequest(user_id=user.id, asked_by=user.id, words="forget what I said about Maya's mom",
                                     about="Maya's mom", source={"app": str(uuid.uuid4())})
        db.add(request)
        db.commit()
    seen: dict = {}
    writing = W.Writing(memories=[_memory(refs=["m1"], covered_by="r1")])
    assert memory_writer.run_once(now=NOW + timedelta(hours=1), model=_scripted(writing, seen))
    assert 'r1 from user: about Maya\'s mom: "forget what I said about Maya\'s mom"' in seen["texts"][0]
    [record] = _records(_trace)
    assert record["memories"][0]["covered_by"] == str(request.id)


def test_the_backlog_is_never_written(database, _trace) -> None:
    with database() as db:
        user, conversation, *_ = _theo_and_maya(db)
        db.add(MemoryWrite(user_id=user.id, conversation_id=conversation.id, from_sequence=1, through_sequence=3,
                           status="backlog"))
        db.commit()
    assert memory_writer.run_once(now=NOW + timedelta(hours=1), model=_scripted(RuntimeError("no"))) is False


# --------------------------------------------------------------------------- #
# 2d: phone people
# --------------------------------------------------------------------------- #


@pytest.fixture
def trail(db_env, monkeypatch):
    import redis

    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("Set TEST_REDIS_URL to exercise the trail")
    bus = redis.from_url(url)
    monkeypatch.setattr(phone_review, "_client", lambda: bus)
    with db_env.db() as db:
        user = _user(db)
        db.commit()
    yield type("Trail", (), {"bus": bus, "user": user.id, "db": db_env.db})
    for key in bus.scan_iter(f"phone_review:*{user.id}*"):
        bus.delete(key)
    bus.srem(phone_review.USERS_KEY, str(user.id))
    bus.close()


class _Note:
    def __init__(self, conversation_id: str, messages: list[dict]):
        self.conversation_id, self.messages = conversation_id, messages


def _post(trail, conversation: str, *messages: dict, now: float | None = None) -> None:
    from app.services import phone_people

    with trail.db() as db:
        for m in messages:
            if m.get("sender_id") != phone_people.OWNER_SENDER:
                phone_people._person_for(db, trail.user, {**m, "identity": "contact"}, NOW)
        db.commit()
    phone_review.add(trail.user, [_Note(conversation, list(messages))], now=now)


def _m(event, sender, sender_id, text_):
    return {"event_id": event, "sender": sender, "sender_id": sender_id, "text": text_, "at": NOW.isoformat()}


def test_a_phone_stretch_is_written_and_the_trail_waits_for_both(trail, _trace) -> None:
    from app.ai import conversation_review as C

    _post(trail, "c_theo", _m("e1", "Theo", "s_theo", "my mom moved to Lyon"),
          _m("e2", "You", "owner", "nice!"), now=time.time() - 7200)
    key = phone_review._trail_key(trail.user, "c_theo")
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    # The writer fails first: the review takes its stretch, the entries stay for the writer.
    assert memory_writer.run_once(now=later, model=_scripted(RuntimeError("model down")))
    assert phone_review.run_once(now=time.time() + 7200, judge=lambda t: C.Review(summary="s"),
                                 policy=lambda n: C.Verdicts(verdicts=[]))
    assert len(phone_review.entries(trail.bus, trail.user, "c_theo")) == 2
    seen: dict = {}
    writing = W.Writing(memories=[
        _memory(about="p1", refs=["m1"], basis="said", content="Theo's mom moved to Lyon.", value="Lyon"),
        _memory(about="user", refs=["m2"], content="The user said nice.", key="x:user")])
    with trail.db() as db:
        retry_at = db.scalar(select(MemoryWrite.next_attempt_at))
    asked = []

    def policy(memories):
        asked.append(memories)
        return W.Verdicts(verdicts=[W.Verdict(id=m["id"], keep=True) for m in memories])

    assert memory_writer.run_once(now=retry_at, model=_scripted(writing, seen), policy=policy)
    assert seen["phone"] is True and "] The user: nice!" in seen["texts"][0]
    assert "- user = The user (whose phone it is)" in seen["texts"][0]
    [failed, record] = _records(_trace)
    assert record["outcome"] == "written" and record["where"] == {"phone": "c_theo"}
    [memory] = record["memories"]
    assert memory["sources"] == [{"phone": "c_theo", "event": "e1"}] and memory["basis"] == "said"
    assert any("about the user" in d for d in record["dropped"]) and len(asked[0]) == 1
    # Both done: the entries are let go (tombstones, so the same message notified again isn't taken twice).
    assert phone_review.entries(trail.bus, trail.user, "c_theo") == []
    assert trail.bus.hlen(key) == 2
    _post(trail, "c_theo", _m("e1", "Theo", "s_theo", "my mom moved to Lyon"))
    assert phone_review.entries(trail.bus, trail.user, "c_theo") == []


def test_a_review_that_runs_first_leaves_the_stretch_to_the_writer(trail, _trace) -> None:
    from app.ai import conversation_review as C

    _post(trail, "c_theo", _m("e1", "Theo", "s_theo", "my mom moved to Lyon"), now=time.time() - 7200)
    assert phone_review.run_once(now=time.time() + 7200, judge=lambda t: C.Review(summary="s"),
                                 policy=lambda n: C.Verdicts(verdicts=[]))
    assert phone_review.run_once(now=time.time() + 7200) is False  # nothing left to review: the user stays listed
    assert trail.bus.sismember(phone_review.USERS_KEY, str(trail.user))
    writing = W.Writing(memories=[_memory(about="p1", refs=["m1"], content="Theo's mom moved to Lyon.")])
    assert memory_writer.run_once(now=datetime.now(timezone.utc) + timedelta(hours=2), model=_scripted(writing),
                                  policy=lambda m: W.Verdicts(verdicts=[W.Verdict(id=x["id"], keep=True) for x in m]))
    [record] = _records(_trace)
    assert record["outcome"] == "written" and len(record["memories"]) == 1
    assert phone_review.entries(trail.bus, trail.user, "c_theo") == []  # both done: let go


def test_a_phone_memory_failing_the_policy_is_not_kept_and_the_check_fails_closed(trail, _trace) -> None:
    _post(trail, "c_rina", _m("e1", "Rina", "s_rina", "is Vincent still sick?"), now=time.time() - 7200)
    writing = W.Writing(memories=[_memory(about="p1", refs=["m1"], content="Rina asked if Vincent is sick.")])

    def down(memories):
        raise RuntimeError("check model down")

    assert memory_writer.run_once(now=datetime.now(timezone.utc) + timedelta(hours=2), model=_scripted(writing),
                                  policy=down)
    [record] = _records(_trace)
    assert record["memories"] == [] and "policy check failed" in record["policy"][0]["why"]


def test_on_a_phone_stretch_she_reads_only_what_came_from_that_person_or_chat(trail, _trace) -> None:
    from app.services import phone_people

    _post(trail, "c_theo", _m("e1", "Theo", "s_theo", "hey"), now=time.time() - 7200)
    with trail.db() as db:
        theo = phone_people.resolve(db, trail.user, "Theo")[0]
        _fact(db, db.get(User, trail.user), "Theo plays bass.", entity_id=theo.entity_id,
              told_by_entity_id=theo.entity_id, basis="said", sources=[{"phone": "c_theo", "event": "e0"}])
        _fact(db, db.get(User, trail.user), "Theo owes the user money.", entity_id=theo.entity_id)  # the owner's
        db.commit()
    seen: dict = {}
    assert memory_writer.run_once(now=datetime.now(timezone.utc) + timedelta(hours=2),
                                  model=_scripted(W.Writing(), seen), policy=lambda m: W.Verdicts(verdicts=[]))
    assert "Theo plays bass." in seen["texts"][0] and "owes the user" not in seen["texts"][0]


def test_wiping_the_notification_sense_loses_a_pending_write_as_failed(trail, _trace) -> None:
    _post(trail, "c_theo", _m("e1", "Theo", "s_theo", "hey"), now=time.time() - 7200)
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    assert memory_writer.run_once(now=later, model=_scripted(RuntimeError("down")))
    phone_review.wipe(trail.user)
    with trail.db() as db:
        retry_at = db.scalar(select(MemoryWrite.next_attempt_at))
    assert memory_writer.run_once(now=retry_at, model=_scripted(W.Writing()))
    with trail.db() as db:
        row = db.scalar(select(MemoryWrite))
        assert row.status == "failed" and "trail is gone" in row.last_error


# --------------------------------------------------------------------------- #
# Erasing a person
# --------------------------------------------------------------------------- #


def test_erasing_a_person_takes_everything_from_them_and_their_trace_lines(database, _trace) -> None:
    with database() as db:
        user = _user(db)
        theo, dan, nora = _person(db, user, "Theo"), _person(db, user, "Dan", "Theo's coworker"), \
            _person(db, user, "Nora", "sister")
        _fact(db, user, "Dan quit.", entity_id=dan.id, told_by_entity_id=theo.id, basis="told")  # told by Theo
        _fact(db, user, "Theo plays bass.", entity_id=theo.id, told_by_entity_id=theo.id, basis="said")
        nora_fact = _fact(db, user, "Nora lives in Porto.", entity_id=nora.id)
        db.add(EpisodicMemory(user_id=user.id, summary="Theo's trip.", entity_id=theo.id))
        db.add(MemoryLetGoRequest(user_id=user.id, asked_by=theo.id, words="forget it", about="the party",
                                  source={"phone": "c", "event": "e"}))
        people.link(db, user.id, theo.id, nora.id, basis="seen", reason="test")
        db.commit()
        ids = (user.id, theo.id, nora.id)
    memory_writer._trace({"user_id": str(ids[0]), "entities": [str(ids[1])], "memories": ["x"]})
    memory_writer._trace({"user_id": str(ids[0]), "entities": [str(ids[2])], "memories": ["y"]})
    with database() as db:
        assert people.forget(db, ids[0], ids[1])
        db.commit()
        assert [f.content for f in db.scalars(select(SemanticMemory))] == ["Nora lives in Porto."]
        assert db.scalars(select(EpisodicMemory)).all() == [] and db.scalars(select(MemoryLetGoRequest)).all() == []
        assert db.get(MemoryEntity, ids[2]) is not None and db.get(SemanticMemory, nora_fact.id) is not None
        with pytest.raises(people.PeopleError):
            people.forget(db, ids[0], ids[0])
    assert [r["memories"] for r in _records(_trace)] == [["y"]]


# --------------------------------------------------------------------------- #
# The migration, on real-shaped data
# --------------------------------------------------------------------------- #


def test_migration_on_real_shaped_data() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run the migration")
    name = "people_memory_" + uuid.uuid4().hex[:12]
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    target = make_url(url).set(database=name).render_as_string(hide_password=False)
    backend = Path(__file__).resolve().parents[1]

    def alembic(*args: str) -> None:
        subprocess.run([sys.executable, "-m", "alembic", *args], cwd=backend, check=True, capture_output=True,
                       env={**os.environ, "DATABASE_URL": target, "PYTHONPATH": str(backend)})

    engine = create_engine(target)
    u, conv, nora, m1, m2, ep1, ep2 = (uuid.uuid4() for _ in range(7))
    try:
        alembic("upgrade", "b8e3f6a2d9c4")
        with engine.begin() as c:
            c.execute(text("INSERT INTO users (id, name, email, hashed_password) VALUES (:u, 'Vincent', 'a@x', 'x')"),
                      {"u": u})
            c.execute(text("INSERT INTO conversations (id, user_id) VALUES (:c, :u)"), {"c": conv, "u": u})
            c.execute(text("INSERT INTO chat_messages (id, conversation_id, role, content) VALUES "
                           "(:a, :c, 'user', 'my sister Nora lives in Porto'), (:b, :c, 'assistant', 'nice')"),
                      {"a": m1, "b": m2, "c": conv})
            c.execute(text("INSERT INTO memory_entities (id, user_id, kind, name, relation) "
                           "VALUES (:e, :u, 'person', 'Nora', 'sister')"), {"e": nora, "u": u})
            c.execute(text("INSERT INTO memory_entities (id, user_id, kind, name, is_owner) "
                           "VALUES (:u, :u, 'person', 'Vincent', true)"), {"u": u})
            for key, entity, source in (("k_own", u, m1), ("k_nora", nora, m1), ("k_none", None, None)):
                c.execute(text(
                    "INSERT INTO semantic_memories (id, user_id, kind, content, normalized_key, importance, "
                    "confidence, status, access_count, entity_id, source_message_id) VALUES (gen_random_uuid(), :u, "
                    "'fact', :t, :k, 0.5, 1, 'active', 0, :e, :s)"), {"u": u, "t": key, "k": key, "e": entity, "s": source})
            c.execute(text("INSERT INTO episodic_memories (id, user_id, summary, source_message_ids, context) VALUES "
                           "(:a, :u, 'visited Nora', jsonb_build_array(CAST(:m AS text)), '{}'), "
                           "(:b, :u, 'built a house', '[]', '{\"source\": \"game\"}')"),
                      {"a": ep1, "b": ep2, "u": u, "m": str(m1)})
            c.execute(text("INSERT INTO memory_entity_links (user_id, entity_id, episode_id, role) "
                           "VALUES (:u, :e, :ep, 'about')"), {"u": u, "e": nora, "ep": ep1})
        alembic("upgrade", "c2e7a4f9d1b6")

        def check(c) -> None:
            speakers = dict(c.execute(text("SELECT role, speaker_entity_id FROM chat_messages")).all())
            assert speakers == {"user": u, "assistant": None}
            facts = {r.normalized_key: (r.told_by_entity_id, r.basis, r.sources) for r in c.execute(text(
                "SELECT normalized_key, told_by_entity_id, basis, sources FROM semantic_memories"))}
            assert facts == {"k_own": (u, "said", [{"app": str(m1)}]), "k_nora": (u, "told", [{"app": str(m1)}]),
                             "k_none": (u, "said", [])}
            episodes = {r.id: (r.entity_id, r.told_by_entity_id, r.basis, r.sources) for r in c.execute(text(
                "SELECT id, entity_id, told_by_entity_id, basis, sources FROM episodic_memories"))}
            assert episodes == {ep1: (nora, u, "told", [{"app": str(m1)}]), ep2: (u, None, "saw", [])}
            writes = c.execute(text("SELECT conversation_id, from_sequence, through_sequence, status "
                                    "FROM memory_writes")).all()
            assert writes == [(conv, 1, 2, "backlog")]

        with engine.begin() as c:
            check(c)
            # Two people may now share a key; the same person may not have it twice.
            c.execute(text("INSERT INTO semantic_memories (id, user_id, kind, content, normalized_key, importance, "
                           "confidence, status, access_count, entity_id, basis) VALUES (gen_random_uuid(), :u, "
                           "'fact', 'x', 'k_own', 0.5, 1, 'active', 0, :e, 'told')"), {"u": u, "e": nora})
            c.execute(text("DELETE FROM semantic_memories WHERE entity_id = :e AND normalized_key = 'k_own'"),
                      {"e": nora})
        with pytest.raises(Exception):
            with engine.begin() as c:
                c.execute(text("INSERT INTO semantic_memories (id, user_id, kind, content, normalized_key, "
                               "importance, confidence, status, access_count, entity_id, basis) VALUES "
                               "(gen_random_uuid(), :u, 'fact', 'x', 'k_own', 0.5, 1, 'active', 0, :u, 'said')"),
                          {"u": u})
        from importlib import util
        spec = util.spec_from_file_location("m", backend / "alembic/versions/c2e7a4f9d1b6_people_memory.py")
        module = util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with engine.begin() as c:
            module.backfill(c)  # running it again changes nothing
            check(c)
        alembic("downgrade", "b8e3f6a2d9c4")
        with engine.begin() as c:
            columns = {r[0] for r in c.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'semantic_memories'"))}
            assert not {"basis", "told_by_entity_id", "sources", "let_go_at"} & columns
            assert c.execute(text("SELECT count(*) FROM semantic_memories")).scalar() == 3
        alembic("upgrade", "head")
        with engine.begin() as c:
            check(c)
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
