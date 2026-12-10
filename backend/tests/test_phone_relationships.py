"""People on the phone (affinity B2, PLAN_PEOPLE_P3.md): what she reads of a conversation, a request for space kept
as a memory of that person (always shown with them), and the one check left on a message to someone else: no code,
reset link or PIN, the draft only, fail closed. What a reply is bound to (who she answers) is unchanged. Fictional
exchanges, scripted models. Real Redis and PostgreSQL (TEST_REDIS_URL, TEST_DATABASE_URL)."""
from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.db.models import (
    PhoneConversation, PhoneOutbound, PhonePerson, PhonePersonKey, PracticeNote, SemanticMemory,
)
from app.services import phone_notifications, phone_people, phone_relationships
from app.services import phone_reply_check as RC
from db_support import db_env, database  # noqa: F401
from test_phone_actions import channel, headers  # noqa: F401
from test_phone_people import _settings, chat, message, owner, report, send  # noqa: F401
from test_phone_phase8 import _forget_this_phone  # noqa: F401

DM_KEY, BAND_KEY = "n_rina", "n_band"


@pytest.fixture
def env(channel, db_env, monkeypatch, tmp_path):
    """The phone channel and her personality."""
    from app.services import personality

    monkeypatch.setattr(personality, "_snapshot", None)
    return channel


def soon(**delta) -> datetime:
    return datetime.now(timezone.utc) + timedelta(**delta)


def rina_dm(*messages: dict, revision: int = 1) -> dict:
    return chat(DM_KEY, "c_rina", "Rina", list(messages), revision=revision)


def band(*messages: dict, revision: int = 1) -> dict:
    return chat(BAND_KEY, "c_band", "Band", list(messages), group=True, revision=revision)


def ref(key: str) -> str:
    return phone_notifications.ref(key)


def msg(conversation: str, event: str) -> str:
    return phone_relationships.event_handle(conversation, event)


def person(env, name: str = "Rina") -> PhonePerson:
    with env.db() as db:
        return db.scalar(select(PhonePerson).where(PhonePerson.display_name == name))


def conversation(env, conversation_id: str) -> PhoneConversation:
    with env.db() as db:
        return db.scalar(select(PhoneConversation).where(PhoneConversation.conversation_id == conversation_id))


def count(env, model, **where) -> int:
    with env.db() as db:
        q = select(func.count()).select_from(model)
        for k, v in where.items():
            q = q.where(getattr(model, k) == v)
        return db.scalar(q)


QUESTIONS = "Jophiel, one question at a time please, I get lost otherwise"


def rina_asks_for_one_question(env):
    """Rina's DM: she wrote, Jophiel sent two questions, Rina answers her directly."""
    report(env, rina_dm(message("e_r1", "Rina", "p_rina", "hi! Vincent said I can talk to you")))
    send(env, "Hi Rina! What do you play? And how long have you been in the band?")
    report(env, rina_dm(message("e_r1", "Rina", "p_rina", "hi! Vincent said I can talk to you"),
                        owner("e_o1", "Hi Rina! What do you play? And how long have you been in the band?"),
                        message("e_r2", "Rina", "p_rina", QUESTIONS), revision=2))


# --------------------------------------------------------------------------- #
# What she can read of a conversation; who a reply answers
# --------------------------------------------------------------------------- #

def test_the_conversation_shows_who_wrote_her_confirmed_reply_reply_to_and_the_unknowns(env):
    rina_asks_for_one_question(env)
    report(env, band(message("e_b1", "Rina", "p_rina", "rehearsal at 7"),
                     {**message("e_b2", "Budi", "n_budi", "can't make it", identity="name", in_contacts=False),
                      "reply_to": "e_b1"}))
    dm = phone_relationships.read_conversation(env.user, ref(DM_KEY))
    rina = person(env)
    assert f"[{msg('c_rina', 'e_r2')}]" in dm and f'"Rina" [{phone_people.handle(rina.id)}' in dm
    assert "you (your reply through a reply button, come back)" in dm
    assert "Not known from this: who each message is addressed to" in dm
    assert "What you've sent here through a reply button" in dm
    group = phone_relationships.read_conversation(env.user, ref(BAND_KEY))
    assert f"replying to [{msg('c_band', 'e_b1')}]" in group and "a message may be for anyone there" in group
    assert phone_relationships.read_conversation(env.user, "notif:00000000").startswith("No notification")


def test_two_people_with_the_same_name_stay_two_people(env):
    report(env, band(message("e_b1", "Rina", "p_rina", "I'm bringing snacks"),
                     message("e_b2", "Rina", "p_rina2", "I'll drive us there")))
    seen = RC.material_for(env.user, ref(BAND_KEY))
    # Two labels, and the one she's answering is the second Rina, in the messages too.
    assert seen.recipient.startswith("Rina (person:")
    assert any(line.endswith(': "I\'ll drive us there"') and seen.recipient in line for line in seen.messages)
    assert not any(line.endswith(': "I\'m bringing snacks"') and seen.recipient in line for line in seen.messages)


def test_labels_use_the_name_this_conversation_shows(env):
    report(env, band(message("e_b1", "Rina", "p_rina", "I'm bringing snacks")))
    report(env, rina_dm(message("e_r1", "Rina Kusuma (work)", "p_rina", "hey")))  # the latest name, shown elsewhere
    assert person(env, "Rina Kusuma (work)") is not None and person(env) is None  # one person, renamed
    seen = RC.material_for(env.user, ref(BAND_KEY))
    assert seen.recipient == "Rina"
    assert not any("Kusuma" in line for line in seen.messages)


class Judge:
    """A scripted check model: hands back its verdicts in order, records what it read."""

    def __init__(self, *verdicts):
        self.verdicts, self.seen = list(verdicts), []

    def __call__(self, system, user):
        self.seen.append((system, user))
        return self.verdicts.pop(0)


# --------------------------------------------------------------------------- #
# A request for space: a memory of that person, always shown with them
# --------------------------------------------------------------------------- #

def space(env) -> list[SemanticMemory]:
    with env.db() as db:
        return list(db.scalars(select(SemanticMemory).where(SemanticMemory.always_shown.is_(True))))


def test_a_request_for_space_is_a_memory_of_them_in_their_words_shown_whenever_shes_with_them(env):
    report(env, rina_dm(message("e_r1", "Rina", "p_rina", "please stop asking me about the audition, ok?")))
    assert phone_relationships.note_request_for_space(
        env.user, ref(DM_KEY), about=[msg("c_rina", "e_r1")], their_words="stop asking about my job").startswith(
        "Not kept: their_words must be their exact words")
    said = phone_relationships.note_request_for_space(
        env.user, ref(DM_KEY), about=[msg("c_rina", "e_r1")], their_words="please stop asking me about the audition")
    assert said.startswith("Kept:") and "let it go" in said
    assert phone_relationships.note_request_for_space(
        env.user, ref(DM_KEY), about=[msg("c_rina", "e_r1")],
        their_words="please stop asking me about the audition").startswith("Already kept")
    [memory] = space(env)
    rina = person(env)
    assert memory.entity_id == rina.entity_id and memory.told_by_entity_id == rina.entity_id
    assert memory.basis == "said" and memory.sources == [{"phone": "c_rina", "event": "e_r1"}]
    assert memory.content == 'Rina asked me: "please stop asking me about the audition"'
    # Shown with her, wherever she's met (no code holds anything back on it).
    report(env, band(message("e_b1", "Rina", "p_rina", "practice tonight?")))
    with env.db() as db:
        room = db.scalar(select(PhoneConversation).where(PhoneConversation.conversation_id == "c_band"))
        lines = "\n".join(phone_relationships.relationship_lines(db, env.user, rina.id, room.id))
    assert "please stop asking me about the audition" in lines and "What they asked of you" in lines
    assert "please stop asking me about the audition" in phone_people.read_person(env.user, "Rina")
    # Let go (they took it back): no longer shown.
    with env.db() as db:
        db.get(SemanticMemory, memory.id).let_go_at = datetime.now(timezone.utc)
        db.commit()
        assert phone_relationships.shown_always(db, env.user, {rina.entity_id}) == []


def test_a_failed_lookup_keeps_nothing(env):
    report(env, rina_dm(message("e_r1", "Rina", "p_rina", "please don't message me for a while")))
    rina = person(env)
    with env.db() as db:  # who wrote can't be looked up (their key is gone): nothing is created
        db.query(PhonePersonKey).filter(PhonePersonKey.person_id == rina.id).delete()
        db.commit()
    said = phone_relationships.note_request_for_space(
        env.user, ref(DM_KEY), about=[msg("c_rina", "e_r1")], their_words="please don't message me for a while")
    assert "couldn't look them up" in said
    assert count(env, PhonePerson) == 1 and space(env) == []


def test_forgetting_a_person_removes_every_derived_record_and_keeps_her_sent_text(env):
    rina_asks_for_one_question(env)
    phone_relationships.note_request_for_space(env.user, ref(DM_KEY), about=[msg("c_rina", "e_r2")],
                                               their_words="one question at a time please")
    rina = person(env)
    with env.db() as db:
        db.add(PracticeNote(user_id=env.user, surface="phone_person", place=str(rina.id), kind="person",
                            status="to_try", text="Rina likes one question at a time."))
        db.commit()
        assert phone_people.delete_person(db, env.user, rina.id)
        db.commit()
    assert count(env, PracticeNote) == 0 and space(env) == []
    with env.db() as db:
        assert [o.text for o in db.scalars(select(PhoneOutbound))] == [
            "Hi Rina! What do you play? And how long have you been in the band?"]


# --------------------------------------------------------------------------- #
# The one check left: codes (the draft only, fails closed)
# --------------------------------------------------------------------------- #

def test_the_codes_check_reads_only_her_draft_and_the_verdict_decides(env):
    report(env, rina_dm(message("e_r1", "Rina", "p_rina", "I'll send you my rehearsal recording, it's my first solo")),
           band(message("e_b1", "Rina", "p_rina", "who's coming saturday?")))
    # What she tells the group is hers: a draft carrying the DM goes out when the check sees no code in it.
    judge = Judge({"send": True})
    ok = RC.check_reply(env.user, ref(BAND_KEY), "Rina, how's the recording going?", model=judge)
    assert ok.send and ok.material.recipient == "Rina"
    [(system, user)] = judge.seen
    assert system == RC.POLICY and user == "HER MESSAGE TO CHECK\nRina, how's the recording going?"
    held = RC.check_reply(env.user, ref(BAND_KEY), "the code is 448120",
                          model=Judge({"send": False, "reveals": ["a one-time code"], "why": "a 2FA code"}))
    assert not held.send and held.reveals == ["a one-time code"]
    for words in ("one-time", "reset", "PIN"):
        assert words in RC.POLICY


def test_the_check_fails_closed_and_never_cuts_a_draft(env):
    report(env, rina_dm(message("e_r1", "Rina", "p_rina", "hey")))

    def broken(system, user):
        raise RuntimeError("model down")

    held = RC.check_reply(env.user, ref(DM_KEY), "hey!", model=broken)
    assert not held.send and "couldn't run" in held.why
    assert not RC.check_reply(env.user, ref(DM_KEY), "hey!", model=lambda system, user: {"nonsense": 1}).send
    unused = Judge()
    assert not RC.check_reply(env.user, ref(DM_KEY), "   ", model=unused).send
    long = RC.check_reply(env.user, ref(DM_KEY), "ha " * 1000, model=unused)
    assert not long.send and "longer than" in long.why and unused.seen == []
    assert RC.check_reply(env.user, ref(DM_KEY), "hey!", model=Judge({"send": True})).send
    drafted = RC.check_draft(env.user, "Rina", "hey!", model=broken)
    assert not drafted.send and "couldn't run" in drafted.why


def test_a_failure_reading_what_the_reply_is_bound_to_holds_it(env, monkeypatch):
    report(env, rina_dm(message("e_r1", "Rina", "p_rina", "hey")))

    def down(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(RC, "_scope", down)
    judge = Judge({"send": True})
    held = RC.check_reply(env.user, ref(DM_KEY), "hey!", model=judge)
    assert not held.send and "couldn't be read" in held.why and judge.seen == []


def test_a_reply_after_the_user_spoke_in_the_group_answers_no_one(env):
    report(env, band(message("e_b1", "Budi", "p_budi", "is Vincent around?")))
    assert RC.material_for(env.user, ref(BAND_KEY)).recipient == "Budi"
    report(env, band(message("e_b1", "Budi", "p_budi", "is Vincent around?"), owner("e_o1", "one sec"), revision=2))
    assert RC.material_for(env.user, ref(BAND_KEY)).recipient is None


def test_without_every_time_merged_notifications_answer_no_one(env):
    now = datetime.now(timezone.utc)
    report(env, band(message("e_b1", "Budi", "p_budi", "is Vincent around?", at=now - timedelta(minutes=5))))
    report(env, chat(BAND_KEY + "_2", "c_band", "Band", [message("e_b9", "Rina", "p_rina", "where is he?")],
                     group=True))
    seen = RC.material_for(env.user, ref(BAND_KEY))
    assert len(seen.messages) == 2 and seen.recipient is None


def test_a_tie_between_speakers_across_notifications_answers_no_one(env):
    at = datetime.now(timezone.utc) - timedelta(minutes=1)
    report(env, band(message("e_b1", "Budi", "p_budi", "is Vincent around?", at=at)))
    report(env, chat(BAND_KEY + "_2", "c_band", "Band", [message("e_b9", "Rina", "p_rina", "where is he?", at=at)],
                     group=True))
    for key in (BAND_KEY, BAND_KEY + "_2"):
        seen = RC.material_for(env.user, ref(key))
        assert len(seen.messages) == 2 and seen.recipient is None


# --------------------------------------------------------------------------- #
# Which turns get which tools
# --------------------------------------------------------------------------- #

def test_exchange_tools_only_on_turns_someone_elses_words_caused_and_no_device_there(monkeypatch):
    import asyncio

    from app.ai import chat as ai_chat
    from app.ai.context import AgentRuntimeContext
    from app.ai.tools import phone as tools
    from app.core.config import get_settings

    settings = get_settings().model_copy(update={"redis_url": "redis://unused"})
    monkeypatch.setattr(ai_chat, "get_settings", lambda: settings)
    monkeypatch.setattr(tools, "get_settings", lambda: settings)
    monkeypatch.setattr(ai_chat, "build_server_config", lambda connections: {})
    monkeypatch.setattr(ai_chat, "build_agent", lambda built, **kwargs: built)
    monkeypatch.setattr(ai_chat, "get_agent", lambda *args: [])

    def names(context) -> set[str]:
        async def run():
            async with ai_chat._orchestrator_for(context) as (built, _):
                return {t.name for t in built}
        return asyncio.run(run())

    mind = SimpleNamespace(conversation_id=None, model=None)
    reply = AgentRuntimeContext(uuid.uuid4(), conversation_id=uuid.uuid4(), source_message_id=uuid.uuid4(), mind=mind)
    theirs = replace(reply, source_message_id=None, wake="a notification", third_party=True)
    own = replace(theirs, third_party=False)
    exchange = {"read_phone_conversation", "note_request_for_space"}
    assert "read_person" in names(reply) and "authorize_detail" not in names(reply)
    assert not exchange & names(reply)
    assert exchange <= names(theirs) and not {"read_person", "phone_action"} & names(theirs)
    assert not exchange & names(own)
