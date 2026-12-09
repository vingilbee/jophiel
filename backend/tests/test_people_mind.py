"""Her mind knows who she's with (PLAN_PEOPLE_P3.md): who a working item is with, a promise to someone on the phone
kept only by words that reached them, the owner's words never keeping it, and her prompts naming the owner. Scripted
models. Real PostgreSQL (TEST_DATABASE_URL)."""
from __future__ import annotations

from app.ai.naming import name_people, owner
from app.db.models import WorkingItem
from app.services import memory_manager, person_promises
from app.services.promise_check import Reading, Verdict
from tests.db_support import database, db_env  # noqa: F401
from tests.test_people import _phone, _user


def kept_all(task: dict) -> Reading:
    return Reading(promises=[Verdict(item=p["id"], kept=True) for p in task["promises"]])


def test_naming_reads_the_user_as_the_owner_by_name():
    assert name_people("Tell the user. The user's phone.", "Vincent") == "Tell Vincent. Vincent's phone."
    assert name_people("The user asked; ask the user", None) == "Your owner asked; ask your owner"
    assert name_people("user_id and the username stay", "Vincent") == "user_id and the username stay"
    assert owner("  ") == "your owner" and name_people(None, "V") is None


def test_an_item_with_no_one_named_is_the_owners(db_env):
    with db_env.db() as db:
        user = _user(db)
        item = memory_manager.note_commitment(db, user.id, "send the notes")
        db.flush()
        assert item.person_id == user.id
        assert person_promises.name(db, user.id, item.person_id) is None
        db.commit()


def test_a_promise_to_someone_on_the_phone_is_kept_only_by_words_that_reach_them(db_env):
    with db_env.db() as db:
        user = _user(db)
        rina = _phone(db, user, "Rina", conversation="c_rina")
        hers = memory_manager.note_commitment(db, user.id, "send Rina the setlist", person_id=rina.entity_id)
        owners = memory_manager.note_commitment(db, user.id, "remind Vincent about the dentist")
        db.flush()
        assert person_promises.name(db, user.id, hers.person_id) == "Rina"
        # Words to the owner never keep Rina's promise.
        assert person_promises.to_owner(db, user.id, [hers.id, owners.id]) == [owners.id]
        user_id, entity, ids = user.id, rina.entity_id, (hers.id, owners.id)
        db.commit()
    said = person_promises.kept_by_reply(user_id, entity, "here's the setlist: ...", judge=kept_all)
    assert said.startswith("Kept, now that it reached them") and "setlist" in said
    with db_env.db() as db:
        assert db.get(WorkingItem, ids[0]).closed_at is not None
        assert db.get(WorkingItem, ids[1]).closed_at is None  # the owner's stays open


def test_a_promise_the_check_cant_read_stays_open(db_env):
    with db_env.db() as db:
        user = _user(db)
        rina = _phone(db, user, "Rina", conversation="c_rina")
        item = memory_manager.note_commitment(db, user.id, "send Rina the setlist", person_id=rina.entity_id)
        user_id, entity, item_id = user.id, rina.entity_id, item.id
        db.commit()

    def broken(task):
        raise RuntimeError("down")

    assert person_promises.kept_by_reply(user_id, entity, "here it is", judge=broken) == ""
    with db_env.db() as db:
        assert db.get(WorkingItem, item_id).closed_at is None


def test_forgetting_someone_closes_what_was_open_with_them(db_env):
    from app.services import people

    with db_env.db() as db:
        user = _user(db)
        rina = _phone(db, user, "Rina", conversation="c_rina")
        item = memory_manager.note_commitment(db, user.id, "send Rina the setlist", person_id=rina.entity_id)
        item_id = item.id
        db.commit()
        assert people.forget(db, user.id, rina.entity_id)
        db.commit()
        db.expire_all()
        row = db.get(WorkingItem, item_id)
        assert row is not None and row.closed_at is not None and row.person_id is None
