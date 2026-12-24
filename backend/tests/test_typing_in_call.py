"""Typing while a call is on: a typed message keeps its answer.

Seen on 2026-12-23's walk: two typed messages went unanswered. Opening the mic (unmuting) stopped the typed reply,
a late stop ended whichever turn was running, and noise with no words in it would have too.
"""

from __future__ import annotations

import json
import uuid

import pytest

from app.schemas.chat import chat_ws_message_adapter
from app.services import stt
from test_auth_sessions import auth_client, socket_client  # noqa: F401  (fixtures)
from test_voice_barge_in import _receive_until, held_reply  # noqa: F401  (fixture)

MIC = {"device": "bluetooth_sco", "route": "bluetooth", "choice": "auto", "detector": "model", "listened_ms": 4200,
       "speech_ms": 900, "speech_level": 0.031, "noise_level": 0.012, "speech_prob": 0.81}


def _open(env):
    return env.client.websocket_connect("/api/chat/ws", headers=env.headers)


def _type(ws, text: str) -> str:
    turn = str(uuid.uuid4())
    ws.send_json({"type": "run", "content": text, "turn_id": turn})
    _receive_until(ws, lambda f: f["type"] == "token" and f["turn_id"] == turn)
    return turn


def _say(ws) -> str:
    turn = str(uuid.uuid4())
    ws.send_json({"type": "voice_start", "turn_id": turn, "sample_rate": 16000})
    ws.send_bytes(b"\x01\x00" * 8000)
    ws.send_json({"type": "voice_end", "turn_id": turn})
    return turn


def _ended(ws, turn: str) -> dict:
    return _receive_until(ws, lambda f: f["type"] in {"done", "stopped"} and f.get("turn_id") == turn)


def test_opening_the_mic_does_not_stop_a_typed_reply(held_reply) -> None:
    env = held_reply("")
    with _open(env) as ws:
        turn = _type(ws, "Which way")
        ws.send_json({"type": "voice_start", "turn_id": str(uuid.uuid4()), "sample_rate": 16000})
        assert _ended(ws, turn)["status"] == "completed"
    assert env.cancelled == []


def test_noise_with_no_words_does_not_stop_a_typed_reply(held_reply) -> None:
    env = held_reply("")
    with _open(env) as ws:
        turn = _type(ws, "Which way")
        noise = _say(ws)
        assert _ended(ws, noise) == {"type": "done", "turn_id": noise, "no_words": True}
        assert _ended(ws, turn)["status"] == "completed"
    assert env.cancelled == []


def test_words_do_take_over_from_a_typed_reply(held_reply) -> None:
    env = held_reply("Never mind, I found it")
    with _open(env) as ws:
        turn = _type(ws, "Which way")
        spoken = _say(ws)
        heard = _receive_until(ws, lambda f: f["type"] == "transcript")
        assert heard["turn_id"] == spoken
    assert env.cancelled[0] == uuid.UUID(turn)


def test_a_late_stop_only_stops_the_turn_it_names(held_reply) -> None:
    env = held_reply("")
    with _open(env) as ws:
        first = _type(ws, "I can't see the map")
        second = _type(ws, "Which way")
        ws.send_json({"type": "stop", "turn_id": first})
        assert _ended(ws, second)["status"] == "completed"
    assert env.cancelled == [uuid.UUID(first)]


def test_a_stop_without_a_turn_still_stops_the_running_one(held_reply) -> None:
    env = held_reply("")
    with _open(env) as ws:
        turn = _type(ws, "Which way")
        ws.send_json({"type": "stop"})
        assert _ended(ws, turn)["type"] == "stopped"
    assert env.cancelled == [uuid.UUID(turn)]


def test_a_new_typed_message_drops_what_was_still_being_transcribed(held_reply, monkeypatch) -> None:
    import asyncio

    env = held_reply("")

    async def slow(pcm, sample_rate, *, minecraft=False):
        await asyncio.sleep(1)
        return "Turn left here?"

    monkeypatch.setattr(stt, "transcribe", slow)
    with _open(env) as ws:
        _type(ws, "I can't see the map")
        spoken = _say(ws)
        second = str(uuid.uuid4())
        ws.send_json({"type": "run", "content": "Which way", "turn_id": second})
        seen = {}
        while second not in seen:
            frame = ws.receive_json()
            if frame["type"] in {"done", "stopped"}:
                seen[frame["turn_id"]] = frame
            assert frame["type"] != "transcript"
    assert seen[spoken]["type"] == "stopped" and seen[second]["status"] == "completed"


# --- what the mic heard (numbers only) ---------------------------------------


def test_what_the_mic_measured_is_written_on_the_clips_row(tmp_path, monkeypatch) -> None:
    import asyncio

    path = tmp_path / "stt.jsonl"
    monkeypatch.setattr(stt, "TRACE", path)
    monkeypatch.setattr(stt, "_client", lambda api_key: None)

    async def heard(*args, **kwargs):
        return "Where do I turn?", [0.9]

    monkeypatch.setattr(stt, "_create", heard)
    pcm = b"\x01\x00" * 16000
    assert asyncio.run(stt.transcribe(pcm, 16000, mic=MIC)) == "Where do I turn?"
    asyncio.run(stt.transcribe(pcm, 16000))  # an older phone
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert rows[0]["mic"] == MIC and rows[0]["outcome"] == "kept" and "mic" not in rows[1]
    assert "turn" not in path.read_text()


def test_the_numbers_reach_the_transcriber_from_the_socket(held_reply, monkeypatch) -> None:
    env = held_reply("")
    got: list[dict | None] = []

    async def transcribe(pcm, sample_rate, *, minecraft=False, mic=None):
        got.append(mic)
        return ""

    monkeypatch.setattr(stt, "transcribe", transcribe)
    no_clip: list[dict] = []
    monkeypatch.setattr(stt, "note_no_clip", no_clip.append)
    with _open(env) as ws:
        for mic in (MIC, None):
            turn = str(uuid.uuid4())
            ws.send_json({"type": "voice_start", "turn_id": turn, "sample_rate": 16000})
            ws.send_bytes(b"\x01\x00" * 8000)
            ws.send_json({"type": "voice_end", "turn_id": turn, **({"mic": mic} if mic else {})})
            _ended(ws, turn)
        ws.send_json({"type": "voice_cancel", "mic": {"listened_ms": 60000, "peak_prob": 0.2}})
        ws.send_json({"type": "voice_cancel"})
        ws.send_json({"type": "voice_end"})
        _receive_until(ws, lambda f: f["type"] == "error")
    assert got == [MIC, None]
    assert no_clip == [{"listened_ms": 60000, "peak_prob": 0.2}]


@pytest.mark.parametrize("mic", [{"speech_level": 7}, {"device": "Someone's buds"}, {"choice": "other"}, "loud"])
def test_numbers_that_make_no_sense_never_cost_what_was_said(mic) -> None:
    frame = chat_ws_message_adapter.validate_json(json.dumps({"type": "voice_end", "mic": mic}))
    assert frame.type == "voice_end" and frame.mic is None
