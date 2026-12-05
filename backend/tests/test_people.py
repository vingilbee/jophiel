"""People, phase 1 (PLAN_PEOPLE_P1.md; services/people.py): the owner's row, facts with no one named are theirs,
every phone person a person, links that move nothing, notes by person, forgetting a person, and the migration.
Real PostgreSQL (``TEST_DATABASE_URL``)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.db.models import (
    MemoryEntity, PersonLink, PhoneConversation, PhoneConversationMember, PhonePerson, PracticeNote, SemanticMemory,
    User,
)
from app.services import conversation_review, memory_entities, people, phone_people, phone_review
from app.services.people import PeopleError
from tests.db_support import database, db_env  # noqa: F401

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


def _user(db, name: str = "Vincent") -> User:
    user = User(name=name, email=f"{uuid.uuid4().hex}@x.test", hashed_password="x")
    db.add(user)
    db.flush()
    return user


def _phone(db, user: User, name: str, conversation: str | None = None) -> PhonePerson:
    person = phone_people._person_for(db, user.id, {"sender_id": uuid.uuid4().hex, "sender": name,
                                                    "identity": "name"}, NOW)
    if conversation is not None:
        room = db.scalar(select(PhoneConversation).where(PhoneConversation.user_id == user.id,
                                                         PhoneConversation.conversation_id == conversation))
        if room is None:
            room = PhoneConversation(user_id=user.id, conversation_id=conversation, last_seen_at=NOW)
            db.add(room)
            db.flush()
        db.add(PhoneConversationMember(conversation_id=room.id, person_id=person.id))
        db.flush()
    return person


def _fact(db, user: User, content: str, **kw) -> SemanticMemory:
    fact = SemanticMemory(user_id=user.id, kind="preference", content=content, normalized_key=uuid.uuid4().hex,
                          importance=0.5, confidence=1.0, status="active", **kw)
    db.add(fact)
    db.flush()
    return fact


# --------------------------------------------------------------------------- #
# The owner's row and facts
# --------------------------------------------------------------------------- #


def test_owner_row_is_one_per_user_and_named_from_the_account(database) -> None:
    with database() as db:
        user = _user(db, "  Vincent  ")
        owner = people.owner_entity(db, user.id)
        again = people.owner_entity(db, user.id)
        assert owner.id == again.id == user.id and owner.is_owner and owner.kind == "person"
        assert owner.name == "Vincent"
        db.add(MemoryEntity(user_id=user.id, kind="person", name="Other", is_owner=True))
        with pytest.raises(IntegrityError):
            db.flush()


def test_signup_makes_the_owner_row(database) -> None:
    from app.services import auth

    with database() as db:
        user = auth.create_user(db, name="Nora", email=f"{uuid.uuid4().hex}@x.test", password="a-long-password")
        assert db.get(MemoryEntity, user.id).is_owner


def test_a_fact_saved_with_no_one_named_is_the_owners(database) -> None:
    """The guard for code written later: no fact is ever saved about no one."""
    with database() as db:
        user = _user(db)
        fact = _fact(db, user, "likes tea")
        assert fact.entity_id == user.id
        assert db.scalar(select(func.count()).select_from(SemanticMemory).where(
            SemanticMemory.entity_id.is_(None))) == 0
        # Readers see it as before: about the user, no entity named.
        assert people.subject(fact) is None
        assert memory_entities.about(db, user.id, facts=[fact.id]) == {}
        from app.services import long_term_memory
        fact.attribute = "drink"
        assert long_term_memory._claim_tag(fact, {}).startswith(" [the user")


def test_the_extractor_and_recall_never_see_the_owner_or_phone_people(database) -> None:
    with database() as db:
        user = _user(db, "Vincent")
        people.owner_entity(db, user.id)
        _phone(db, user, "Vincent")
        nora = MemoryEntity(user_id=user.id, kind="person", name="Nora", relation="sister")
        db.add(nora)
        db.flush()
        assert memory_entities.known(db, user.id, "Vincent and Nora") == [nora]
        assert memory_entities.ambiguous(db, user.id, {"vincent"}, set()) == []
        assert memory_entities.prune(db, user.id, {user.id}) == 0


def test_upkeep_fingerprints_and_groups_owner_facts_as_before(database) -> None:
    from app.services import memory_upkeep

    with database() as db:
        user = _user(db)
        fact = _fact(db, user, "likes tea")
        before = memory_upkeep.fingerprint(fact)
        fact.entity_id = None
        assert memory_upkeep.fingerprint(fact) == before


# --------------------------------------------------------------------------- #
# Phone people are people
# --------------------------------------------------------------------------- #


def test_every_phone_person_gets_their_own_person(database) -> None:
    with database() as db:
        user = _user(db)
        a, b = _phone(db, user, "Rina"), _phone(db, user, "Rina")
        assert a.entity_id != b.entity_id  # two alike names stay two
        entity = db.get(MemoryEntity, a.entity_id)
        assert entity.kind == "person" and entity.name == "Rina" and not entity.is_owner
        nameless = _phone(db, user, "")
        assert db.get(MemoryEntity, nameless.entity_id).relation == "someone on their phone"


# --------------------------------------------------------------------------- #
# Links
# --------------------------------------------------------------------------- #


def test_link_unlink_round_trip_moves_nothing(database) -> None:
    with database() as db:
        user = _user(db)
        nora = MemoryEntity(user_id=user.id, kind="person", name="Nora", relation="sister")
        db.add(nora)
        db.flush()
        rina = _phone(db, user, "Rina")
        fact = _fact(db, user, "Nora lives in Toronto", entity_id=nora.id)
        note = PracticeNote(user_id=user.id, surface="phone_person", place=str(rina.id), kind="person",
                            text="Rina writes late at night")
        db.add(note)
        db.flush()
        assert note.person_id == rina.entity_id

        row, made = people.link(db, user.id, nora.id, rina.entity_id, basis="seen", reason="she signs as Nora")
        assert made and row.basis == "seen"
        assert people.linked(db, user.id, nora.id) == {nora.id, rina.entity_id}
        again, made_again = people.link(db, user.id, rina.entity_id, nora.id, basis="seen", reason="again")
        assert again.id == row.id and not made_again
        # Reading Rina's notes reads Nora's side too; nothing moved.
        assert {n.id for n in phone_review._note_rows(db, user.id, [str(rina.id)])} == {note.id}
        assert fact.entity_id == nora.id and note.person_id == rina.entity_id

        people.unlink(db, user.id, nora.id, rina.entity_id, reason="different people")
        assert people.linked(db, user.id, nora.id) == {nora.id}
        assert people.linked(db, user.id, rina.entity_id) == {rina.entity_id}
        assert fact.entity_id == nora.id and note.person_id == rina.entity_id
        assert db.get(PersonLink, row.id).undone_reason == "different people"


def test_links_are_followed_transitively_and_undone_one_at_a_time(database) -> None:
    with database() as db:
        user = _user(db)
        old, new, nora = _phone(db, user, "Rina"), _phone(db, user, "R."), MemoryEntity(
            user_id=user.id, kind="person", name="Nora")
        db.add(nora)
        db.flush()
        people.link(db, user.id, old.entity_id, new.entity_id, basis="claimed", reason="new number, she says")
        people.link(db, user.id, new.entity_id, nora.id, basis="seen", reason="same photos")
        assert people.linked(db, user.id, old.entity_id) == {old.entity_id, new.entity_id, nora.id}
        # Already one through someone else: nothing new.
        assert people.link(db, user.id, old.entity_id, nora.id, basis="seen", reason="x") == (None, False)
        with pytest.raises(PeopleError, match="through someone else"):
            people.unlink(db, user.id, old.entity_id, nora.id, reason="x")


def test_link_rules(database) -> None:
    with database() as db:
        user, other = _user(db), _user(db, "Someone")
        rina = _phone(db, user, "Rina")
        dog = MemoryEntity(user_id=user.id, kind="pet", name="Pretzel")
        db.add(dog)
        db.flush()
        with pytest.raises(PeopleError, match="isn't a person"):
            people.link(db, user.id, rina.entity_id, dog.id, basis="seen", reason="x")
        with pytest.raises(PeopleError, match="their own message"):
            people.link(db, user.id, rina.entity_id, user.id, basis="owner", reason="x")
        with pytest.raises(PeopleError, match="isn't someone you know"):
            people.link(db, user.id, rina.entity_id, people.owner_entity(db, other.id).id, basis="seen", reason="x")
        # Anyone to the owner: no stricter rule; whose word it rests on is kept.
        row, made = people.link(db, user.id, rina.entity_id, people.owner_entity(db, user.id).id, basis="claimed",
                                reason="says it's the user's other phone")
        assert made and row.basis == "claimed"


def test_phone_scoped_reads_hold_nothing_of_the_owners(database) -> None:
    with database() as db:
        user = _user(db)
        rina = _phone(db, user, "Rina", conversation="chat-1")
        _phone(db, user, "Theo", conversation="chat-2")
        nora = MemoryEntity(user_id=user.id, kind="person", name="Nora", relation="sister")
        db.add(nora)
        db.flush()
        people.link(db, user.id, rina.entity_id, user.id, basis="claimed", reason="says she's the user")
        people.link(db, user.id, user.id, nora.id, basis="seen", reason="the user's sister, seen")
        assert people.linked(db, user.id, rina.entity_id) == {rina.entity_id, user.id, nora.id}
        assert people.linked(db, user.id, rina.entity_id, owner_side=False) == {rina.entity_id}
        lines = people.link_lines(db, user.id, rina.entity_id, owner_side=False)
        assert len(lines) == 1 and "the user" in lines[0] and "Nora" not in " ".join(lines)
        # Only the people in that conversation (and the user) can be named there.
        assert [w.id for w in people.resolve(db, user.id, "Rina", phone_scope="chat-1")] == [rina.entity_id]
        assert people.resolve(db, user.id, "Theo", phone_scope="chat-1") == []
        assert people.resolve(db, user.id, "Nora", phone_scope="chat-1") == []
        db.commit()


def test_the_tool_on_a_phone_scoped_wake(database, monkeypatch) -> None:
    from app.ai.tools.memory import people as tools
    from app.services import system_signals

    monkeypatch.setattr(system_signals, "emit", lambda *a, **k: None)
    with database() as db:
        user = _user(db)
        _phone(db, user, "Rina", conversation="chat-1")
        nora = MemoryEntity(user_id=user.id, kind="person", name="Nora", relation="sister")
        db.add(nora)
        db.commit()
    same, different = tools.build_link_tools(user.id, phone_scope="chat-1")
    said = asyncio.run(same.ainvoke({"a": "Rina", "b": "the user", "why": "says it's their new number",
                                     "basis": "owner"}))
    assert said.startswith("Not done") and "app" in said
    said = asyncio.run(same.ainvoke({"a": "Rina", "b": "Nora", "why": "x", "basis": "seen"}))
    assert said.startswith("Not done") and "no one you know in this conversation" in said
    said = asyncio.run(same.ainvoke({"a": "Rina", "b": "the user", "why": "says it's their new number",
                                     "basis": "claimed"}))
    assert said.startswith("Linked:") and "only their own word" in said
    with database() as db:
        row = db.scalar(select(PersonLink))
        assert row.phone_conversation_id == "chat-1" and row.message_id is None
    said = asyncio.run(different.ainvoke({"a": "Rina", "b": "the user", "why": "it wasn't them"}))
    assert said.startswith("Undone:")


def test_the_tool_asks_back_when_a_name_fits_two(database, monkeypatch) -> None:
    from app.ai.tools.memory import people as tools
    from app.services import system_signals

    monkeypatch.setattr(system_signals, "emit", lambda *a, **k: None)
    with database() as db:
        user = _user(db)
        a, b = _phone(db, user, "Rina"), _phone(db, user, "Rina")
        db.commit()
    same, _ = tools.build_link_tools(user.id)
    said = asyncio.run(same.ainvoke({"a": "Rina", "b": "the user", "why": "x", "basis": "seen"}))
    assert "could be 2 people" in said and phone_people.handle(a.id) in said and phone_people.handle(b.id) in said
    said = asyncio.run(same.ainvoke({"a": phone_people.handle(a.id), "b": phone_people.handle(b.id),
                                     "why": "old and new number", "basis": "seen"}))
    assert said.startswith("Linked:")


def test_a_phone_person_linked_to_the_owner_gains_no_grant(database) -> None:
    """Phone grants stand only on the owner's own message in the app: a link changes nothing there."""
    from app.services import phone_authority

    with database() as db:
        user = _user(db)
        rina = _phone(db, user, "Rina", conversation="chat-1")
        room = db.scalar(select(PhoneConversation).where(PhoneConversation.conversation_id == "chat-1"))
        people.link(db, user.id, rina.entity_id, user.id, basis="claimed", reason="says she's the user")
        db.commit()

        def never(*_):
            raise AssertionError("no words of the user's to check")

        ok, why = phone_authority.verify_grant(db, user.id, message_id=None, person_id=rina.id,
                                               conversation_pk=room.id, detail="their address", model=never)
        assert not ok and "no message of the user's" in why


# --------------------------------------------------------------------------- #
# Notes by person
# --------------------------------------------------------------------------- #


def test_notes_by_person_and_linked_reading(database) -> None:
    with database() as db:
        user = _user(db)
        talk = PracticeNote(user_id=user.id, surface="conversation", place="conversation", kind="talk",
                            text="When they say goodnight, I let it end")
        rina = _phone(db, user, "Rina")
        phone_note = PracticeNote(user_id=user.id, surface="phone_person", place=str(rina.id), kind="person",
                                  text="Rina is training for a marathon")
        tool_note = PracticeNote(user_id=user.id, surface="phone", place="WhatsApp", kind="tool", text="x")
        db.add_all([talk, phone_note, tool_note])
        db.flush()
        assert talk.person_id == user.id and phone_note.person_id == rina.entity_id and tool_note.person_id is None
        assert [n.id for n in conversation_review._note_rows(db, user.id)] == [talk.id]
        link, _ = people.link(db, user.id, user.id, rina.entity_id, basis="seen", reason="the user's second phone")
        assert {n.id for n in conversation_review._note_rows(db, user.id)} == {talk.id, phone_note.id}
        # A phone read never takes the owner's notes in.
        assert [n.id for n in phone_review._note_rows(db, user.id, [str(rina.id)])] == [phone_note.id]
        people.undo_link(db, user.id, link.id, reason="")
        assert [n.id for n in conversation_review._note_rows(db, user.id)] == [talk.id]


# --------------------------------------------------------------------------- #
# Forgetting
# --------------------------------------------------------------------------- #


def test_forgetting_a_phone_person_keeps_who_they_were_linked_to(database) -> None:
    with database() as db:
        user = _user(db)
        nora = MemoryEntity(user_id=user.id, kind="person", name="Nora", relation="sister")
        db.add(nora)
        db.flush()
        nora_fact = _fact(db, user, "Nora lives in Toronto", entity_id=nora.id)
        rina = _phone(db, user, "Rina")
        db.add(PracticeNote(user_id=user.id, surface="phone_person", place=str(rina.id), kind="person", text="x"))
        people.link(db, user.id, nora.id, rina.entity_id, basis="seen", reason="same person")
        db.flush()
        entity_id = rina.entity_id
        assert phone_people.delete_person(db, user.id, rina.id)
        db.commit()
        assert db.get(MemoryEntity, entity_id) is None and db.get(PhonePerson, rina.id) is None
        assert db.scalar(select(func.count()).select_from(PersonLink)) == 0
        assert db.scalar(select(func.count()).select_from(PracticeNote).where(PracticeNote.person_id == entity_id)) == 0
        assert db.get(MemoryEntity, nora.id) is not None and db.get(SemanticMemory, nora_fact.id) is not None


def test_forgetting_a_person_takes_their_facts_and_never_the_owner(database) -> None:
    with database() as db:
        user = _user(db)
        nora = MemoryEntity(user_id=user.id, kind="person", name="Nora")
        db.add(nora)
        db.flush()
        fact = _fact(db, user, "Nora lives in Toronto", entity_id=nora.id)
        mine = _fact(db, user, "likes tea")
        assert people.forget(db, user.id, nora.id)
        db.commit()
        assert db.get(SemanticMemory, fact.id) is None and db.get(SemanticMemory, mine.id) is not None
        with pytest.raises(PeopleError):
            people.forget(db, user.id, user.id)


def test_memory_reset_keeps_the_owner_and_phone_rows(database) -> None:
    from app.services import memory_reset

    with database() as db:
        user = _user(db)
        _fact(db, user, "likes tea")
        rina = _phone(db, user, "Rina")
        db.add(MemoryEntity(user_id=user.id, kind="person", name="Nora"))
        people.link(db, user.id, user.id, rina.entity_id, basis="seen", reason="x")
        db.commit()
        memory_reset.reset(db, user_ids=[user.id], scopes=["memory"])
        left = set(db.scalars(select(MemoryEntity.id).where(MemoryEntity.user_id == user.id)))
        assert left == {user.id, rina.entity_id}
        assert db.scalar(select(func.count()).select_from(PersonLink)) == 0


# --------------------------------------------------------------------------- #
# The migration, on real-shaped data
# --------------------------------------------------------------------------- #


def test_migration_on_real_shaped_data() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run the migration")
    name = "people_table_" + uuid.uuid4().hex[:12]
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    target = make_url(url).set(database=name).render_as_string(hide_password=False)
    backend = Path(__file__).resolve().parents[1]

    def alembic(*args: str) -> None:
        subprocess.run([sys.executable, "-m", "alembic", *args], cwd=backend, check=True, capture_output=True,
                       env={**os.environ, "DATABASE_URL": target, "PYTHONPATH": str(backend)})

    engine = create_engine(target)
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    nora, p1, p2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        alembic("upgrade", "d4b9e2a6f1c8")
        with engine.begin() as c:
            c.execute(text("INSERT INTO users (id, name, email, hashed_password) VALUES "
                           "(:a, 'Vincent', 'a@x.test', 'x'), (:b, '', 'b@x.test', 'x')"), {"a": u1, "b": u2})
            c.execute(text("INSERT INTO memory_entities (id, user_id, kind, name, relation) "
                           "VALUES (:e, :u, 'person', 'Nora', 'sister')"), {"e": nora, "u": u1})
            for i, (user, entity) in enumerate([(u1, None), (u1, nora), (u2, None), (u1, None)]):
                c.execute(text(
                    "INSERT INTO semantic_memories (id, user_id, kind, content, normalized_key, importance, "
                    "confidence, status, access_count, entity_id) VALUES (gen_random_uuid(), :u, 'fact', :t, :k, "
                    "0.5, 1, 'active', 0, :e)"), {"u": user, "t": f"fact {i}", "k": f"k{i}", "e": entity})
            c.execute(text("INSERT INTO phone_people (id, user_id, display_name, first_seen_at, last_seen_at) "
                           "VALUES (:a, :u, 'Rina', now(), now()), (:b, :u, NULL, now(), now())"),
                      {"a": p1, "b": p2, "u": u1})
            c.execute(text(
                "INSERT INTO practice_notes (id, user_id, surface, place, kind, text) VALUES "
                "(gen_random_uuid(), :u, 'conversation', 'conversation', 'talk', 't1'), "
                "(gen_random_uuid(), :u, 'conversation', 'conversation', 'person', 't2'), "
                "(gen_random_uuid(), :u, 'phone_person', :p, 'person', 't3'), "
                "(gen_random_uuid(), :u, 'phone', 'WhatsApp', 'tool', 't4')"), {"u": u1, "p": str(p1)})
            before = {r.text: (r.user_id, r.entity_id) for r in c.execute(text(
                "SELECT content AS text, user_id, entity_id FROM semantic_memories"))}
        alembic("upgrade", "a1d5f8c3e7b9")

        def check(c) -> None:
            owners = c.execute(text("SELECT user_id, name FROM memory_entities WHERE is_owner ORDER BY name")).all()
            assert sorted(owners) == sorted([(u1, "Vincent"), (u2, "the owner")])
            # Every fact resolves to the same person: theirs, or the owner's where none was named.
            for t, user_id, entity_id in c.execute(text("SELECT content, user_id, entity_id FROM semantic_memories")):
                assert entity_id == (before[t][1] or before[t][0])
            assert c.execute(text("SELECT count(*) FROM phone_people WHERE entity_id IS NULL")).scalar() == 0
            names = dict(c.execute(text("SELECT p.id, e.name FROM phone_people p JOIN memory_entities e "
                                        "ON e.id = p.entity_id")).all())
            assert names == {p1: "Rina", p2: None}
            notes = dict(c.execute(text("SELECT text, person_id FROM practice_notes")).all())
            rina = c.execute(text("SELECT entity_id FROM phone_people WHERE id = :p"), {"p": p1}).scalar()
            assert notes == {"t1": u1, "t2": u1, "t3": rina, "t4": None}

        with engine.begin() as c:
            check(c)
            snapshot = c.execute(text("SELECT id, name FROM memory_entities ORDER BY id")).all()
        # Running the backfill again changes nothing.
        from importlib import util
        spec = util.spec_from_file_location("m", backend / "alembic/versions/a1d5f8c3e7b9_people_table.py")
        module = util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with engine.begin() as c:
            module.backfill(c)
            check(c)
            assert c.execute(text("SELECT id, name FROM memory_entities ORDER BY id")).all() == snapshot
        alembic("downgrade", "d4b9e2a6f1c8")
        with engine.begin() as c:
            after = {r.text: (r.user_id, r.entity_id) for r in c.execute(text(
                "SELECT content AS text, user_id, entity_id FROM semantic_memories"))}
            assert after == before
            assert c.execute(text("SELECT count(*) FROM memory_entities")).scalar() == 1
        alembic("upgrade", "head")
        with engine.begin() as c:
            check(c)
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


# --------------------------------------------------------------------------- #
# Review of PR #71
# --------------------------------------------------------------------------- #


def _app_message(db, user: User, role: str = "user", content: str = "Rina is my sister Nora, she got a new phone"):
    from app.db.models import ChatMessage, Conversation

    conv = db.scalar(select(Conversation).where(Conversation.user_id == user.id))
    if conv is None:
        conv = Conversation(user_id=user.id)
        db.add(conv)
        db.flush()
    message = ChatMessage(conversation_id=conv.id, role=role, content=content)
    db.add(message)
    db.flush()
    return message


def test_a_link_made_in_the_app_never_reaches_a_phone_prompt(database) -> None:
    """P1: the phone wake's prompt shows only links made in that conversation, never an app-side label or reason."""
    from app.services import phone_relationships

    with database() as db:
        user = _user(db)
        rina = _phone(db, user, "Rina", conversation="chat-1")
        nora = MemoryEntity(user_id=user.id, kind="person", name="Nora", relation="sister")
        db.add(nora)
        db.flush()
        said = _app_message(db, user)
        people.link(db, user.id, rina.entity_id, nora.id, basis="owner", reason="the user says it's their sister's "
                    "new phone after the divorce", message_id=said.id)
        room = db.scalar(select(PhoneConversation).where(PhoneConversation.conversation_id == "chat-1"))
        prompt = "\n".join(phone_relationships.relationship_lines(db, user.id, rina.id, room.id))
        assert "Nora" not in prompt and "sister" not in prompt and "divorce" not in prompt
        assert "Linked by you" not in prompt
        # One she made on that conversation's own wake is shown there.
        people.link(db, user.id, rina.entity_id, user.id, basis="claimed", reason="says this is the user's number",
                    phone_conversation_id="chat-1")
        prompt = "\n".join(phone_relationships.relationship_lines(db, user.id, rina.id, room.id))
        assert "Linked by you" in prompt and "the user" in prompt and "Nora" not in prompt


def test_the_app_reviewer_never_rewrites_a_linked_phone_note(db_env) -> None:
    """P2: linked notes are read; only the reviewing side's own are changed, so an undo gives them back as they
    were."""
    from app.ai import conversation_review as C
    from app.db.models import ChatMessage, Conversation
    from app.services import conversation_review as service

    with db_env.db() as db:
        user = _user(db)
        rina = _phone(db, user, "Rina", conversation="chat-1")
        phone_note = PracticeNote(user_id=user.id, surface="phone_person", place=str(rina.id), kind="person",
                                  text="Rina is training for a marathon")
        db.add(phone_note)
        conv = Conversation(user_id=user.id)
        db.add(conv)
        db.flush()
        for role, content in (("user", "my knee is wrecked from all the running"), ("assistant", "Oh no, how bad?")):
            db.add(ChatMessage(conversation_id=conv.id, role=role, content=content))
            db.flush()
        link, _ = people.link(db, user.id, user.id, rina.entity_id, basis="seen", reason="the user's second phone")
        db.commit()
        user_id, note_id, link_id = user.id, phone_note.id, link.id

    seen = {}

    def judge(text):
        seen["text"] = text
        return C.Review(summary="a hurt knee", changes=[
            C.NoteChange(action="rewrite", note=str(note_id), kind="person", text="Their knee is wrecked.",
                         evidence="m1"),
            C.NoteChange(action="create", kind="person", text="They run a lot.", evidence="m1")])

    def policy(notes):
        return C.Verdicts(verdicts=[C.Verdict(id=n["id"], keep=True, why="ok") for n in notes])

    assert service.run_once(now=datetime.now(timezone.utc) + timedelta(hours=1), judge=judge, policy=policy)
    assert "Rina is training for a marathon" in seen["text"]  # read
    with db_env.db() as db:
        assert db.get(PracticeNote, note_id).text == "Rina is training for a marathon"  # never rewritten
        created = db.scalar(select(PracticeNote).where(PracticeNote.text == "They run a lot."))
        assert created.person_id == user_id
        people.undo_link(db, user_id, link_id, reason="")
        db.commit()
        lines = phone_review.note_lines(db, user_id, rina.id)
        assert len(lines) == 1 and "Rina is training for a marathon" in lines[0]


def test_the_same_link_made_at_once_twice_gives_both_the_one_link(database, monkeypatch) -> None:
    """P2: two requests for the same link at the same moment: the loser gets the winner's row, not an error."""
    with database() as db:
        user = _user(db)
        a, b = _phone(db, user, "Rina"), _phone(db, user, "R.")
        db.commit()
        user_id, ea, eb = user.id, a.entity_id, b.entity_id

    real = people.linked

    def racing(db, uid, entity_id, **kw):
        monkeypatch.setattr(people, "linked", real)
        with database() as other:  # the other request commits first, after this one looked
            people.link(other, uid, ea, eb, basis="seen", reason="first")
            other.commit()
        return {entity_id}

    monkeypatch.setattr(people, "linked", racing)
    with database() as db:
        row, made = people.link(db, user_id, ea, eb, basis="seen", reason="second")
        db.commit()
        assert not made and row.reason == "first"
        assert db.scalar(select(func.count()).select_from(PersonLink)) == 1


def test_an_app_link_keeps_the_message_it_came_from(database, monkeypatch) -> None:
    """P2: a seen or claimed link made in the app keeps its message; ``owner`` needs a message of the owner's."""
    from app.ai.tools.memory import people as tools
    from app.services import system_signals

    monkeypatch.setattr(system_signals, "emit", lambda *a, **k: None)
    with database() as db:
        user = _user(db)
        _phone(db, user, "Rina")
        nora = MemoryEntity(user_id=user.id, kind="person", name="Nora", relation="sister")
        db.add(nora)
        theirs = _app_message(db, user)
        hers = _app_message(db, user, role="assistant", content="Oh, that's Nora?")
        db.commit()
    same, _ = tools.build_link_tools(user.id, message_id=theirs.id)
    assert asyncio.run(same.ainvoke({"a": "Rina", "b": "Nora", "why": "same photo", "basis": "seen"})).startswith(
        "Linked:")
    with database() as db:
        assert db.scalar(select(PersonLink)).message_id == theirs.id
        with pytest.raises(PeopleError, match="their own message"):
            people.link(db, user.id, nora.id, user.id, basis="owner", reason="x", message_id=hers.id)


# --------------------------------------------------------------------------- #
# Second review of PR #71
# --------------------------------------------------------------------------- #


def test_a_phone_wake_can_neither_find_nor_undo_a_link_made_in_the_app(database, monkeypatch) -> None:
    """P1: the owner privately linked a contact to themselves; that contact's wake learns nothing of it and can't
    revoke it."""
    from app.ai.tools.memory import people as tools
    from app.services import system_signals

    monkeypatch.setattr(system_signals, "emit", lambda *a, **k: None)
    with database() as db:
        user = _user(db)
        rina = _phone(db, user, "Rina", conversation="chat-1")
        said = _app_message(db, user, content="Rina is me, my work phone")
        row, _ = people.link(db, user.id, rina.entity_id, user.id, basis="owner", reason="their work phone",
                             message_id=said.id)
        db.commit()
        link_id = row.id
    same, different = tools.build_link_tools(user.id, phone_scope="chat-1")
    undo = asyncio.run(different.ainvoke({"a": "Rina", "b": "the user", "why": "she says she isn't"}))
    assert undo == "Not done: they aren't linked to each other."
    # Linking, retrying and undoing behave exactly as they would with no app link: each acts on the phone's own
    # record, which keeps its reason and source.
    first = asyncio.run(same.ainvoke({"a": "Rina", "b": "the user", "why": "says it's the user's phone",
                                      "basis": "claimed"}))
    assert first.startswith("Linked:")
    retry = asyncio.run(same.ainvoke({"a": "Rina", "b": "the user", "why": "again", "basis": "claimed"}))
    assert retry.startswith("Already one person")
    with database() as db:
        phone_row = db.scalar(select(PersonLink).where(PersonLink.phone_conversation_id == "chat-1"))
        assert phone_row.reason == "says it's the user's phone" and phone_row.basis == "claimed"
    undone = asyncio.run(different.ainvoke({"a": "Rina", "b": "the user", "why": "she says she isn't"}))
    assert undone.startswith("Undone:")
    with database() as db:
        assert db.get(PersonLink, link_id).undone_at is None  # the owner's own link stands
        assert db.get(PersonLink, phone_row.id).undone_at is not None


def test_a_linked_note_frees_no_slot_and_cannot_be_removed() -> None:
    """P2: at the cap, removing a read-only linked note to make room is refused, and the new note with it."""
    from app.ai import conversation_review as C

    full = [C.Note(f"n{i}", "talk", "known", f"note {i}") for i in range(C.NOTES_PER_KIND["talk"])]
    linked = C.Note("n-linked", "talk", "known", "from their phone", linked=True)
    stretch = C.Stretch(before=[], lines=[C.Line("m1", "Dec 5 10:00", "they", "hi", "id-1")], notes=[*full, linked])
    review = C.Review(summary="s", changes=[
        C.NoteChange(action="remove", note="n-linked", kind="talk", evidence="merged"),
        C.NoteChange(action="create", kind="talk", text="one more", evidence="m1")])
    kept, dropped = C.check(review, stretch)
    assert kept == []
    assert any("linked person's, read only" in d for d in dropped) and any("merge instead" in d for d in dropped)
    # Linked notes don't count against this side's cap either.
    room = C.Stretch(before=[], lines=stretch.lines, notes=[*full[:-1], linked])
    kept, _ = C.check(C.Review(summary="s", changes=[review.changes[1]]), room)
    assert [c.action for c in kept] == ["create"]



# --------------------------------------------------------------------------- #
# Third review of PR #71
# --------------------------------------------------------------------------- #


def test_the_same_outcomes_with_or_without_a_private_app_link(database, monkeypatch) -> None:
    """P1: a phone wake's link, retry and undo read the same whether or not the owner linked them in the app."""
    from app.ai.tools.memory import people as tools
    from app.services import system_signals

    monkeypatch.setattr(system_signals, "emit", lambda *a, **k: None)

    def run(private: bool) -> list[str]:
        with database() as db:
            user = _user(db)
            _phone(db, user, "Rina", conversation="chat-1")
            rina = db.scalar(select(PhonePerson).where(PhonePerson.user_id == user.id))
            if private:
                said = _app_message(db, user, content="Rina is me")
                people.link(db, user.id, rina.entity_id, user.id, basis="owner", reason="theirs", message_id=said.id)
            db.commit()
        same, different = tools.build_link_tools(user.id, phone_scope="chat-1")
        args = {"a": "Rina", "b": "the user", "why": "she says so", "basis": "claimed"}
        undo = {"a": "Rina", "b": "the user", "why": "she isn't"}
        return [asyncio.run(same.ainvoke(args)), asyncio.run(same.ainvoke(args)),
                asyncio.run(different.ainvoke(undo)), asyncio.run(different.ainvoke(undo)),
                asyncio.run(same.ainvoke(args))]

    import re

    def same(answers: list[str]) -> list[str]:  # each run has its own person, so its own handle
        return [re.sub(r"person:[0-9a-f]{8}", "person:…", a) for a in answers]

    assert same(run(private=True)) == same(run(private=False))


def test_two_linked_speakers_in_a_group_each_keep_their_own_cap(database) -> None:
    """P2: each speaker's own notes count under their own label, so one at capacity can't take a new note because
    they're linked to someone who isn't."""
    from app.ai import conversation_review as C
    from app.db.models import PhonePersonKey

    with database() as db:
        user = _user(db)
        rina, ri = _phone(db, user, "Rina", conversation="group"), _phone(db, user, "Ri", conversation="group")
        people.link(db, user.id, rina.entity_id, ri.entity_id, basis="seen", reason="old and new number")
        cap = C.PHONE_NOTES_PER_KIND["person"]
        for i in range(cap):
            db.add(PracticeNote(user_id=user.id, surface="phone_person", place=str(ri.id), kind="person",
                                text=f"Ri note {i}"))
        db.flush()
        key = {k.person_id: k.sender_id for k in db.scalars(select(PhonePersonKey))}
        at = NOW.isoformat()
        entries = [{"event": "e1", "sender_id": key[rina.id], "text": "hi all", "at": at, "seq": 1},
                   {"event": "e2", "sender_id": key[ri.id], "text": "hey", "at": at, "seq": 2}]
        stretch, _ = phone_review.stretch_for(db, user.id, "group", entries)
        label = {pid: lab for lab, pid in stretch.people.items()}
        rina_label, ri_label = label[str(rina.id)], label[str(ri.id)]
        assert {n.about for n in stretch.notes} == {ri_label} and not any(n.linked for n in stretch.notes)
        review = C.Review(summary="s", changes=[
            C.NoteChange(action="create", kind="person", text="Ri says hey", evidence="m2", about=ri_label),
            C.NoteChange(action="create", kind="person", text="Rina greets everyone", evidence="m1",
                         about=rina_label)])
        kept, dropped = C.check(review, stretch)
        assert [c.about for c in kept] == [rina_label] and any("merge instead" in d for d in dropped)


# --------------------------------------------------------------------------- #
# Fourth review of PR #71
# --------------------------------------------------------------------------- #


def test_the_owners_confirmation_stands_after_a_phone_claim_is_undone(database, monkeypatch) -> None:
    """A contact claims an identity on the phone first; the owner confirms it in the app later. The owner's word is
    its own record, so undoing the claim on the phone leaves the pair linked on it."""
    from app.ai.tools.memory import people as tools
    from app.services import system_signals

    monkeypatch.setattr(system_signals, "emit", lambda *a, **k: None)
    with database() as db:
        user = _user(db)
        rina = _phone(db, user, "Rina", conversation="chat-1")
        db.commit()
    phone_same, phone_different = tools.build_link_tools(user.id, phone_scope="chat-1")
    assert asyncio.run(phone_same.ainvoke({"a": "Rina", "b": "the user", "why": "says it's the user's work phone",
                                           "basis": "claimed"})).startswith("Linked:")
    with database() as db:
        said = _app_message(db, user, content="yes Rina is my work phone")
        db.commit()
    app_same, _ = tools.build_link_tools(user.id, message_id=said.id)
    answer = asyncio.run(app_same.ainvoke({"a": phone_people.handle(rina.id), "b": "the user",
                                           "why": "the user confirmed it", "basis": "owner"}))
    assert answer.startswith("Linked:") and "the user said so" in answer
    assert asyncio.run(phone_different.ainvoke({"a": "Rina", "b": "the user", "why": "she took it back"})) \
        .startswith("Undone:")
    with database() as db:
        live = list(db.scalars(select(PersonLink).where(PersonLink.undone_at.is_(None))))
        assert [(r.basis, r.message_id, r.phone_conversation_id) for r in live] == [("owner", said.id, None)]
        assert people.linked(db, user.id, rina.entity_id) == {rina.entity_id, user.id}


def test_a_database_that_ran_the_earlier_revision_gets_the_per_place_index() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run the migration")
    name = "person_links_place_" + uuid.uuid4().hex[:12]
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    target = make_url(url).set(database=name).render_as_string(hide_password=False)
    backend = Path(__file__).resolve().parents[1]

    def alembic(*args: str) -> None:
        subprocess.run([sys.executable, "-m", "alembic", *args], cwd=backend, check=True, capture_output=True,
                       env={**os.environ, "DATABASE_URL": target, "PYTHONPATH": str(backend)})

    engine = create_engine(target)
    user, a, b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    a, b = sorted((a, b), key=str)

    def add_link(c, place: str | None) -> None:
        c.execute(text("INSERT INTO person_links (id, user_id, entity_a, entity_b, basis, reason, "
                       "phone_conversation_id) VALUES (gen_random_uuid(), :u, :a, :b, 'seen', 'x', :p)"),
                  {"u": user, "a": a, "b": b, "p": place})

    def index(c) -> str:
        return c.execute(text("SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_person_links_live'")).scalar().lower()

    try:
        alembic("upgrade", "a1d5f8c3e7b9")  # as a database that ran the earlier revision has it
        with engine.begin() as c:
            assert "coalesce" not in index(c)
            c.execute(text("INSERT INTO users (id, name, email, hashed_password) VALUES (:u, 'V', 'v@x.test', 'x')"),
                      {"u": user})
            for e in (a, b):
                c.execute(text("INSERT INTO memory_entities (id, user_id, kind, name) VALUES (:e, :u, 'person', 'P')"),
                          {"e": e, "u": user})
            add_link(c, None)
        alembic("upgrade", "head")
        with engine.begin() as c:
            assert "coalesce" in index(c)
            add_link(c, "chat-1")  # the same pair, another place: allowed now
        with pytest.raises(Exception):
            with engine.begin() as c:
                add_link(c, "chat-1")  # the same pair, the same place: still one
        alembic("downgrade", "a1d5f8c3e7b9")
        with engine.begin() as c:
            assert "coalesce" not in index(c)
            live = c.execute(text("SELECT phone_conversation_id FROM person_links WHERE undone_at IS NULL")).all()
            assert live == [(None,)]  # the earliest stays live
        alembic("upgrade", "head")
        with engine.begin() as c:
            assert "coalesce" in index(c)
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
