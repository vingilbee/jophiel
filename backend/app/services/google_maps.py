"""The Maps web APIs. Expose only fields used by the phone and chat tools."""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from math import asin, cos, radians, sin, sqrt
from typing import Literal
from urllib.error import URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import httpx

from app.core.config import get_settings

Mode = Literal["drive", "two_wheeler", "walk", "transit", "bicycle"]
Point = tuple[float, float]
MODES = {"drive": "DRIVE", "two_wheeler": "TWO_WHEELER", "walk": "WALK",
         "transit": "TRANSIT", "bicycle": "BICYCLE"}

# https://developers.google.com/maps/documentation/routes/coverage-two-wheeled
TWO_WHEELER_REGIONS = frozenset(
    "AR BD BJ BO BR CL CO CR DZ EC EG GH GT HK HN ID IN KE KH LA LK MM MX MY NG NI "
    "PE PH PK PY RW SG TG TH TN TW UG UY VN ZA".split()
)
PLACE_DETAILS_URL = "https://places.googleapis.com/v1/places"
PLACES_URL = f"{PLACE_DETAILS_URL}:searchText"
ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
GEOCODING_URL = "https://geocode.googleapis.com/v4/geocode/location"
PLACE_FIELDS = ("id", "displayName", "formattedAddress", "location")
BASIC_FIELDS = ",".join(f"places.{field}" for field in PLACE_FIELDS)
HOURS_FIELDS = ",places.currentOpeningHours.openNow,places.regularOpeningHours.weekdayDescriptions"
TIMEOUT = 5.0
ROUTE_FIELDS = "routes.distanceMeters,routes.duration,fallbackInfo.routingMode"
STEP_FIELDS = (",routes.legs.steps.distanceMeters,routes.legs.steps.polyline.encodedPolyline,"
               "routes.legs.steps.navigationInstruction.instructions,"
               "routes.legs.steps.navigationInstruction.maneuver")
# A transit route's rides and the walks between them (PLAN_VOICE_OUTSIDE.md step 5): asked for every transit route.
TRANSIT_FIELDS = (",routes.legs.steps.travelMode,routes.legs.steps.staticDuration,routes.legs.steps.distanceMeters,"
                  "routes.legs.steps.transitDetails")
START_METRES = 25
FIRST_STEPS = 2
MOST_STEPS = 60  # a whole route's steps (services/trip_route.py)
MOST_PARTS = 12


class MapsUnavailable(RuntimeError):
    """Provider unavailable, quota exceeded, credentials missing or an invalid response."""


@dataclass(frozen=True)
class Place:
    name: str
    address: str
    point: Point
    place_id: str
    country: str | None = None
    open_now: bool | None = None
    hours: tuple[str, ...] = ()


@dataclass(frozen=True)
class Waypoint:
    address: str | None = None
    place_id: str | None = None
    point: Point | None = None

    def request_data(self) -> dict:
        if self.place_id:
            return {"placeId": self.place_id}
        if self.point is not None:
            return {"location": {"latLng": _lat_lng(self.point)}}
        return {"address": self.address}


@dataclass(frozen=True)
class Step:
    instruction: str
    distance_m: int
    maneuver: str | None = None  # Google's own name for the turn (TURN_LEFT), whatever language the words are in
    main: str | None = None  # the instruction without its notes ("Destination will be on the right"), when it has any
    # The line walked after the turn, up to the next one. A part of the way Google gives no words for is in the line of
    # the step before it, so the whole route's line has no holes.
    points: tuple[Point, ...] = ()


@dataclass(frozen=True)
class Ride:
    """One ride of a transit route, in the words the Routes API gives (times in the stop's own zone)."""
    line: str
    vehicle: str | None = None
    headsign: str | None = None
    board: str | None = None
    alight: str | None = None
    stops: int | None = None
    departs: str | None = None
    arrives: str | None = None


@dataclass(frozen=True)
class Walk:
    """Walking between rides (consecutive walking steps as one)."""
    distance_m: int
    duration_s: float


@dataclass(frozen=True)
class Route:
    distance_m: int
    duration_s: float
    mode: Mode
    traffic_aware: bool
    fell_back: bool
    # Asked for only from the phone's own position (PLAN_HEADING.md): the first steps' instructions and the
    # bearing of the way out, taken ~``START_METRES`` along it so the first metres of GPS noise don't decide it.
    first_steps: tuple[Step, ...] = ()
    start_bearing: float | None = None
    # A transit route only: its rides and the walks between, in order (empty when Maps gave none).
    transit: tuple[Ride | Walk, ...] = ()
    steps: tuple[Step, ...] = ()  # every step with words, when steps were asked for


def _lat_lng(point: Point) -> dict[str, float]:
    return {"latitude": point[0], "longitude": point[1]}


def _headers(fields: str) -> dict[str, str]:
    key = get_settings().google_maps_api_key
    if not key:
        raise MapsUnavailable
    return {"X-Goog-Api-Key": key, "X-Goog-FieldMask": fields}


def _post(url: str, body: dict, fields: str) -> httpx.Response:
    try:
        return httpx.post(url, json=body, headers=_headers(fields), timeout=TIMEOUT)
    except httpx.HTTPError:
        raise MapsUnavailable from None


def _response_data(response: httpx.Response) -> dict:
    if not response.is_success:
        raise MapsUnavailable
    try:
        body = response.json()
    except ValueError:
        raise MapsUnavailable from None
    if not isinstance(body, dict):
        raise MapsUnavailable
    return body


def search(query: str, *, near: Point | None = None, hours: bool = False, country: bool = False) -> list[Place]:
    fields = BASIC_FIELDS
    if hours:
        fields += HOURS_FIELDS
    if country:
        fields += ",places.addressComponents"
    body: dict = {"textQuery": query, "pageSize": 5}
    if near is not None:
        body["locationBias"] = {"circle": {"center": _lat_lng(near), "radius": 5000.0}}
    values = _response_data(_post(PLACES_URL, body, fields))
    return [place for item in values.get("places", []) if (place := _place(item)) is not None]


def place_details(place_id: str, *, country: bool = False) -> Place | None:
    fields = ",".join(PLACE_FIELDS) + (",addressComponents" if country else "")
    try:
        url = f"{PLACE_DETAILS_URL}/{quote(place_id, safe='')}"
        response = httpx.get(url, headers=_headers(fields), timeout=TIMEOUT)
    except httpx.HTTPError:
        raise MapsUnavailable from None
    if response.status_code == 404:
        return None
    return _place(_response_data(response))


def _place(item: dict) -> Place | None:
    location = item.get("location")
    name = item.get("displayName", {}).get("text")
    if location is None or not name:
        return None
    # Protobuf JSON can omit zero fields.
    point = (location.get("latitude", 0.0), location.get("longitude", 0.0))
    return Place(
        name=name, address=item.get("formattedAddress", ""), point=point, place_id=item.get("id", ""),
        country=_country(item, "shortText"),
        open_now=item.get("currentOpeningHours", {}).get("openNow"),
        hours=tuple(item.get("regularOpeningHours", {}).get("weekdayDescriptions", [])),
    )


def _country(result: dict, field: str) -> str | None:
    return next((part.get(field) for part in result.get("addressComponents", [])
                 if "country" in part.get("types", [])), None)


def _compute(origin: Waypoint, destination: Waypoint, mode: Mode, steps: bool = False) -> dict | None:
    body = {"origin": origin.request_data(), "destination": destination.request_data(), "travelMode": MODES[mode]}
    if mode in ("drive", "two_wheeler"):
        body["routingPreference"] = "TRAFFIC_AWARE"
    fields = ROUTE_FIELDS + (STEP_FIELDS if steps else "")
    if mode == "transit":
        fields += "".join(f",{f}" for f in TRANSIT_FIELDS.strip(",").split(",") if f not in fields)
    response = _post(ROUTES_URL, body, fields)
    if mode == "two_wheeler" and response.status_code in (400, 404):
        # Routes rejects a two-wheeler request where that travel mode is unavailable.
        return None
    data = _response_data(response)
    if not data.get("routes"):
        return None
    return {
        **data["routes"][0],
        "traffic_aware": mode in ("drive", "two_wheeler")
        and data.get("fallbackInfo", {}).get("routingMode") != "FALLBACK_TRAFFIC_UNAWARE",
    }


def route(origin: Waypoint, destination: Waypoint, mode: Mode, *, steps: bool = False) -> Route | None:
    row = _compute(origin, destination, mode, steps)
    fell_back = row is None and mode == "two_wheeler"
    if fell_back:
        mode = "drive"
        row = _compute(origin, destination, mode, steps)
    if row is None:
        return None
    try:
        duration = row["duration"]
        if not duration.endswith("s"):
            raise ValueError
        found = Route(row.get("distanceMeters", 0), float(duration[:-1]), mode, row["traffic_aware"], fell_back)
    except (KeyError, ValueError, AttributeError, TypeError):
        raise MapsUnavailable from None
    parts = _transit(row) if mode == "transit" else ()
    if not steps:
        return Route(found.distance_m, found.duration_s, mode, found.traffic_aware, fell_back, transit=parts)
    listed, way_out = _steps(row)
    return Route(found.distance_m, found.duration_s, mode, found.traffic_aware, fell_back,
                 listed[:FIRST_STEPS], _start_bearing(way_out), parts, listed)


def _words(value, limit: int = 120) -> str | None:
    return " ".join(value.split())[:limit] or None if isinstance(value, str) else None


def _seconds(value) -> float:
    try:
        return float(value[:-1]) if isinstance(value, str) and value.endswith("s") else 0.0
    except ValueError:
        return 0.0


def _ride(details: dict) -> Ride | None:
    line = details.get("transitLine") if isinstance(details.get("transitLine"), dict) else {}
    vehicle = line.get("vehicle") if isinstance(line.get("vehicle"), dict) else {}
    name = _words(line.get("nameShort")) or _words(line.get("name"))
    if name is None:
        return None
    stops = details.get("stopDetails") if isinstance(details.get("stopDetails"), dict) else {}
    when = details.get("localizedValues") if isinstance(details.get("localizedValues"), dict) else {}

    def stop(key: str) -> str | None:
        return _words((stops.get(key) or {}).get("name")) if isinstance(stops.get(key), dict) else None

    def time(key: str) -> str | None:
        value = when.get(key)
        return _words(((value.get("time") or {}).get("text"))) if isinstance(value, dict) else None

    count = details.get("stopCount")
    return Ride(name, _words((vehicle.get("name") or {}).get("text")) if isinstance(vehicle.get("name"), dict)
                else None, _words(details.get("headsign")), stop("departureStop"), stop("arrivalStop"),
                count if isinstance(count, int) and count >= 0 else None, time("departureTime"),
                time("arrivalTime"))


def _transit(row: dict) -> tuple[Ride | Walk, ...]:
    """Every leg's rides and the walks between them, in order; walking steps in a row are one walk. Anything
    malformed is left out: the route's time and distance still stand."""
    parts: list[Ride | Walk] = []
    for leg in row.get("legs") if isinstance(row.get("legs"), list) else []:
        for step in (leg.get("steps") or []) if isinstance(leg, dict) else []:
            if not isinstance(step, dict):
                continue
            details = step.get("transitDetails")
            if step.get("travelMode") == "TRANSIT" or isinstance(details, dict):
                ride = _ride(details) if isinstance(details, dict) else None
                if ride is not None:
                    parts.append(ride)
            elif step.get("travelMode") == "WALK":
                metres, seconds = int(step.get("distanceMeters") or 0), _seconds(step.get("staticDuration"))
                if parts and isinstance(parts[-1], Walk):
                    parts[-1] = Walk(parts[-1].distance_m + metres, parts[-1].duration_s + seconds)
                elif metres or seconds:
                    parts.append(Walk(metres, seconds))
    return tuple(parts[:MOST_PARTS])


def _steps(row: dict) -> tuple[tuple[Step, ...], list[Point]]:
    """Every step with words, and the line of the way out (the first steps' points, in order). Anything malformed is
    left out: the route's time and distance still stand."""
    listed: list[Step] = []
    line: list[Point] = []
    unsaid: list[Point] = []  # a way that starts without words: the first step's
    legs = row.get("legs") if isinstance(row.get("legs"), list) else []
    for step in [s for leg in legs if isinstance(leg, dict) for s in leg.get("steps") or []]:
        if not isinstance(step, dict):
            continue
        encoded = (step.get("polyline") or {}).get("encodedPolyline")
        points: list[Point] = []
        if isinstance(encoded, str):
            try:
                points = decode_polyline(encoded)
            except (IndexError, ValueError):
                pass
        if len(line) < 200:
            line.extend(points)
        said = step.get("navigationInstruction") or {}
        words = said.get("instructions")
        if isinstance(words, str) and words.strip():
            whole, main = " ".join(words.split())[:200], " ".join(words.strip().splitlines()[0].split())[:200]
            listed.append(Step(whole, int(step.get("distanceMeters") or 0), _words(said.get("maneuver"), 40),
                               main if main != whole else None, (*unsaid, *points)))
            unsaid = []
        elif listed:
            listed[-1] = replace(listed[-1], points=(*listed[-1].points, *points))
        else:
            unsaid += points
        if len(listed) >= MOST_STEPS:
            break
    return tuple(listed), line


def _start_bearing(line: list[Point]) -> float | None:
    """The bearing from the start to the first point ~``START_METRES`` along the way out (or its last point)."""
    if len(line) < 2:
        return None
    from app.ai.bearing import bearing_deg  # pure; kept local so this module stays a thin client

    start, gone = line[0], 0
    for previous, point in zip(line, line[1:]):
        gone += distance_m(previous, point)
        if gone >= START_METRES:
            return bearing_deg(start, point)
    return bearing_deg(start, line[-1]) if distance_m(start, line[-1]) >= 3 else None


def decode_polyline(encoded: str) -> list[Point]:
    """Google's encoded polyline format (precision 5)."""
    points: list[Point] = []
    index = lat = lng = 0
    while index < len(encoded):
        values = []
        for _ in range(2):
            shift = result = 0
            while True:
                byte = ord(encoded[index]) - 63
                index += 1
                if byte < 0:
                    raise ValueError("bad polyline")
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            values.append(~(result >> 1) if result & 1 else result >> 1)
        lat += values[0]
        lng += values[1]
        points.append((lat / 1e5, lng / 1e5))
    return points


def _reverse(point: Point, fields: str) -> list[dict]:
    # Coordinates go in Google's query string. urllib doesn't log request URLs; keep provider errors private.
    query = urlencode({"location.latitude": point[0], "location.longitude": point[1]})
    request = Request(f"{GEOCODING_URL}?{query}", headers=_headers(fields))
    try:
        with urlopen(request, timeout=TIMEOUT) as response:
            return json.load(response).get("results", [])
    except (URLError, OSError, ValueError, AttributeError):
        raise MapsUnavailable from None


def address_at(point: Point) -> str | None:
    results = _reverse(point, "results.formattedAddress,results.types")
    for result in results:
        if result.get("formattedAddress") and set(result.get("types", [])) - {"plus_code"}:
            return result["formattedAddress"]
    return None


def country_at(point: Point) -> str | None:
    results = _reverse(point, "results.addressComponents.shortText,results.addressComponents.types")
    return next((country for result in results if (country := _country(result, "shortText"))), None)


def distance_m(start: Point, end: Point) -> int:
    a_lat, a_lng = map(radians, start)
    b_lat, b_lng = map(radians, end)
    h = sin((b_lat - a_lat) / 2) ** 2 + cos(a_lat) * cos(b_lat) * sin((b_lng - a_lng) / 2) ** 2
    return round(12_742_000 * asin(sqrt(min(1.0, h))))
