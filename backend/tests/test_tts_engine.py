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
