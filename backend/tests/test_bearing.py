"""Which way things are from the user (PLAN_HEADING.md): the pure maths, the route's way out, the tools' facts."""
import asyncio
import uuid

import httpx
import pytest

from app.ai import bearing
from app.ai.bearing import Heading
from app.ai.tools import phone as tools
from app.core.config import get_settings
from app.services import google_maps, phone_actions

HERE = (1.3000, 103.8000)
NORTH = (1.3010, 103.8000)
EAST = (1.3000, 103.8010)


def test_bearings_and_compass_names():
    assert bearing.bearing_deg(HERE, NORTH) == pytest.approx(0, abs=0.1)
    assert bearing.bearing_deg(HERE, EAST) == pytest.approx(90, abs=0.1)
    assert [bearing.compass_name(d) for d in (0, 22, 23, 90, 200, 337.6, 359)] == [
        "north", "north", "north-east", "east", "south", "north", "north"]


def test_relative_directions_and_clock():
    facing_east = Heading(90, "compass")
    assert bearing.relative(facing_east, 90) == "ahead, about 12 o'clock"
    assert bearing.relative(facing_east, 0) == "left, about 9 o'clock"
    assert bearing.relative(facing_east, 210) == "behind-right, about 4 o'clock"
    assert bearing.relative(Heading(350, "course"), 20) == "ahead-right, about 1 o'clock"
    assert bearing.relative(Heading(350, "course"), 5) == "ahead, about 12 o'clock"
    assert bearing.relative(Heading(0, "compass", reliable=False), 300) == (
        "ahead-left, about 10 o'clock (compass may be off)")
    assert bearing.direction(HERE, NORTH, None) == "north"
    assert bearing.direction(HERE, NORTH, facing_east) == "left, about 9 o'clock"


def test_heading_from_sealed_values():
    assert bearing.heading_from([47.5, "compass", "ok"]) == Heading(47.5, "compass", True)
    assert bearing.heading_from([360, "course", "unreliable"]) == Heading(0, "course", False)
    for bad in ([], [47.5], [True, "compass", "ok"], [400, "compass", "ok"], [10, "gps", "ok"],
                [10, "compass", "maybe"], "47"):
        assert bearing.heading_from(bad) is None


def _encode(points):
    """Google's polyline encoding, for the test's route."""
    out, last = [], (0, 0)
    for lat, lng in points:
        here = (round(lat * 1e5), round(lng * 1e5))
        for value in (here[0] - last[0], here[1] - last[1]):
            value = ~(value << 1) if value < 0 else value << 1
            while value >= 0x20:
                out.append(chr((0x20 | (value & 0x1F)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        last = here
    return "".join(out)


def test_polyline_round_trip():
    line = [(1.3, 103.8), (1.30012, 103.80031), (-33.5, 151.25)]
    assert google_maps.decode_polyline(_encode(line)) == pytest.approx(line)


@pytest.fixture
def maps(monkeypatch):
    settings = get_settings().model_copy(update={"google_maps_api_key": "test-key"})
    monkeypatch.setattr(tools, "get_settings", lambda: settings)
    monkeypatch.setattr(google_maps, "get_settings", lambda: settings)
    monkeypatch.setattr(phone_actions, "record_position_use", lambda *_: None)
    seen = {}

    def answer(heading):
        def act(user, conversation, action, args, **kwargs):
            assert action == "get_position"
            return phone_actions.Outcome("done", uuid.uuid4(), "Phone returned a location", HERE, heading=heading)
        monkeypatch.setattr(phone_actions, "act", act)

    def post(url, *, json, headers, timeout):
        seen.setdefault("masks", []).append(headers["X-Goog-FieldMask"])
        if url == google_maps.ROUTES_URL:
            # Out to the east for 40 m (two points 20 m apart, then on), then a turn.
            east = [HERE, (1.3, 103.80018), (1.3, 103.80036), (1.3, 103.8006)]
            return httpx.Response(200, json={"routes": [{"distanceMeters": 900, "duration": "660s", "legs": [{
                "steps": [
                    {"distanceMeters": 60, "polyline": {"encodedPolyline": _encode(east)},
                     "navigationInstruction": {"instructions": "Head east on Jalan Besar"}},
                    {"distanceMeters": 300, "polyline": {"encodedPolyline": _encode([east[-1], (1.302, 103.8006)])},
                     "navigationInstruction": {"instructions": "Turn left onto Rowell Road"}},
                    {"distanceMeters": 540, "navigationInstruction": {"instructions": "Arrive"}},
                ]}]}]})
        return httpx.Response(200, json={"places": [
            {"id": "a", "displayName": {"text": "Kopi"}, "location": {"latitude": NORTH[0], "longitude": NORTH[1]}},
            {"id": "b", "displayName": {"text": "Mart"}, "location": {"latitude": EAST[0], "longitude": EAST[1]}},
        ]})

    monkeypatch.setattr(google_maps.httpx, "post", post)
    return answer, seen


def test_route_from_here_says_which_way_it_leaves(maps):
    answer, seen = maps
    answer(Heading(0, "compass"))
    _, route, *_ = tools.build_phone_tools(uuid.uuid4(), uuid.uuid4())
    text = asyncio.run(route.ainvoke({"destination": "Mustafa Centre", "mode": "walk"}))
    assert text.splitlines() == [
        "About 11 min by walking, 900 m.",
        "The route leaves from where they stand: right, about 3 o'clock.",
        "Facing north (compass: where the phone points).",
        "Step 1: Head east on Jalan Besar (60 m)",
        "Step 2: Turn left onto Rowell Road (300 m)",
    ]
    assert "steps.polyline" in seen["masks"][-1]


def test_route_without_a_heading_gives_a_compass_direction(maps):
    answer, _ = maps
    answer(None)
    _, route, *_ = tools.build_phone_tools(uuid.uuid4(), uuid.uuid4())
    text = asyncio.run(route.ainvoke({"destination": "Mustafa Centre", "mode": "walk"}))
    assert "The route leaves from where they stand: east." in text and "Facing" not in text


def test_route_from_elsewhere_asks_for_no_steps(maps):
    _, seen = maps
    _, route, *_ = tools.build_phone_tools(uuid.uuid4(), uuid.uuid4())
    text = asyncio.run(route.ainvoke({"destination": "B", "origin": "A", "mode": "walk"}))
    assert text == "About 11 min by walking, 900 m." and "steps" not in seen["masks"][-1]


def test_nearby_places_have_directions(maps):
    import json
    answer, _ = maps
    answer(Heading(90, "course"))
    _, _, search, *_ = tools.build_phone_tools(uuid.uuid4(), uuid.uuid4())
    places = json.loads(asyncio.run(search.ainvoke({"query": "shop", "nearby": True})))
    assert [(p["name"], p["direction"]) for p in places] == [
        ("Kopi", "left, about 9 o'clock"), ("Mart", "ahead, about 12 o'clock")]
