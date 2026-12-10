"""Her mind knows who she's with (PLAN_PEOPLE_P3.md): who a working item is with, a promise to someone on the phone
bound to the sender and conversation its wake was bound to and kept only by a reply delivered there (at once or
late, read in full batches), the owner's words never keeping it, and her prompts naming the owner. Scripted models.
Real PostgreSQL (TEST_DATABASE_URL)."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.ai.naming import name_people, owner
from app.db.models import PhoneConversation, PhoneConversationMember, PhoneOutbound, PhonePerson, WorkingItem
from app.services import memory_manager, person_promises, phone_people, promise_check
from app.services.promise_check import Reading, Verdict
from tests.db_support import database, db_env  # noqa: F401
from tests.test_people import NOW, _user


def kept_all(task: dict) -> Reading:
    return Reading(promises=[Verdict(item=p["id"], kept=True) for p in task["promises"]])


def member(db, user, name: str, sender: str, conversation: str) -> PhonePerson:
    """Someone on the phone with a known sender id, in a conversation."""
    person = phone_people._person_for(db, user.id, {"sender_id": sender, "sender": name, "identity": "name"}, NOW)
    room = db.scalar(select(PhoneConversation).where(PhoneConversation.user_id == user.id,
                                                     PhoneConversation.conversation_id == conversation))
    if room is None:
        room = PhoneConversation(user_id=user.id, conversation_id=conversation, last_seen_at=NOW)
        db.add(room)
        db.flush()
    db.add(PhoneConversationMember(conversation_id=room.id, person_id=person.id))
    db.flush()
    return person


def target(conversation: str, sender: str, event: str = "e1", *, group: bool = False) -> dict:
    return {"handle": f"notif:{conversation}", "key": f"n_{conversation}", "revision": 1,
            "conversation_id": conversation, "is_group": group, "event_id": event, "sender_id": sender}


def wake(user_id, *targets_, follow_up=None, item=None):
    return SimpleNamespace(user_id=user_id, phone_scope=(targets_[0]["conversation_id"] if targets_ else "c"),
                           phone_follow_up=follow_up, reply_targets=list(targets_),
                           wake={"input": {"item": str(item)}} if item else None, keeping={})


def promise(db, user, text: str, person: PhonePerson, conversation: str | None) -> WorkingItem:
    item = memory_manager.note_commitment(db, user.id, text, person_id=person.entity_id)
    item.phone_conversation_id = conversation
    db.flush()
    return item


# --------------------------------------------------------------------------- #
# Naming and who an item is with
# --------------------------------------------------------------------------- #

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
        assert item.person_id == user.id and item.phone_conversation_id is None
        assert person_promises.name(db, user.id, item.person_id) is None
        db.commit()


# --------------------------------------------------------------------------- #
# Review 1: bound to the wake's sender and conversation, or an error
# --------------------------------------------------------------------------- #

def test_a_promise_is_bound_to_the_wakes_sender_never_the_newest_or_the_owner(db_env):
    with db_env.db() as db:
        user = _user(db)
        rina = member(db, user, "Rina", "s_rina", "c_band")
        member(db, user, "Budi", "s_budi", "c_band")  # wrote after Rina; the wake was bound to Rina's message
        db.commit()
        entity, follow_up = person_promises.with_whom(db, wake(user.id, target("c_band", "s_rina", group=True)))
        assert entity == rina.entity_id
        assert follow_up["conversation_id"] == "c_band" and follow_up["sender_id"] == "s_rina"
        assert follow_up["person_id"] == str(rina.id) and follow_up["set_on"] == "phone"
        # Not a phone wake: the owner's, with nothing to bind.
        assert person_promises.with_whom(db, SimpleNamespace(phone_scope=None)) == (None, None)
        # Nothing bound, two people bound, or a sender not recorded: an error, never a fallback.
        for ev in (wake(user.id), wake(user.id, target("c_band", "s_rina"), target("c_band", "s_budi")),
                   wake(user.id, target("c_band", "s_nobody"))):
            with pytest.raises(person_promises.Unbound):
                person_promises.with_whom(db, ev)


def test_the_tool_says_so_when_the_wake_isnt_bound_and_keeps_nothing(db_env):
    import asyncio

    from app.ai.tools.memory.tools import build_memory_tools

    with db_env.db() as db:
        user = _user(db)
        rina = member(db, user, "Rina", "s_rina", "c_rina")
        user_id = user.id
        db.commit()
    for ev, kept in ((wake(user_id, target("c_rina", "s_rina", "e1"), target("c_rina", "s_other", "e2")), False),
                     (wake(user_id, target("c_rina", "s_rina")), True)):
        ev.promises, ev.scheduled = [], []
        tools = {t.name: t for t in build_memory_tools(user_id, evaluation=ev, phone_scope="c_rina")}
        said = asyncio.run(tools["note_commitment"].ainvoke({"what": "send Rina the setlist"}))
        assert said.startswith("Kept") == kept, said
    with db_env.db() as db:
        [item] = db.scalars(select(WorkingItem).where(WorkingItem.kind == "commitment")).all()
        assert item.person_id == rina.entity_id and item.phone_conversation_id == "c_rina"


# --------------------------------------------------------------------------- #
# Review 2: kept only by a reply delivered in the promise's conversation
# --------------------------------------------------------------------------- #

def test_a_reply_keeps_only_the_promises_of_the_conversation_it_reached(db_env):
    with db_env.db() as db:
        user = _user(db)
        rina = member(db, user, "Rina", "s_rina", "c_rina")
        member(db, user, "Rina", "s_rina", "c_band")
        dm = promise(db, user, "send Rina the setlist", rina, "c_rina")
        named = promise(db, user, "send Rina the photos", rina, None)  # named, bound to no conversation
        owners = memory_manager.note_commitment(db, user.id, "remind Vincent about the dentist")
        db.flush()
        assert person_promises.name(db, user.id, dm.person_id) == "Rina"
        assert person_promises.to_owner(db, user.id, [dm.id, owners.id]) == [owners.id]
        user_id, ids = user.id, (dm.id, named.id, owners.id)
        db.commit()
    # Delivered in the band chat: Rina is there, but the promise was made in her DM.
    assert person_promises.kept_by_reply(user_id, "c_band", "here's the setlist", judge=kept_all) == ""
    said = person_promises.kept_by_reply(user_id, "c_rina", "here's the setlist", judge=kept_all)
    assert said.startswith("Kept, now that it reached them") and "setlist" in said
    with db_env.db() as db:
        assert db.get(WorkingItem, ids[0]).closed_at is not None
        assert db.get(WorkingItem, ids[1]).closed_at is None and db.get(WorkingItem, ids[2]).closed_at is None


def test_a_promise_the_check_cant_read_stays_open(db_env):
    with db_env.db() as db:
        user = _user(db)
        rina = member(db, user, "Rina", "s_rina", "c_rina")
        item_id, user_id = promise(db, user, "send Rina the setlist", rina, "c_rina").id, user.id
        db.commit()

    def broken(task):
        raise RuntimeError("down")

    assert person_promises.kept_by_reply(user_id, "c_rina", "here it is", judge=broken) == ""
    with db_env.db() as db:
        assert db.get(WorkingItem, item_id).closed_at is None


# --------------------------------------------------------------------------- #
# Review 3: a late done receipt runs the same, idempotent completion
# --------------------------------------------------------------------------- #

def test_a_late_done_receipt_keeps_what_the_reply_carried_out_once(db_env):
    with db_env.db() as db:
        user = _user(db)
        rina = member(db, user, "Rina", "s_rina", "c_rina")
        item_id = promise(db, user, "send Rina the setlist", rina, "c_rina").id
        action = uuid.uuid4()
        db.add(PhoneOutbound(id=action, user_id=user.id, conversation_id="c_rina", notification_key="n_rina",
                             revision=1, text="here's the setlist", asked_by="her", status="unknown"))
        db.commit()
    assert phone_people.settle_outbound(action, "done") is True
    assert phone_people.settle_outbound(action, "done") is False  # settles once
    seen: list[dict] = []
    judge = lambda task: seen.append(task) or kept_all(task)  # noqa: E731
    person_promises.kept_by_late_receipt(action, judge=judge, background=False)
    with db_env.db() as db:
        assert db.get(WorkingItem, item_id).closed_at is not None
    person_promises.kept_by_late_receipt(action, judge=judge, background=False)  # again: nothing left to read
    assert len(seen) == 1


def test_the_late_receipt_path_runs_the_completion_only_when_it_settles_as_sent(monkeypatch):
    from app.services import phone_actions

    ran: list = []
    monkeypatch.setattr(phone_actions, "_record_activity", lambda *a, **k: None)
    monkeypatch.setattr(person_promises, "kept_by_late_receipt", lambda action_id: ran.append(action_id))
    action = uuid.uuid4()
    for settled in (True, False):
        monkeypatch.setattr(phone_people, "settle_outbound", lambda a, s, settled=settled: settled)
        phone_actions._record_late(None, uuid.uuid4(), uuid.uuid4(), action, "reply_notification",
                                   {"status": "done", "text": "sent"})
    assert ran == [action]


# --------------------------------------------------------------------------- #
# Review 4: the wake's promise first, then every other in bounded batches
# --------------------------------------------------------------------------- #

def test_every_promise_is_read_in_batches_with_the_wakes_own_first(db_env):
    with db_env.db() as db:
        user = _user(db)
        rina = member(db, user, "Rina", "s_rina", "c_rina")
        items = [promise(db, user, f"promise {n}", rina, "c_rina") for n in range(promise_check.MAX + 3)]
        ids, user_id = [i.id for i in items], user.id
        db.commit()
    newest = ids[-1]
    batches: list[list[str]] = []

    def judge(task):
        batches.append([p["owed"] for p in task["promises"]])
        return kept_all(task)

    said = person_promises.kept_by_reply(user_id, "c_rina", "all done", judge=judge,
                                         evaluation=wake(user_id, item=newest))
    assert [len(b) for b in batches] == [promise_check.MAX, 3]
    assert f"promise {promise_check.MAX + 2}" in batches[0]  # the wake's own, read first
    assert said.count("[") == len(ids)
    with db_env.db() as db:
        assert all(db.get(WorkingItem, i).closed_at is not None for i in ids)


def test_forgetting_someone_closes_what_was_open_with_them(db_env):
    from app.services import people

    with db_env.db() as db:
        user = _user(db)
        rina = member(db, user, "Rina", "s_rina", "c_rina")
        item_id = promise(db, user, "send Rina the setlist", rina, "c_rina").id
        db.commit()
        assert people.forget(db, user.id, rina.entity_id)
        db.commit()
        db.expire_all()
        row = db.get(WorkingItem, item_id)
        assert row is not None and row.closed_at is not None and row.person_id is None
