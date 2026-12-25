"""A trip guided by Google's route and the phone's own GPS (PLAN_GPS_GUIDANCE.md, steps 2 to 4): her lines belong to
the route's steps and are written once, Maps' words are never said on it, and Maps' flicker starts nothing; she reads how
far the turn is and which way they go, by how they last walked and never by the compass; when the phone says they've
left the route, and only then, another one is read and written for. Real PostgreSQL and Redis; the phone's position, Google and her model's run are faked. Every street is made up."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta

import pytest

from app.ai import bearing
from app.ai.prompts import build_prompt_parts
from app.schemas.phone import GuidanceOut
from app.ai.tools import phone as phone_tools
from app.services import google_maps, guidance, phone_actions, trip_route
from app.workers import guidance as worker
from db_support import database, db_env  # noqa: F401
from test_guidance import rows, served, settle_loop, the_trip, trip  # noqa: F401
from test_phone_actions import channel, headers  # noqa: F401
from test_trip_route import maps, now_lines, shows, step  # noqa: F401


def line(number, kind="turn", text=None, metres=20, **more):
    said = text or f"{kind} {number}"
    return {"step": number, "text": said, "metres_before": metres, "kind": kind,
            **({"cutting_in": f"wait, {said}"} if kind == "turn" else {}), **more}


def writes(*lines, answers=None):
    async def script(use):
        for one in lines:
            said = await use("say_at", **one)
            if answers is not None:
                answers.append(said)
    return script


ALL = [line(n) for n in range(1, 6)]


def on_foot(trip, maps, *scripts, first="Elm St", rounds=4):  # noqa: F811
    """She sent Maps there on foot and guides it, on a phone that follows routes; the route is read and written for."""
    trip.scripts += scripts
    maps.go()
    trip.report(shows(first), says_lines=True, follows_routes=True)
    said = trip.use()["guide_trip"](turn="on")
    trip.run(rounds)
    return said


def phone(trip):  # noqa: F811
    return guidance.for_phone(trip.user)["trip"]


def on_route(trip):  # noqa: F811
    return [(r["route_step"], r["when"], r["text"]) for r in phone(trip)["lines"]]


def settle(trip, line_id, status="played"):  # noqa: F811
    assert guidance.settle(trip.user, line_id, status=status, version="plain", heard_chars=None, cut_in_on=None,
                           distance_m=18, at=None)


def place(trip, step, by="gps", where=None, left=None):  # noqa: F811
    guidance.placed(trip.user, route=the_trip(trip).route_id, step=step, by=by, where=where, left=left)


def where(**more):
    return {"to_turn_m": 40, "since_turn_m": 80, "on_route": True, "off_m": 3, "going": "with", "walked": "with",
            "still_s": None, "accuracy_m": 8, "age_s": 4, **more}


def place_line(trip):  # noqa: F811
    [line] = [x for x in now_lines(trip).splitlines() if x.startswith("- Where they are: ")]
    return line


# --- one writing for the whole way ----------------------------------------------------------------------------------


def test_the_lines_for_the_whole_way_are_written_once_when_the_route_arrives(trip, maps):  # noqa: F811
    said = on_foot(trip, maps, writes(*ALL, line(3, "heads_up", metres=60)))
    assert "being read" in said and "once for the whole way" in said
    [writing] = trip.seen
    _, moment = build_prompt_parts(writing.context, [])
    for words in ("1. Head north", "2. Turn left onto Elm St [TURN_LEFT], then 120 m", "4. Turn left onto Birch Ln",
                  "5. Cafe Lumen: where it ends", "follows the way by its own GPS"):
        assert words in moment
    assert sorted(on_route(trip)) == [(0, "now", "turn 1"), (1, "now", "turn 2"), (2, "now", "turn 3"),
                                      (2, "soon", "heads_up 3"), (3, "now", "turn 4"), (4, "now", "turn 5")]
    assert all(r["audio"] and r["step"] is None for r in phone(trip)["lines"])
    GuidanceOut.model_validate({"trip": phone(trip)})
    assert rows(trip, source="maps") == []
    # Everything Maps shows after it, a reroute's flicker too, starts nothing and tells the phone nothing.
    told, route = len(trip.told), phone(trip)["route"]["id"]
    for name in ("Rerouting...", "Oak Ave", "Rerouting...", "Maple Way", "Oak Ave", "Birch Ln"):
        trip.report(shows(name))
        trip.run(2)
    assert len(trip.seen) == 1 and len(maps.asked) == 1 and len(trip.told) == told
    assert phone(trip)["route"]["id"] == route and rows(trip, source="maps") == []
    assert len(on_route(trip)) == 6


def test_maps_words_wait_while_the_route_is_read_and_stand_in_when_there_is_none(trip, maps, monkeypatch):  # noqa: F811
    maps.point = None  # no position to read one from
    maps.go()
    trip.report(shows("Elm St"), says_lines=True, follows_routes=True)
    trip.use()["guide_trip"](turn="on")
    assert the_trip(trip).guided_by == "coming" and served(trip) == [] and rows(trip) == []
    assert guidance.claim_steps() == []
    assert "haven't come yet" in now_lines(trip)
    trip.run()
    assert the_trip(trip).guided_by == "maps" and served(trip) == [("maps", "now", "Elm St")]
    assert len(trip.seen) == 1 and trip.seen[0].context.mind.trip_route is None


def test_a_reading_that_never_ends_gives_maps_its_words_back(trip, maps, monkeypatch):  # noqa: F811
    monkeypatch.setattr(trip_route, "keep", lambda trip_id: None)
    maps.go()
    trip.report(shows("Elm St"), says_lines=True, follows_routes=True)
    trip.use()["guide_trip"](turn="on")
    trip.run()
    assert served(trip) == [] and trip.seen == []
    monkeypatch.setattr(trip_route, "COMING_SECONDS", 0)
    trip.run()
    assert served(trip) == [("maps", "now", "Elm St")] and len(trip.seen) == 1


@pytest.mark.parametrize("mode, follows", [("walk", None), ("walk", False), ("drive", True)])
def test_an_older_app_and_a_drive_go_by_maps_as_before(trip, maps, mode, follows):  # noqa: F811
    maps.go(mode=mode)
    trip.report(shows("Elm St"), says_lines=True, **({} if follows is None else {"follows_routes": follows}))
    trip.use()["guide_trip"](turn="on")
    trip.run()
    assert the_trip(trip).guided_by == "maps" and served(trip) == [("maps", "now", "Elm St")]
    trip.report(shows("Maple Way"))
    trip.run()
    assert len(maps.asked) == 2 and len(trip.seen) == 2


# --- her lines for its steps --------------------------------------------------------------------------------------------


def test_what_a_line_for_a_step_needs_is_said_back_to_her(trip, maps):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    route = the_trip(trip).route_id
    use = trip.use(1, route)["say_at"]
    assert "from 1 to 5" in use(**line(6)) and "from 1 to 5" in use(**line(0))
    assert "cutting_in" in use(**{**line(3), "cutting_in": None})
    assert "takes the place" in use(**line(3, text="right at the bakery"))
    trip.run()
    assert (2, "now", "right at the bakery") in on_route(trip) and (2, "now", "turn 3") not in on_route(trip)
    settle(trip, rows(trip, route_step=1)[0].id)
    assert "already settled" in use(**line(2))
    place(trip, 3)
    assert "behind them" in use(**line(3)) and use(**line(4, "heads_up")).startswith("Kept")
    assert "other directions by now" in trip.use(1, "another")["say_at"](**line(4))
    # The tool of a trip that goes by Maps' steps, held by an evaluation from before the route came.
    assert "goes by Google's directions now" in trip.use(1)["say_at"](
        text="Left", cutting_in="left", metres_before=10, kind="turn")


def test_her_replies_read_where_they_are_and_the_lines_around_there(trip, maps):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    now = now_lines(trip)
    assert "It hasn't said yet which step they're on" in now and 'Maps shows "Elm St"' in now
    assert "1. Head north" in now and "and 1 more after those, 1 of them with a line of yours waiting" in now
    settle(trip, rows(trip, route_step=1)[0].id)
    place(trip, 2)
    now = now_lines(trip)
    assert "past the turn of step 3, with step 4 next" in now and "1. Head north" not in now
    assert "5. Cafe Lumen: where it ends" in now and '"turn 4"' in now
    assert "Earlier on it" in now and '"turn 2" said at' in now and '"turn 1"' not in now
    with trip.db() as db:
        lines, seq, route = guidance.describe(db, trip.user, guidance._now())
    assert route == the_trip(trip).route_id and seq == 1


def test_a_run_that_fails_or_writes_nothing_is_started_again_a_few_times(trip, maps, monkeypatch):  # noqa: F811
    async def broken(use):
        raise RuntimeError("the model is down")
    real, ahead = guidance._now, [0]
    monkeypatch.setattr(guidance, "_now", lambda: real() + timedelta(seconds=ahead[0]))
    on_foot(trip, maps, broken)
    assert len(trip.seen) == 1 and the_trip(trip).route_write_at is not None
    ahead[0] = 5
    trip.scripts.append(writes())  # nothing at all: nothing else would say those turns
    trip.run()
    assert len(trip.seen) == 2
    ahead[0] = 20
    trip.scripts.append(writes(line(2)))
    trip.run()
    assert len(trip.seen) == 3 and on_route(trip) == [(1, "now", "turn 2")]
    ahead[0] = 600
    trip.run()
    assert len(trip.seen) == 3 and the_trip(trip).route_write_at is None
    assert rows(trip, source="maps") == []


def test_it_gives_up_writing_after_a_few(trip, maps, monkeypatch):  # noqa: F811
    real, ahead = guidance._now, [0]
    monkeypatch.setattr(guidance, "_now", lambda: real() + timedelta(seconds=ahead[0]))
    on_foot(trip, maps)
    for _ in range(guidance.ROUTE_TRIES + 2):
        ahead[0] += 100
        trip.run(2)
    assert len(trip.seen) == guidance.ROUTE_TRIES and the_trip(trip).route_write_at is None


def test_the_nearest_lines_are_made_first_and_a_failed_one_again(trip, maps, monkeypatch):  # noqa: F811
    order = []
    monkeypatch.setattr(worker, "make_audio", lambda line_id, wordings: _made(order, wordings))
    on_foot(trip, maps, writes(*reversed(ALL), line(2, "heads_up", text="BROKEN soon")), rounds=1)
    worker.run_once()  # the route is there: written for
    settle_loop()
    while len(order) < 6:
        before = len(order)
        worker.run_once()
        settle_loop()
        assert 0 < len(order) - before <= worker.AUDIO_AT_ONCE
    assert order[0] == "turn 1" and set(order[1:3]) == {"turn 2", "BROKEN soon"} and order[3:] == [
        "turn 3", "turn 4", "turn 5"]
    [failed] = rows(trip, moment="soon")
    guidance.keep_audio(failed.id, {"plain": b""}, 24000)
    assert rows(trip, moment="soon")[0].status == "failed" and guidance.claim_audio() == []
    later = guidance._now() + timedelta(seconds=guidance.AUDIO_RETRY_SECONDS + 1)
    monkeypatch.setattr(guidance, "_now", lambda: later)
    assert failed.id in [line_id for line_id, _ in guidance.claim_audio()]


async def _made(order, wordings):
    order.append(wordings["plain"])


# --- GPS too poor, and back ------------------------------------------------------------------------------------------------


def test_without_gps_the_same_lines_go_by_the_maps_step_they_fit(trip, maps):  # noqa: F811
    on_foot(trip, maps, writes(*[one for one in ALL if one["step"] != 4]))
    place(trip, 1)
    settle(trip, rows(trip, route_step=1)[0].id)
    told = len(trip.told)
    place(trip, 1, by="maps")
    trip.run()
    assert len(trip.told) > told and the_trip(trip).guided_by == "maps"
    assert "too poor to follow these" in now_lines(trip)
    # Maps still shows the turn that was said: not said again, by nobody.
    assert phone(trip)["lines"] == [] and len(trip.seen) == 1
    trip.report(shows("Oak Ave"))
    trip.run()
    [one] = phone(trip)["lines"]
    assert (one["text"], one["step"], one["step_text"], one["route_step"]) == (
        "turn 3", the_trip(trip).step_seq, "Oak Ave", None)
    assert len(trip.seen) == 1 and rows(trip, source="maps") == []  # hers is there: nothing to write or stand in
    # A step she has no line for is written for, as on any trip by Maps, with Maps' words until then.
    trip.report(shows("Birch Ln"))
    trip.run()
    assert len(trip.seen) == 2 and trip.seen[1].context.mind.trip_route is None
    assert served(trip) == [("maps", "now", "Birch Ln")]
    trip.report(shows("Rerouting..."))
    trip.run()
    assert len(maps.asked) == 1  # Maps' words don't take the route away, GPS or not
    # GPS again: the route's own, and nothing of Maps'.
    place(trip, 3)
    trip.run()
    assert the_trip(trip).guided_by == "route" and [r[0] for r in on_route(trip)] == [0, 2, 4]
    assert len(trip.seen) == 3  # the step Maps showed meanwhile, and no more


def test_the_destination_by_maps_words_has_her_line_for_it(trip, maps):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    place(trip, 3, by="maps")
    trip.report(shows("Cafe Lumen"))
    trip.run()
    assert [r["text"] for r in phone(trip)["lines"]] == ["turn 5"]


# --- where they are and which way they go ------------------------------------------------------------------------------


@pytest.mark.parametrize("seen, says, never", [
    ({}, ("4 s ago; good to about 8 m", "walking along the route the right way", "step 3 (Turn right onto Oak Ave "
          "[TURN_RIGHT]) was 40 m ahead of them", "the turn of step 2 was 80 m behind", "only 20 s to a minute later"),
     ("standing",)),
    ({"going": "against", "walked": "against"},
     ("the wrong way", "was 40 m behind them", "None of your lines is said while they walk back"), ("ahead of them",)),
    ({"going": "stopped", "still_s": 50}, ("standing still, for at least 50 s", "last walked along the route the right way",
                                          "is 40 m ahead"), ("isn't known",)),
    ({"going": "stopped", "walked": "against", "still_s": 50}, ("last walked back", "is 40 m behind them"), ("ahead",)),
    ({"going": "stopped", "walked": None, "still_s": 50}, ("isn't known until they've walked some 15 s",), ("last walked",)),
    ({"going": None, "walked": None}, ("couldn't tell whether they walk or stand", "isn't known until they've walked"),
     ("last walked",)),
    ({"on_route": False, "off_m": 62, "going": None, "walked": None},
     ("off the route, about 62 m from its line", "Which way they go there isn't known"), ("step 3", "ahead", "behind")),
])
def test_which_way_they_go_is_by_how_they_last_walked(trip, maps, seen, says, never):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    place(trip, 1, where=where(**seen))
    line = place_line(trip)
    assert all(words in line for words in says) and not any(words in line for words in never), line
    assert guidance.whereabouts(trip.user)[0].startswith("On the trip you're guiding: At ")


def test_the_last_step_leads_to_the_destination_and_the_age_runs_on(trip, maps, monkeypatch):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    place(trip, 3, where=where())
    now = time.time()
    monkeypatch.setattr(trip_route.time, "time", lambda: now + 20)
    assert "the destination (Cafe Lumen) was 40 m ahead" in place_line(trip) and "(24 s ago" in place_line(trip)


@pytest.mark.parametrize("seen", [{}, {"going": "against", "walked": "against"}, {"going": "stopped", "still_s": 50},
                                  {"on_route": False, "off_m": 62, "going": None, "walked": None}])
@pytest.mark.parametrize("by", ["gps", "maps"])
def test_an_old_place_says_nothing_of_where_they_are_now(trip, maps, monkeypatch, seen, by):  # noqa: F811
    """GPS too poor since, or the phone not heard from (``by`` still "gps"): no distance and no direction."""
    on_foot(trip, maps, writes(*ALL))
    place(trip, 1, where=where(**seen))
    if by == "maps":
        place(trip, 1, by="maps")
    with monkeypatch.context() as later:
        now = time.time()
        later.setattr(trip_route.time, "time", lambda: now + 60)
        line = place_line(trip)
    assert "their place on the route now isn't known" in line and "64 s ago" in line
    assert "step 3 (Turn right onto Oak Ave [TURN_RIGHT]); they may have passed it since" in line
    assert not any(words in line for words in (" m ", "ahead", "behind", "walking", "standing", "wrong way", "off the route"))
    # Heard from again: where they are is known again.
    place(trip, 1, where=where())
    assert "40 m ahead of them" in place_line(trip)


def test_poor_gps_leaves_the_last_good_place_said_to_be_old(trip, maps):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    place(trip, 1, where=where(going="against", walked="against"))
    place(trip, 1, by="maps")
    trip.run()
    line = place_line(trip)
    assert "its last good position, GPS is too poor since" in line and "None of your lines" not in line
    assert "too poor to follow these" in now_lines(trip)
    # A place on another route says nothing about this one.
    guidance.placed(trip.user, route="another", step=1, by="gps", where=where())
    assert guidance.whereabouts(trip.user) == [] and "Where they are:" not in now_lines(trip)


def test_the_compass_is_no_left_or_right_on_a_trip_she_guides(trip, maps, monkeypatch):  # noqa: F811
    """``maps`` answers every position with a compass heading of 0 (north)."""
    monkeypatch.setattr(phone_actions, "record_position_use", lambda *_: None)
    monkeypatch.setattr(google_maps, "address_at", lambda point: "Pine Rd")

    def ask(name, **args):
        tools = {t.name: t for t in phone_tools.build_phone_tools(trip.user, trip.conversation)}
        return asyncio.run(tools[name].ainvoke(args))

    assert guidance.whereabouts(trip.user) is None
    assert "Facing north (compass" in ask("where_am_i") and "o'clock" in ask("search_places", query="cafe", nearby=True)
    on_foot(trip, maps, writes(*ALL))
    assert "o'clock" not in now_lines(trip)
    said = ask("where_am_i")
    assert "Facing" not in said and "Which way they face isn't known" in said
    place(trip, 1, where=where())
    said = ask("where_am_i")
    assert said.startswith("Pine Rd\nOn the trip you're guiding: At ") and "40 m ahead of them" in said
    assert "o'clock" not in ask("search_places", query="cafe", nearby=True)
    said = ask("get_route", destination="Cafe Lumen", mode="walk")
    assert "o'clock" not in said and "Facing" not in said and "40 m ahead of them" in said


# --- another route ----------------------------------------------------------------------------------------------------------


def test_a_new_destination_has_lines_of_its_own_and_one_that_never_opened_changes_nothing(trip, maps):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    first, before = the_trip(trip).route_id, on_route(trip)
    maps.opened = "failed"
    maps.go(destination="Harbour Museum")
    trip.run()
    assert on_route(trip) == before and len(trip.seen) == 1
    maps.opened = "done"
    maps.steps = [step("Head west", "DEPART", 30), step("Turn right onto Cedar Ct", "TURN_RIGHT", 70)]
    trip_route.going(trip.user, name="Harbour Museum", mode="walk", at=time.time(), over=True, place_id="museum")
    guidance.rerouting(trip.user, time.time())
    trip.run()
    assert the_trip(trip).guided_by == "coming" and phone(trip)["lines"] == []  # nothing of the old way is said
    assert {r.status for r in rows(trip)} == {"ready"}
    trip.scripts.append(writes(line(2, text="right on Cedar")))
    trip.report(shows("Cedar Ct"))
    trip.run(4)
    assert the_trip(trip).route_id != first and on_route(trip) == [(1, "now", "right on Cedar")]
    assert {r.status for r in rows(trip, route_id=first)} == {"passed"} and len(trip.seen) == 2


def test_stopping_and_starting_again_reads_and_writes_anew(trip, maps):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    place(trip, 2)
    trip.use(1)["guide_trip"](turn="off")
    assert not trip.client.exists(trip_route._route_key(trip.user), trip_route._place_key(trip.user))
    trip.scripts.append(writes(line(1)))
    trip.use()["guide_trip"](turn="on")
    trip.run(4)
    assert on_route(trip) == [(0, "now", "turn 1")] and rows(trip, source="maps") == []


# --- off the route -----------------------------------------------------------------------------------------------------------


AGAIN = [step("Head south on Elm St", "DEPART", 50), step("Turn left onto Oak Ave", "TURN_LEFT", 90),
         step("Turn left onto Birch Ln", "TURN_LEFT", 40)]
OFF = {"on_route": False, "off_m": 48, "going": None, "walked": None}
BACK = {"going": "against", "walked": "against"}


@pytest.mark.parametrize("left, seen, says", [
    ("against", BACK, "had them turned round on it, walking back the way they'd come"),
    ("off", OFF, "had them off it, about 48 m from its line")])
def test_left_the_route_another_one_is_read_from_there_and_written_for(trip, maps, monkeypatch, left, seen, says):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    first = the_trip(trip).route_id
    settle(trip, rows(trip, route_step=1)[0].id)
    woken = []
    monkeypatch.setattr(guidance, "wake", lambda *a: woken.append(1))
    # Off it or walking back is a fact to read; only the phone's word that they've left it reads another one.
    place(trip, 1, where=where(**seen))
    trip.run()
    assert not woken and len(maps.asked) == 1 and "being read" not in place_line(trip)
    place(trip, 1, where=where(**seen), left=left)
    assert woken and "New directions from where they are are being read now" in place_line(trip)
    assert "New directions" in guidance.whereabouts(trip.user)[0]
    assert "None of your lines is said" in place_line(trip)
    woken.clear()
    place(trip, 1, where=where(**seen), left=left)
    assert not woken  # said again and again while it's so
    maps.steps = AGAIN
    monkeypatch.setattr(phone_actions, "act", lambda *a, **kw: phone_actions.Outcome(
        "done", None, "Phone returned a location", (11.0, 21.0), heading=bearing.Heading(0.0, "course")))
    trip.scripts.append(writes(line(1, text="turn round"), line(2, text="left on Oak"), line(4, text="there")))
    told = len(trip.told)
    trip.run(4)
    assert maps.asked[-1]["origin"]["location"]["latLng"] == {"latitude": 11.0, "longitude": 21.0}
    now = the_trip(trip)
    assert now.route_id != first and now.guided_by == "route" and len(trip.told) > told
    assert on_route(trip) == [(0, "now", "turn round"), (1, "now", "left on Oak"), (3, "now", "there")]
    assert phone(trip)["route"]["id"] == now.route_id and len(phone(trip)["route"]["steps"]) == 3
    assert {r.status for r in rows(trip, route_id=first)} == {"played", "passed"}
    # Why she was woken, as facts, and what was said on the way before.
    writing = trip.seen[-1].context
    assert len(trip.seen) == 2 and "They've left the way you were guiding them on" in writing.guidance
    assert says in writing.guidance and "No line of yours has told them" in writing.guidance
    for words in (says, "1. Head south on Elm St", "seen from the way they were walking then)", '"turn 2" said at'):
        assert words in writing.now
    # A word on the old one that comes late changes nothing, and nothing Maps shows does.
    guidance.placed(trip.user, route=first, step=1, by="gps", where=where(**seen), left=left)
    trip.report(shows("Rerouting..."))
    trip.run()
    assert len(maps.asked) == 2 and len(trip.seen) == 2 and the_trip(trip).route_id == now.route_id
    assert rows(trip, source="maps") == []


def test_the_first_writing_says_nothing_of_a_way_before(trip, maps):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    [writing] = trip.seen
    assert "left the way" not in writing.context.guidance and "left the way" not in writing.context.now


def test_another_route_that_cannot_be_read_leaves_the_one_there_is(trip, maps, monkeypatch):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    first, lines = the_trip(trip).route_id, on_route(trip)
    now, ahead = time.time, [0]
    monkeypatch.setattr(trip_route.time, "time", lambda: now() + ahead[0])

    def still_off():
        place(trip, 1, where=where(**OFF), left="off")
        trip.run()
        return len(maps.positions)

    maps.point = None
    assert still_off() == 2 and still_off() == 2  # not every second
    assert "couldn't be read at" in place_line(trip) and "location is off" in place_line(trip)
    assert "tried again while they're off this way" in place_line(trip)
    assert the_trip(trip).route_id == first and on_route(trip) == lines and the_trip(trip).guided_by == "route"
    ahead[0] = 6
    assert still_off() == 3
    ahead[0] = 12
    assert still_off() == 3
    ahead[0] = 17
    assert still_off() == 4
    # Back on it by themselves: it goes on, and nothing is read.
    ahead[0] = 60
    place(trip, 1, where=where())
    trip.run()
    assert len(maps.positions) == 4 and "New directions" not in place_line(trip) and on_route(trip) == lines
    # Off again, and now there's one.
    maps.point, maps.steps = (11.0, 21.0), AGAIN
    trip.scripts.append(writes(line(1, text="turn round")))
    place(trip, 1, where=where(**OFF), left="off")
    trip.run(4)
    assert the_trip(trip).route_id != first and on_route(trip) == [(0, "now", "turn round")]


def test_poor_gps_or_an_old_word_reads_no_other_route(trip, maps, monkeypatch):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    place(trip, 1, where=where(**OFF), left="off")
    place(trip, 1, by="maps", left="off")
    trip.run()
    assert len(maps.asked) == 1 and "being read" not in now_lines(trip)
    place(trip, 1, where=where(**OFF), left="off")
    now = time.time()
    with monkeypatch.context() as later:
        later.setattr(trip_route.time, "time", lambda: now + 60)
        assert not trip_route.wanted(trip.user)
    assert trip_route.wanted(trip.user)


def test_on_the_way_out_only_its_own_line_is_said_off_the_route(trip, maps):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    place(trip, 0, where=where(**OFF))
    assert "None of your lines but step 1's is said until they're back on it" in place_line(trip)
    place(trip, 0, where=where(**BACK))
    assert "None of your lines but step 1's is said while they walk back" in place_line(trip)


# --- what's kept, and the phone's side ----------------------------------------------------------------------------------------


def test_the_log_and_the_place_hold_no_street_and_no_position(trip, maps):  # noqa: F811
    on_foot(trip, maps, writes(*ALL))
    place(trip, 2, where=where())
    settle(trip, rows(trip, route_step=2)[0].id)
    text = trip.log.read_text()
    entries = [json.loads(x) for x in text.splitlines()]
    logged = json.dumps([{k: v for k, v in e.items() if k != "at"} for e in entries])  # a time can read like a position
    assert not any(word in logged for word in ("Elm", "Oak", "Lumen", "turn 3", "38.5"))
    [written] = [e for e in entries if e["op"] == "written"]
    assert written["route"] is True and written["kept"] == 5
    assert (entries[-1]["by"], entries[-1]["route_step"], entries[-1]["at_m"]) == ("route", 2, 18)
    assert set(json.loads(trip.client.get(trip_route._place_key(trip.user)))) == {"route", "step", "by", "at", "where"}


def test_the_phone_says_where_on_the_route_it_is(channel, monkeypatch):  # noqa: F811
    said = []
    monkeypatch.setattr(guidance, "placed", lambda user, **where: said.append((user, where)))
    put = lambda body, token=channel.token: channel.client.put(  # noqa: E731
        "/api/phone/guidance/place", headers=headers(token), json=body).status_code
    assert put({"route": "r1", "step": 2, "by": "gps"}) == 204
    assert said == [(channel.user, {"route": "r1", "step": 2, "by": "gps", "where": None, "left": None})]
    assert put({"route": "r1", "step": 2, "by": "gps", "left": "off"}) == 204 and said[-1][1]["left"] == "off"
    assert put({"route": "r1", "step": 2, "by": "gps", "left": "lost"}) == 422
    assert put({"route": "r1", "step": 2, "by": "gps", "where": where()}) == 204 and said[-1][1]["where"] == where()
    assert put({"route": "r1", "step": 2, "by": "gps", "where": where(lat=1.0)}) == 422
    assert put({"route": "r1", "step": 2, "by": "gps", "where": where(walked="stopped")}) == 422
    assert put({"route": "r1", "step": 2, "by": "gps", "lat": 1.0}) == 422 and put({"route": "r1", "step": -1, "by": "gps"}) == 422
    assert put({"route": "r1", "step": 2, "by": "gps"}, channel.web) == 403
    state = channel.client.put("/api/phone/state", headers=headers(channel.token), json={"follows_routes": True})
    assert state.status_code == 200
