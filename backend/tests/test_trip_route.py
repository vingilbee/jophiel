"""The turns of a guided trip as facts (services/trip_route.py): Google's route beside Maps' own words. Real
PostgreSQL and Redis; the phone's position and Google are faked. Every street and place is made up."""
from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest

from app.ai import bearing
from app.ai.tools import phone as phone_tools
from app.core.config import get_settings
from app.schemas.phone import GuidanceOut
from app.services import google_maps, guidance, phone_actions, trip_route
from app.workers import guidance as worker
from db_support import database, db_env  # noqa: F401
from test_guidance import begin, rows, the_trip, trip  # noqa: F401

HERE = (10.0, 20.0)


def step(words, turn, metres, line="_p~iF~ps|U_ulLnnqC"):
    return {"distanceMeters": metres, "polyline": {"encodedPolyline": line},
            "navigationInstruction": {"instructions": words, "maneuver": turn}}


ROUTE = [step("Head north on Pine Rd toward Elm St", "DEPART", 60), step("Turn left onto Elm St", "TURN_LEFT", 120),
         step("Turn right onto Oak Ave", "TURN_RIGHT", 90),
         step("Turn left onto Birch Ln\nDestination will be on the right", "TURN_LEFT", 40)]


def shows(name, metres="80 m"):
    return {"next_step": name, "distance_text": metres, "eta_text": "9 min"}


@pytest.fixture
def maps(trip, monkeypatch):  # noqa: F811
    settings = get_settings().model_copy(update={"google_maps_api_key": "test-key"})
    monkeypatch.setattr(google_maps, "get_settings", lambda: settings)
    monkeypatch.setattr(phone_tools, "get_settings", lambda: settings)
    env = SimpleNamespace(steps=ROUTE, asked=[], positions=[], point=HERE, slow=None, lines=[], opened="done",
                          fixes=[])  # (point, accuracy in metres) to answer with first

    def act(user, conversation, action, args, **kw):
        if action == "navigate_to":
            return phone_actions.Outcome(env.opened, uuid.uuid4(), "Opened Maps")
        env.positions.append(kw.get("quiet"))
        if env.slow is not None:
            env.slow.wait(10)
        point, accuracy = env.fixes.pop(0) if env.fixes else (env.point, 5.0)
        if point is not env.point:
            return phone_actions.Outcome("done", uuid.uuid4(), "Phone returned a location", point, accuracy_m=accuracy)
        why = "Phone returned a location" if env.point else "Couldn't get your location (location is off)"
        return phone_actions.Outcome("done" if env.point else "failed", uuid.uuid4(), why, env.point,
                                     heading=bearing.Heading(0.0, "compass"))

    def post(url, *, json, headers, timeout):
        if url == google_maps.ROUTES_URL:
            env.asked.append(json)
            return httpx.Response(200, json={"routes": [{"distanceMeters": 310, "duration": "260s",
                                                         "legs": [{"steps": env.steps}]}]})
        return httpx.Response(200, json={"places": [{"id": "cafe", "displayName": {"text": "Cafe Lumen"},
                                                     "location": {"latitude": 10.01, "longitude": 20.01}}]})

    monkeypatch.setattr(phone_actions, "act", act)
    monkeypatch.setattr(phone_actions, "record_line", lambda *a: env.lines.append(a[2:]))
    monkeypatch.setattr(google_maps.httpx, "post", post)
    monkeypatch.setattr(phone_tools, "NAVIGATION_WAIT_SECONDS", 0.0)
    env.go = lambda **kw: asyncio.run({t.name: t for t in phone_tools.build_phone_tools(
        trip.user, trip.conversation)}["phone_action"].ainvoke(
            {"action": "navigate_to", "destination": "Cafe Lumen", "mode": "walk", **kw}))
    yield env
    if env.slow is not None:
        env.slow.set()


def now_lines(trip):  # noqa: F811
    with trip.db() as db:
        return "\n".join(guidance.describe(db, trip.user, guidance._now())[0])


def guided(trip, maps, first="Elm St"):  # noqa: F811
    maps.go()
    trip.report(shows(first), says_lines=True)
    trip.use()["guide_trip"](turn="on")
    trip.run()


# --- matching, by itself --------------------------------------------------------------------------------------------


def listed(*words):
    return [{"words": w, "main": w, "turn": None, "metres": 10} for w in words]


@pytest.mark.parametrize("text, after, found", [
    ("Elm St", -1, 1),  # also in the way out's "toward Elm St": Maps shows the step that comes next
    ("Turn left onto Elm St", -1, 1),
    ("OAK AVE.", 1, 2),
    ("Elm St", 1, None),  # behind them: not this step
    ("Maple Way", -1, None),
    ("Oak", -1, 2),
    ("Elm Street", -1, None),  # close isn't the same
    ("St", -1, None),
    ("", -1, None), (None, -1, None),
])
def test_maps_words_find_the_one_coming_step(text, after, found):
    steps = listed("Head north on Pine Rd toward Elm St", "Turn left onto Elm St", "Turn right onto Oak Ave")
    assert trip_route.match(steps, text, after) == found


def test_two_turns_that_fit_are_none():
    steps = listed("Head north", "Turn left onto Elm St", "Turn right to stay on Elm St")
    assert trip_route.match(steps, "Elm St") is None
    assert trip_route.match(steps, "Turn left onto Elm St") == 1
    assert trip_route.match(steps, "Elm St", 1) == 2  # the first is behind them


# --- where the route begins ---


def begins_at(asked):
    at = asked["origin"]["location"]["latLng"]
    return at["latitude"], at["longitude"]


def test_a_rough_position_isnt_where_a_route_begins(trip, maps, monkeypatch):  # noqa: F811
    monkeypatch.setattr(trip_route, "ROUGH_PAUSE_SECONDS", 0.0)
    maps.fixes = [((10.002, 20.0), 98.0)]
    guided(trip, maps)
    assert len(maps.positions) == 2 and [begins_at(a) for a in maps.asked] == [HERE]


def test_never_a_good_one_the_best_of_them_is_used(trip, maps, monkeypatch):  # noqa: F811
    monkeypatch.setattr(trip_route, "ROUGH_PAUSE_SECONDS", 0.01)
    monkeypatch.setattr(trip_route, "ROUGH_WAIT_SECONDS", 0.2)
    maps.fixes = [((10.002, 20.0), 98.0), ((10.001, 20.0), 70.0), *[((10.003, 20.0), 120.0)] * 500]
    guided(trip, maps)
    assert [begins_at(a) for a in maps.asked] == [(10.001, 20.0)]


# --- a trip she started ---------------------------------------------------------------------------------------------


def test_her_line_writing_reads_which_way_a_bare_street_name_turns(trip, maps):  # noqa: F811
    guided(trip, maps)
    [writing] = trip.seen
    now = writing.context.now
    assert "Cafe Lumen, walking" in now and "The step Maps is at is number 2 of these" in now
    assert "2. Turn left onto Elm St [TURN_LEFT], then 120 m" in now and "3. Turn right onto Oak Ave" in now
    assert "1. Head north" not in now
    # The same in her replies while it's on; the position was asked once, without a chat line per read.
    assert "Turn left onto Elm St [TURN_LEFT]" in now_lines(trip)
    assert maps.positions == [True] and [text for _, text in maps.lines] == ["Used your location to guide your trip"]
    assert maps.asked[0]["destination"] == {"placeId": "cafe"} and maps.asked[0]["travelMode"] == "WALK"


def test_the_next_steps_are_placed_without_asking_again(trip, maps):  # noqa: F811
    guided(trip, maps)
    trip.report({**shows("Elm St"), "distance_text": "20 m"})
    trip.report(shows("Oak Ave"))
    trip.run()
    assert "is number 3 of these" in trip.seen[-1].context.now
    trip.report(shows("Birch Ln"))
    trip.run()
    assert "4. Turn left onto Birch Ln Destination will be on the right" in trip.seen[-1].context.now
    trip.report(shows("Cafe Lumen"))
    trip.run()
    assert "Maps' step now is the destination itself" in trip.seen[-1].context.now
    assert len(maps.asked) == 1


def test_a_step_that_fits_nothing_is_read_again_and_said_to_differ(trip, maps):  # noqa: F811
    guided(trip, maps)
    trip.report(shows("Maple Way"))
    trip.run()
    now = trip.seen[-1].context.now
    assert len(maps.asked) == 2 and "They differ from what Maps shows" in now and "is number" not in now
    trip.run()
    trip.report(shows("Maple Way", "30 m"))
    trip.run()
    assert len(maps.asked) == 2  # once for that step, never on every report
    maps.steps = [step("Head south", "DEPART", 30), step("Turn right onto Cedar Ct", "TURN_RIGHT", 70)]
    trip.report(shows("Cedar Ct"))
    trip.run()
    assert "2. Turn right onto Cedar Ct [TURN_RIGHT]" in trip.seen[-1].context.now and len(maps.asked) == 3


def test_a_slow_position_never_holds_up_her_lines(trip, maps, monkeypatch):  # noqa: F811
    monkeypatch.setattr(worker, "ROUTE_WAIT_SECONDS", 0.2)
    maps.slow = threading.Event()
    maps.go()
    trip.report(shows("Elm St"), says_lines=True)
    trip.use()["guide_trip"](turn="on")
    worker.run_once()
    for _ in range(100):
        if trip.seen:
            break
        time.sleep(0.05)
    assert "Google's directions for it haven't come yet" in trip.seen[0].context.now
    maps.slow.set()
    trip.run()
    assert "[TURN_LEFT]" in now_lines(trip)  # there for the next read


def test_a_position_that_cannot_be_had_is_said_and_not_asked_every_second(trip, maps):  # noqa: F811
    maps.point = None
    guided(trip, maps)
    trip.run()
    assert "couldn't be read" in now_lines(trip) and "location is off" in now_lines(trip)
    assert len(maps.positions) == 1 and maps.lines == []
    maps.point = HERE
    trip.report(shows("Oak Ave"))
    trip.run()
    assert "is number 3 of these" in now_lines(trip)


# --- where it goes, never guessed -------------------------------------------------------------------------------------


def test_a_trip_they_started_themselves_has_no_known_destination(trip, maps):  # noqa: F811
    begin(trip, shows("Elm St"))
    trip.run()
    assert "Where this trip goes isn't known here" in trip.seen[0].context.now
    assert maps.asked == [] and maps.positions == []


def test_a_later_trip_of_theirs_is_not_the_one_she_sent_maps_on(trip, maps):  # noqa: F811
    guided(trip, maps)
    trip.use(1)["guide_trip"](turn="off")
    start = trip.clock
    trip.report(None)
    trip_route.reported(trip.user, shows("Elm St"), start + 20, trip.client)  # a blink: still that trip
    assert trip_route._known(trip_route._get(trip.client, trip_route._to_key(trip.user)), start + 20)
    trip_route.reported(trip.user, None, start + 30, trip.client)
    trip_route.reported(trip.user, shows("Elm St"), start + 200, trip.client)
    assert trip_route._get(trip.client, trip_route._to_key(trip.user)) is None


def test_maps_staying_on_the_trip_it_had_is_not_taken_for_hers(trip, maps):  # noqa: F811
    begin(trip, shows("Elm St"))
    trip.run()
    maps.go(mode="transit")
    to = trip_route._get(trip.client, trip_route._to_key(trip.user))
    trip_route.reported(trip.user, shows("Oak Ave"), to["at"] + trip_route.TOOK_OVER_SECONDS + 5, trip.client)
    assert "it went on with the trip it had" in now_lines(trip) and maps.asked == []


def test_a_new_destination_is_read_at_once_and_a_failed_one_changes_nothing(trip, maps):  # noqa: F811
    guided(trip, maps)
    was = trip_route._get(trip.client, trip_route._to_key(trip.user))
    maps.opened = "failed"
    maps.go(destination="Harbour Museum")
    assert trip_route._get(trip.client, trip_route._to_key(trip.user)) == was
    maps.opened = "done"
    maps.steps = [step("Head west", "DEPART", 30), step("Turn right onto Elm St", "TURN_RIGHT", 70)]
    trip_route.going(trip.user, name="Harbour Museum", mode="walk", at=time.time(), over=True, place_id="museum")
    guidance.rerouting(trip.user, time.time())
    trip.report(shows("Elm St", "70 m"))
    trip.run()
    now = trip.seen[-1].context.now
    assert "Harbour Museum" in now and "2. Turn right onto Elm St" in now and "TURN_LEFT" not in now
    assert len(maps.asked) == 2


def test_sending_maps_to_the_same_place_again_keeps_it_known(trip, maps):  # noqa: F811
    guided(trip, maps)
    maps.go()
    assert "It goes to Cafe Lumen" in now_lines(trip)


def test_everything_goes_with_the_trip_and_nothing_of_it_is_logged(trip, maps):  # noqa: F811
    guided(trip, maps)
    keys = [trip_route._to_key(trip.user), trip_route._route_key(trip.user)]
    assert all(0 < trip.client.ttl(k) <= trip_route.TTL_SECONDS for k in keys)
    assert "10.0" not in json.dumps(json.loads(trip.client.get(keys[1])))  # where they stood isn't in it
    log = trip.log.read_text()
    assert '"op": "route"' in log and not any(w in log for w in ("Elm", "Oak", "Lumen", "TURN"))
    trip.use(1)["guide_trip"](turn="off")
    assert [trip.client.exists(k) for k in keys] == [1, 0]  # Maps goes on: she may be asked again
    trip.use()["guide_trip"](turn="on")
    with trip.db() as db:
        guidance.end(db, guidance.active(db, trip.user), "trip_over")
        db.commit()
    assert not any(trip.client.exists(k) for k in keys)
    assert rows(trip) and the_trip(trip).status == "ended"


# --- the line the phone follows (PLAN_GPS_GUIDANCE.md, step 1) ---------------------------------------------------------


def test_the_phone_gets_the_route_with_every_steps_own_line_and_is_told_when_it_comes(trip, maps):  # noqa: F811
    begin_told = len(trip.told)
    guided(trip, maps)
    route = guidance.for_phone(trip.user)["trip"]["route"]
    assert [s["turn"] for s in route["steps"]] == ["DEPART", "TURN_LEFT", "TURN_RIGHT", "TURN_LEFT"]
    assert route["steps"][1]["words"] == "Turn left onto Elm St" and route["steps"][1]["metres"] == 120
    assert route["steps"][0]["points"] == [[38.5, -120.2], [40.7, -120.95]]
    assert len(trip.told) > begin_told + 1  # its first step, and the route once it was read
    GuidanceOut.model_validate({"trip": guidance.for_phone(trip.user)["trip"]})
    trip.report(shows("Oak Ave"))
    trip.run()
    assert guidance.for_phone(trip.user)["trip"]["route"]["id"] == route["id"]
    trip.report(shows("Maple Way"))
    trip.run()
    assert guidance.for_phone(trip.user)["trip"]["route"]["id"] != route["id"]  # read again: another route
    assert "38.5" not in now_lines(trip) and not any("38.5" in json.dumps({k: v for k, v in json.loads(x).items() if k != "at"})
                                                     for x in trip.log.read_text().splitlines())


def test_no_line_for_a_drive_or_for_a_trip_of_unknown_destination(trip, maps):  # noqa: F811
    maps.go(mode="drive")
    trip.report(shows("Elm St"), says_lines=True)
    trip.use()["guide_trip"](turn="on")
    trip.run()
    assert "[TURN_LEFT]" in now_lines(trip) and guidance.for_phone(trip.user)["trip"]["route"] is None


def test_the_old_route_isnt_followed_to_a_new_destination(trip, maps):  # noqa: F811
    guided(trip, maps)
    trip_route.going(trip.user, name="Harbour Museum", mode="walk", at=time.time(), over=True, place_id="museum")
    assert guidance.for_phone(trip.user)["trip"]["route"] is None


def test_a_part_of_the_way_without_words_leaves_no_hole_in_the_line(maps):
    bare = {"distanceMeters": 20, "polyline": {"encodedPolyline": "_p~iF~ps|U"}}
    maps.steps = [bare, *ROUTE[:2], bare, ROUTE[2]]
    found = google_maps.route(google_maps.Waypoint(point=HERE), google_maps.Waypoint(address="x"), "walk", steps=True)
    assert [len(s.points) for s in found.steps] == [3, 3, 2]
    assert found.steps[0].points[0] == (38.5, -120.2) == found.steps[1].points[-1]


def test_a_route_keeps_every_step_with_googles_name_for_the_turn(maps):
    found = google_maps.route(google_maps.Waypoint(point=HERE), google_maps.Waypoint(address="x"), "walk", steps=True)
    assert len(found.steps) == 4 and found.first_steps == found.steps[:2]
    assert found.steps[3].main == "Turn left onto Birch Ln" and found.steps[3].maneuver == "TURN_LEFT"


# --- a line for the step in front of her --------------------------------------------------------------------------------


async def _wait_line(use, **more):
    return await use("say_at", text="Maps is rerouting", cutting_in="Hold on, it's rerouting", metres_before=15,
                     kind="turn", **more)


def test_a_line_for_the_step_in_front_is_not_said_at_a_later_one_in_those_words(trip):  # noqa: F811
    begin(trip, shows("Rerouting..."))
    trip.run()
    with trip.db() as db:
        seen = guidance.active(db, trip.user).step_seq
    trip.report(shows("Elm St"))
    trip.run()
    # Written for what she had in front of her, by its name, a moment too late.
    said = trip.use(seen)["say_at"](text="Hold on", cutting_in="Hold on", metres_before=15, kind="turn",
                                    step="Rerouting...")
    assert said.startswith("Not kept: their trip has moved on") and rows(trip, source="her") == []
    # One that's really still to come is kept as before.
    assert trip.use(seen)["say_at"](text="Right", cutting_in="Right", metres_before=15, kind="turn",
                                    step="Oak Ave").startswith("Kept")


def test_a_flickers_own_line_goes_with_it_and_one_written_ahead_stays(trip):  # noqa: F811
    async def ahead(use):
        await use("say_at", text="Right on Oak", cutting_in="Right on Oak", metres_before=20, kind="turn",
                  step="Oak Ave")
    trip.scripts += [ahead, _wait_line]
    begin(trip, shows("Elm St"))
    trip.run()
    trip.report(shows("Rerouting..."))
    trip.run()
    trip.report(shows("Elm St"))  # back within the flicker's time
    trip.run()
    status = {r.words: (r.status, r.step_seq) for r in rows(trip, source="her")}
    assert status["Maps is rerouting"][0] == "passed"
    assert status["Right on Oak"] == ("ready", None)
    trip.report(shows("Oak Ave"))
    trip.run()
    trip.report(shows("Rerouting..."))
    trip.run()
    assert not any("Maps is rerouting" == text for _, _, text in guidance_served(trip))


def guidance_served(trip):  # noqa: F811
    return [(r["source"], r["when"], r["text"]) for r in guidance.for_phone(trip.user)["trip"]["lines"]]
