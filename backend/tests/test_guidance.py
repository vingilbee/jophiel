"""Live guidance (services/guidance.py): she guides a Maps trip with lines written before they're due. Real PostgreSQL
and Redis (``TEST_DATABASE_URL``, ``TEST_REDIS_URL``); only her model's run and the voice are scripted, her tools, the
worker and the phone's side are the real code.

- Every new step wakes her once to write its lines, beside a reply under way; a changed distance wakes nothing.
- Maps' own words stand in until her line is ready; a turn is said once; only the phone makes a line "said".
- It ends when she stops it or the trip is gone, not when Maps' notification blinks."""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
import redis
from sqlalchemy import select

from app.ai.context import AgentRuntimeContext
from app.ai.prompts import build_prompt_parts
from app.ai.tools.guidance import build_guidance_tools
from app.core.config import get_settings
from app.db.models import GuidedTrip, GuidedTripLine, MindEvaluation
from app.services import chat as chat_service
from app.services import guidance, mind_turn, phone_actions, phone_state, presence
from app.workers import chat as chat_worker
from app.workers import guidance as worker
from db_support import create_conversation, create_user, database, db_env  # noqa: F401
from test_phone_actions import channel, headers  # noqa: F401

LEFT = {"next_step": "Turn left onto Elm St", "distance_text": "120 m", "eta_text": "9 min"}
RIGHT = {"next_step": "Turn right onto Oak Ave", "distance_text": "80 m", "eta_text": "7 min"}


@pytest.fixture
def trip(db_env, monkeypatch, tmp_path):
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("Set TEST_REDIS_URL to exercise real Redis")
    settings = get_settings()
    monkeypatch.setattr(settings, "mind_turn_log_path", str(tmp_path / "turns.jsonl"))
    monkeypatch.setattr(settings, "guidance_log_path", str(tmp_path / "guidance.jsonl"))
    client = redis.from_url(url)
    monkeypatch.setattr(presence, "_client", lambda: client)
    monkeypatch.setattr(chat_worker, "_redis", lambda: client)
    told, scripts, seen = [], [], []
    monkeypatch.setattr(guidance, "tell_phone", lambda user, trip_id, revision: told.append(revision))
    monkeypatch.setattr(guidance, "HOLD_SECONDS", 0)  # its own tests set it

    async def stream(*, messages, context, on_stage=None):
        """One line-writing evaluation: the next script writes, with her real tools."""
        seen.append(SimpleNamespace(messages=messages, context=context))
        tools = {t.name: t for t in build_guidance_tools(context.user_id, context.conversation_id, zone=context.zone,
                                                         step=context.mind.trip_step, route=context.mind.trip_route)}

        async def use(name, **args):
            result = await tools[name].ainvoke(args)
            context.mind.actions.append({"tool": name, "status": "success", "result": result})
            on_stage("loop_tool_end", tool=name, ok=True)
            return result

        if scripts:
            await scripts.pop(0)(use)
        yield {"type": "token", "content": "words nobody sees"}

    async def speech(words, report=None):
        if "BROKEN" in words:
            report.failed = True
            return
        yield b"\x01\x00" * 100 * len(words)

    monkeypatch.setattr(worker, "stream_chat", stream)
    monkeypatch.setattr(worker.tts_service, "synthesize", speech)
    with db_env.db() as db:
        user = create_user(db)
        conversation = create_conversation(db, user)
    env = SimpleNamespace(db=db_env.db, user=user.id, conversation=conversation.id, client=client, told=told,
                          scripts=scripts, seen=seen, log=tmp_path / "guidance.jsonl", clock=time.time())

    def report(navigation="same", **fields):
        env.clock = max(env.clock + 0.001, time.time())
        if navigation != "same":
            fields["navigation"] = navigation
        phone_state.report(env.user, fields, now=env.clock)

    def run(rounds=3):
        """The worker's passes, each with everything it started finished."""
        for _ in range(rounds):
            worker.run_once()
            settle_loop()

    env.report, env.run = report, run
    env.use = lambda step=None, route=None: {
        t.name: (lambda _t=t, **a: asyncio.run(_t.ainvoke(a)))
        for t in build_guidance_tools(env.user, env.conversation, step=step, route=route)}
    try:
        yield env
    finally:
        worker._writing.clear()
        worker._making.clear()
        for key in client.scan_iter(f"*{env.user}*"):
            client.delete(key)
        client.close()


def settle_loop(timeout=10.0):
    """Wait for what the worker started on the turn loop."""
    async def rest():
        mine = asyncio.current_task()
        while left := [t for t in asyncio.all_tasks() if t is not mine]:
            await asyncio.wait(left, timeout=1)
    asyncio.run_coroutine_threadsafe(rest(), chat_worker._turn_loop()).result(timeout)


def begin(trip, navigation=LEFT):
    trip.report(navigation, says_lines=True)
    return trip.use()["guide_trip"](turn="on")


def rows(trip, **where):
    with trip.db() as db:
        return list(db.scalars(select(GuidedTripLine).filter_by(**where).order_by(GuidedTripLine.created_at)))


def the_trip(trip):
    with trip.db() as db:
        return db.scalar(select(GuidedTrip).order_by(GuidedTrip.started_at.desc()).limit(1))


def served(trip):
    found = guidance.for_phone(trip.user)["trip"]
    return [(line["source"], line["when"], line["text"]) for line in found["lines"]] if found else None


async def _turn(use, text="Left here, onto Elm", cutting_in="Sorry, left here", metres=20, **more):
    return await use("say_at", text=text, cutting_in=cutting_in, metres_before=metres, kind="turn", **more)


# --- on, off, and what the phone can do -------------------------------------------------------------------------


def test_an_app_that_cannot_say_lines_is_said_so_and_nothing_is_on(trip):
    trip.report(LEFT)
    assert "Not started" in trip.use()["guide_trip"](turn="on")
    assert the_trip(trip) is None
    assert "Not done" in trip.use()["guide_trip"](turn="off")


def test_a_trip_they_opened_in_maps_themselves_is_guided_from_its_current_step(trip):
    said = begin(trip)
    assert "Turn left onto Elm St" in said and "120 m" in said
    assert served(trip) == [("maps", "now", "Turn left onto Elm St")]  # the backup is there before she has written
    assert "already" in trip.use()["guide_trip"](turn="on")
    with trip.db() as db:
        assert len(list(db.scalars(select(GuidedTrip)))) == 1


def test_turned_on_before_the_trip_shows_it_begins_with_the_first_step(trip):
    assert "no Maps trip yet" in begin(trip, None)
    trip.run()
    assert trip.seen == [] and served(trip) == []
    trip.report(LEFT)
    trip.run()
    assert len(trip.seen) == 1 and the_trip(trip).step_seq == 1


def test_off_says_nothing_more_and_tells_the_phone(trip):
    begin(trip)
    trip.run()
    before = len(trip.told)
    assert trip.use(1)["guide_trip"](turn="off").startswith("Off")
    assert served(trip) is None and len(trip.told) == before + 1
    assert the_trip(trip).end_reason == "stopped"
    assert {r.status for r in rows(trip)} == {"passed"}


# --- every step wakes her once ----------------------------------------------------------------------------------


def test_each_new_step_wakes_her_once_and_the_distance_never(trip):
    begin(trip)
    trip.run()
    trip.report({**LEFT, "distance_text": "60 m", "eta_text": "8 min"})
    trip.run()
    assert len(trip.seen) == 1 and the_trip(trip).distance_text == "60 m"
    trip.report(RIGHT)
    trip.run()
    assert len(trip.seen) == 2 and the_trip(trip).step_seq == 2
    # Not evaluations in her history: the trip's lines are the record.
    with trip.db() as db:
        assert list(db.scalars(select(MindEvaluation))) == []


def test_a_step_that_changes_as_she_turns_it_on_is_not_missed(trip):
    begin(trip)
    trip.report(RIGHT)  # before the worker ever looked
    trip.run()
    assert the_trip(trip).step_text == RIGHT["next_step"] and len(trip.seen) == 1
    assert RIGHT["next_step"] in trip.seen[0].context.now


def test_a_step_passing_stops_the_writing_for_it_and_keeps_what_she_kept(trip):
    began, stopped = [], []

    async def slow(use):
        began.append(await use("say_at", text="Next one's Oak, on the right", metres_before=60, kind="heads_up",
                               step=RIGHT["next_step"]))
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.append(True)
            raise

    trip.scripts += [slow, _turn]
    begin(trip)
    worker.run_once()
    for _ in range(100):
        if began:
            break
        time.sleep(0.05)
    trip.report(RIGHT)
    trip.run()
    assert stopped == [True] and len(trip.seen) == 2
    # The line she wrote ahead found its step, in Maps' own words.
    [ahead] = rows(trip, moment="soon")
    assert ahead.step_seq == 2 and ahead.status == "ready"


# --- the same words again, and Maps flipping between steps ------------------------------------------------------------


def test_the_same_words_counted_again_are_a_new_step_said_again(trip):
    begin(trip)
    trip.run()
    [first] = rows(trip, source="maps")
    guidance.settle(trip.user, first.id, status="played", version="plain", heard_chars=None, cut_in_on=None,
                    distance_m=14, at=None)
    trip.report({**LEFT, "distance_text": "90 m"})
    trip.run()
    assert the_trip(trip).step_seq == 1 and served(trip) == []  # the distance alone is never a new step here
    trip.report({**LEFT, "distance_text": "80 m", "step_repeat": 1})
    trip.run()
    assert the_trip(trip).step_seq == 2 and len(trip.seen) == 2
    assert served(trip) == [("maps", "now", LEFT["next_step"])]
    assert guidance.for_phone(trip.user)["trip"]["step_repeat"] == 1
    # The phone's reader started over: a lower count is the same step still, and what it now serves says so.
    told = len(trip.told)
    trip.report({**LEFT, "distance_text": "60 m"})
    trip.run()
    assert the_trip(trip).step_seq == 2 and len(trip.seen) == 2 and len(trip.told) == told + 1
    assert guidance.for_phone(trip.user)["trip"]["step_repeat"] == 0
    trip.report({**LEFT, "distance_text": "90 m", "step_repeat": 1})
    trip.run()
    assert the_trip(trip).step_seq == 3


def test_her_wake_on_the_trip_comes_for_the_same_words_again():
    from app.services import navigation_wakes as wakes

    first, second = wakes.snapshot(LEFT), wakes.snapshot({**LEFT, "step_repeat": 1})
    assert first == {"step": LEFT["next_step"]}  # as wakes kept before this have it
    assert not wakes.snapshot_equal(first, second) and wakes.snapshot_equal(second, first)
    assert "another one in the same words" in wakes.woke_line({"trip_changed": {"was": first, "now": second}})


def _at(trip, monkeypatch, started):
    """Move the clock to ``seconds`` after ``started``: what the phone reports, and what the worker reads."""
    def go(seconds, navigation="same"):
        trip.clock = started + seconds
        if navigation != "same":
            phone_state.report(trip.user, {"navigation": navigation}, now=trip.clock)
        monkeypatch.setattr(guidance, "_now", lambda: guidance.datetime.fromtimestamp(trip.clock,
                                                                                     guidance.timezone.utc))
        trip.run(1)
    return go


def test_only_a_step_maps_stayed_on_is_written_for(trip, monkeypatch):
    monkeypatch.setattr(guidance, "HOLD_SECONDS", 2)
    go = _at(trip, monkeypatch, time.time())
    trip.report(LEFT, says_lines=True)
    go(10)  # under way a while when she turns it on: no wait
    trip.use()["guide_trip"](turn="on")
    go(10.1)
    assert len(trip.seen) == 1
    for i, step in enumerate(("Head north", "Turn right", "Keep left", "Continue onto Oak Ave")):
        go(20 + i, {"next_step": step})
        assert served(trip) == [("maps", "now", step)]  # Maps' own words stand in at once
    assert len(trip.seen) == 1
    go(24.9)
    assert len(trip.seen) == 1
    go(25.1)
    assert len(trip.seen) == 2 and "Continue onto Oak Ave" in trip.seen[1].context.now
    go(40)
    assert len(trip.seen) == 2


def test_a_flicker_to_another_step_and_back_leaves_her_lines_as_they_were(trip, monkeypatch):
    monkeypatch.setattr(guidance, "HOLD_SECONDS", 2)

    async def both(use):
        await _turn(use)
        await _turn(use, text="Right on Oak", step=RIGHT["next_step"])
    trip.scripts.append(both)
    go = _at(trip, monkeypatch, time.time())
    trip.report(LEFT, says_lines=True)
    trip.use()["guide_trip"](turn="on")
    go(5)
    go(6)
    assert ("her", "now", "Left here, onto Elm") in served(trip)
    go(10, RIGHT)
    assert served(trip) == [("her", "now", "Right on Oak")]
    go(11, LEFT)
    assert the_trip(trip).step_seq == 1 and len(trip.seen) == 1
    assert sorted(served(trip)) == [("her", "now", "Left here, onto Elm"), ("her", "now", "Right on Oak")]
    # And when it really comes, it's a step of its own, with the line she had for it.
    go(30, RIGHT)
    assert the_trip(trip).step_seq == 3 and served(trip) == [("her", "now", "Right on Oak")]
    go(33)
    assert len(trip.seen) == 2
    # Long after, the same words again aren't a flicker.
    go(60, LEFT)
    assert the_trip(trip).step_seq == 4 and served(trip) == [("maps", "now", LEFT["next_step"])]


def test_a_flicker_long_enough_to_be_written_for_gives_the_step_its_writing_back(trip, monkeypatch):
    monkeypatch.setattr(guidance, "HOLD_SECONDS", 2)
    go = _at(trip, monkeypatch, time.time())
    trip.report(LEFT, says_lines=True)
    trip.use()["guide_trip"](turn="on")
    go(5)
    go(10, RIGHT)
    go(12.5)
    assert len(trip.seen) == 2
    go(13, LEFT)
    assert the_trip(trip).step_seq == 1 and served(trip) == [("maps", "now", LEFT["next_step"])]
    go(15.5)
    assert len(trip.seen) == 3 and LEFT["next_step"] in trip.seen[2].context.now
    go(20)
    assert len(trip.seen) == 3


# --- her lines and Maps' --------------------------------------------------------------------------------------------


def test_a_line_said_before_the_step_was_reported_belongs_to_that_step(trip):
    async def ahead(use):
        await _turn(use, text="Then right on Oak", step=RIGHT["next_step"])
    trip.scripts.append(ahead)
    begin(trip)
    trip.run()
    [line] = rows(trip, source="her")
    assert line.step_seq is None
    guidance.settle(trip.user, line.id, status="played", version="plain", heard_chars=None, cut_in_on=None,
                    distance_m=18, at=None)
    trip.report(RIGHT)
    trip.run()
    [line] = rows(trip, source="her")
    assert (line.step_seq, line.status) == (2, "played")
    # The turn is said: Maps' own words for it aren't served on top.
    assert not [r for r in guidance.for_phone(trip.user)["trip"]["lines"] if r["step"] == 2 and r["when"] == "now"]


def test_her_line_takes_the_place_of_maps_words_once_its_audio_is_there(trip):
    trip.scripts.append(_turn)
    begin(trip)
    worker.run_once()
    settle_loop()  # written, not made yet
    assert ("her", "now", "Left here, onto Elm") not in served(trip)
    trip.run()
    assert served(trip) == [("her", "now", "Left here, onto Elm")]
    [line] = rows(trip, source="her")
    assert set(line.audio) == {"plain", "cut_in"} and line.sample_rate
    pcm, rate = guidance.audio(trip.user, line.id, "cut_in")
    assert len(pcm) == 200 * len("Sorry, left here") and rate == line.sample_rate
    assert guidance.audio(uuid.uuid4(), line.id, "plain") is None  # someone else's


def test_without_audio_for_hers_maps_words_stay(trip):
    async def broken(use):
        await _turn(use, text="BROKEN")
    trip.scripts.append(broken)
    begin(trip)
    trip.run()
    assert served(trip) == [("maps", "now", LEFT["next_step"])]
    assert rows(trip, source="her")[0].status == "failed"


def test_one_line_of_each_kind_per_step_and_a_new_one_replaces_hers(trip):
    begin(trip)
    use = trip.use(1)["say_at"]
    first = use(text="Left at the bakery", metres_before=70, kind="heads_up")
    second = use(text="Left coming up", metres_before=50, kind="heads_up")
    assert "takes the place" not in first and "takes the place" in second
    trip.run()
    assert sorted(served(trip)) == [("her", "soon", "Left coming up"), ("maps", "now", LEFT["next_step"])]


def test_what_a_line_needs_is_said_back_to_her(trip):
    begin(trip)
    use = trip.use(1)["say_at"]
    assert "cutting_in" in use(text="Left here", metres_before=20, kind="turn")
    assert "Not kept" in use(text="  ", metres_before=20, kind="heads_up")
    assert "metres" in use(text="Left", metres_before=9000, kind="heads_up")
    trip.report(RIGHT)
    trip.run()
    assert "moved on" in use(text="Left", metres_before=20, kind="heads_up")  # worded for the step before
    assert rows(trip, source="her") == []


def test_a_turn_is_said_once_even_if_hers_comes_late(trip):
    begin(trip)
    trip.run()
    [maps] = rows(trip)
    assert guidance.settle(trip.user, maps.id, status="played", version="plain", heard_chars=None, cut_in_on=None,
                           distance_m=14, at=None)
    assert "already settled (Maps' own words" in trip.use(1)["say_at"](
        text="Left", cutting_in="left", metres_before=10, kind="turn")
    assert served(trip) == []


# --- what became of a line --------------------------------------------------------------------------------------------


def test_only_the_phone_makes_a_line_said_and_the_first_answer_stands(trip):
    trip.scripts.append(_turn)
    begin(trip)
    trip.run()
    [line] = rows(trip, source="her")
    trip.report(RIGHT)
    trip.run()
    assert rows(trip, id=line.id)[0].status == "passed"
    # The turn was made while it was being said: its outcome comes after the step passed.
    settle = lambda **k: guidance.settle(trip.user, line.id, **{  # noqa: E731
        "status": "cut", "version": "cut_in", "heard_chars": 6, "cut_in_on": "user", "distance_m": 12, "at": None, **k})
    assert settle() and settle(status="played")
    assert rows(trip, id=line.id)[0].status == "cut"
    assert not guidance.settle(uuid.uuid4(), line.id, status="played", version=None, heard_chars=None,
                               cut_in_on=None, distance_m=None, at=None)
    with trip.db() as db:
        text = "\n".join(guidance.describe(db, trip.user, guidance._now())[0])
    assert "cutting in on them" in text and "Sorry," in text and "Now at step 2" in text


def test_the_log_holds_numbers_never_streets_or_her_words(trip):
    trip.scripts.append(_turn)
    begin(trip)
    trip.run()
    [line] = rows(trip, source="her")
    guidance.settle(trip.user, line.id, status="played", version="plain", heard_chars=None, cut_in_on=None,
                    distance_m=18.5, at=None)
    text = trip.log.read_text()
    assert "Elm" not in text and "Left" not in text
    entries = [json.loads(x) for x in text.splitlines()]
    assert [e["op"] for e in entries if e["op"] in ("step", "written", "outcome")] == ["step", "written", "outcome"]
    [written] = [e for e in entries if e["op"] == "written"]
    assert written["kept"] == 1 and written["first_line_after_step_ms"] is not None
    assert entries[-1]["planned_m"] == 20 and entries[-1]["at_m"] == 18.5 and entries[-1]["during_reply"] is False


# --- the end, and a new destination ------------------------------------------------------------------------------------


def test_a_blink_of_maps_notification_ends_nothing_but_a_minute_without_a_trip_does(trip, monkeypatch):
    begin(trip)
    trip.run()
    trip.report(None)
    trip.run()
    trip.report(LEFT)
    trip.run()
    assert the_trip(trip).status == "on" and the_trip(trip).step_seq == 1 and len(trip.seen) == 1
    trip.report(None)
    trip.run()
    later = guidance._now() + timedelta(seconds=guidance.GONE_SECONDS + 1)
    monkeypatch.setattr(guidance, "_now", lambda: later)
    trip.run()
    assert the_trip(trip).end_reason == "trip_over" and served(trip) is None


def test_none_ever_starting_and_a_lost_phone_end_it(trip, monkeypatch):
    begin(trip, None)
    real = guidance._now
    monkeypatch.setattr(guidance, "_now", lambda: real() + timedelta(seconds=guidance.WAITING_SECONDS + 1))
    trip.run()
    assert the_trip(trip).end_reason == "no_trip"
    monkeypatch.setattr(guidance, "_now", real)
    begin(trip)
    monkeypatch.setattr(guidance, "_now", lambda: real() + timedelta(seconds=guidance.LOST_SECONDS + 5))
    trip.run()
    assert the_trip(trip).end_reason == "phone_lost"


def test_a_new_destination_drops_the_old_lines_even_when_its_first_step_reads_the_same(trip):
    async def ahead(use):
        await _turn(use)
        await _turn(use, text="Right on Oak", step=RIGHT["next_step"])
    trip.scripts.append(ahead)
    begin(trip)
    trip.run()
    guidance.rerouting(trip.user, time.time())
    trip.report({**LEFT, "eta_text": "22 min"})
    trip.run()
    assert the_trip(trip).step_seq == 2 and len(trip.seen) == 2
    assert {r.status for r in rows(trip, source="her")} == {"passed"}
    assert served(trip) == [("maps", "now", LEFT["next_step"])]


# --- in the chat and in her history --------------------------------------------------------------------------------------


def _message(trip, content, role="user", **kw):
    with trip.db() as db:
        conversation = db.get(chat_service.Conversation, trip.conversation)
        return chat_service.add_message(db, conversation=conversation, role=role, content=content, **kw)


def _settle(trip, line, status="played", **kw):
    guidance.settle(trip.user, line.id, **{"status": status, "version": "plain" if status != "notified" else None,
                                           "heard_chars": None, "cut_in_on": None, "distance_m": None, "at": None, **kw})


def _guided_trip(trip):
    """Three steps: hers cut off, Maps' own read, hers shown as a notification; a fourth line nobody got."""
    async def two(use):
        await _turn(use)
        await use("say_at", text="Left in a bit", metres_before=80, kind="heads_up")
    trip.scripts.append(two)
    begin(trip)
    trip.run()
    lines = {r.moment: r for r in rows(trip, source="her")}
    _settle(trip, lines["now"], "cut", version="cut_in", heard_chars=6, cut_in_on="user")
    _settle(trip, lines["soon"], "dropped")
    trip.report(RIGHT)
    trip.run()
    _settle(trip, rows(trip, step_seq=2, source="maps")[0])

    async def last(use):
        await _turn(use, text="And you're there")
    trip.scripts.append(last)
    trip.report({"next_step": "Arrive at the cafe"})
    trip.run()
    _settle(trip, rows(trip, step_seq=3, source="her")[0], "notified")


def test_a_trip_is_one_entry_in_the_chat_with_the_lines_that_reached_them(trip):
    from app.services import agent_say

    heard = trip.client.pubsub()
    heard.subscribe(agent_say.channel(trip.user))
    _guided_trip(trip)
    with trip.db() as db:
        [entry] = guidance.entries(db, trip.conversation)
    assert (entry.kind, entry.content, entry.trip.on, entry.trip.ended_at) == ("trip", "Guiding your trip", True, None)
    assert [(r.source, r.status, r.text, r.heard_chars) for r in entry.trip.lines] == [
        ("her", "cut", "Sorry, left here", 6), ("maps", "played", RIGHT["next_step"], None),
        ("her", "notified", "And you're there", None)]
    trip.use(3)["guide_trip"](turn="off")
    frames = [json.loads(m["data"]) for m in iter(lambda: heard.get_message(timeout=0.2), None)
              if m["type"] == "message"]
    heard.close()
    frames = [f for f in frames if f["kind"] == "trip"]
    # It began, three lines reached them (the dropped one tells nothing), it ended: always the same entry.
    assert [(len(f["trip"]["lines"]), f["trip"]["on"]) for f in frames] == [
        (0, True), (1, True), (2, True), (3, True), (3, False)]
    assert {f["message_id"] for f in frames} == {str(entry.id)}
    assert {f["created_at"] for f in frames} == {entry.created_at.isoformat()}
    assert frames[-1]["text"] == "Guided your trip" and frames[-1]["trip"]["ended_at"]


def test_her_history_has_the_trip_once_compactly_where_it_ended(trip):
    def history():
        with trip.db() as db:
            conversation = db.get(chat_service.Conversation, trip.conversation)
            return chat_service.get_history(db, conversation=conversation, records=True, zone=None)

    _message(trip, "guide me to the cafe")
    _message(trip, "sure", role="assistant")
    _guided_trip(trip)
    assert [t["role"] for t in history()] == ["user", "assistant"]  # still on: it's under Now
    trip.use(3)["guide_trip"](turn="off")
    _message(trip, "that was nice")
    turns = history()
    assert [t["role"] for t in turns] == ["user", "assistant", "record", "user"]
    text = turns[2]["content"]
    assert '"Sorry," (cut off there), "And you\'re there" (as a notification)' in text
    assert "Maps' own instruction stood in for yours 1 time" in text and "you stopped it" in text
    assert "Left in a bit" not in text and RIGHT["next_step"] not in text
    with trip.db() as db:
        assert guidance.describe(db, trip.user, guidance._now()) == ([], None, None)


# --- beside her replies ------------------------------------------------------------------------------------------------


def _replying(trip, content="where should we eat after?"):
    with trip.db() as db:
        conversation = db.get(chat_service.Conversation, trip.conversation)
        turn = uuid.uuid4()
        message = chat_service.add_message(db, conversation=conversation, role="user", content=content, turn_id=turn)
        chat_service.enqueue_job(db, user_id=trip.user, conversation=conversation, turn_id=turn,
                                 user_message_id=message.id, payload={"content": content, "voice": True})
    with trip.db() as db:
        job = chat_service.claim_next_job(db, lease_seconds=60)
    return job


def test_lines_are_written_while_a_reply_runs_and_each_side_sees_the_other(trip):
    begin(trip)
    job = _replying(trip)
    key = chat_worker.stream_key(job.turn_id)
    for piece in ("There's a ramen place ", "near Oak"):
        trip.client.xadd(key, {"event": json.dumps({"type": "token", "content": piece})})
    trip.scripts.append(_turn)
    trip.run()  # the reply's job is still processing
    trip.client.delete(key)
    [writing] = trip.seen
    standing, moment = build_prompt_parts(writing.context, [])
    assert "There's a ramen place near Oak" in moment and LEFT["next_step"] in moment
    assert any("where should we eat after?" in str(m["content"]) for m in writing.messages)
    # The reply, now or next, reads the trip and the line waiting on it.
    ev = mind_turn.Evaluation(user_id=trip.user, conversation_id=trip.conversation, request_id=uuid.uuid4(),
                              reason="user_message", trigger_message_id=job.user_message_id)
    now = ev.situation()
    assert "THE TRIP YOU'RE GUIDING" in now and "Left here, onto Elm" in now and ev.trip_step == 1
    [line] = rows(trip, source="her")
    guidance.settle(trip.user, line.id, status="played", version="cut_in", heard_chars=None, cut_in_on="her",
                    distance_m=20, at=None)
    assert json.loads(trip.log.read_text().splitlines()[-1])["during_reply"] is True


def test_a_wake_someone_elses_words_caused_never_reads_the_trip(trip):
    begin(trip)
    ev = mind_turn.Evaluation(user_id=trip.user, conversation_id=trip.conversation, request_id=uuid.uuid4(),
                              reason="thought", wake={"kind": "mind", "input": {"third_party": True}})
    with trip.db() as db:
        assert mind_turn._guiding(db, ev, guidance._now()) == []


def test_the_line_writing_evaluation_has_the_guidance_tools_alone(trip, monkeypatch):
    from app.ai import chat as ai_chat

    built = {}
    monkeypatch.setattr(ai_chat, "build_agent", lambda tools, **kw: built.update(tools=tools, **kw))
    context = AgentRuntimeContext(user_id=trip.user, user_name="Sam", conversation_id=trip.conversation,
                                  guidance="a new step",
                                  mind=SimpleNamespace(trip_step=3, trip_route=None, model=None))

    async def assemble():
        async with ai_chat._assemble(context):
            pass
    asyncio.run(assemble())
    assert [t.name for t in built["tools"]] == ["guide_trip", "say_at"]
    assert built["model"] == get_settings().mind_model


# --- the phone's side ---------------------------------------------------------------------------------------------------


def test_the_phone_is_told_on_its_socket_else_by_push(trip, monkeypatch):
    monkeypatch.undo()  # the real tell_phone; everything it reaches is set here
    from app.services import fcm, phone_devices
    sent, pushed = [], []
    monkeypatch.setattr(presence, "_client", lambda: SimpleNamespace(
        publish=lambda channel, data: sent.append((channel, json.loads(data))) or trip.listening))
    monkeypatch.setattr(phone_actions, "target_for", lambda user: ("session", "socket-1"))
    monkeypatch.setattr(guidance, "SessionLocal", trip.db)
    monkeypatch.setattr(phone_devices, "action_device", lambda db, user, session: SimpleNamespace(fcm_token="token"))
    monkeypatch.setattr(fcm, "send", lambda token, data, **kw: pushed.append(data))
    trip_id = uuid.uuid4()
    trip.listening = 1
    guidance.tell_phone(trip.user, trip_id, 4)
    assert sent == [("phone:action:socket:socket-1", {"type": "guidance", "trip_id": str(trip_id), "revision": 4})]
    assert pushed == []
    trip.listening = 0
    guidance.tell_phone(trip.user, trip_id, 5)
    assert pushed == [{"type": "guidance", "trip_id": str(trip_id), "revision": "5"}]  # a push carries text only


def test_the_phone_reads_its_lines_fetches_the_audio_and_answers(channel, monkeypatch):
    """Its whole side over HTTP: only a signed-in phone, only its own lines."""
    monkeypatch.setattr(guidance, "SessionLocal", channel.db)
    monkeypatch.setattr(guidance, "tell_phone", lambda *a: None)
    monkeypatch.setattr(guidance, "note", lambda entry: None)
    client, mine = channel.client, headers(channel.token)
    assert client.get("/api/phone/guidance", headers=mine).json() == {"trip": None}
    assert client.get("/api/phone/guidance", headers=headers(channel.web)).status_code == 403
    put = client.put("/api/phone/state", headers=mine, json={"says_lines": True, "navigation": LEFT})
    assert put.status_code == 200 and channel.bus.llen(guidance.QUEUE) == 1  # the worker is woken by the report
    guidance.start(channel.user, channel.conversation, None)
    guidance.say_at(channel.user, words="Left here", cutting_in="wait, left here", metres=20, moment="now",
                    step=None, seen=1)
    for line_id, wordings in guidance.claim_audio():
        guidance.keep_audio(line_id, {v: b"\x01\x00" * 240 for v in wordings}, 24000)
    trip = client.get("/api/phone/guidance", headers=mine).json()["trip"]
    [line] = trip["lines"]
    assert (line["source"], line["when"], line["distance_m"], line["step"]) == ("her", "now", 20, trip["step"])
    assert line["cut_in_text"] == "wait, left here" and line["audio"] == ["plain", "cut_in"]
    base = f"/api/phone/guidance/lines/{line['id']}"
    got = client.get(f"{base}/audio/plain", headers=mine)
    assert got.status_code == 200 and len(got.content) == 480 and got.headers["X-Sample-Rate"] == "24000"
    assert client.get(f"{base}/audio/loud", headers=mine).status_code == 422
    assert client.get(f"/api/phone/guidance/lines/{uuid.uuid4()}/audio/plain", headers=mine).status_code == 404
    post = lambda body: client.post(f"{base}/outcome", headers=mine, json=body).status_code  # noqa: E731
    assert post({"status": "ready"}) == 422 and post({"status": "played", "extra": 1}) == 422
    assert post({"status": "played", "version": "plain", "distance_m": 19.0}) == 204
    assert post({"status": "dropped"}) == 204  # said again: the first answer stands
    assert client.get("/api/phone/guidance", headers=mine).json()["trip"]["lines"] == []
    with channel.db() as db:
        assert db.get(GuidedTripLine, uuid.UUID(line["id"])).status == "played"
    # Its entry in the chat: the phone's, not the web's.
    chat = f"/api/chat/conversations/{channel.conversation}"
    [entry] = [m for m in client.get(chat, headers=mine).json()["messages"] if m["kind"] == "trip"]
    assert entry["id"] == trip["id"] and [r["text"] for r in entry["trip"]["lines"]] == ["Left here"]
    assert not [m for m in client.get(chat, headers=headers(channel.web)).json()["messages"] if m["kind"]]
    channel.bus.delete(guidance.QUEUE)
