"""Looking back over chats on the user's phone: the trail (services/phone_review.py) and the one reviewer
(services/conversation_review.py, PLAN_PEOPLE_P4.md). Real Redis and PostgreSQL (TEST_REDIS_URL, TEST_DATABASE_URL);
scripted models."""
from __future__ import annotations

import time

import pytest
from sqlalchemy import select

from app.ai import conversation_review as C
from app.db.models import (ConversationReview, Conversation, MemoryEntity, PersonWatch, PhoneOutbound, PhonePerson,
                           PracticeNote, WorkingItem)
from app.services import conversation_review as review, people, phone_people, phone_relationships, phone_review
from db_support import db_env, database  # noqa: F401
from test_phone_actions import channel, headers  # noqa: F401
from test_phone_people import _settings, chat, message, owner, report, send  # noqa: F401
from test_phone_phase8 import _forget_this_phone  # noqa: F401
from test_phone_relationships import env  # noqa: F401

BAND = "n_band"


@pytest.fixture
def trail(env, monkeypatch):
    monkeypatch.setattr(phone_review, "_client", lambda: env.bus)
    env.bus.delete(phone_review.USERS_KEY)  # only this test's user: never a trail left by another run
    return env


def band(*messages, revision=1):
    return chat(BAND, "c_band", "Band", list(messages), group=True, revision=revision)


def later() -> float:
    return time.time() + 3600


def scripted(*changes, summary="a plan for saturday", **more):
    seen = {}

    def judge(text):
        seen["text"] = text
        return C.Review(summary=summary, reading="they sorted out who brings what", changes=list(changes), **more)

    return judge, seen


def keep_all(notes):
    return C.Verdicts(verdicts=[C.Verdict(id=n["id"], keep=True) for n in notes])


def entity(env, name: str):
    with env.db() as db:
        return db.scalar(select(PhonePerson.entity_id).where(PhonePerson.display_name == name))


def notes(env):
    with env.db() as db:
        return db.scalars(select(PracticeNote).where(PracticeNote.kind.in_(("talk", "person")))).all()


def test_every_chat_she_sees_waits_on_a_trail_then_is_reviewed_once(trail):
    report(trail, band(message("e_b1", "Rina", "p_rina", "I'll bring snacks"),
                       message("e_b2", "Budi", "p_budi", "I'll drive us there")))
    report(trail, band(message("e_b1", "Rina", "p_rina", "I'll bring snacks"),
                       message("e_b2", "Budi", "p_budi", "I'll drive us there"),
                       owner("e_o1", "great, see you saturday"), revision=2))  # the same messages again: once each
    assert trail.bus.hlen(phone_review._trail_key(trail.user, "c_band")) == 3
    judge, seen = scripted(
        C.NoteChange(action="create", kind="person", about="p1", text="Rina offers to bring food for plans (m1).",
                     evidence="m1"),
        C.NoteChange(action="create", kind="talk", about="p2", text="I never wrote to Budi.", evidence="m2"),
        C.NoteChange(action="create", kind="person", about="p3", text="They settle plans in one line.",
                     evidence="m3"))
    assert review.run_once(now=time.time(), judge=judge, policy=keep_all) is False  # not quiet yet
    assert review.run_once(now=later(), judge=judge, policy=keep_all) is True
    text = seen["text"]
    assert "Rina (p1): I'll bring snacks" in text and "Budi (p2): I'll drive us there" in text
    assert "(p3): great, see you saturday" in text and 'group chat "Band"' in text  # the owner has a label too
    # Reviewed, but kept for her memory writer (PLAN_PEOPLE_P2.md 2d): let go once both are done with it.
    assert len(phone_review.entries(trail.bus, trail.user, "c_band")) == 3
    assert review.run_once(now=later(), judge=judge, policy=keep_all) is False  # reviewed once
    rina = entity(trail, "Rina")
    kept = {n.text: n for n in notes(trail)}
    assert (kept["Rina offers to bring food for plans."].surface,
            kept["Rina offers to bring food for plans."].place) == ("conversation", str(rina))
    # The owner's note from a group stretch is theirs, read with the app chat's notes.
    assert kept["They settle plans in one line."].person_id == trail.user
    assert "They settle plans in one line." in review.for_turn(trail.user)[0]
    assert "I never wrote to Budi." not in kept  # no talk note where she didn't write
    with trail.db() as db:
        row = db.scalar(select(ConversationReview))
        assert (row.source, row.phone_conversation_id, row.conversation_id) == ("phone", "c_band", None)
        assert set(row.people) == {rina, entity(trail, "Budi"), trail.user}
        lines = phone_relationships.relationship_lines(db, trail.user, db.scalar(
            select(PhonePerson.id).where(PhonePerson.display_name == "Rina")), None)
    assert any("Rina offers to bring food for plans." in line for line in lines)
    assert "Rina offers to bring food for plans." in phone_people.read_person(trail.user, "Rina")
    assert "Rina offers to bring food" not in phone_people.read_person(trail.user, "Budi")  # hers only


def test_a_phone_review_keeps_no_message_text_anywhere_it_writes(trail, monkeypatch, tmp_path):
    from app.db.models import MindThought

    monkeypatch.setattr(review, "TRACE_PATH", str(tmp_path / "trace.jsonl"))
    long = "my secret plan is pineapple pizza on the roof tonight"
    report(trail, chat("n_theo", "c_theo", "Theo", [message("e_t1", "Theo", "p_theo", long)]))
    send(trail, "Sounds fun", conversation="c_theo")  # she wrote to him: watch lines and questions are open
    report(trail, chat("n_theo", "c_theo", "Theo", [message("e_t1", "Theo", "p_theo", long),
                                                    owner("e_o1", "Sounds fun"),
                                                    message("e_t2", "Theo", "p_theo", "my code is 4812")], revision=2))
    judge, _ = scripted(
        C.NoteChange(action="create", kind="person", about="p1", text="Theo told me my code is 4812.",
                     evidence="m3: he wrote 'my code is 4812'"),
        C.NoteChange(action="create", kind="talk", about="p1", text="When he shares a plan I answer briefly.",
                     evidence=f"m1-m2: '{long}'"),
        summary="Theo said my code is 4812 and that My secret plan is pineapple pizza on the roof.",
        looking_back="New: he shares codes like 4812.",
        watch=[C.Watch(about="p1", text="Why he wrote my code is 4812.", evidence="m3")],
        questions=[C.Question(about="p1", question="Why tell me my code is 4812?", why=f"he wrote '{long}'",
                              messages=["m3"])])

    def quoting(text):
        return judge(text).model_copy(update={"reading": "the plan is pineapple pizza on the roof tonight, he says"})

    assert review.run_once(now=later(), judge=quoting, policy=keep_all)
    trace = (tmp_path / "trace.jsonl").read_text()
    assert "pineapple" not in trace and "my code is 4812" not in trace and '"source": "phone"' in trace
    assert '"summary"' not in trace and '"reading"' not in trace  # counts and what changed only
    with trail.db() as db:
        row = db.scalar(select(ConversationReview))
        theo = entity(trail, "Theo")
        written = [row.summary, row.looking_back, row.changes, row.watch, row.questions,
                   [(n.text, n.evidence) for n in notes(trail)], db.get(PersonWatch, (trail.user, theo)).lines,
                   [(t.text, t.question, t.thinking) for t in db.scalars(select(MindThought))]]
        kept = " ".join(str(v) for v in written)
        assert "pineapple" not in kept and "my code is 4812" not in kept
        assert row.summary.startswith("Theo said […] and that […]")  # her own words stay
        assert "4812" in row.looking_back  # not a whole message, not a long run: her own sentence stays
    assert C.system_prompt(phone=True).count("never quote their") == 1


def test_a_failed_phone_review_keeps_only_the_kind_of_failure(trail, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(review, "TRACE_PATH", str(tmp_path / "trace.jsonl"))
    report(trail, chat("n_theo", "c_theo", "Theo", [message("e_t1", "Theo", "p_theo", "my code is 4812")]))

    def judge(text):
        C.Question.model_validate({"question": ["my code is 4812"], "why": "x"})  # an error echoing its input

    assert review.run_once(now=later(), judge=judge, policy=keep_all)
    trace = (tmp_path / "trace.jsonl").read_text()
    assert '"outcome": "failed: ValidationError"' in trace and "4812" not in trace
    assert "4812" not in caplog.text
    with trail.db() as db:
        assert db.scalar(select(ConversationReview)).outcome == "failed"


def test_an_emoji_only_message_is_never_kept_quoted():
    assert C.scrub("Theo wrote 💔", ["💔"]) == "Theo wrote […]"
    assert C.scrub("She sent 😂😂, then ❤️.", ["😂😂", "❤️"]) == "She sent […], then […]."
    assert C.scrub("he wrote 'my code is 4812', ok!", ["my code is 4812", "ok"]) == "he wrote '[…]', ok!"
    assert C.scrub("a plan, for dinner.", ["my secret plan is pineapple pizza tonight"]) == "a plan, for dinner."


def test_a_message_arriving_during_the_review_is_the_next_stretchs_alone(trail):
    report(trail, band(message("e_b1", "Rina", "p_rina", "I'll bring snacks")))
    texts = []

    def judge(text):
        texts.append(text)
        if len(texts) == 1:  # while the model thinks: a new message, and another worker looking
            report(trail, band(message("e_b1", "Rina", "p_rina", "I'll bring snacks"),
                               message("e_b2", "Budi", "p_budi", "I'll drive"), revision=2))
            again = phone_review.take(trail.bus, trail.user, "c_band")
            assert [e["event"] for e in again] == ["e_b2"]  # never e_b1 twice
            trail.bus.zadd(phone_review._due_key(trail.user), {"c_band": 0})  # left for the next run
        return C.Review(summary="s")

    assert review.run_once(now=later(), judge=judge, policy=keep_all)
    assert "I'll bring snacks" in texts[0] and "I'll drive" not in texts[0]
    report(trail, band(message("e_b1", "Rina", "p_rina", "I'll bring snacks"),
                       message("e_b2", "Budi", "p_budi", "I'll drive"),
                       message("e_b3", "Budi", "p_budi", "at 8"), revision=3))
    assert review.run_once(now=later(), judge=judge, policy=keep_all)
    assert "at 8" in texts[1] and "I'll bring snacks" not in texts[1] and "I'll drive" not in texts[1]


def test_a_question_for_someone_else_is_never_read_in_the_app_chat(trail):
    from app.services import memory_manager, open_questions

    report(trail, chat("n_theo", "c_theo", "Theo", [message("e_t1", "Theo", "p_theo", "hey")]))
    with trail.db() as db:
        people.owner_entity(db, trail.user)
        mine = memory_manager.add_item(db, trail.user, kind="question", text_="Is the user free?", owner="columbina",
                                       epistemic="inferred", person_id=trail.user)
        theirs = memory_manager.add_item(db, trail.user, kind="question", text_="Is Theo ok?", owner="columbina",
                                         epistemic="inferred", person_id=entity(trail, "Theo"))
        db.commit()
        assert [q.id for q in open_questions._questions(db, trail.user, ("open",))] == [mine.id]
        assert theirs.id


def test_her_own_reply_reads_as_hers_and_the_owners_as_theirs(trail):
    report(trail, chat("n_rina", "c_rina", "Rina", [message("e_r1", "Rina", "p_rina", "hi! who's this?")]))
    send(trail, "Hi Rina, it's Jophiel")
    report(trail, chat("n_rina", "c_rina", "Rina", [message("e_r1", "Rina", "p_rina", "hi! who's this?"),
                                                    owner("e_o1", "Hi Rina, it's Jophiel"),
                                                    owner("e_o2", "that's my assistant lol"),
                                                    message("e_r2", "Rina", "p_rina", "oh cool")], revision=2))
    judge, seen = scripted()
    assert review.run_once(now=later(), judge=judge, policy=keep_all)
    text = seen["text"]
    assert "You: Hi Rina, it's Jophiel" in text and text.count("Hi Rina, it's Jophiel") == 1
    assert "(p2): that's my assistant lol" in text
    assert "p1 = Rina" in text and "you talk with them" in text  # she wrote to Rina


def test_a_chat_where_only_the_owner_wrote_is_still_about_them(trail):
    report(trail, chat("n_note", "c_self", "Me", [owner("e_o1", "remember milk"), owner("e_o2", "and eggs")]))
    judge, seen = scripted(C.NoteChange(action="create", kind="person", about="p1",
                                        text="They keep shopping lists in a chat to themselves.", evidence="m1, m2"))
    assert review.run_once(now=later(), judge=judge, policy=keep_all)
    assert "p1 = " in seen["text"] and "(p1): remember milk" in seen["text"]
    [note] = notes(trail)
    assert note.person_id == trail.user  # about the owner, read with the app chat's notes
    with trail.db() as db:
        assert db.scalar(select(ConversationReview)).people == [trail.user]


def test_switching_notifications_off_wipes_the_trails(trail):
    report(trail, band(message("e_b1", "Rina", "p_rina", "I'll bring snacks")))
    assert trail.bus.exists(phone_review._trail_key(trail.user, "c_band"))
    response = trail.client.post("/api/phone/notifications", headers=headers(trail.token),
                                 json={"posted": [], "removed": [], "all_removed": True})
    assert response.status_code == 200
    assert not trail.bus.exists(phone_review._trail_key(trail.user, "c_band"))


def test_a_failing_check_keeps_nothing(trail):
    report(trail, band(message("e_b1", "Rina", "p_rina", "ok see you")))

    def down(notes):
        raise RuntimeError("check model down")

    judge, _ = scripted(C.NoteChange(action="create", kind="person", about="p1", text="Rina signs off briefly.",
                                     evidence="m1"))
    assert review.run_once(now=later(), judge=judge, policy=down)
    assert notes(trail) == []


def test_a_long_chat_is_due_at_the_same_count_as_the_app(trail, _settings):
    from app.core.config import get_settings

    settings = get_settings().model_copy(update={"conversation_review_max_messages": 4})
    import app.services.phone_review as module
    original = module.get_settings
    module.get_settings = lambda: settings
    try:
        report(trail, band(*[message(f"e_{i}", "Rina", "p_rina", f"line {i}") for i in range(3)]))
        assert phone_review.due(trail.bus, trail.user, time.time()) is None
        report(trail, band(*[message(f"e_{i}", "Rina", "p_rina", f"line {i}") for i in range(4)], revision=2))
        assert phone_review.due(trail.bus, trail.user, time.time()) == "c_band"
    finally:
        module.get_settings = original


def test_two_workers_never_take_one_stretch(trail):
    report(trail, band(message("e_b1", "Rina", "p_rina", "hi")))
    first = phone_review.take(trail.bus, trail.user, "c_band")
    assert [e["event"] for e in first] == ["e_b1"]
    assert phone_review.take(trail.bus, trail.user, "c_band") == []  # already off the due list
    with trail.db() as db:
        assert review._claim_phone(db, trail.user, "c_band", first) is not None
    with trail.db() as db:
        assert review._claim_phone(db, trail.user, "c_band", first) is None  # the same entries: one claim


def _group_with_a_reply(trail):
    """The owner, Maya and Sam write in a group; she replies to Maya once."""
    group = [message("e_g1", "Maya", "p_maya", "who's in for friday?"),
             owner("e_g2", "me!"),
             message("e_g3", "Sam", "p_sam", "maybe")]
    report(trail, chat("n_grp", "c_grp", "Friday", group, group=True))
    action = send(trail, "Count me in, Maya", conversation="c_grp")
    with trail.db() as db:
        maya = db.scalar(select(PhonePerson).where(PhonePerson.display_name == "Maya"))
        db.get(PhoneOutbound, action).recipient_person_id = maya.id
        db.commit()
    report(trail, chat("n_grp", "c_grp", "Friday", [*group, owner("e_g4", "Count me in, Maya")], group=True,
                       revision=2))


def test_watch_lines_and_questions_go_only_to_people_she_talks_with(trail):
    _group_with_a_reply(trail)
    with trail.db() as db:  # an older line about Sam, and one about the owner, from elsewhere
        sam = db.scalar(select(PhonePerson.entity_id).where(PhonePerson.display_name == "Sam"))
        db.add(PersonWatch(user_id=trail.user, person_id=sam, lines=["Whether Sam ever commits."]))
        db.commit()
    judge, seen = scripted(
        watch=[C.Watch(about="p1", text="Whether Maya plans for everyone.", evidence="m1"),
               C.Watch(about="p2", text="Whether they want to go at all.", evidence="m2"),
               C.Watch(about="p3", text="What Sam's maybe means.", evidence="m3")],
        questions=[C.Question(about="p1", question="Is Maya hosting?", why="unclear", messages=["m1"]),
                   C.Question(about="p3", question="Is Sam coming?", why="unclear", messages=["m3"])])
    assert review.run_once(now=later(), judge=judge, policy=keep_all)
    assert "p1 = Maya" in seen["text"] and "p3 = Sam" in seen["text"]
    assert "you only watched them: notes only" in seen["text"]
    with trail.db() as db:
        maya = db.scalar(select(PhonePerson.entity_id).where(PhonePerson.display_name == "Maya"))
        lines = {w.person_id: w.lines for w in db.scalars(select(PersonWatch))}
        assert lines[maya] == ["Whether Maya plans for everyone."]
        assert lines[trail.user] == ["Whether they want to go at all."]
        assert lines[sam] == ["Whether Sam ever commits."]  # not covered: left as it was
        row = db.scalar(select(ConversationReview))
        assert [q["person"] for q in row.questions] == [str(maya)]


def test_a_question_about_someone_on_the_phone_is_theirs_and_offered_when_they_write(trail, monkeypatch):
    from app.db.models import CoordinatorWork
    from app.services import open_questions, thought_memory

    report(trail, chat("n_theo", "c_theo", "Theo", [message("e_t1", "Theo", "p_theo", "did you see it?")]))
    send(trail, "See what, Theo?", conversation="c_theo")
    report(trail, chat("n_theo", "c_theo", "Theo", [message("e_t1", "Theo", "p_theo", "did you see it?"),
                                                    owner("e_t2", "See what, Theo?"),
                                                    message("e_t3", "Theo", "p_theo", "never mind")], revision=2))
    judge, _ = scripted(questions=[C.Question(about="p1", question="What did Theo want me to see?", why="dropped",
                                              messages=["m3"])])
    assert review.run_once(now=later(), judge=judge, policy=keep_all)
    while thought_memory.run_once(judge=lambda thought, shown: thought_memory.Judgement(keep=True)):
        pass
    theo = entity(trail, "Theo")
    with trail.db() as db:
        item = db.scalar(select(WorkingItem).where(WorkingItem.kind == "question"))
        assert (item.person_id, item.phone_conversation_id) == (theo, "c_theo")
        theo_phone = db.scalar(select(PhonePerson.id).where(PhonePerson.display_name == "Theo"))
        db.add(Conversation(user_id=trail.user))
        db.commit()
    assert "What did Theo want me to see?" in phone_people.read_person(trail.user, "Theo")
    with trail.db() as db:
        # Theo's message is the newest there and can be answered: offered as a follow-up bound to him, once.
        offered = open_questions.hand_over(db)
        assert offered and "offered" in offered[0]
        work = db.scalar(select(CoordinatorWork).where(CoordinatorWork.kind == "wake"))
        assert work.input["phone_follow_up"]["person_id"] == str(theo_phone)
        assert work.input["wake"] == "question" and work.input["third_party"] is True
        assert open_questions.hand_over(db) == []


def test_forgetting_someone_takes_their_watch_lines_and_their_place_in_her_reviews(trail):
    _group_with_a_reply(trail)
    judge, _ = scripted(watch=[C.Watch(about="p1", text="Whether Maya plans for everyone.", evidence="m1")])
    assert review.run_once(now=later(), judge=judge, policy=keep_all)
    maya = entity(trail, "Maya")
    with trail.db() as db:
        people.forget(db, trail.user, maya)
        db.commit()
        assert db.get(PersonWatch, (trail.user, maya)) is None
        row = db.scalar(select(ConversationReview))
        assert maya not in row.people and trail.user in row.people
        assert db.get(MemoryEntity, maya) is None
