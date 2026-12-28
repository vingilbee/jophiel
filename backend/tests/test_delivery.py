"""Her notes for her own voice (app/ai/delivery.py): out of the words everywhere, in order for the voice."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.ai import delivery
from app.core.config import get_settings
from app.services import tts
from db_support import database, db_env  # noqa: F401
from test_voice_barge_in import voice_turn  # noqa: F401

REPLY = ("[[voice: very excited, fast]] No way! [[sound: laughs]] I knew you'd get it! "
         "[[voice: warm, proud]] You worked so hard for this.")
WORDS = "No way! I knew you'd get it! You worked so hard for this."


def _events(text, size):
    notes = delivery.Notes()
    out = []
    for i in range(0, len(text), size):
        out += notes.feed(text[i:i + size])
    return [*out, *notes.end()]


@pytest.mark.parametrize("size", [1, 2, 3, 7, 500])
def test_notes_come_out_of_the_words_however_the_reply_is_cut(size):
    events = _events(REPLY, size)
    assert "".join(e["content"] for e in events if e["type"] == "token") == WORDS
    assert [e.get("voice") or e["sound"] for e in events if e["type"] == "delivery"] == [
        "very excited, fast", "laugh", "warm, proud"]


@pytest.mark.parametrize("size", [1, 5, 500])
def test_what_isnt_a_note_stays_and_a_broken_one_is_never_shown(size):
    def words(text):
        return "".join(e["content"] for e in _events(text, size) if e["type"] == "token")

    for plain in ("a[0] and [[1, 2]] and [link](x)", "[[sticker:yum]] hi", "ends with ["):
        assert words(plain) == plain
    assert words("Hi. [[voice: sad") == "Hi. "
    assert words("Hi. [[sound: explosion]]You.") == "Hi. You."
    assert words("Hi. [[voice: never closed\nNext line.") == "Hi. Next line."


def test_the_worker_says_each_part_as_noted_and_stores_only_the_words(voice_turn, db_env, monkeypatch):  # noqa: F811
    from app.db.models import ChatMessage
    from app.workers import chat as chat_worker

    said = []

    async def stream(*, messages, context, **_):
        for event in _events(REPLY, 4):
            yield event

    async def speak(text, report=None, note=None):
        said.append((note, delivery.with_sounds(text).strip()))
        yield b"\x01\x00" * 160

    monkeypatch.setattr(get_settings(), "tts_engine", "breeze")
    monkeypatch.setattr(chat_worker, "stream_chat", stream)
    monkeypatch.setattr(chat_worker.tts_service, "synthesize", speak)
    result = voice_turn()
    assert [note for note, _ in said] == ["very excited, fast", "warm, proud"]
    assert "(laugh)" in said[0][1] and said[1][1] == "You worked so hard for this."
    assert not any(e["type"] == "delivery" or "[[" in str(e.get("content")) for e in result["events"])
    with db_env.db() as db:
        reply = db.scalar(select(ChatMessage).where(ChatMessage.turn_id == uuid.UUID(result["turn_id"]),
                                                    ChatMessage.role == "assistant"))
    assert reply.content == WORDS
    spans = [(e["text_start"], e["text_end"]) for e in result["events"] if e["type"] == "audio_segment"]
    assert WORDS[:spans[0][1]].endswith("get it!") and spans[-1][1] == len(WORDS)


def test_a_stored_message_is_cut_where_its_notes_stand(monkeypatch):
    monkeypatch.setattr(get_settings(), "tts_engine", "breeze")
    notes, text = [], ""
    for event in _events(REPLY, 500):
        if event["type"] == "token":
            text += event["content"]
        else:
            notes.append({**event, "at": len(text)})
    pieces = tts.SpokenReply.read(text, notes)
    assert [note for _, note in pieces] == ["very excited, fast", "warm, proud"]
    assert "(laugh)" in delivery.with_sounds(pieces[0][0])
    assert tts.SpokenReply.read(WORDS) and all(note is None for _, note in tts.SpokenReply.read(WORDS))


def test_a_sound_is_known_however_she_puts_it():
    assert [delivery.sound_of(v) for v in ("happy laugh", "Sighs softly", "clears throat", "explosion", "slaughter")] == [
        "laugh", "sigh", "clears throat", None, None]


def test_only_breeze_is_given_the_sounds(monkeypatch):
    piece = f"No way! {delivery.SOUND_MARKS['laugh']}I knew it!"
    assert " ".join(delivery.with_sounds(tts.breeze_text(piece)).split()) == "No way! (laugh) I knew it!"
    assert delivery.without_sounds(piece) == "No way! I knew it!"


def test_she_is_told_of_it_only_when_that_voice_speaks(monkeypatch):
    from app.ai.context import AgentRuntimeContext
    from app.ai.prompts import build_prompt_parts

    def told(engine, voice):
        monkeypatch.setattr(get_settings(), "tts_engine", engine)
        return "[[voice:" in "".join(build_prompt_parts(AgentRuntimeContext(user_id=uuid.uuid4(), voice=voice)))

    assert told("breeze", True) and not told("breeze", False) and not told("openai", True)
