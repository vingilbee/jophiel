"""Her voice from OpenAI's speech API (``tts_engine="openai"``): 24 kHz PCM announced as such, even-length chunks,
a failure reported and never raised."""
from __future__ import annotations

import asyncio

import httpx

from app.core.config import get_settings
from app.services import tts


def _collect(text, report=None):
    async def main():
        return [c async for c in tts.synthesize(text, report)]
    return asyncio.run(main())


def test_the_api_voice_streams_pcm_at_24k(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "tts_engine", "openai")
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, content=b"\x01\x02\x03")

    monkeypatch.setattr(tts, "_openai_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    chunks = _collect("Get off at the next stop.")
    assert tts.sample_rate() == 24000
    assert b"".join(chunks) == b"\x01\x02" and all(len(c) % 2 == 0 for c in chunks)
    assert seen["body"]["response_format"] == "pcm" and seen["body"]["input"] == "Get off at the next stop."
    assert seen["auth"] == "Bearer sk-test"


def test_an_api_error_is_reported_not_raised(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "tts_engine", "openai")
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    monkeypatch.setattr(tts, "_openai_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    report = tts.SpeechReport()
    assert _collect("hello there", report) == [] and report.failed


def test_the_local_voice_keeps_its_rate(monkeypatch):
    monkeypatch.setattr(get_settings(), "tts_engine", "local")
    assert tts.sample_rate() == get_settings().tts_sample_rate


def _breeze(monkeypatch, handler):
    monkeypatch.setattr(get_settings(), "tts_engine", "breeze")
    monkeypatch.setattr(tts, "_breeze_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(tts, "BREEZE_RETRY_SECONDS", 0)


def test_breeze_speaks_in_the_saved_voice_and_waits_its_turn(monkeypatch):
    from urllib.parse import parse_qs
    asked = []

    def handler(request):
        asked.append(parse_qs(request.content.decode()))
        return httpx.Response(409) if len(asked) < 3 else httpx.Response(200, content=b"\x01\x02\x03")

    _breeze(monkeypatch, handler)
    report = tts.SpeechReport()
    assert b"".join(_collect("Hi (it's me)!", report)) == b"\x01\x02" and not report.failed
    assert len(asked) == 3 and tts.sample_rate() == 24000
    assert asked[-1]["voice_id"] == [get_settings().tts_breeze_voice] and asked[-1]["text"] == ["Hi, it's me!"]


def test_breeze_busy_for_too_long_is_a_failure(monkeypatch):
    _breeze(monkeypatch, lambda r: httpx.Response(409))
    monkeypatch.setattr(tts, "BREEZE_BUSY_SECONDS", 0)
    report = tts.SpeechReport()
    assert _collect("hello there", report) == [] and report.failed and not report.unreachable


def test_the_laptop_off_is_told_apart_from_an_error(monkeypatch):
    def off(request):
        raise httpx.ConnectTimeout("off", request=request)

    _breeze(monkeypatch, off)
    report = tts.SpeechReport()
    assert _collect("hello there", report) == [] and report.failed and report.unreachable


def test_only_real_sound_effects_would_be_in_brackets():
    assert tts.breeze_text("I found it (the blue one) today. 🎉") == "I found it, the blue one, today."
    assert tts.breeze_text("(Maybe.) *Really*?") == "Maybe. Really?"


def test_a_dropped_connection_is_tried_again_only_before_any_sound(monkeypatch):
    asked = []

    class Breaks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"\x01\x02"
            raise httpx.ReadError("gone")

    def dropped_once(request):
        asked.append(1)
        if len(asked) == 1:
            raise httpx.ReadError("reset", request=request)
        return httpx.Response(200, content=b"\x01\x02")

    _breeze(monkeypatch, dropped_once)
    report = tts.SpeechReport()
    assert _collect("hello there", report) == [b"\x01\x02"] and not report.failed and len(asked) == 2

    asked.clear()
    _breeze(monkeypatch, lambda r: asked.append(1) or httpx.Response(200, stream=Breaks()))
    report = tts.SpeechReport()
    assert _collect("hello there", report) == [b"\x01\x02"] and report.failed and len(asked) == 1


def test_she_takes_a_breath_between_sentences(monkeypatch):
    monkeypatch.setattr(get_settings(), "tts_engine", "breeze")
    ms = lambda piece: len(tts.pause_after(piece)) / 48
    assert ms('Just for a "sandwich?"') == ms("Hmm...") == 550
    assert ms("That's amazing.") == 420 and ms("and then we walked,") == 150
    monkeypatch.setattr(get_settings(), "tts_engine", "local")
    assert tts.pause_after("Really?") == b""
