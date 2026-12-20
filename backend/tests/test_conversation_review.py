"""Her conversation reviewer (app/ai/conversation_review.py, services/conversation_review.py)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from app.ai import conversation_review as C
from db_support import database, db_env  # noqa: F401
from look_back_support import review_once


OWNER = "owner-entity"


def _stretch(**over) -> C.Stretch:
    values = dict(
        before=[],
        lines=[C.Line("m1", "Nov 30 19:02", "they", "can you attack in clash", "id-1", name="Vincent (p1)"),
               C.Line(None, "Nov 30 19:07", "record", "your tools this turn: your hands on their phone, 60 actions"),
               C.Line("m2", "Nov 30 19:07", "you", "We got **1 star and 87%**. We're back at your village now :)",
                      "id-2"),
               C.Line("m3", "Nov 30 19:08", "they", "ok", "id-3", name="Vincent (p1)")],
        notes=[C.Note("n-mine", "talk", "to_try", "After a game I list everything.", about="p1"),
               C.Note("n-theirs", "person", "known", "Short replies when busy.", source="user", about="p1"),
               C.Note("n-pinned", "talk", "known", "One thing, not all.", pinned=True, about="p1")],
        people={"p1": OWNER}, names={"p1": "Vincent"}, owner="p1", close={"p1"},
        watch={"p1": ["Opening with the score after every attack."]},
        open_questions={"p1": ["Does he want the attack told back to him?"]},
    )
    values.update(over)
    return C.Stretch(**values)


def test_every_note_needs_messages_of_this_stretch_and_theirs_are_never_touched():
    review = C.Review(summary="an attack, then quiet", changes=[
        C.NoteChange(action="create", kind="person", status="known", text="He answers 'ok' when he's done (m3).",
                     evidence="m2-m3: one word after my report"),  # one person here: about them without a label
        C.NoteChange(action="create", kind="talk", text="People like short replies.", evidence="in general"),
        C.NoteChange(action="rewrite", note="n-mine", kind="talk", status="known",
                     text="After a game I report the score and he answers in one word.", evidence="m2, m3"),
        C.NoteChange(action="rewrite", note="n-theirs", kind="person", text="changed", evidence="m3"),
        C.NoteChange(action="remove", note="n-pinned", kind="talk", evidence="m3"),
        C.NoteChange(action="rewrite", note="nope", kind="talk", text="x", evidence="m1"),
        C.NoteChange(action="create", kind="talk", text="x" * (C.NOTE_CHARS + 1), evidence="m2"),
    ])
    kept, dropped = C.check(review, _stretch())
    assert [(c.action, c.kind, c.status, c.text, c.about) for c in kept] == [
        ("create", "person", "to_try", "He answers 'ok' when he's done.", "p1"),  # seen once; refs out of the note
        ("rewrite", "talk", "known", "After a game I report the score and he answers in one word.", "p1")]
    assert len(dropped) == 5
    assert any("no message of this stretch" in d for d in dropped)
    assert sum("the user's or pinned" in d for d in dropped) == 2


def test_the_owner_has_their_own_caps_and_everyone_else_smaller_ones():
    full = [C.Note(f"n{i}", "talk", "known", f"note {i}", about="p1") for i in range(C.NOTES_PER_KIND["talk"])]
    review = C.Review(summary="s", changes=[C.NoteChange(action="create", kind="talk", about="p1", text="one more",
                                                         evidence="m2")])
    kept, dropped = C.check(review, _stretch(notes=full))
    assert kept == [] and "merge instead" in dropped[0]
    review.changes.insert(0, C.NoteChange(action="remove", note="n0", kind="talk", evidence="merged into one more"))
    kept, _ = C.check(review, _stretch(notes=full))
    assert [c.action for c in kept] == ["remove", "create"]
    # Someone else's cap is smaller, counted per person.
    theirs = [C.Note(f"s{i}", "talk", "known", f"sam {i}", about="p2")
              for i in range(C.PERSON_NOTES_PER_KIND["talk"])]
    group = _stretch(notes=theirs, people={"p1": OWNER, "p2": "sam"}, names={"p1": "Vincent", "p2": "Sam"})
    kept, dropped = C.check(C.Review(summary="s", changes=[
        C.NoteChange(action="create", kind="talk", about="p2", text="one more on Sam", evidence="m2"),
        C.NoteChange(action="create", kind="talk", about="Vincent", text="on Vincent", evidence="m2"),
        C.NoteChange(action="create", kind="talk", text="whose?", evidence="m2")]), group)
    assert [c.about for c in kept] == ["p1"]  # by name too
    assert "on p2" in dropped[0] and "no one in this conversation" in dropped[1]


def test_watch_lines_stay_unless_shown_wrong_and_new_ones_need_refs():
    stretch = _stretch()
    review = C.Review(summary="s", watch=[C.Watch(about="p1", text="Listing every moment of a game.", evidence="m2"),
                                          C.Watch(about="p1", text="Made up line.", evidence="always")])
    assert C.check_watch(review, stretch) == {"p1": ["Listing every moment of a game.",
                                                     "Opening with the score after every attack."]}  # still there
    review.unwatch = [C.Unwatch(about="p1", text="Opening with the score after every attack.", why="m2 shows otherwise")]
    assert C.check_watch(review, stretch) == {"p1": ["Listing every moment of a game."]}


def test_watch_lines_and_questions_only_for_people_she_talks_with():
    stretch = _stretch(people={"p1": OWNER, "p2": "maya", "p3": "sam"},
                       names={"p1": "Vincent", "p2": "Maya", "p3": "Sam"}, close={"p1", "p2"},
                       watch={"p1": [], "p2": ["Whether Maya wants plans or just to chat."]})
    review = C.Review(summary="s", watch=[C.Watch(about="p3", text="What Sam meant.", evidence="m1"),
                                          C.Watch(about="p2", text="Whether Maya is upset.", evidence="m3")],
                      questions=[C.Question(about="p3", question="Is Sam ok?", why="", messages=["m1"]),
                                 C.Question(about="p2", question="Is Maya coming?", why="", messages=["m3"])])
    watch = C.check_watch(review, stretch)
    assert watch == {"p1": [], "p2": ["Whether Maya is upset.", "Whether Maya wants plans or just to chat."]}
    kept, dropped = C.check_questions(review, stretch)
    assert [(label, q) for label, q, _, _ in kept] == [("p2", "Is Maya coming?")]
    assert "not someone you talk with here" in dropped[0]


def test_questions_are_about_this_stretch_and_not_already_open():
    review = C.Review(summary="s", questions=[
        C.Question(about="p1", question="Was 'ok' bored or busy?", why="I couldn't tell", messages=["m3"]),
        C.Question(about="p1", question="Does he want the attack told back to him?", why="", messages=["m2"]),
        C.Question(about="p1", question="Something general?", why="", messages=[]),
    ])
    kept, dropped = C.check_questions(review, _stretch())
    assert kept == [("p1", "Was 'ok' bored or busy?", "I couldn't tell", ["id-3"])]
    assert len(dropped) == 2


def test_the_stretch_reads_with_refs_records_and_whose_notes_are_whose():
    text = C.render_stretch(_stretch(), owner="Vincent")
    assert "m2 [Nov 30 19:07] You: We got **1 star and 87%**" in text
    assert "m1 [Nov 30 19:02] Vincent (p1): can you attack in clash" in text
    assert "- p1 = Vincent (the person whose phone and app this is); you talk with them" in text
    assert "(your tools this turn: your hands on their phone, 60 actions)" in text
    assert "n-theirs [about p1] (Vincent's" in text and "pinned by Vincent: never rewrite or remove it" in text
    assert "Questions you already have open about p1" in text


def test_one_prompt_and_one_policy_for_every_conversation():
    app, phone = C.system_prompt(owner="Vincent"), C.system_prompt(phone=True, owner="Vincent")
    assert "{" not in app and "{" not in phone
    assert "This is a chat on Vincent's phone" in phone and "This is a chat on" not in app
    assert "give their label in about" in app and "Questions: at most 3" in app
    assert "the user" not in app.lower().replace("the user's", "")  # named
    assert "private details" not in C.POLICY and "about this person" in C.POLICY
    assert not hasattr(C, "PHONE_POLICY")


def test_her_notes_and_watch_lines_read_as_her_experience():
    notes = C.notes_text([C.Note("a", "talk", "to_try", "One thing after a game."),
                          C.Note("b", "person", "known", "Writes in lowercase.", source="user")])
    assert notes.startswith("## What you've learned from talking with them")
    assert "How you are with them:\n- (to try) One thing after a game." in notes
    assert "About them:\n- (the user's) Writes in lowercase." in notes
    assert C.notes_text([]) is None and C.watch_text([]) is None
    assert C.watch_text(["x"]).endswith("\n- x")


def test_her_prompt_carries_notes_in_the_standing_part_and_watch_lines_in_the_moment():
    from app.ai.context import AgentRuntimeContext
    from app.ai.prompts import build_prompt_parts

    context = AgentRuntimeContext(user_id=uuid.uuid4(), talk_notes="## What you've learned from talking with them",
                                  talk_watch="What you watch for in how you talk with them:\n- one thing")
    standing, moment = build_prompt_parts(context)
    assert "What you've learned from talking with them" in standing and "What you watch for" not in standing
    assert "What you watch for in how you talk with them" in moment


def test_a_quiet_conversation_is_reviewed_once_and_her_questions_become_her_thoughts(db_env):
    from app.db.models import (ChatMessage, Conversation, ConversationReview, MindThought, Observation, PersonWatch,
                               PracticeNote, User, WorkingItem)
    from app.services import conversation_review as service

    with db_env.db() as db:
        user = User(email=f"{uuid.uuid4().hex}@x.test", hashed_password="x", name="T")
        db.add(user)
        db.flush()
        conv = Conversation(user_id=user.id)
        db.add(conv)
        db.flush()
        for role, content in (("user", "can you attack"), ("assistant", "We got 2 stars. Back at your village."),
                              ("user", "ok")):
            db.add(ChatMessage(conversation_id=conv.id, role=role, content=content))
            db.flush()
        theirs = PracticeNote(user_id=user.id, surface="conversation", place="conversation", kind="person",
                              source="user", text="Short replies when busy.")  # an older place: still the owner's
        db.add(theirs)
        db.commit()
        user_id, conv_id = user.id, conv.id

    seen = {}

    def judge(text):
        seen["text"] = text
        return C.Review(summary="an attack, a one-word answer", looking_back="first look back",
                        watch=[C.Watch(text="Reporting the score and where things ended up.", evidence="m2")],
                        changes=[C.NoteChange(action="create", kind="talk", text="After the attack I reported it.",
                                              evidence="m2-m3"),
                                 C.NoteChange(action="create", kind="person", text="Men want it short.",
                                              evidence="m3")],
                        questions=[C.Question(question="Was 'ok' bored or busy?", why="couldn't tell",
                                              messages=["m3"])])

    def policy(notes):
        return C.Verdicts(verdicts=[C.Verdict(id=n["id"], keep="Men" not in n["text"], why="about a group")
                                    for n in notes])

    soon = datetime.now(timezone.utc) + timedelta(minutes=1)
    assert review_once(now=soon, judge=judge, policy=policy) is False  # not quiet long enough yet
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert review_once(now=later, judge=judge, policy=policy) is True
    assert "m1 [" in seen["text"] and "T (user): ok" in seen["text"] and "Short replies when busy." in seen["text"]
    assert review_once(now=later, judge=judge, policy=policy) is False  # reviewed: nothing new

    with db_env.db() as db:
        row = db.query(ConversationReview).filter_by(conversation_id=conv_id).one()
        assert (row.outcome, row.source, row.from_sequence, row.through_sequence) == ("reviewed", "app", 1, 3)
        assert row.people == [user_id]
        assert db.get(PersonWatch, (user_id, user_id)).lines == ["Reporting the score and where things ended up."]
        kept = {n.text: n for n in db.query(PracticeNote).filter_by(user_id=user_id).all()}
        created = kept["After the attack I reported it."]
        assert (created.status, created.surface, created.place, created.person_id) == (
            "to_try", "conversation", str(user_id), user_id)
        assert "Men want it short." not in kept  # the policy check dropped it
        assert db.query(WorkingItem).filter_by(user_id=user_id).count() == 0  # memory keeps it on its own worker
        thought = db.query(MindThought).filter_by(user_id=user_id).one()
        assert (thought.trigger, thought.conclusion_kind, thought.question) == (
            "look_back", "question", "Was 'ok' bored or busy?")
        assert thought.thinking.startswith("From looking back over your conversation")
        handed = db.query(Observation).filter_by(user_id=user_id, kind="thought_concluded").one()
        assert handed.payload["basis"]["messages"]  # the message it's about
        assert handed.payload["person_id"] == str(user_id) and handed.payload["phone_conversation_id"] is None

    notes, watch = service.for_turn(user_id)
    assert "After the attack I reported it." in notes and "Short replies when busy." in notes
    assert watch.endswith("- Reporting the score and where things ended up.")

    # A new message starts the next stretch; it reads this review as the past and keeps the watch line.
    with db_env.db() as db:
        db.add(ChatMessage(conversation_id=conv_id, role="user", content="another one?"))
        db.commit()

    def judge_again(text):
        seen["again"] = text
        return C.Review(summary="asked again")

    assert review_once(now=later + timedelta(hours=1), judge=judge_again, policy=policy) is True
    assert "an attack, a one-word answer" in seen["again"] and "first look back" in seen["again"]
    assert "Reporting the score and where things ended up." in seen["again"]
    assert service.for_turn(user_id)[1].endswith("- Reporting the score and where things ended up.")


def test_a_failing_policy_check_keeps_nothing_new(db_env):
    kept = [C.Checked("create", None, "talk", "to_try", "a", "m1"), C.Checked("remove", "x", "talk", "known", "b", "gone")]
    from app.services import conversation_review as service

    def broken(notes):
        raise RuntimeError("down")

    out, dropped = service._passing(kept, broken)
    assert [c.action for c in out] == ["remove"] and "policy check failed" in dropped[0]
