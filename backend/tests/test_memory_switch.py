"""The switch (PLAN_PEOPLE_P2.md 2c): the memory writer keeps her memories; the per-turn pass keeps only corrections
and disagreements; "forget that" is letting go (services/memory_let_go.py, her let_go tool); let-go memories stay out
of what's put in front of her; a phone audience hears back only what it has seen; erasing someone from the System
page. Real PostgreSQL (``TEST_DATABASE_URL``); scripted models."""
from __future__ import annotations

import asyncio
import re
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.ai import memory_writer as W
from app.db.models import (
    MemoryConflict, MemoryLetGoRequest, PhonePerson, SemanticMemory, WorkingItem,
)
from app.schemas.long_term_memory import CorrectionCandidate, TurnCheck
from app.services import long_term_memory, memory_let_go, memory_writer, people, phone_reply_check, recall
from tests.db_support import database  # noqa: F401
from tests.test_memory_writer import (  # noqa: F401 - _trace is an autouse fixture there, used here too
    NOW, _conversation, _fact, _memory, _person, _records, _say, _scripted, _theo_and_maya, _trace, _user,
)

LATER = NOW + timedelta(hours=1)


def _ref_of(text_: str, words: str) -> str:
    """The k ref the writer was shown for a memory with these words."""
    found = re.search(rf"- (k\d+) about [^\n]*{re.escape(words)}", text_)
    assert found, text_
    return found.group(1)


# --------------------------------------------------------------------------- #
# The writer saves
# --------------------------------------------------------------------------- #


def test_a_plan_said_again_revises_the_one_it_updates_never_a_second(database) -> None:
    with database() as db:
        user, conversation, maya, _ = _theo_and_maya(db)
    first = W.Writing(memories=[_memory(about="h1", refs=["m3"], kind="plan", key="plan:pottery",
                                        content="Maya has pottery on Thursdays.", words="pottery class thursdays")])
    assert memory_writer.run_once(now=LATER, model=_scripted(first))
    with database() as db:
        _say(db, conversation, "user", "oh maya's pottery class moved to fridays", LATER + timedelta(minutes=1))
        db.commit()
    seen: dict = {}

    def model(text_, *, phone):
        seen["text"] = text_
        ref = _ref_of(text_, "pottery")
        # Another key and other words: only "updates" says it's the same plan (the eval's duplicates).
        return W.Writing(memories=[_memory(about="h1", refs=["m1"], kind="plan", key="plan:clay_class",
                                           content="Maya's pottery class is on Fridays now.", updates=ref,
                                           words="pottery class moved to fridays")])

    assert memory_writer.run_once(now=LATER + timedelta(hours=1), model=model)
    with database() as db:
        plans = db.scalars(select(WorkingItem).where(WorkingItem.kind == "plan",
                                                     WorkingItem.closed_at.is_(None))).all()
        assert len(plans) == 1 and "Fridays" in plans[0].text


def test_someone_new_in_the_stretch_gets_a_row_once_and_their_memories(database) -> None:
    with database() as db:
        user, conversation, *_ = _theo_and_maya(db)
        _say(db, conversation, "user", "my neighbour Ruth fell, she's in hospital. ruth hates hospitals",
             NOW + timedelta(minutes=2))
        db.commit()
    writing = W.Writing(new_people=[W.NewPerson(ref="n1", name="Ruth", relation="neighbour")], memories=[
        _memory(about="n1", refs=["m4"], key="health:hospital", content="Ruth is in hospital after a fall."),
        _memory(about="n1", refs=["m4"], key="preference:hospitals", content="Ruth hates hospitals.")])
    assert memory_writer.run_once(now=LATER, model=_scripted(writing))
    with database() as db:
        from app.db.models import MemoryEntity

        [ruth] = db.scalars(select(MemoryEntity).where(MemoryEntity.name == "Ruth")).all()
        about = db.scalars(select(SemanticMemory.content).where(SemanticMemory.entity_id == ruth.id)).all()
        assert sorted(about) == ["Ruth hates hospitals.", "Ruth is in hospital after a fall."]


def test_a_disagreement_with_what_she_knows_is_kept_unresolved_and_the_fact_left_as_it_was(database) -> None:
    with database() as db:
        user, conversation, *_ = _theo_and_maya(db)
        _say(db, conversation, "user", "honestly i hate rain", NOW + timedelta(minutes=2))
        db.commit()

    def model(text_, *, phone):
        ref = _ref_of(text_, "likes rain")
        return W.Writing(memories=[_memory(about="user", refs=["m4"], key="preference:weather",
                                           content="The user hates rain.", value="hates rain")],
                         conflicts=[W.Disagreement(about="user", known=ref, refs=["m4"], stated="hates rain")])

    assert memory_writer.run_once(now=LATER, model=model)
    with database() as db:
        fact = db.scalar(select(SemanticMemory).where(SemanticMemory.normalized_key == "preference:weather"))
        assert fact.content == "The user likes rain."
        [conflict] = db.scalars(select(MemoryConflict)).all()
        assert conflict.fact_id == fact.id and conflict.stated == "hates rain"
    [record] = _records(Path(memory_writer.TRACE_PATH))
    assert any("disagrees" in s for s in record["saved"]["skipped"])


def test_what_a_pending_request_covers_is_kept_as_let_go(database) -> None:
    with database() as db:
        user, conversation, maya, _ = _theo_and_maya(db)
        request = MemoryLetGoRequest(user_id=user.id, asked_by=user.id, words="forget what I said about Maya's mom",
                                     about="Maya's mom", source={"app": str(uuid.uuid4())}, matched=[])
        db.add(request)
        db.commit()
    writing = W.Writing(memories=[_memory(refs=["m1"], covered_by="r1")])
    assert memory_writer.run_once(now=LATER, model=_scripted(writing))
    with database() as db:
        fact = db.scalar(select(SemanticMemory).where(SemanticMemory.content == "Maya's mom lives in Toronto."))
        assert fact.let_go_at is not None and fact.let_go_by == user.id
        request = db.get(MemoryLetGoRequest, request.id)
        assert request.status == "matched" and request.matched == [{"kind": "fact", "id": str(fact.id)}]


def test_a_request_found_in_the_stretch_is_recorded_and_lets_go_what_it_covers(database) -> None:
    with database() as db:
        user, conversation, *_ = _theo_and_maya(db)
        _say(db, conversation, "user", "actually forget the rain thing", NOW + timedelta(minutes=2))
        db.commit()

    def model(text_, *, phone):
        ref = _ref_of(text_, "likes rain")
        return W.Writing(let_go=[W.LetGo(asked_by="user", about="the rain thing", words="forget the rain thing",
                                         refs=["m4"], covers=[ref])])

    assert memory_writer.run_once(now=LATER, model=model)
    with database() as db:
        fact = db.scalar(select(SemanticMemory).where(SemanticMemory.normalized_key == "preference:weather"))
        assert fact.let_go_at is not None
        [request] = db.scalars(select(MemoryLetGoRequest)).all()
        assert request.asked_by == user.id and request.status == "matched" and "app" in request.source


def test_a_phone_plan_is_kept_as_a_fact_told_by_them(database) -> None:
    with database() as db:
        user = _user(db)
        theo = _person(db, user, "Theo")
        db.commit()
    message = W.Message(ref="m1", at=NOW, label="now", who="p1", text="dinner friday at 8?",
                        source={"phone": "c_theo", "event": "e1"})
    stretch = W.Stretch(where="phone", phone=True, messages=[message],
                        people=[W.Person("p1", str(theo.id), "Theo, on their phone", "talked", True)])
    writing = W.Writing(memories=[_memory(about="p1", refs=["m1"], basis="said", kind="plan", key="plan:dinner",
                                          content="Theo wants dinner Friday at 8.")])
    checked = W.check(writing, stretch)
    with database() as db:
        row = SimpleNamespace(user_id=user.id, conversation_id=None)
        saved = memory_writer.save(db, row, stretch, checked, checked.kept)
        db.commit()
        assert saved["plans"] == [] and len(saved["facts"]) == 1
        fact = db.get(SemanticMemory, uuid.UUID(saved["facts"][0]))
        assert (fact.entity_id, fact.told_by_entity_id) == (theo.id, theo.id)
        assert fact.sources == [{"phone": "c_theo", "event": "e1"}]
        assert db.scalars(select(WorkingItem)).all() == []


# --------------------------------------------------------------------------- #
# The per-turn pass: corrections and disagreements only
# --------------------------------------------------------------------------- #


def test_the_per_turn_pass_finds_only_corrections_and_disagreements(monkeypatch) -> None:
    sent: dict = {}
    answer = TurnCheck(corrections=[CorrectionCandidate(
        subject="Maya's mom", new_value="Porto", user_words="it's Porto", kind="mistaken")])

    def parse(**kwargs):
        sent.update(kwargs)
        return SimpleNamespace(status="completed", output_parsed=answer)

    monkeypatch.setattr(long_term_memory, "_client", lambda: SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    out = long_term_memory._extract("it's Porto", "ok")
    assert sent["text_format"] is TurnCheck
    assert out.memories == [] and out.forget == [] and [c.new_value for c in out.corrections] == ["Porto"]
    prompt = long_term_memory._prompt()
    assert "You store nothing" in prompt and "memories" not in prompt.replace("KNOWN memories", "")


def test_let_go_facts_are_never_checked_against_each_turn(database) -> None:
    with database() as db:
        user = _user(db)
        kept = _fact(db, user, "The user likes tea.")
        gone = _fact(db, user, "The user's brother is in rehab.")
        memory_let_go.mark(gone, by=user.id, source={"app": "x"})
        db.commit()
        assert [f.id for f in long_term_memory._known_facts(db, user.id)] == [kept.id]


# --------------------------------------------------------------------------- #
# Letting go
# --------------------------------------------------------------------------- #


def _covers(*ids):
    return lambda who, about, words, shown: memory_let_go.Covered(covers=list(ids))


def test_the_owners_request_finds_what_it_covers_and_lets_it_go(database) -> None:
    with database() as db:
        user = _user(db)
        theo = _person(db, user, "Theo")
        mine = _fact(db, user, "The user had a fight with their brother.")
        theirs = _fact(db, user, "Theo says the brother fight was bad.", entity_id=theo.id,
                       told_by_entity_id=theo.id, basis="said")
        _fact(db, user, "The user likes tea.")
        seen: list = []

        def judge(who, about, words, shown):
            seen.append((who, [m["text"] for m in shown]))
            return memory_let_go.Covered(covers=["m1", "m2", "m9"])  # m9 was never shown: ignored

        row, let = memory_let_go.request(db, user.id, asked_by=user.id, words="forget the fight with my brother",
                                         about="the fight with their brother", source={"app": "a1"}, judge=judge)
        db.commit()
        assert seen[0][0] == "the user" and len(seen[0][1]) == 2  # tea shares no word: never shown
        assert {r.id for r in let} == {mine.id, theirs.id} and row.status == "matched"
        # The same request again is the same row, and nothing is let go twice.
        again, let_again = memory_let_go.request(db, user.id, asked_by=user.id, words="forget the fight with my brother",
                                                 about="the fight with their brother", source={"app": "a1"},
                                                 judge=judge)
        assert again.id == row.id and let_again == []


def test_someone_elses_request_reaches_only_what_they_told_her_and_links_they_didnt_claim(database) -> None:
    with database() as db:
        user = _user(db)
        theo, old, claimer = _person(db, user, "Theo"), _person(db, user, "Theo (old number)"), \
            _person(db, user, "Theo?")
        owners = _fact(db, user, "Theo's party was loud.", entity_id=theo.id)  # the user told her
        his = _fact(db, user, "Theo's party was loud, he says.", entity_id=theo.id, told_by_entity_id=theo.id,
                    basis="said")
        old_number = _fact(db, user, "Theo's party was on the roof.", entity_id=theo.id,
                           told_by_entity_id=old.id, basis="said")
        claimed = _fact(db, user, "Theo's party had a band.", entity_id=theo.id, told_by_entity_id=claimer.id,
                        basis="said")
        plan = WorkingItem(user_id=user.id, kind="plan", owner="user", text="Theo's party Saturday")  # not stored
        people.link(db, user.id, theo.id, old.id, basis="seen", reason="new number")
        people.link(db, user.id, theo.id, claimer.id, basis="claimed", reason="says it's him")
        db.flush()
        shown: list = []

        def judge(who, about, words, rows):
            shown.extend(m["text"] for m in rows)
            return memory_let_go.Covered(covers=[m["id"] for m in rows])

        _row, let = memory_let_go.request(db, user.id, asked_by=theo.id, words="forget my party",
                                          about="Theo's party", source={"phone": "c", "event": "e"}, judge=judge)
        assert {r.id for r in let} == {his.id, old_number.id}
        assert owners.let_go_at is None and claimed.let_go_at is None
        assert sorted(shown) == sorted(f"fact: {f.content}" for f in (his, old_number))  # only theirs, shown
        assert not memory_let_go.allowed(db, user.id, theo.id, plan)


def test_a_request_whose_judge_fails_marks_nothing_and_stays_pending(database) -> None:
    with database() as db:
        user = _user(db)
        fact = _fact(db, user, "The user's surgery is on Monday.")

        def down(*args):
            raise RuntimeError("model down")

        row, let = memory_let_go.request(db, user.id, asked_by=user.id, words="forget my surgery",
                                         about="their surgery", source={"app": "s"}, judge=down)
        assert let == [] and row.status == "pending" and fact.let_go_at is None


def test_let_go_memories_stay_out_of_her_turns_and_are_marked_when_searched(database) -> None:
    with database() as db:
        user = _user(db)
        allergy = _fact(db, user, "The user is allergic to peanuts.")
        secret = _fact(db, user, "The user is afraid of hospitals.")
        for f in (allergy, secret):
            f.kind, f.importance = "constraint", 0.9
        memory_let_go.mark(secret, by=user.id, source={"app": "x"})
        db.commit()
        turn = recall.search(db, recall.RecallRequest(user_id=user.id, query="what should we cook tonight",
                                                      purpose="reply", now=NOW))
        ids = {r.ref.id for r in turn.records}
        assert str(allergy.id) in ids and str(secret.id) not in ids  # standing, but let go
        # They bring it up themselves: she still knows, marked.
        brought = recall.search(db, recall.RecallRequest(user_id=user.id, query="i'm scared of hospitals",
                                                         purpose="reply", now=NOW))
        [hit] = [r for r in brought.records if r.ref.id == str(secret.id)]
        assert hit.let_go == "the user"
        line = recall._record_line(hit, NOW, ZoneInfo("UTC"))
        assert "let go: the user asked you to let this go" in line


def test_the_let_go_tool_needs_their_own_words(database) -> None:
    from app.ai.tools.memory.let_go import build_let_go_tools

    with database() as db:
        user = _user(db)
        conversation = _conversation(db, user)
        fact = _fact(db, user, "The user's ex is called Sam.")
        message = _say(db, conversation, "user", "ugh forget I ever mentioned Sam", NOW)
        db.commit()
        user_id, message_id, fact_id = user.id, message.id, fact.id
    [tool] = build_let_go_tools(user_id, message_id=message_id)
    refused = asyncio.run(tool.ainvoke({"words": "forget about Sam please", "about": "their ex Sam"}))
    assert refused.startswith("Not done")
    original = memory_let_go._judge
    memory_let_go._judge = _covers("m1")
    try:
        done = asyncio.run(tool.ainvoke({"words": "forget I ever mentioned Sam", "about": "their ex Sam"}))
    finally:
        memory_let_go._judge = original
    assert done.startswith("Let go: 1 memory")
    with database() as db:
        assert db.get(SemanticMemory, fact_id).let_go_at is not None
        [row] = db.scalars(select(MemoryLetGoRequest)).all()
        assert row.source == {"app": str(message_id)}


# --------------------------------------------------------------------------- #
# A phone audience hears back only what it has seen
# --------------------------------------------------------------------------- #


def test_the_outgoing_check_reads_what_this_audience_has_seen(database) -> None:
    with database() as db:
        user = _user(db)
        theo = _person(db, user, "Theo")
        phone = PhonePerson(user_id=user.id, display_name="Theo", entity_id=theo.id, first_seen_at=NOW,
                            last_seen_at=NOW)
        db.add(phone)
        db.flush()
        _fact(db, user, "Theo plays bass.", entity_id=theo.id, told_by_entity_id=theo.id, basis="said",
              sources=[{"phone": "c_dm", "event": "e1"}])
        _fact(db, user, "Theo is job hunting.", entity_id=theo.id, told_by_entity_id=theo.id, basis="said",
              sources=[{"phone": "c_other", "event": "e2"}])
        _fact(db, user, "Theo owes the user money.", entity_id=theo.id, told_by_entity_id=user.id,
              sources=[{"phone": "c_dm", "event": "e3"}])  # the user's words, even if said there
        gone = _fact(db, user, "Theo's dad is ill.", entity_id=theo.id, told_by_entity_id=theo.id, basis="said",
                     sources=[{"phone": "c_dm", "event": "e4"}])
        memory_let_go.mark(gone, by=theo.id, source={"phone": "c_dm", "event": "e5"})
        db.flush()
        direct = phone_reply_check.remembered(db, user.id, "c_dm", phone, is_group=False)
        group = phone_reply_check.remembered(db, user.id, "c_group", phone, is_group=True)
        assert sorted(direct) == ["Theo is job hunting.", "Theo plays bass."]
        # Someone only claiming to be Theo reads nothing of his.
        impostor = _person(db, user, "Theo?")
        fake = PhonePerson(user_id=user.id, display_name="Theo?", entity_id=impostor.id, first_seen_at=NOW,
                           last_seen_at=NOW)
        db.add(fake)
        people.link(db, user.id, impostor.id, theo.id, basis="claimed", reason="says it's him")
        db.flush()
        assert phone_reply_check.remembered(db, user.id, "c_new", fake, is_group=False) == []
        assert group == []  # what Theo told her elsewhere is news to a group
        material = phone_reply_check.Material(audience="Theo (a direct chat)", is_group=False, recipient="Theo",
                                              remembered=direct)
        assert "Theo plays bass." in material.render("hey")


# --------------------------------------------------------------------------- #
# Erasing someone from the System page
# --------------------------------------------------------------------------- #


def test_everyone_she_knows_is_listed_and_someone_only_heard_of_can_be_erased(database) -> None:
    from app.api.routes import memory as route

    with database() as db:
        user = _user(db)
        nora = _person(db, user, "Nora", "sister")
        _fact(db, user, "Nora lives in Porto.", entity_id=nora.id)
        db.commit()
        listed = people.everyone(db, user.id)
        assert [(p["text"], p["how"], p["memories"]) for p in listed] == [
            (people.who(db, user.id, nora.id).text(), "heard", 1)]
        assert route.forget_person(nora.id, user=user, db=db).status_code == 204
        assert people.everyone(db, user.id) == [] and db.scalars(select(SemanticMemory)).all() == []
        with pytest.raises(route.HTTPException) as owner:
            route.forget_person(user.id, user=user, db=db)
        assert owner.value.status_code == 409
