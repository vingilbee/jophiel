"""Looking back over chats on the user's phone (services/phone_review.py; the contract's phone form in
app/ai/conversation_review.py). Real Redis and PostgreSQL (TEST_REDIS_URL, TEST_DATABASE_URL); scripted models."""
from __future__ import annotations

import time

import pytest
from sqlalchemy import select

from app.ai import conversation_review as C
from app.db.models import PhonePerson, PracticeNote
from app.services import phone_people, phone_relationships, phone_review
from db_support import db_env, database  # noqa: F401
from test_phone_actions import channel, headers  # noqa: F401
from test_phone_people import _settings, chat, message, owner, report, send  # noqa: F401
from test_phone_phase8 import _forget_this_phone  # noqa: F401
from test_phone_relationships import env  # noqa: F401

BAND = "n_band"


@pytest.fixture
def trail(env, monkeypatch):
    monkeypatch.setattr(phone_review, "_client", lambda: env.bus)
    return env


def band(*messages, revision=1):
    return chat(BAND, "c_band", "Band", list(messages), group=True, revision=revision)


def later() -> float:
    return time.time() + 3600


def scripted(*changes, summary="a plan for saturday"):
    seen = {}

    def judge(text):
        seen["text"] = text
        return C.Review(summary=summary, reading="they sorted out who brings what", changes=list(changes))

    return judge, seen


def keep_all(notes):
    return C.Verdicts(verdicts=[C.Verdict(id=n["id"], keep=True) for n in notes])


# --------------------------------------------------------------------------- #
# The contract's phone form
# --------------------------------------------------------------------------- #

def _stretch(**over):
    values = dict(before=[], lines=[C.Line("m1", "Nov 30 19:00", "they", "I'll bring snacks", name="Rina (p1)"),
                                   C.Line("m2", "Nov 30 19:01", "they", "ok", name="The user"),
                                   C.Line("m3", "Nov 30 19:02", "they", "I'll drive", name="Budi (p2)")],
                  people={"p1": "rina-id", "p2": "budi-id"}, where="a group chat \"Band\"")
    values.update(over)
    return C.Stretch(**values)


def test_every_note_on_the_phone_is_about_one_person_in_the_chat():
    review = C.Review(summary="s", changes=[
        C.NoteChange(action="create", kind="person", about="p1", text="Rina offers to bring things.",
                     evidence="m1"),
        C.NoteChange(action="create", kind="person", text="Someone drives.", evidence="m3"),
        C.NoteChange(action="create", kind="person", about="p9", text="Who?", evidence="m3"),
    ])
    kept, dropped = C.check(review, _stretch())
    assert [(c.about, c.text) for c in kept] == [("p1", "Rina offers to bring things.")]
    assert len(dropped) == 2 and all("no one in this chat" in d for d in dropped)


def test_the_cap_is_per_person():
    full = [C.Note(f"n{i}", "person", "known", f"note {i}", about="p1")
            for i in range(C.PHONE_NOTES_PER_KIND["person"])]
    review = C.Review(summary="s", changes=[
        C.NoteChange(action="create", kind="person", about="p1", text="one more on Rina", evidence="m1"),
        C.NoteChange(action="create", kind="person", about="p2", text="Budi offers to drive.", evidence="m3")])
    kept, dropped = C.check(review, _stretch(notes=full))
    assert [c.about for c in kept] == ["p2"] and "on p1" in dropped[0]


def test_the_phone_reviewer_is_told_whose_chat_it_is_and_that_each_note_is_about_one_person():
    prompt = C.system_prompt(phone=True)
    assert "This chat isn't with the user" in prompt and "Every note is about one person" in prompt
    assert "Never a note about the user" not in prompt  # the user may come into a note (PLAN_PEOPLE_P3.md)
    assert "{" not in prompt and "No watch lines and no questions here" in prompt
    assert "Things other people said" not in prompt  # here other people are who she learns about
    text = C.render_stretch(_stretch())
    assert text.startswith('Where: a group chat "Band"') and "m1 [Nov 30 19:00] Rina (p1): I'll bring snacks" in text
    assert "m2 [Nov 30 19:01] The user: ok" in text


# --------------------------------------------------------------------------- #
# The trail, the review and what she reads
# --------------------------------------------------------------------------- #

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
        C.NoteChange(action="create", kind="talk", about="p2", text="I never wrote to Budi.", evidence="m2"))
    assert phone_review.run_once(now=time.time(), judge=judge, policy=keep_all) is False  # not quiet yet
    assert phone_review.run_once(now=later(), judge=judge, policy=keep_all) is True
    assert "Rina (p1): I'll bring snacks" in seen["text"] and "Budi (p2): I'll drive us there" in seen["text"]
    assert "The user: great, see you saturday" in seen["text"] and 'group chat "Band"' in seen["text"]
    # Reviewed, but kept for her memory writer (PLAN_PEOPLE_P2.md 2d): let go once both are done with it.
    assert len(phone_review.entries(trail.bus, trail.user, "c_band")) == 3
    assert phone_review.run_once(now=later(), judge=judge, policy=keep_all) is False  # reviewed once
    with trail.db() as db:
        rina = db.scalar(select(PhonePerson.id).where(PhonePerson.display_name == "Rina"))
        notes = db.scalars(select(PracticeNote).where(PracticeNote.surface == "phone_person")).all()
        assert [(n.place, n.kind, n.status, n.text) for n in notes] == [
            (str(rina), "person", "to_try", "Rina offers to bring food for plans.")]
        lines = phone_relationships.relationship_lines(db, trail.user, rina, None)
    assert any("Rina offers to bring food for plans." in line for line in lines)
    assert "Rina offers to bring food for plans." in phone_people.read_person(trail.user, "Rina")
    assert "Rina offers to bring food" not in phone_people.read_person(trail.user, "Budi")  # hers only


def test_her_own_reply_reads_as_hers_and_the_users_as_theirs(trail):
    report(trail, chat("n_rina", "c_rina", "Rina", [message("e_r1", "Rina", "p_rina", "hi! who's this?")]))
    send(trail, "Hi Rina, it's Jophiel")
    report(trail, chat("n_rina", "c_rina", "Rina", [message("e_r1", "Rina", "p_rina", "hi! who's this?"),
                                                    owner("e_o1", "Hi Rina, it's Jophiel"),
                                                    owner("e_o2", "that's my assistant lol"),
                                                    message("e_r2", "Rina", "p_rina", "oh cool")], revision=2))
    judge, seen = scripted()
    assert phone_review.run_once(now=later(), judge=judge, policy=keep_all)
    text = seen["text"]
    assert "You: Hi Rina, it's Jophiel" in text and text.count("Hi Rina, it's Jophiel") == 1
    assert "The user: that's my assistant lol" in text


def test_a_chat_with_no_one_else_in_it_isnt_reviewed(trail):
    report(trail, chat("n_note", "c_self", "Me", [owner("e_o1", "remember milk")]))
    judge, seen = scripted()
    assert phone_review.run_once(now=later(), judge=judge, policy=keep_all)
    assert seen == {}  # nothing to learn about anyone: no model call


def test_switching_notifications_off_wipes_the_trails(trail):
    report(trail, band(message("e_b1", "Rina", "p_rina", "I'll bring snacks")))
    assert trail.bus.exists(phone_review._trail_key(trail.user, "c_band"))
    response = trail.client.post("/api/phone/notifications", headers=headers(trail.token),
                                 json={"posted": [], "removed": [], "all_removed": True})
    assert response.status_code == 200
    assert not trail.bus.exists(phone_review._trail_key(trail.user, "c_band"))


def test_a_note_about_the_user_never_passes_and_a_failing_check_keeps_nothing(trail):
    report(trail, band(message("e_b1", "Rina", "p_rina", "is Vincent still sick?")))
    judge, _ = scripted(C.NoteChange(action="create", kind="person", about="p1",
                                     text="Rina knows Vincent has been sick.", evidence="m1"))
    asked = []

    def policy(notes):
        asked.append(notes)
        return C.Verdicts(verdicts=[C.Verdict(id=n["id"], keep=False, why="about the user") for n in notes])

    assert phone_review.run_once(now=later(), judge=judge, policy=policy)
    assert asked and asked[0][0]["text"] == "Rina knows Vincent has been sick."
    report(trail, band(message("e_b2", "Rina", "p_rina", "ok see you"), revision=2))

    def down(notes):
        raise RuntimeError("check model down")

    judge, _ = scripted(C.NoteChange(action="create", kind="person", about="p1", text="Rina signs off briefly.",
                                     evidence="m1"))
    assert phone_review.run_once(now=later(), judge=judge, policy=down)
    with trail.db() as db:
        assert db.scalars(select(PracticeNote).where(PracticeNote.surface == "phone_person")).all() == []


def test_the_policy_check_gets_the_phone_policy():
    seen = {}

    class Parsed:
        output_parsed = C.Verdicts(verdicts=[])

    class Client:
        class responses:  # noqa: N801
            @staticmethod
            def parse(**kwargs):
                seen.update(kwargs)
                return Parsed

    from app.services import long_term_memory
    original = long_term_memory._client
    long_term_memory._client = lambda: Client
    try:
        phone_review._policy([{"id": "0", "kind": "person", "text": "x"}])
    finally:
        long_term_memory._client = original
    assert seen["input"][0]["content"] == C.PHONE_POLICY
