"""Time readings (services/memory_time.py): "last month" stays the month before it was said, a year that wasn't
said is labelled as assumed, words the user didn't say are never kept, a reading that doesn't fit keeps only its
words, and a schedule repeats in the user's zone, never the server's. Pure: no database, no model calls."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.schemas.long_term_memory import TimeReading
from app.services import memory_time

SAID = datetime(2026, 10, 30, 14, 0, tzinfo=timezone.utc)


def _ground(words, start=None, end=None, precision="month", text=None, role="any", zone="Europe/Lisbon", **extra):
    reading = TimeReading(words=words, start=start, end=end, precision=precision, **extra)
    return memory_time.ground(reading, user_text=text or f"she moved {words}", said_at=SAID, zone=zone, role=role)


def test_last_month_is_the_month_before_it_was_said_whenever_it_is_read():
    values = _ground("last month", "2026-09-01", "2026-09-30")
    assert values["time_precision"] == "month" and values["time_words"] == "last month"
    assert values["time_start"].isoformat() == "2026-09-01T00:00:00+01:00"
    assert values["time_end"].isoformat() == "2026-10-01T00:00:00+01:00"
    assert values["time_said_at"] == SAID and values["time_zone"] == "Europe/Lisbon"
    span = memory_time.span(type("Row", (), values)())
    much_later = datetime(2027, 3, 1, tzinfo=timezone.utc)
    text = memory_time.describe(span, much_later)
    assert text.startswith('"last month" (said on 30 Oct 2026): September 2026') and "now past" in text


def test_december_keeps_its_year_labelled_as_assumed():
    values = _ground("in December", "2026-12-01", "2026-12-31", year_inferred=True, role="future",
                     text="I'm seeing Nora in December")
    assert values["time_inferred"] is True
    text = memory_time.describe(memory_time.span(type("Row", (), values)()), SAID)
    assert "December 2026 (the year wasn't said; assumed), still ahead" in text
    said_year = _ground("in December 2026", "2026-12-01", "2026-12-31", year_inferred=True, role="future",
                        text="I'm seeing Nora in December 2026")
    assert said_year["time_inferred"] is False  # the year was said


@pytest.mark.parametrize("case", [
    dict(words="in spring", text="she moved last month"),  # not the user's words: nothing kept
])
def test_words_the_user_did_not_say_are_never_kept(case):
    assert _ground(case["words"], "2026-03-01", "2026-05-31", "season", text=case["text"]) == {}


@pytest.mark.parametrize("start,end,precision,role", [
    ("2026-09-01", "2026-09-29", "month", "any"),  # not a whole month
    ("2026-09-03", "2026-09-01", "day", "any"),  # ends before it starts
    ("2026-09-01", "2026-09-30", "month", "future"),  # a plan over before it was made
    ("2026-12-01", "2026-12-31", "month", "past"),  # an episode after it was told
    (None, None, "month", "any"),
])
def test_a_reading_that_does_not_fit_keeps_its_words_and_no_bounds(start, end, precision, role):
    values = _ground("last month", start, end, precision, role=role)
    assert values["time_words"] == "last month" and values["time_precision"] == "unknown"
    assert values["time_start"] is None and values["time_end"] is None


def test_a_schedule_repeats_and_an_unknown_zone_is_never_the_servers():
    values = _ground("Thursdays at 7pm", precision="repeating", repeats="weekly", weekdays=["thu"],
                     local_time="19:00", text="pottery is Thursdays at 7pm now", zone=None)
    assert values["time_precision"] == "repeating" and values["time_zone"] is None
    assert values["time_repeats"] == {"repeats": "weekly", "weekdays": ["thu"], "local_time": "19:00"}
    text = memory_time.describe(memory_time.span(type("Row", (), values)()), SAID)
    assert "weekly on Thursday at 19:00 (time zone unknown)" in text
