"""Which way things are from the user (pure; PLAN_HEADING.md).

A heading comes with one position lookup (the phone's direction of travel while moving, else its compass) and is
never stored. Code turns it into facts she reads in her tools' results: a compass name, or a direction relative to
where the phone points ("ahead-left, about 10 o'clock"). Eight sectors at most: a phone compass isn't precise enough
for more.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import atan2, cos, degrees, radians, sin
from typing import Literal

Point = tuple[float, float]
Source = Literal["course", "compass"]

COMPASS = ("north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west")
RELATIVE = ("ahead", "ahead-right", "right", "behind-right", "behind", "behind-left", "left", "ahead-left")


@dataclass(frozen=True)
class Heading:
    """Where the phone points (true north, degrees), how it was read, and whether the phone trusts it."""

    degrees: float
    source: Source
    reliable: bool = True

    def describe(self) -> str:
        how = "the way they're moving" if self.source == "course" else "compass: where the phone points"
        caveat = "" if self.reliable else "; may be off, the compass reports itself unreliable"
        return f"Facing {compass_name(self.degrees)} ({how}{caveat})."


def bearing_deg(start: Point, end: Point) -> float:
    """Initial great-circle bearing from start to end, 0-360, clockwise from true north."""
    a_lat, a_lng = map(radians, start)
    b_lat, b_lng = map(radians, end)
    d_lng = b_lng - a_lng
    x = sin(d_lng) * cos(b_lat)
    y = cos(a_lat) * sin(b_lat) - sin(a_lat) * cos(b_lat) * cos(d_lng)
    return (degrees(atan2(x, y)) + 360.0) % 360.0


def walked(heading: Heading | None) -> Heading | None:
    """Only a heading that is the way they move: a compass one is where the phone points, which in a pocket or a hand
    says nothing about which way they face. For a trip she's guiding, where "left" has to be theirs."""
    return heading if heading is not None and heading.source == "course" else None


def _sector(deg: float) -> int:
    return int(((deg % 360.0) + 22.5) // 45.0) % 8


def compass_name(deg: float) -> str:
    return COMPASS[_sector(deg)]


def clock(offset: float) -> int:
    """An offset from ahead (degrees, clockwise) as a clock hour: 0 → 12, 90 → 3, 270 → 9."""
    hour = round((offset % 360.0) / 30.0) % 12
    return 12 if hour == 0 else hour


def relative(heading: Heading, bearing: float) -> str:
    """A bearing as seen from where the phone points: "ahead-left, about 10 o'clock"."""
    offset = (bearing - heading.degrees) % 360.0
    text = f"{RELATIVE[_sector(offset)]}, about {clock(offset)} o'clock"
    return text if heading.reliable else f"{text} (compass may be off)"


def direction(start: Point, end: Point, heading: Heading | None) -> str:
    """Relative with a heading, a compass name without one."""
    bearing = bearing_deg(start, end)
    return relative(heading, bearing) if heading is not None else compass_name(bearing)


def heading_from(values: object) -> Heading | None:
    """A heading from the sealed position's extra fields ``[deg, source, accuracy]``; anything else is none."""
    if not isinstance(values, (list, tuple)) or len(values) != 3:
        return None
    deg, source, accuracy = values
    if isinstance(deg, bool) or not isinstance(deg, (int, float)) or not 0 <= deg <= 360:
        return None
    if source not in ("course", "compass") or accuracy not in ("ok", "unreliable"):
        return None
    return Heading(float(deg) % 360.0, source, accuracy == "ok")
