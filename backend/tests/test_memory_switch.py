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
    MemoryLetGoRequest, PageLine, WorkingItem,
)
from app.schemas.long_term_memory import LineCorrection, TurnCheck
from app.services import long_term_memory, memory_let_go, memory_writer, pages, people, recall
from tests.db_support import database  # noqa: F401
from tests.look_back_support import write_once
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
    assert write_once(now=LATER, model=_scripted(first))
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

    assert write_once(now=LATER + timedelta(hours=1), model=model)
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
    assert write_once(now=LATER, model=_scripted(writing))
    with database() as db:
        from app.db.models import MemoryEntity

        [ruth] = db.scalars(select(MemoryEntity).where(MemoryEntity.name == "Ruth")).all()
        about = db.scalars(select(PageLine.content).where(PageLine.entity_id == ruth.id)).all()
        assert sorted(about) == ["Ruth hates hospitals.", "Ruth is in hospital after a fall."]


def test_a_disagreement_with_what_she_knows_is_one_line_with_both_sides(database) -> None:
    with database() as db:
        user, conversation, *_ = _theo_and_maya(db)
        _say(db, conversation, "user", "honestly i hate rain", NOW + timedelta(minutes=2))
        db.commit()

    def model(text_, *, phone):
        ref = _ref_of(text_, "likes rain")
        return W.Writing(memories=[_memory(about="user", refs=["m4"], key="preference:weather",
                                           content="The user hates rain.", value="hates rain")],
                         conflicts=[W.Disagreement(about="user", key="preference:weather", known=ref, sides=[
                             W.Side(who="user", says="The user hates rain.", refs=["m4"])])])

    assert write_once(now=LATER, model=model)
    with database() as db:
        fact = db.scalar(select(PageLine).where(PageLine.normalized_key == "preference:weather"))
        assert [s["says"] for s in fact.sides] == ["The user likes rain.", "The user hates rain."]
        assert fact.content.endswith("I don't know which.")
    [record] = _records(Path(memory_writer.TRACE_PATH))
    assert any("disagree" in s for s in record["saved"]["skipped"])


def test_what_a_pending_request_covers_is_kept_as_let_go(database) -> None:
    with database() as db:
        user, conversation, maya, _ = _theo_and_maya(db)
        request = MemoryLetGoRequest(user_id=user.id, asked_by=user.id, words="forget what I said about Maya's mom",
                                     about="Maya's mom", source={"app": str(uuid.uuid4())}, matched=[])
        db.add(request)
        db.commit()
    writing = W.Writing(memories=[_memory(refs=["m1"], covered_by="r1")])
    assert write_once(now=LATER, model=_scripted(writing))
    with database() as db:
        fact = db.scalar(select(PageLine).where(PageLine.content == "Maya's mom lives in Toronto."))
        assert fact.let_go_at is not None and fact.let_go_by == user.id
        request = db.get(MemoryLetGoRequest, request.id)
        assert request.status == "matched" and request.matched == [{"kind": "line", "id": str(fact.id)}]


def test_a_request_found_in_the_stretch_is_recorded_and_lets_go_what_it_covers(database) -> None:
    with database() as db:
        user, conversation, *_ = _theo_and_maya(db)
        _say(db, conversation, "user", "actually forget the rain thing", NOW + timedelta(minutes=2))
        db.commit()

    def model(text_, *, phone):
        ref = _ref_of(text_, "likes rain")
        return W.Writing(let_go=[W.LetGo(asked_by="user", about="the rain thing", words="forget the rain thing",
                                         refs=["m4"], covers=[ref])])

    assert write_once(now=LATER, model=model)
    with database() as db:
        fact = db.scalar(select(PageLine).where(PageLine.normalized_key == "preference:weather"))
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
        assert saved["plans"] == [] and len(saved["lines"]) == 1
        fact = db.get(PageLine, uuid.UUID(saved["lines"][0]))
        assert (fact.entity_id, fact.told_by_entity_id) == (theo.id, theo.id)
        assert fact.sources == [{"phone": "c_theo", "event": "e1", "by": str(theo.id)}]
        assert db.scalars(select(WorkingItem)).all() == []


# --------------------------------------------------------------------------- #
# The per-turn pass: corrections and disagreements only
# --------------------------------------------------------------------------- #


def test_the_owners_correction_changes_the_line_at_once_and_an_older_look_back_never_undoes_it(
        database, monkeypatch) -> None:
    with database() as db:
        user, conversation, maya, _ = _theo_and_maya(db)
        line = _fact(db, user, "Maya's mom lives in Toronto.", entity_id=maya.id, key="relationship:mom_location",
                     said_at=NOW)
        message = _say(db, conversation, "user", "no wait, she moved to Porto", NOW + timedelta(minutes=2))
        db.commit()
        shown = {"l1": line.id}
        check = TurnCheck(corrections=[
            LineCorrection(line="l1", content="Maya's mom lives in Porto.", previous="Toronto", value="Porto",
                           user_words="she moved to Porto"),
            LineCorrection(line="l1", content="Maya's mom lives in Rome.", value="Rome", user_words="it's Rome"),
            LineCorrection(line="l7", content="Something else.", value="x", user_words="no wait")])
        # Words that aren't in the message, and a line that wasn't shown, change nothing.
        assert long_term_memory._apply_corrections(db, user.id, check, shown, message.content, message) == [line.id]
        db.commit()
        line_id = line.id

    def model(text_, *, phone):  # the look back reads the older message first
        return W.Writing(memories=[_memory(refs=["m1"], value="Toronto", updates=_ref_of(text_, "Porto"))])

    assert write_once(now=LATER, model=model)
    with database() as db:
        line = db.get(PageLine, line_id)
        assert line.content == "Maya's mom lives in Porto."
        assert line.history[0]["content"] == "Maya's mom lives in Toronto."
        assert line.sources == [{"app": str(message.id), "by": str(user.id)}]


def test_the_per_turn_prompt_asks_only_for_corrections(monkeypatch) -> None:
    sent: dict = {}

    def parse(**kwargs):
        sent.update(kwargs)
        return SimpleNamespace(status="completed", output_parsed=TurnCheck())

    monkeypatch.setattr(long_term_memory, "_client", lambda: SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    assert long_term_memory._extract("it's Porto", "ok", [], ["l1 (about Maya) Maya lives in Rome."]).corrections == []
    assert sent["text_format"] is TurnCheck and "l1 (about Maya)" in sent["input"][1]["content"]


def test_let_go_facts_are_never_checked_against_each_turn(database) -> None:
    with database() as db:
        user = _user(db)
        kept = _fact(db, user, "The user likes tea.")
        gone = _fact(db, user, "The user's brother is in rehab.")
        memory_let_go.mark(db, gone, by=user.id, source={"app": "x"})
        db.commit()
        assert [f.id for f in long_term_memory._correctable(db, user.id, "tea")] == [kept.id]


# --------------------------------------------------------------------------- #
# Letting go
# --------------------------------------------------------------------------- #


def _covers(*ids):
    return lambda who, about, words, shown, chat: memory_let_go.Covered(covers=list(ids))


def test_the_owners_request_finds_what_it_covers_and_lets_it_go(database) -> None:
    with database() as db:
        user = _user(db)
        theo = _person(db, user, "Theo")
        mine = _fact(db, user, "The user had a fight with their brother.")
        theirs = _fact(db, user, "Theo says the brother fight was bad.", entity_id=theo.id,
                       told_by_entity_id=theo.id, basis="said")
        _fact(db, user, "The user likes tea.")
        seen: list = []

        def judge(who, about, words, shown, chat):
            seen.append((who, [m["text"] for m in shown]))
            return memory_let_go.Covered(covers=[m["id"] for m in shown if "tea" not in m["text"]] + ["m9"])

        row, let = memory_let_go.request(db, user.id, asked_by=user.id, words="forget the fight with my brother",
                                         about="the fight with their brother", source={"app": "a1"}, judge=judge)
        db.commit()
        assert seen[0][0] == "the user" and len(seen[0][1]) == 3  # no word has to match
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

        def judge(who, about, words, rows, chat):
            shown.extend(m["text"] for m in rows)
            return memory_let_go.Covered(covers=[m["id"] for m in rows])

        _row, let = memory_let_go.request(db, user.id, asked_by=theo.id, words="forget my party",
                                          about="Theo's party", source={"phone": "c", "event": "e"}, judge=judge)
        assert {r.id for r in let} == {his.id, old_number.id}
        assert owners.let_go_at is None and claimed.let_go_at is None
        assert sorted(shown) == sorted(f"about Theo, fact: {f.content}" for f in (his, old_number))  # only theirs, shown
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
        memory_let_go.mark(db, secret, by=user.id, source={"app": "x"})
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
        assert db.get(PageLine, fact_id).let_go_at is not None
        [row] = db.scalars(select(MemoryLetGoRequest)).all()
        assert row.source == {"app": str(message_id)}


# --------------------------------------------------------------------------- #
# A phone audience hears back only what it has seen
# --------------------------------------------------------------------------- #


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
        # Her own row comes first (PLAN_HER_LIFE.md), then everyone she knows.
        assert [(p["text"], p["how"], p["memories"]) for p in listed] == [
            (people.SELF_LABEL, "self", 0), (people.who(db, user.id, nora.id).text(), "heard", 1)]
        assert route.forget_person(nora.id, user=user, db=db).status_code == 204
        assert [p["is_self"] for p in people.everyone(db, user.id)] == [True]
        assert db.scalars(select(PageLine)).all() == []
        with pytest.raises(route.HTTPException) as owner:
            route.forget_person(user.id, user=user, db=db)
        assert owner.value.status_code == 409


# --------------------------------------------------------------------------- #
# One page per person, from chat to her prompt (PLAN_MEMORY_SIMPLE.md, step 2)
# --------------------------------------------------------------------------- #


def test_the_same_thing_in_three_chats_is_one_line_with_three_sources(database) -> None:
    with database() as db:
        user, conversation, *_ = _theo_and_maya(db)
    assert write_once(now=LATER, model=_scripted(W.Writing(memories=[_memory(refs=["m1"])])))
    for n in (1, 2):
        at = LATER + timedelta(hours=2 * n)
        with database() as db:
            _say(db, conversation, "user", "maya's mom in toronto again", at)
            db.commit()
        assert write_once(now=at + timedelta(hours=1), model=lambda t, *, phone: W.Writing(
            memories=[_memory(refs=["m1"], key="place:parents", updates=_ref_of(t, "Toronto"))]))
    with database() as db:
        [line] = db.scalars(select(PageLine).where(PageLine.content.contains("Toronto"))).all()
        assert len(line.sources) == 3


def test_an_indirect_request_takes_the_memory_and_the_note_and_leaves_the_rest(database) -> None:
    from app.services import who_comes_up

    with database() as db:
        user = _user(db)
        daniel = _person(db, user, "Daniel", "brother")
        conversation = _conversation(db, user)
        _say(db, conversation, "user", "forget the argument with my brother. I start at the archive monday", NOW)
        fell_out = _fact(db, user, "He fell out with Daniel.", entity_id=daniel.id)
        _fact(db, user, "Daniel has a boat.", entity_id=daniel.id)
        hint = pages.add_note(db, user.id, entity_id=user.id, kind="person", status="to_try",
                              text="He goes quiet when family comes up.", evidence="m2", sources=[], said_at=NOW)
        db.commit()
        covered = [fell_out.id, hint.id]

    def model(text_, *, phone):
        return W.Writing(
            memories=[_memory(about="user", refs=["m1"], key="work:archive", content="He starts at the archive Monday.")],
            let_go=[W.LetGo(asked_by="user", about="the argument with his brother",
                            words="forget the argument with my brother", refs=["m1"],
                            covers=[_ref_of(text_, "fell out")] if "fell out" in text_ else [])])

    original = memory_let_go._judge
    shown: list = []

    def judge(who, about, words, rows, chat):
        shown.extend(m["text"] for m in rows)
        assert any("archive" in said for _, said in chat)  # it reads the chat the words came in
        return memory_let_go.Covered(covers=[m["id"] for m in rows if "fell out" in m["text"] or "quiet" in m["text"]])

    memory_let_go._judge = judge
    try:
        assert write_once(now=LATER, model=model)
    finally:
        memory_let_go._judge = original
    assert any("goes quiet" in x for x in shown) and any("has a boat" in x for x in shown)
    with database() as db:
        gone = {x.id for x in db.scalars(select(PageLine).where(PageLine.let_go_at.is_not(None)))}
        assert gone == set(covered)
        assert {x.content for x in pages.basics(db, user.id, {user.id})} == {"He starts at the archive Monday."}
        mine = "\n".join(who_comes_up.about(db, user.id, db.get(type(daniel), daniel.id)))
        assert "Daniel has a boat." in mine and "fell out" not in mine  # she doesn't raise it on her own
        assert who_comes_up.notes(db, user.id, {user.id}) == []


def test_letting_go_reaches_what_she_still_wonders_about_it(database) -> None:
    from app.ai import conversation_review as C
    from app.db.models import ConversationReview, MindThought, PersonWatch
    from app.services import conversation_review, memory_manager, thought_memory

    with database() as db:
        user = _user(db)
        theo = _person(db, user, "Theo")
        conversation = _conversation(db, user)
        people.owner_entity(db, user.id)
        db.add(PersonWatch(user_id=user.id, person_id=user.id, lines=["Are they done with the fight?", "Why bass?"]))
        db.add(PersonWatch(user_id=user.id, person_id=theo.id, lines=["Is Theo tired of the fight?"]))
        asked = memory_manager.add_item(db, user.id, kind="question", text_="Who started the fight?",
                                        owner="columbina", epistemic="inferred", person_id=user.id)
        kept = memory_manager.add_item(db, user.id, kind="question", text_="Which bass do they play?",
                                       owner="columbina", epistemic="inferred", person_id=user.id)
        look = ConversationReview(user_id=user.id, source="app", conversation_id=conversation.id, from_sequence=1,
                                  through_sequence=1, outcome="reviewed")
        db.add(look)
        db.flush()
        stretch = C.Stretch(before=[], lines=[], people={"user": str(user.id)}, names={"user": "Sam"}, owner="user", close={"user"})
        conversation_review._hand_questions(db, user.id, look, stretch, [
            ("user", "Do they miss him since the fight?", "couldn't tell", []),
            ("user", "Do they like the rain?", "couldn't tell", [])])
        db.commit()

        def judge(who, about, words, rows, chat):
            return memory_let_go.Covered(covers=[m["id"] for m in rows if "fight" in m["text"]])

        # Theo's words reach only what she wonders about him.
        _row, let = memory_let_go.request(db, user.id, asked_by=theo.id, words="forget the fight", about="the fight",
                                          source={"phone": "c", "event": "e"}, judge=judge)
        assert [r.text for r in let] == ["Is Theo tired of the fight?"]
        row, let = memory_let_go.request(db, user.id, asked_by=user.id, words="forget the fight", about="the fight",
                                         source={"app": "a1"}, judge=judge)
        db.commit()
        assert len(let) == 3 and row.status == "matched"
        assert {m["kind"] for m in row.matched} == {"watch", "item", "thought"}
        assert conversation_review.watch_of(db, user.id, user.id) == ["Why bass?"]
        assert conversation_review.watch_of(db, user.id, theo.id) == []
        assert asked.status == "dropped" and asked.closed_at and asked.let_go_at and kept.status == "open"
        assert conversation_review._open_questions(db, user.id, {user.id}) == ["Which bass do they play?"]
        assert {t.question: t.status for t in db.scalars(select(MindThought))} == {
            "Do they miss him since the fight?": "dropped", "Do they like the rain?": "done"}
    # The question still waiting for memory never becomes one of hers; the other one does.
    while thought_memory.run_once(judge=lambda thought, shown: thought_memory.Judgement(keep=True)):
        pass
    with database() as db:
        open_now = set(db.scalars(select(WorkingItem.text).where(WorkingItem.kind == "question",
                                                                 WorkingItem.closed_at.is_(None))))
        assert open_now == {"Which bass do they play?", "Do they like the rain?"}


def test_how_she_describes_someone_is_let_go_too_and_the_person_stays(database) -> None:
    with database() as db:
        user = _user(db)
        petros, nora = _person(db, user, "Petros", "person they lent money to"), _person(db, user, "Nora", "sister")
        for who in (petros, nora):
            _fact(db, user, f"{who.name} lives in Athens.", entity_id=who.id)

        def judge(who, about, words, rows, chat):
            assert any(m["text"] == "how she describes Nora: sister" for m in rows)
            return memory_let_go.Covered(covers=[m["id"] for m in rows if "money" in m["text"]
                                                 and m["text"].startswith("how she describes")])

        row, _let = memory_let_go.request(db, user.id, asked_by=user.id, words="forget the loan", about="the loan",
                                          source={"app": "a1"}, judge=judge)
        db.commit()
        assert row.matched == [{"kind": "person", "id": str(petros.id)}]
        db.refresh(petros)
        assert (petros.name, petros.relation, nora.relation) == ("Petros", None, "sister")


def test_a_failed_request_never_logs_their_words(database, caplog) -> None:
    with database() as db:
        user = _user(db)
        theo = _person(db, user, "Theo")
        _fact(db, user, "Theo has a lump.", entity_id=theo.id, told_by_entity_id=theo.id, basis="said")

        def down(*args):
            raise RuntimeError("Theo has a lump")

        memory_let_go.request(db, user.id, asked_by=theo.id, words="forget the lump", about="the lump",
                              source={"phone": "c", "event": "e"}, judge=down)
        assert "pending" in caplog.text and "lump" not in caplog.text


def test_search_finds_what_a_long_page_doesnt_show(database) -> None:
    with database() as db:
        user = _user(db)
        for n in range(60):
            _fact(db, user, f"The user knows recipe number {n}.").importance = 0.9
        _fact(db, user, "The user once broke an ankle skating.").importance = 0.1
        db.commit()
        assert not any("ankle" in x.content for x in pages.basics(db, user.id, {user.id}))
        found = recall.search(db, recall.RecallRequest(user_id=user.id, query="ankle skating", purpose="reply", now=NOW))
        assert any("ankle" in str(r) for r in found.records)
