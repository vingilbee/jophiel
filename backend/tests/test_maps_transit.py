"""Maps that tell the truth (PLAN_VOICE_OUTSIDE.md step 5): a transit route's rides, and navigate_to saying what
Maps reports after it. Routes responses are shaped like the Routes API v2 transit fields; the phone is faked."""
import asyncio
import time
import uuid

import httpx
import pytest

from app.ai.tools import phone as tools
from app.core.config import get_settings
from app.services import google_maps, phone_actions, phone_state

HERE = (-6.2, 106.8)


def _ride(line, vehicle, headsign, board, alight, stops, departs, arrives):
    return {"travelMode": "TRANSIT", "distanceMeters": 4000, "staticDuration": "900s", "transitDetails": {
        "stopDetails": {"departureStop": {"name": board}, "arrivalStop": {"name": alight}},
        "localizedValues": {"departureTime": {"time": {"text": departs}}, "arrivalTime": {"time": {"text": arrives}}},
        "headsign": headsign, "stopCount": stops,
        "transitLine": {"name": f"Line {line}", "nameShort": line, "vehicle": {"name": {"text": vehicle}}}}}


def _walk(metres, seconds):
    return {"travelMode": "WALK", "distanceMeters": metres, "staticDuration": f"{seconds}s"}


TRANSIT_ROUTE = {"routes": [{"distanceMeters": 9200, "duration": "2400s", "legs": [{"steps": [
    _walk(200, 150), _walk(100, 90),
    _ride("1", "Bus", "Blok M", "Bundaran HI", "Senayan", 5, "20:05", "20:20"),
    _walk(400, 300),
    _ride("MRT", "Subway", "Lebak Bulus", "Istora", "Blok M", 1, "20:27", "20:31"),
    {"travelMode": "TRANSIT", "transitDetails": "garbage"},
]}]}]}


@pytest.fixture
def maps(monkeypatch):
    settings = get_settings().model_copy(update={"google_maps_api_key": "test-key"})
    monkeypatch.setattr(tools, "get_settings", lambda: settings)
    monkeypatch.setattr(google_maps, "get_settings", lambda: settings)
    seen = {"masks": []}

    def post(url, *, json, headers, timeout):
        seen["masks"].append(headers["X-Goog-FieldMask"])
        if url == google_maps.ROUTES_URL:
            if json["travelMode"] == "TRANSIT":
                return httpx.Response(200, json=TRANSIT_ROUTE)
            return httpx.Response(200, json={"routes": [{"distanceMeters": 900, "duration": "660s"}]})
        return httpx.Response(200, json={"places": [{"id": "p1", "displayName": {"text": "The Boardroom"},
                                                     "location": {"latitude": -6.3, "longitude": 106.9}}]})

    monkeypatch.setattr(google_maps.httpx, "post", post)
    return seen


def test_transit_route_lists_rides_and_walks(maps):
    route = google_maps.route(google_maps.Waypoint(address="A"), google_maps.Waypoint(address="B"), "transit")
    assert route.transit == (
        google_maps.Walk(300, 240),
        google_maps.Ride("1", "Bus", "Blok M", "Bundaran HI", "Senayan", 5, "20:05", "20:20"),
        google_maps.Walk(400, 300),
        google_maps.Ride("MRT", "Subway", "Lebak Bulus", "Istora", "Blok M", 1, "20:27", "20:31"),
    )
    assert "routes.legs.steps.transitDetails" in maps["masks"][-1]
    assert maps["masks"][-1].count("routes.legs.steps.distanceMeters") == 1
    route = google_maps.route(google_maps.Waypoint(address="A"), google_maps.Waypoint(address="B"), "transit",
                              steps=True)
    assert maps["masks"][-1].count("routes.legs.steps.distanceMeters") == 1 and len(route.transit) == 4


def test_other_modes_ask_for_no_transit(maps):
    route = google_maps.route(google_maps.Waypoint(address="A"), google_maps.Waypoint(address="B"), "drive")
    assert route.transit == () and "transitDetails" not in maps["masks"][-1]


def test_get_route_says_each_ride(maps):
    _, route, *_ = tools.build_phone_tools(uuid.uuid4(), uuid.uuid4())
    text = asyncio.run(route.ainvoke({"destination": "B", "origin": "A", "mode": "transit"}))
    assert text.splitlines() == [
        "About 40 min by public transit, 9.2 km.",
        "Walk 300 m, about 4 min.",
        "Ride 1: bus 1 towards Blok M, from Bundaran HI at 20:05, 5 stops, get off at Senayan (20:20).",
        "Walk 400 m, about 5 min.",
        "Ride 2: subway MRT towards Lebak Bulus, from Istora at 20:27, 1 stop, get off at Blok M (20:31).",
    ]


@pytest.fixture
def phone(monkeypatch, maps):
    """A phone whose Maps reports ``after`` (a trip or None) ``delay`` seconds after navigate_to, or nothing."""
    monkeypatch.setattr(tools, "NAVIGATION_WAIT_SECONDS", 0.6)
    trips = {}

    def read(user_id, **_):
        values = {}
        for at, trip in trips.get("reports", []):
            if at <= time.time():
                values["navigation"] = phone_state.Value(trip, at, at)
        return phone_state.PhoneState(values=values)

    def act(user, conversation, action, args, **kwargs):
        assert action == "navigate_to"
        trips["args"] = args
        if "after" in trips:
            trips["reports"].append((time.time() + 0.1, trips["after"]))
        return phone_actions.Outcome("done", uuid.uuid4(), "Opened Maps → The Boardroom")

    monkeypatch.setattr(phone_state, "read", read)
    monkeypatch.setattr(phone_actions, "act", act)

    def setup(before=None, **after):
        trips["reports"] = [(time.time() - 60, before)] if before is not None else []
        trips.update(after)
        action, *_ = tools.build_phone_tools(uuid.uuid4(), uuid.uuid4())
        return action
    return setup, trips


DRIVE = {"next_step": "Turn left onto Jalan Sudirman", "distance_text": "200 m", "eta_text": "20:40 ETA"}
TRANSIT = {"next_step": "Walk to Bundaran HI", "eta_text": "20:45 ETA"}


def _navigate(action, mode):
    return asyncio.run(action.ainvoke({"action": "navigate_to", "destination": "The Boardroom", "mode": mode}))


def test_navigate_says_the_trip_maps_shows_after(phone):
    setup, _ = phone
    text = _navigate(setup(before=DRIVE, after=TRANSIT), "transit")
    assert text.splitlines() == [
        "Opened Maps → The Boardroom",
        "Maps now reports a trip: next, Walk to Bundaran HI; 20:45 ETA. (Before it: next, Turn left onto Jalan "
        "Sudirman (200 m); 20:40 ETA.)",
    ]


def test_navigate_says_when_the_running_trip_stayed(phone):
    setup, _ = phone
    text = _navigate(setup(before=DRIVE), "transit")
    assert text.splitlines()[1] == ("Maps reported no change in 1 s: the trip it had before is still its last "
                                    "report (next, Turn left onto Jalan Sudirman (200 m); 20:40 ETA).")


def test_navigate_with_no_trip_reported(phone):
    setup, _ = phone
    assert _navigate(setup(), "transit").splitlines()[1].startswith("No Maps trip reported in 1 s (transit opens")
    assert _navigate(setup(), "drive").splitlines()[1] == "No Maps trip reported in 1 s."


def test_navigate_not_done_waits_for_nothing(phone, monkeypatch):
    setup, _ = phone
    action = setup(before=DRIVE)
    monkeypatch.setattr(phone_actions, "act", lambda *a, **k: phone_actions.Outcome(
        "notified", uuid.uuid4(), "Tap to start navigation is on their phone"))
    started = time.time()
    assert _navigate(action, "drive") == "Tap to start navigation is on their phone"
    assert time.time() - started < 0.5
