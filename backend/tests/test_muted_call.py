"""A call stays spoken while muted (PLAN_VOICE_OUTSIDE.md step 3): what the phone reports, what she's told,
and which typed turns are said aloud. The socket's spoken delivery is in tests/test_phone_delivery.py."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.api.routes import chat
from app.core.config import get_settings
from app.schemas.chat import SenseUpdateRequest
from app.services.awareness import AwarenessState, SenseReport


def _state(report: SenseReport) -> AwarenessState:
    return AwarenessState(
        now=datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc), zone_name="UTC", part_of_day="evening",
        session_seconds=600, since_last_message_seconds=30, calories_today=0, entries_today=0,
        days_since_last_log=None, senses=report)


def _ears(report: SenseReport) -> str:
    return next(line for line in _state(report).describe().splitlines() if line.startswith("- Ears:"))


@pytest.fixture
def voice_on(monkeypatch):
    settings = get_settings().model_copy(update={"voice_enabled": True})
    monkeypatch.setattr(chat, "get_settings", lambda: settings)


def test_an_older_client_without_call_live_has_a_call_exactly_when_the_mic_is_open():
    assert SenseReport(hearing_enabled=True).call_on
    assert not SenseReport(hearing_enabled=False).call_on
    assert SenseUpdateRequest(type="sense").call_live is None


def test_a_muted_call_is_still_a_call():
    report = SenseReport(hearing_enabled=False, call_live=True, voice_state="idle")
    assert report.call_on
    assert _ears(report) == "- Ears: call on, their microphone muted: you can talk, you can't hear them."


def test_no_call_is_a_typed_conversation():
    report = SenseReport(hearing_enabled=False, call_live=False, voice_state="off")
    assert not report.call_on
    assert "typed conversation" in _ears(report)


def test_an_open_mic_reads_as_before():
    assert _ears(SenseReport(hearing_enabled=True, call_live=True, voice_state="listening")) == \
        "- Ears: open — microphone live (listening)."


@pytest.mark.parametrize(("report", "speak"), [
    (SenseReport(hearing_enabled=False, call_live=True, voice_state="idle"), True),  # typed on a muted call
    (SenseReport(hearing_enabled=True, voice_state="idle"), True),  # an older phone, mic open
    (SenseReport(hearing_enabled=False, call_live=False, voice_state="off"), False),  # no call
    (SenseReport(hearing_enabled=False, call_live=True, voice_state="off"), False),  # a call that just ended
    (SenseReport(hearing_enabled=False, voice_state="idle"), False),  # an older phone, muted: as before
])
def test_a_message_typed_during_a_live_call_is_answered_aloud(voice_on, report, speak):
    payload = chat._text_job_payload("hi", [], [], _state(report))
    assert payload["speak"] is speak
    assert payload["voice"] is False  # still a typed turn: her typed model and rules


def test_nothing_is_spoken_with_voice_off(monkeypatch):
    settings = get_settings().model_copy(update={"voice_enabled": False})
    monkeypatch.setattr(chat, "get_settings", lambda: settings)
    state = SimpleNamespace(senses=SenseReport(hearing_enabled=False, call_live=True, voice_state="idle"),
                            describe=lambda: "", zone_name="UTC")
    assert chat._text_job_payload("hi", [], [], state)["speak"] is False
