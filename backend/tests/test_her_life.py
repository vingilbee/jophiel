"""Her own life, piece 1 (PLAN_HER_LIFE.md): her own row beside the owner's, what the memory writer keeps about her
(opinions from her own words, events never; someone else's claim stays theirs until she agrees), her sessions as
episodes, her recent days in each turn's moment, recall reading her memories as hers, the owner erasing one, and the
clean start. Real PostgreSQL where marked (``TEST_DATABASE_URL``); scripted models."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.ai import memory_writer as W
from app.ai.context import AgentRuntimeContext
from app.ai.prompts import build_prompt_parts
from app.ai.recall.contracts import origin_label
from app.db.models import (
    ChatMessage, Conversation, ConversationReview, EpisodicMemory, MemoryEntity, PhonePerson, PracticeNote,
    PracticeReview, SemanticMemory, User, self_id,
)
from app.schemas.long_term_memory import TimeReading
from app.services import her_life, memory_entities, memory_reset, memory_writer, people, phone_review, recall
from app.services import who_comes_up
from tests.db_support import database, db_env  # noqa: F401
from tests.look_back_support import write_once

NOW = datetime(2026, 12, 11, 18, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _quiet(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_writer, "TRACE_PATH", str(tmp_path / "memory_writer.jsonl"))
    monkeypatch.setattr(phone_review, "_client", lambda: None)
    from app.services import long_term_memory
    monkeypatch.setattr(long_term_memory, "_embedding", lambda text: None)


# --------------------------------------------------------------------------- #
# The writer's check (pure)
# --------------------------------------------------------------------------- #


def _msg(ref, who, text) -> W.Message:
    return W.Message(ref=ref, at=NOW, label="Fri 11 Dec 2026, 18:00", who=who, text=text, source={"app": ref})


def _stretch(messages) -> W.Stretch:
    return W.Stretch(where="here", messages=list(messages), people=[
        W.Person("user", "owner-id", "Vincent", "talked", True),
        W.Person("me", "her-id", "Jophiel", "talked"),
        W.Person("p1", "theo-id", "Theo, on their phone", "talked", True)])


def _about_me(**kw) -> W.Memory:
    values = dict(about="me", refs=["m2"], basis="said", kind="preference", key="preference:song",
                  content="I like that song.", importance=0.5, confidence=0.9)
    values.update(kw)
    return W.Memory(**values)


def test_her_opinion_is_kept_as_hers_and_an_event_from_her_words_alone_never():
    stretch = _stretch([_msg("m1", "user", "what did you think of it?"),
                        _msg("m2", None, "I like that song. I went for a walk yesterday too.")])
    checked = W.check(W.Writing(memories=[
        _about_me(),
        _about_me(kind="episode", key="episode:walk", content="I went for a walk."),
        _about_me(kind="fact", key="activity:walk", content="I went for a walk yesterday.",
                  time=TimeReading(words="yesterday", precision="day")),
        _about_me(kind="fact", key="past:walks", content="I used to walk a lot.", historical=True),
        _about_me(kind="goal", key="goal:walk", content="I want to walk more."),
        _about_me(kind="plan", key="plan:walk", content="I'll walk tomorrow.", whose="theirs"),
    ]), stretch)
    assert [(k.about, k.told_by, k.basis, k.grounded_on) for k in checked.kept] == [("me", "me", "said", "m2")]
    assert sum("event about her from her own words alone" in d for d in checked.dropped) == 4
    assert any("promise of hers" in d for d in checked.dropped)


def test_someone_elses_claim_about_her_stays_theirs_until_she_agrees():
    stretch = _stretch([_msg("m1", "p1", "you don't like horror games"),
                        _msg("m2", None, "ha, true, I really don't"),
                        _msg("m3", "user", "you hate jazz")])
    checked = W.check(W.Writing(memories=[
        # Theo's word, and she agreed in her own: hers.
        _about_me(refs=["m1", "m2"], key="preference:horror_games", content="I don't like horror games."),
        # The user's word only, the model calling it hers: told by the user.
        _about_me(refs=["m3"], key="preference:jazz", content="The user says I hate jazz."),
        # Told, though her message is cited: it stays told by Theo.
        _about_me(refs=["m1", "m2"], basis="told", key="preference:horror_told", content="Theo says I don't."),
    ]), stretch)
    kept = {k.memory.key: (k.told_by, k.basis) for k in checked.kept}
    assert kept == {"preference:horror_games": ("me", "said"), "preference:jazz": ("user", "told"),
                    "preference:horror_told": ("p1", "told")}
    assert any("no message of hers says it" in a for a in checked.adjusted)


def test_an_event_she_agreed_with_stays_told_by_who_said_it_never_lost():
    stretch = _stretch([_msg("m1", "p1", "you beat me at chess last week"), _msg("m2", None, "yes I did")])
    checked = W.check(W.Writing(memories=[
        _about_me(refs=["m1", "m2"], kind="episode", key="episode:chess", content="I beat Theo at chess.",
                  time=TimeReading(words="last week", precision="week")),
    ]), stretch)
    assert [(k.memory.key, k.told_by, k.basis, k.grounded_on) for k in checked.kept] == [
        ("episode:chess", "p1", "told", "m1")]


def test_the_stretch_shows_her_as_me_and_the_prompt_says_how_she_keeps_herself():
    text = W.render(_stretch([_msg("m1", "user", "hi"), _msg("m2", None, "hello")]))
    assert "- me = you (Jophiel)" in text and "m2 [Fri 11 Dec 2026, 18:00] You: hello" in text
    prompt = W.system_prompt()
    assert '"me" is you' in prompt and "never as something that happened" in prompt


# --------------------------------------------------------------------------- #
# Her row (PostgreSQL)
# --------------------------------------------------------------------------- #


def _user(db, name: str = "Vincent") -> User:
    user = User(name=name, email=f"{uuid.uuid4().hex}@x.test", hashed_password="x")
    db.add(user)
    db.flush()
    return user


def test_her_row_is_one_per_account_beside_the_owners_and_never_a_person_she_knows(database) -> None:
    with database() as db:
        user = _user(db)
        owner, me = people.owner_entity(db, user.id), people.self_entity(db, user.id)
        assert people.self_entity(db, user.id).id == me.id == self_id(user.id) != owner.id
        assert (me.kind, me.name, me.is_self, me.is_owner) == ("person", "Jophiel", True, False)
        nora = MemoryEntity(user_id=user.id, kind="person", name="Nora", relation="sister")
        db.add(nora)
        db.commit()
        # Never listed as someone she knows.
        assert people.resolve(db, user.id, "Jophiel") == []
        assert me.id not in {e.id for e in memory_entities.known(db, user.id, "Jophiel and Nora")}
        assert [e.id for e in who_comes_up.named_in(db, user.id, "Jophiel and Nora")] == [nora.id]
        with pytest.raises(people.PeopleError):
            people.link(db, user.id, me.id, nora.id, basis="seen", reason="x")
        with pytest.raises(people.PeopleError):
            people.forget(db, user.id, me.id)
        # The System page: her row first, marked, never erased whole.
        listed = people.everyone(db, user.id)
        assert listed[0]["id"] == me.id and listed[0]["is_self"] and listed[0]["how"] == "self"
        assert [p["id"] for p in listed[1:]] == [nora.id]
        # A second row of hers can't exist.
        with pytest.raises(IntegrityError), db.begin_nested():
            db.add(MemoryEntity(user_id=user.id, kind="person", name="Jophiel", is_self=True))
            db.flush()


def test_a_memory_naming_no_one_is_still_the_owners(database) -> None:
    with database() as db:
        user = _user(db)
        people.self_entity(db, user.id)
        fact = SemanticMemory(user_id=user.id, kind="fact", content="Likes rain.", normalized_key="pref:rain",
                              importance=0.5, confidence=1.0, status="active")
        db.add(fact)
        db.flush()
        assert fact.entity_id == user.id and fact.told_by_entity_id == user.id


def test_signup_makes_both_rows(database) -> None:
    from app.services import auth

    with database() as db:
        user = auth.create_user(db, name="Vincent", email=f"{uuid.uuid4().hex}@x.test", password="a long password!")
        assert db.get(MemoryEntity, user.id).is_owner and db.get(MemoryEntity, self_id(user.id)).is_self


# --------------------------------------------------------------------------- #
# What the writer keeps about her (PostgreSQL, scripted model)
# --------------------------------------------------------------------------- #


def _chat(db, user: User, *lines: tuple[str, str]) -> Conversation:
    conversation = Conversation(user_id=user.id)
    db.add(conversation)
    db.flush()
    for i, (role, content) in enumerate(lines):
        db.add(ChatMessage(conversation_id=conversation.id, role=role, content=content, turn_id=uuid.uuid4(),
                           created_at=(NOW + timedelta(seconds=i)).replace(tzinfo=None)))
        db.flush()
    db.commit()
    return conversation


def _scripted(writing: W.Writing, seen: dict | None = None):
    def model(text, *, phone):
        if seen is not None:
            seen.setdefault("texts", []).append(text)
        return writing
    return model


def test_the_writer_keeps_her_opinion_and_a_changed_mind_keeps_the_old_one(database) -> None:
    with database() as db:
        user = _user(db)
        _chat(db, user, ("user", "what do you think of Clair de Lune?"), ("assistant", "I love it, honestly."))
        user_id = user.id
    first = W.Writing(memories=[_about_me(content="I love Clair de Lune.", key="preference:clair_de_lune")])
    assert write_once(now=NOW + timedelta(hours=1), model=_scripted(first)) is True
    with database() as db:
        fact = db.scalar(select(SemanticMemory).where(SemanticMemory.entity_id == self_id(user_id)))
        assert (fact.content, fact.told_by_entity_id, fact.basis) == ("I love Clair de Lune.", self_id(user_id),
                                                                      "said")
        conversation = db.scalar(select(Conversation).where(Conversation.user_id == user_id))
        for i, (role, content) in enumerate([("user", "still love it?"), ("assistant", "Not anymore, it bores me.")]):
            db.add(ChatMessage(conversation_id=conversation.id, role=role, content=content, turn_id=uuid.uuid4(),
                               created_at=(NOW + timedelta(hours=2, seconds=i)).replace(tzinfo=None)))
        db.commit()
    seen: dict = {}
    changed = W.Writing(memories=[_about_me(content="Clair de Lune bores me now.", key="preference:clair_de_lune",
                                            updates="k1")])
    assert write_once(now=NOW + timedelta(hours=3), model=_scripted(changed, seen)) is True
    assert "- me = you (Jophiel)" in seen["texts"][0] and "about me [preference · you said it" in seen["texts"][0]
    with database() as db:
        [fact] = db.scalars(select(SemanticMemory).where(SemanticMemory.entity_id == self_id(user_id))).all()
        assert fact.content == "Clair de Lune bores me now."
        assert [h["content"] for h in fact.metadata_["history"]] == ["I love Clair de Lune."]


def test_what_she_keeps_about_herself_is_left_out_of_the_owners_corrections_and_rundown(database) -> None:
    from app.services import long_term_memory

    with database() as db:
        user = _user(db)
        me = people.self_entity(db, user.id)
        db.add_all([SemanticMemory(user_id=user.id, kind="preference", content="I like jazz.",
                                   normalized_key="preference:jazz", importance=0.5, confidence=1.0,
                                   status="active", entity_id=me.id, told_by_entity_id=me.id, basis="said"),
                    SemanticMemory(user_id=user.id, kind="preference", content="Likes jazz.",
                                   normalized_key="preference:jazz", importance=0.5, confidence=1.0,
                                   status="active")])
        db.commit()
        assert [f.content for f in long_term_memory._known_facts(db, user.id)] == ["Likes jazz."]


def test_a_key_only_she_has_is_never_the_owners_and_back(database) -> None:
    from app.services import long_term_memory

    with database() as db:
        user = _user(db)
        me = people.self_entity(db, user.id)
        db.add_all([SemanticMemory(user_id=user.id, kind="preference", content="Arrival is the best.",
                                   normalized_key="preference:favorite_movie", importance=0.5, confidence=1.0,
                                   status="active", entity_id=me.id, told_by_entity_id=me.id, basis="said"),
                    SemanticMemory(user_id=user.id, kind="preference", content="Likes tea.",
                                   normalized_key="preference:drink", importance=0.5, confidence=1.0,
                                   status="active")])
        db.commit()
        assert long_term_memory.by_key(db, user.id, "preference:favorite_movie", None) is None
        assert long_term_memory.by_key(db, user.id, "preference:favorite_movie", me.id).content == \
            "Arrival is the best."
        assert long_term_memory.by_key(db, user.id, "preference:drink", me.id) is None
        assert long_term_memory.by_key(db, user.id, "preference:drink", None).content == "Likes tea."


# --------------------------------------------------------------------------- #
# Her sessions and her recent days (PostgreSQL)
# --------------------------------------------------------------------------- #


def test_a_session_review_becomes_one_episode_about_her_never_two(database) -> None:
    with database() as db:
        user = _user(db)
        review = PracticeReview(user_id=user.id, surface="phone", places=["Clash of Clans"],
                                summary="She attacked a base and placed troops by name.", result="57%, victory")
        db.add(review)
        db.flush()
        episode = her_life.keep_session(db, review)
        assert her_life.keep_session(db, review) is None  # never twice
        db.commit()
        assert (episode.entity_id, episode.basis, episode.told_by_entity_id) == (self_id(user.id), "saw", None)
        assert episode.sources == [{"practice": str(review.id)}]
        assert episode.summary == ("On the phone, in Clash of Clans: She attacked a base and placed troops by name. "
                                   "It ended: 57%, victory.")
        assert episode.context["source"] == her_life.SESSION
        assert db.scalar(select(EpisodicMemory.id).where(EpisodicMemory.user_id == user.id)
                         .where(EpisodicMemory.id != episode.id)) is None


def _episode(db, user: User, summary: str, at: datetime, **kw) -> EpisodicMemory:
    episode = EpisodicMemory(user_id=user.id, summary=summary, event_at=at, importance=0.5, confidence=1.0,
                             status="active", source_message_ids=[], **kw)
    db.add(episode)
    db.flush()
    return episode


def test_lately_is_her_last_week_newest_first_and_a_few_lines(database) -> None:
    with database() as db:
        user = _user(db)
        me = people.self_entity(db, user.id)
        _episode(db, user, "Played a match.", NOW - timedelta(days=1), entity_id=me.id, basis="saw")
        _episode(db, user, "Built a shelter in Minecraft.", NOW - timedelta(hours=3), basis="saw",
                 context={"source": "game", "game": "minecraft"})
        theo = MemoryEntity(user_id=user.id, kind="person", name="Theo")
        db.add(theo)
        db.flush()
        # Someone's claim about her, and two people she only watched: not what she did.
        _episode(db, user, "Went hiking with Theo.", NOW - timedelta(hours=4), entity_id=me.id, basis="told",
                 told_by_entity_id=theo.id)
        _episode(db, user, "Theo and Maya planned a trip.", NOW - timedelta(hours=5), entity_id=theo.id,
                 basis="saw")
        _episode(db, user, "Old match.", NOW - timedelta(days=9), entity_id=me.id, basis="saw")
        _episode(db, user, "Vincent's trip, told.", NOW - timedelta(hours=1))  # told by the owner: not her life
        let = _episode(db, user, "Let go.", NOW - timedelta(hours=2), entity_id=me.id, basis="saw")
        let.let_go_at = NOW
        for i in range(4):
            _episode(db, user, f"Older session {i}.", NOW - timedelta(days=2, hours=i), entity_id=me.id, basis="saw")
        db.commit()
        lines = her_life.lately_lines(db, user.id, zone="Europe/Paris", now=NOW)
    assert lines == ["- Fri 11 Dec: Built a shelter in Minecraft.", "- Thu 10 Dec: Played a match.",
                     "- Wed 09 Dec: Older session 0.", "- Wed 09 Dec: Older session 1."]
    with database() as db:
        empty = _user(db)
        db.commit()
        assert her_life.lately_lines(db, empty.id, now=NOW) == []


def test_lately_goes_in_the_moment_never_the_standing_prompt_and_nothing_means_no_section() -> None:
    user_id = uuid.uuid4()
    standing, moment = build_prompt_parts(AgentRuntimeContext(user_id=user_id, now="Fri 11 Dec"))
    assert "Your days lately" not in standing + moment
    with_life = build_prompt_parts(AgentRuntimeContext(user_id=user_id, now="Fri 11 Dec",
                                                       lately="- Thu 10 Dec: Played a match."))
    assert with_life[0] == standing  # the cached part holds
    assert "## Your days lately" in with_life[1] and "- Thu 10 Dec: Played a match." in with_life[1]
    assert with_life[1].replace("\n" + her_prompt_section("- Thu 10 Dec: Played a match."), "") == moment


def her_prompt_section(lines: str) -> str:
    from app.ai import prompts
    return prompts._LATELY_PROMPT.format(lately=lines)


# --------------------------------------------------------------------------- #
# Recall reads hers as hers; the owner erases one (PostgreSQL)
# --------------------------------------------------------------------------- #


def test_recall_reads_her_memories_as_hers(database) -> None:
    with database() as db:
        user = _user(db)
        me = people.self_entity(db, user.id)
        fact = SemanticMemory(user_id=user.id, kind="preference", content="I like Clair de Lune.",
                              normalized_key="preference:clair_de_lune", importance=0.6, confidence=1.0,
                              status="active", entity_id=me.id, told_by_entity_id=me.id, basis="said")
        db.add(fact)
        review = PracticeReview(user_id=user.id, surface="phone", places=["Chess"], summary="She played chess.")
        db.add(review)
        db.flush()
        episode = her_life.keep_session(db, review)
        db.commit()
        found = recall.search(db, recall.RecallRequest(user_id=user.id, query="Clair de Lune", purpose="explicit_search",
                                                       now=NOW))
        mine = next(r for r in found.records if r.ref.id == str(fact.id))
        assert mine.about == ("you",) and origin_label(mine) == "You said it yourself (your own view)"
        [session] = recall.annotate(db, [recall._episode_record(episode)])
        assert session.about == ("you",) and origin_label(session) == "You did this yourself (from a record of it)"


def test_the_owner_erases_one_of_her_memories_and_only_hers(database) -> None:
    with database() as db:
        user = _user(db)
        me = people.self_entity(db, user.id)
        hers = SemanticMemory(user_id=user.id, kind="preference", content="I like rain.", normalized_key="p:rain",
                              importance=0.5, confidence=1.0, status="active", entity_id=me.id,
                              told_by_entity_id=me.id, basis="said")
        theirs = SemanticMemory(user_id=user.id, kind="preference", content="Likes rain.", normalized_key="p:rain",
                                importance=0.5, confidence=1.0, status="active")
        db.add_all([hers, theirs])
        db.commit()
        assert [m["text"] for m in people.memories_of(db, user.id, me.id)] == ["I like rain."]
        assert people.memories_of(db, user.id, me.id)[0]["about"] == "Jophiel"
        assert people.erase_own_memory(db, user.id, theirs.id) is False
        assert people.erase_own_memory(db, user.id, hers.id) is True
        db.commit()
        assert db.get(SemanticMemory, hers.id) is None and db.get(SemanticMemory, theirs.id) is not None


# --------------------------------------------------------------------------- #
# The clean start (PostgreSQL)
# --------------------------------------------------------------------------- #


def test_the_wipe_takes_people_and_their_reviews_and_keeps_her_know_how(database) -> None:
    with database() as db:
        user = _user(db)
        me = people.self_entity(db, user.id)
        theo = MemoryEntity(user_id=user.id, kind="person", name="Theo")
        db.add(theo)
        db.flush()
        db.add(PhonePerson(user_id=user.id, display_name="Theo", entity_id=theo.id, first_seen_at=NOW,
                           last_seen_at=NOW))
        conversation = _chat(db, user, ("user", "hi"))
        db.add_all([
            ConversationReview(user_id=user.id, source="phone", phone_conversation_id="c1", claim_key="k",
                               outcome="reviewed", people=[theo.id]),
            PracticeNote(user_id=user.id, surface="conversation", place=str(theo.id), kind="talk",
                         text="He jokes first.", person_id=theo.id),
            PracticeNote(user_id=user.id, surface="phone", place="Clash of Clans", text="Tap by look."),
            PracticeNote(user_id=user.id, surface="phone", place="Clash of Clans", kind="strategy",
                         text="Funnel first."),
            PracticeReview(user_id=user.id, surface="phone", places=["Clash of Clans"], summary="s"),
            SemanticMemory(user_id=user.id, kind="preference", content="I like rain.", normalized_key="p:rain",
                           importance=0.5, confidence=1.0, status="active", entity_id=me.id,
                           told_by_entity_id=me.id, basis="said"),
        ])
        db.commit()
        conversation_id = conversation.id
        memory_reset.reset(db, user_ids=[user.id])  # the usual test wipe: the people she knows stay
        assert db.get(MemoryEntity, theo.id) is not None and db.scalar(select(PhonePerson.id)) is not None
        assert db.scalar(select(ConversationReview.id)) is not None
        memory_reset.reset(db, user_ids=[user.id], scopes=memory_reset.SCOPES)
        assert db.get(MemoryEntity, user.id) is not None and db.get(MemoryEntity, me.id) is not None
        assert db.get(MemoryEntity, theo.id) is None
        assert db.scalar(select(PhonePerson.id)) is None and db.scalar(select(ConversationReview.id)) is None
        assert db.get(Conversation, conversation_id) is None
        assert db.scalar(select(SemanticMemory.id).where(SemanticMemory.user_id == user.id)) is None
        assert sorted(n.text for n in db.scalars(select(PracticeNote))) == ["Funnel first.", "Tap by look."]
        assert db.scalar(select(PracticeReview.id)) is not None


def test_the_people_scope_alone_takes_what_was_about_them_never_leaving_it_to_the_owner(database) -> None:
    with database() as db:
        user = _user(db)
        nora = MemoryEntity(user_id=user.id, kind="person", name="Nora")
        db.add(nora)
        db.flush()
        db.add_all([
            SemanticMemory(user_id=user.id, kind="fact", content="Nora lives in Porto.", normalized_key="f:city",
                           importance=0.5, confidence=1.0, status="active", entity_id=nora.id,
                           told_by_entity_id=user.id, basis="told"),
            SemanticMemory(user_id=user.id, kind="fact", content="Works in Lyon.", normalized_key="f:work",
                           importance=0.5, confidence=1.0, status="active"),
        ])
        db.commit()
        memory_reset.reset(db, user_ids=[user.id], scopes=["people"])
        assert db.get(MemoryEntity, nora.id) is None
        assert [f.content for f in db.scalars(select(SemanticMemory).where(SemanticMemory.user_id == user.id))] \
            == ["Works in Lyon."]
