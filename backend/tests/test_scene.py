"""Her picture of what's going on (app/ai/scene.py, services/scene.py): what the updater may do to a line, what runs out,
when an update is due, and what letting go, forgetting and a reset do to it."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.ai import scene as S
from app.db.models import (
    CoordinatorWork, MemoryEntity, MemoryLetGoRequest, MindEvaluation, Scene, SceneLine,
)
from app.services import chat as chat_service
from app.services import memory_let_go, memory_reset, people, phone_control, scene
from db_support import create_conversation, create_user, database, db_env  # noqa: F401

ZONE = ZoneInfo("America/Phoenix")
NOON = datetime(2026, 12, 24, 19, 0, tzinfo=timezone.utc)  # 12:00 there


def _line(**more):
    return S.Line(**{"id": "s1", "part": "people", "text": "They're at a pottery class", "how": "told",
                     "since": NOON - timedelta(hours=1), "seen_at": NOON - timedelta(hours=1), **more})


def _ref(id="m1", kind="theirs", at=NOON - timedelta(minutes=1)):
    return S.Ref(id, kind, at, "words", {"message": id})


REFS = {r.id: r for r in (_ref(), _ref("m2", "hers"), _ref("m3", "looked_up"), _ref("p1", "phone"), _ref("t1", "time"))}


def _edit(op, evidence, **more):
    return S.Edit(evidence=evidence, why="because", op=op, **more)


def _apply(edits, lines=(), now=NOON):
    return S.apply(list(lines), S.Update(edits=edits), REFS, now=now, zone=ZONE, next_number=7)


# --- what an edit may do -----------------------------------------------------------------------


def test_a_line_is_only_told_when_their_own_words_are_behind_it():
    for how, evidence, kept in (("told", "m1", "told"), ("told", "m2", "guessed"), ("told", "p1", "guessed"),
                                ("looked_up", "m3", "looked_up"), ("looked_up", "m2", "guessed"),
                                ("sensed", "p1", "sensed"), ("sensed", "m1", "guessed"), ("guessed", "m1", "guessed")):
        [change] = _apply([_edit("add", [evidence], part="around", how=how, text="A studio")]).changes
        assert (change.line.how, change.line.id) == (kept, "s7"), (how, evidence)


def test_a_passing_reading_alone_is_never_a_line_but_a_place_is():
    refs = {"p1": S.Ref("p1", "phone", NOON, "now cycling", {"phone": "motion"}),
            "r1": S.Ref("r1", "phone", NOON, "Playing: a song", {"phone": "reading"}),
            "p2": S.Ref("p2", "phone", NOON, "Arrived at home", {"phone": "place"}), "m1": _ref()}

    def add(*evidence):
        edit = _edit("add", list(evidence), part="people", how="sensed", text="x")
        return S.apply([], S.Update(edits=[edit]), refs, now=NOON, zone=ZONE, next_number=1).changes

    assert not add("p1") and not add("p1", "r1")
    assert add("p2") and add("p1", "p2") and add("p1", "m1")

    def against(op, *evidence, line=_line()):
        edit = _edit(op, list(evidence), id="s1")
        return [c.op for c in S.apply([line], S.Update(edits=[edit]), refs, now=NOON, zone=ZONE, next_number=2).changes]

    # How the phone moves says nothing against what they said; where it is does.
    assert against("doubt", "p1") == against("end", "p1", "r1") == []
    assert against("doubt", "p2") == against("end", "p1", "p2") == ["doubt"]
    assert against("end", "p1", line=_line(how="guessed")) == ["end"]


def test_an_edit_that_rests_on_nothing_it_was_shown_is_refused():
    out = _apply([_edit("add", [], part="people", how="told", text="x"),
                  _edit("add", ["m99"], part="people", how="told", text="x"),
                  _edit("end", ["m1"], id="s44"), _edit("add", ["m1"], how="told", text="no part")])
    assert not out.changes and len(out.refused) == 4


def test_a_sensor_or_a_guess_never_rewrites_or_ends_what_they_said():
    told = _line()
    for evidence in ("p1", "m2", "t1"):  # a rewording on that is refused: it says nothing against the line
        out = _apply([_edit("change", [evidence], id="s1", how="sensed", text="They're cycling")], [told])
        assert not out.changes and len(out.refused) == 1
    for op, evidence in (("end", "p1"), ("end", "t1"), ("end", "m2"), ("doubt", "p1")):
        [change] = _apply([_edit(op, [evidence], id="s1", how="sensed", text="They're cycling")], [told]).changes
        assert change.op == "doubt" and change.line.text == told.text and change.line.how == "told"
        assert change.line.doubt == "because" and change.line.doubted_at == NOON
    # Their words, or something she looked up, do.
    for evidence in ("m1", "m3"):
        assert _apply([_edit("end", [evidence], id="s1")], [told]).changes[0].op == "end"
    [change] = _apply([_edit("change", ["m1", "p1"], id="s1", how="told", text="They're walking home")], [told]).changes
    assert (change.op, change.was, change.line.text, change.line.since) == (
        "change", told.text, "They're walking home", told.since)


def test_a_sensed_or_guessed_line_follows_the_sensor():
    line = _line(how="sensed", text="Something is moving them")
    assert _apply([_edit("end", ["p1"], id="s1")], [line]).changes[0].op == "end"


def test_only_their_words_clear_a_doubt_about_what_they_said():
    doubted = _line(doubt="the phone says they're home", doubted_at=NOON - timedelta(minutes=5))
    [by_phone] = _apply([_edit("confirm", ["p1"], id="s1")], [doubted]).changes
    [by_words] = _apply([_edit("confirm", ["m1"], id="s1")], [doubted]).changes
    assert by_phone.line.doubt and by_words.line.doubt is None and by_words.line.seen_at == REFS["m1"].at


def test_times_are_theirs_and_a_time_already_past_is_no_end():
    [a, b, c] = _apply([
        _edit("add", ["m3"], part="ahead", how="looked_up", text="It closes", until="2026-12-24T15:30"),
        _edit("add", ["m1"], part="people", how="told", text="At the class", since="09:15"),
        _edit("add", ["m1"], part="ahead", how="told", text="Nonsense", until="2026-12-24T09:00", since="soon")]).changes
    assert a.line.until == datetime(2026, 12, 24, 22, 30, tzinfo=timezone.utc)
    assert b.line.since == datetime(2026, 12, 24, 16, 15, tzinfo=timezone.utc)
    assert c.line.until is None and c.line.since == REFS["m1"].at


def test_a_full_picture_takes_no_more_until_a_line_goes():
    lines = [_line(id=f"s{n}") for n in range(100, 100 + S.LINES_MAX)]
    add = _edit("add", ["m1"], part="people", how="told", text="One more")
    assert _apply([add], lines).refused == ["add: the picture is full"]
    assert [c.op for c in _apply([_edit("end", ["m1"], id="s100"), add], lines).changes] == ["end", "add"]


def test_guesses_fade_first_and_a_known_end_holds():
    seen = NOON
    ends = {how: S.ends_at(_line(how=how, seen_at=seen)) for how in S.HOW}
    assert ends["guessed"] < ends["sensed"] < ends["told"]
    tonight = NOON + timedelta(hours=20)
    assert S.ends_at(_line(seen_at=seen, until=tonight)) == tonight
    assert S.ends_at(_line(how="guessed", seen_at=seen, until=tonight)) == ends["guessed"]
    assert S.ends_at(_line(seen_at=seen, doubt="x", doubted_at=seen)) == seen + S.DOUBT_FADES


def test_something_ahead_ends_at_its_time_or_soon_when_nobody_gave_one():
    told = _line(part="ahead", text="The cafe opens at 11")
    assert S.ends_at(told) == told.seen_at + S.AHEAD_FADES < S.ends_at(_line())
    tomorrow = NOON + timedelta(hours=35)
    assert S.ends_at(_line(part="ahead", until=tomorrow)) == tomorrow
    guess = _line(part="ahead", how="guessed")
    assert S.ends_at(guess) == guess.seen_at + S.FADES["guessed"]


def test_the_picture_reads_with_how_she_knows_it_and_leaves_out_what_ran_out():
    text = S.for_her([_line(), _line(id="s2", part="unknown", text="How long it lasts", how="guessed"),
                      _line(id="s3", part="around", text="long gone", how="guessed", seen_at=NOON - timedelta(hours=9)),
                      _line(id="s4", doubt="the phone says they're home", doubted_at=NOON)],
                     ["No call is on."], name="Ada", zone=ZONE, now=NOON)
    assert text.startswith("You:\n- No call is on.\n\nAda's moment, not yours:\nPeople:\n- They're at a pottery class (told; since 11:00)")
    assert "What you don't know:" in text and "long gone" not in text
    assert "in doubt since 12:00: the phone says they're home" in text


def test_where_she_is_reads_the_same_for_any_place_and_leaves_out_what_it_doesnt_know():
    assert S.here_lines(S.Here("Spotify on their phone"), zone=ZONE, now=NOON) == ["You're in Spotify on their phone."]
    lines = S.here_lines(S.Here("Hay Day on their phone", doing="I'm harvesting wheat.", aim="fill the truck order",
                                where="by the barn", near=tuple(f"thing {n}" for n in range(6)),
                                at=NOON - timedelta(minutes=3)), zone=ZONE, now=NOON)
    assert lines == ["You're in Hay Day on their phone (as of 11:57). Doing: I'm harvesting wheat. "
                     "It's for: fill the truck order.", "Where you are in it: by the barn.",
                     "Around you there: thing 2; thing 3; thing 4; thing 5."]


# --- the service -------------------------------------------------------------------------------


class World:
    """A user talking with her, a clock, a phone that says what the test says, and a scripted updater."""

    def __init__(self, db_env, monkeypatch, tmp_path):
        monkeypatch.setattr(scene, "TRACE_PATH", str(tmp_path / "scene.jsonl"))
        scene._standing.clear()
        scene._failed.clear()
        self.factory, self.now = db_env.db, NOON
        with self.factory() as db:
            user = create_user(db)
            user.name = "Ada"
            self.user, self.conversation = user.id, create_conversation(db, user).id
            db.commit()
        self.phone, self.doing, self.her, self.words = {"motion": "still"}, {}, ("No call is on.",), {}
        self.asked, self.answer = [], S.Update(edits=[])

    def sense(self, db, user_id, now, name):
        current = dict(self.phone)
        return scene.Senses(("Moving: " + str(current["motion"]),), current,
                            lambda before: [(now, k, f"now {current[k]}") for k in current if current[k] != before.get(k)],
                            self.her, dict(self.doing), "America/Phoenix")

    def say(self, text, role="user", **more):
        with self.factory() as db:
            conversation = db.get(chat_service.Conversation, self.conversation)
            message = chat_service.add_message(db, conversation=conversation, role=role, content=text,
                                               turn_id=more.pop("turn_id", uuid.uuid4()), **more)
            message.created_at = self.now.replace(tzinfo=None)
            db.commit()
            return message.id

    def later(self, seconds):
        self.now += timedelta(seconds=seconds)

    def update(self, *edits, fail=False, meanwhile=None):
        def model(name, text):
            self.asked.append(text)
            if meanwhile:
                meanwhile()
            if fail:
                raise RuntimeError("provider down")
            return S.Update(edits=list(edits)), {}

        return scene.update(self.user, now=self.now, model=model, sense=self.sense)

    def lines(self, ended=False):
        with self.factory() as db:
            return list(db.scalars(select(SceneLine).where(SceneLine.ended_at.is_not(None) if ended else
                                                           SceneLine.ended_at.is_(None)).order_by(SceneLine.number)))

    def told(self, text="Ada is at a pottery class", **more):
        """One line told, by a message and her answer."""
        self.say("I'm at the pottery class")
        self.say("Have fun.", role="assistant")
        self.later(10)
        ref = f"m{1 + len(self._before())}"
        assert self.update(_edit("add", [ref], part="people", how="told", text=text, **more))
        return self.lines()[-1]

    def _before(self):
        with self.factory() as db:
            read = db.get(Scene, self.user)
            seen = (read.read or {}).get(str(self.conversation), 0) if read else 0
        return range(min(seen, scene.BEFORE_READ))


@pytest.fixture
def world(db_env, monkeypatch, tmp_path):
    return World(db_env, monkeypatch, tmp_path)


def test_a_talk_is_read_once_after_her_reply_with_what_it_rests_on(world):
    assert not world.update()  # nothing said, the phone only just seen
    message = world.say("I'm at the pottery class")
    world.later(5)
    assert not world.update()  # her reply is still coming
    world.say("Have fun.", role="assistant")
    assert not world.update()
    world.later(5)
    assert world.update(_edit("add", ["m1"], part="people", how="told", text="Ada is at a pottery class"))
    [line] = world.lines()
    assert (line.text, line.how, line.number) == ("Ada is at a pottery class", "told", 1)
    assert line.changes[0]["sources"] == [{"message": str(message)}] and line.changes[0]["why"] == "because"
    assert "m1 12:00 Ada: I'm at the pottery class" in world.asked[0]
    world.later(60)
    assert not world.update() and len(world.asked) == 1  # nothing new: no call
    # Next time what was read comes as before, not as new.
    world.say("Still here")
    world.later(13)
    assert world.update()
    before, new = world.asked[1].split("\nNEW\n")
    assert "I'm at the pottery class" in before and "s1 Ada is at a pottery class" in before
    assert new.startswith("- m3 ") and "Still here" in new


def test_a_message_she_never_answers_and_a_talk_without_a_pause_are_read_too(world):
    world.say("table for one please")
    world.later(scene.REPLY_WAITS)
    assert world.update()
    for n in range(12):
        world.say(f"line {n}", role="user" if n % 2 else "assistant")
        world.later(3)
        if world.update():
            break
    assert n * 3 + 3 == scene.TALK_WAITS_MOST


def test_a_change_on_the_phone_counts_once_it_stood(world):
    world.told()
    world.phone["motion"] = "walking"
    assert not world.update()
    world.later(10)
    world.phone["motion"] = "still"  # it was nothing
    assert not world.update()
    world.phone["motion"] = "cycling"
    assert not world.update()
    world.later(scene.PHONE_SETTLES)
    assert world.update(_edit("end", ["p1"], id="s1"))
    assert "p1 12:00 the phone: now cycling" in world.asked[-1]
    assert world.lines()[0].doubt is None  # how they move says nothing against their words
    world.phone["place"] = "home"
    world.update()
    world.later(scene.PHONE_SETTLES)
    assert world.update(_edit("end", ["p1"], id="s1"))
    [line] = world.lines()  # what they said stands, in doubt
    assert line.doubt == "because" and line.changes[-1]["op"] == "doubt"
    world.later(120)
    assert not world.update()


def test_her_own_part_is_kept_by_code_and_a_game_starting_is_news(world):
    world.told()
    world.her, world.doing = ("You're playing Minecraft.",), {"game": "Minecraft"}
    assert not world.update()
    with world.factory() as db:
        assert db.get(Scene, world.user).her == ["You're playing Minecraft."]
    world.later(scene.PHONE_SETTLES)
    assert world.update() and "Jophiel started playing Minecraft" in world.asked[-1]
    with world.factory() as db:
        assert scene.read(db, world.user, world.now).startswith("You:\n- You're playing Minecraft.")


def test_a_failed_call_loses_nothing_and_waits_longer_each_time(world):
    world.say("I'm at the pottery class")
    world.later(20)
    assert not world.update(fail=True)
    world.later(10)
    assert not world.update() and len(world.asked) == 1
    world.later(scene.RETRY_BASE)
    assert not world.update(fail=True) and len(world.asked) == 2
    world.later(scene.RETRY_BASE + 5)
    assert not world.update()
    world.later(scene.RETRY_BASE)
    assert world.update(_edit("add", ["m1"], part="people", how="told", text="At the class"))
    assert len(world.lines()) == 1


def test_what_ran_out_ends_with_its_why_and_a_time_that_came_is_news(world):
    world.told(until="2026-12-24T12:30")
    world.later(20 * 60)
    world.say("mm")
    world.later(13)
    assert world.update(_edit("add", ["m3"], part="around", how="guessed", text="A studio"))
    world.later(15 * 60)
    assert world.update()  # half past twelve
    assert "the time came of: Ada is at a pottery class" in world.asked[-1]
    world.later(2 * 3600)
    assert not world.update()  # a guess that faded is no news
    assert not world.lines()
    assert [(row.text, row.changes[-1]["op"]) for row in world.lines(ended=True)] == [
        ("Ada is at a pottery class", "time came"), ("A studio", "faded")]


def test_other_peoples_words_and_what_was_let_go_stay_out(world):
    turn = uuid.uuid4()
    world.say("Rina wrote: I'm at the airport", role="assistant", turn_id=turn)
    with world.factory() as db:
        owner = people.owner_entity(db, world.user)
        db.add(MindEvaluation(user_id=world.user, conversation_id=world.conversation, turn_id=turn, reason="thought",
                              outcome="said", delivery="delivered", phone_conversation_id="c1", started_at=world.now,
                              finished_at=world.now))
        db.add(MemoryLetGoRequest(user_id=world.user, asked_by=owner.id, words="forget the argument",
                                  about="the argument with their brother", source={"app": "x"}, matched=[],
                                  created_at=world.now))
        db.commit()
    world.later(5)
    assert world.update() and not world.asked  # nothing of theirs: no call, and it isn't looked at again
    assert not world.update()
    world.say("Lunch now")
    world.later(13)
    assert world.update()
    assert "airport" not in world.asked[0] and "the argument with their brother" in world.asked[0]


def test_letting_go_takes_the_line_and_drops_an_update_under_way(world):
    message = str(world.say("The argument was awful"))
    line = world.told("Ada is upset about the argument")

    def let_go():
        with world.factory() as db:
            owner = people.owner_entity(db, world.user)
            row, let = memory_let_go.request(
                db, world.user, asked_by=owner.id, words="forget it", about="the argument", source={"app": message},
                judge=lambda who, about, words, shown, chat: memory_let_go.Covered(
                    covers=[m["id"] for m in shown if "what's going on" in m["text"]]))
            # Nothing kept in memory covers it yet: the look back still has to honour it.
            assert row.status == "pending" and let == []
            db.commit()

    world.say("Anyway")
    world.later(13)
    assert world.update(_edit("change", ["m1"], id="s1", how="told", text="Still upset"), meanwhile=let_go)
    assert not world.lines() and not world.lines(ended=True) and line.number == 1
    world.later(1)
    assert world.update()  # made again, over the picture without it
    assert "Ada is upset" not in world.asked[-1] and "Anyway" in world.asked[-1].split("\nNEW\n")[1]


def test_forgetting_someone_takes_the_lines_that_name_them_and_a_reset_clears_the_picture(world):
    world.told("Ada is having lunch with Rina")
    world.told("Ada is in Marina bay")
    with world.factory() as db:
        rina = MemoryEntity(user_id=world.user, kind="person", name="Rina")
        db.add(rina)
        db.commit()
        assert people.forget(db, world.user, rina.id)
        db.commit()
    assert [line.text for line in world.lines()] == ["Ada is in Marina bay"]
    with world.factory() as db:
        memory_reset.reset(db, user_ids=[world.user], scopes=["working"])
        assert db.get(Scene, world.user) is None and scene.view(db, world.user) is None


def test_the_system_page_sees_each_line_with_why_it_changed(world):
    world.told()
    world.say("We moved to the glaze room")
    world.later(13)
    assert world.update(_edit("change", ["m3"], id="s1", how="told", text="Ada is glazing"))
    with world.factory() as db:
        view = scene.view(db, world.user)
    [line] = view["lines"]
    assert line["text"] == "Ada is glazing" and view["her"] == ["No call is on."] and view["ended"] == []
    assert [(c["op"], c["was"]) for c in line["changes"]] == [("change", "Ada is at a pottery class"), ("add", None)]


def test_her_part_says_what_of_hers_is_running_from_records(world, monkeypatch):
    with world.factory() as db:
        lines, doing = scene.her_part(db, world.user, None, NOON, ZONE, "Ada")
        assert doing == {} and "You have no body" in lines[0] and "Nothing else of yours is running" in lines[1]
        monkeypatch.setattr(phone_control, "last_step", lambda user_id, now=None: (now - 5, "Spotify"))
        lines, doing = scene.her_part(db, world.user, None, NOON, ZONE, "Ada")
        assert doing == {"hands": "Spotify"} and lines[1] == "Your hands are on their phone, in Spotify."
        monkeypatch.setattr(phone_control, "last_step", lambda user_id, now=None: (now - 300, "Spotify"))
        lines, doing = scene.her_part(db, world.user, None, NOON, ZONE, "Ada")
        assert doing == {} and "last on their phone at 11:55, in Spotify" in lines[1]


def test_where_her_hands_are_is_read_live_with_its_plans_goal_and_never_kept(world, monkeypatch):
    from app.ai import place_memory as P
    from app.ai import strategy as plans
    from app.services import place_memory, strategy

    world.told()
    seen = P.Picture(place="Hay Day", doing="harvesting wheat", where="by the barn", now_at=world.now.timestamp(),
                     sitting=(P.Entry(id="s1", text="2 crates of eggs still to load"),))
    plan = plans.LivePlan(id="p", place="hay day", goal="fill the truck order", at=0, sees="", steps=[])
    monkeypatch.setattr(place_memory, "latest", lambda user_id, **k: seen)
    monkeypatch.setattr(strategy, "current", lambda user_id: plan)
    world.say("Nice one")
    world.later(13)
    assert world.update()
    with world.factory() as db:
        text = scene.read(db, world.user, world.now)
        assert "Doing: harvesting wheat. It's for: fill the truck order." in text and "2 crates of eggs" in text
        assert text.index("harvesting") < text.index("Ada's moment, not yours:") < text.index("pottery")
        assert "harvesting" not in str(db.get(Scene, world.user).her) and "harvesting" not in world.asked[-1]
        plan.place = "Clash of Clans"  # a plan for somewhere else says nothing of this
        assert "truck order" not in scene.read(db, world.user, world.now)
        monkeypatch.setattr(place_memory, "latest", lambda user_id, **k: None)  # she left, or her screens were wiped
        assert "Hay Day" not in scene.read(db, world.user, world.now)


def test_what_shes_thinking_over_is_hers_until_it_ends(world):
    world.told()
    with world.factory() as db:
        work = CoordinatorWork(request_id=uuid.uuid4(), user_id=world.user, conversation_id=world.conversation,
                               kind="mind", status="running", input={"think_about": "which glaze suits the bowl"},
                               deadline_at=world.now + timedelta(minutes=5), idempotency_key="k")
        db.add(work)
        db.flush()
        assert "thinking something over in the background: which glaze" in scene.read(db, world.user, world.now)
        work.status = "completed"
        db.flush()
        assert "which glaze" not in scene.read(db, world.user, world.now)


def test_the_place_she_used_last_is_where_she_is(monkeypatch):
    from app.services import place_memory

    used = {"Spotify": 100.0, "Hay Day": 160.0}

    class Places:
        def smembers(self, key):
            return {name.encode() for name in used}

    monkeypatch.setattr(place_memory, "_client", Places)
    monkeypatch.setattr(place_memory, "_epoch", lambda user_id: 1)
    monkeypatch.setattr(place_memory, "_now_part", lambda client, user, surface, place, epoch: {"used": used[place]})
    monkeypatch.setattr(place_memory, "_picture", lambda db, client, user, surface, place, epoch: place)
    assert place_memory.latest("u", within=60, now=200) == "Hay Day"
    assert place_memory.latest("u", within=60, now=220) is None
    used.clear()
    assert place_memory.latest("u", within=60, now=200) is None


def test_the_phones_changes_are_worded_as_her_mind_words_them():
    from app.services import phone_state

    at = NOON.timestamp()
    state = phone_state.PhoneState(values={"motion": phone_state.Value("cycling", at - 90, at),
                                           "media": phone_state.Value({"app": "Spotify", "state": "playing"}, at - 30, at)})
    now = scene._phone_now(state)
    assert now["media"] == ["Spotify", "playing"]  # as the row gives it back
    before = {**now, "motion": "walking"}
    assert scene._phone_changes(state, NOON)(before) == [(NOON - timedelta(seconds=90), "motion", "Started cycling")]
    assert scene._phone_changes(state, NOON)(now) == []


