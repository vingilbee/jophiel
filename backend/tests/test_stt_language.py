"""A misheard language must not reach the agent (it would answer in kind)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.services import stt

PCM = b"\x01\x00" * 16000  # 1s at 16 kHz


@pytest.fixture(autouse=True)
def _trace(tmp_path, monkeypatch):
    path = tmp_path / "stt.jsonl"
    monkeypatch.setattr(stt, "TRACE", path)
    return path


@pytest.mark.parametrize(("text", "wrong"), [
    ("喂", True), ("웨이", True), ("待って", True), ("Wait.", False),
    ("How much protein is in 豆腐?", False), ("", False), ("...", False),
])
def test_is_wrong_script(text: str, wrong: bool) -> None:
    assert stt.is_wrong_script(text) is wrong


def _fake_client(monkeypatch, replies: dict[str, str], logprobs: list[float] | None = None):
    calls: list[dict] = []

    async def create(**kwargs):
        calls.append(kwargs)
        tokens = [SimpleNamespace(token="x", logprob=lp) for lp in logprobs or []]
        return SimpleNamespace(text=replies[kwargs["model"]],
                               logprobs=tokens if "include" in kwargs else None)

    client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)))
    monkeypatch.setattr(stt, "_client", lambda api_key: client)
    return calls


def test_wrong_script_retries_with_whisper(monkeypatch) -> None:
    calls = _fake_client(monkeypatch, {"gpt-4o-mini-transcribe": "喂", "whisper-1": "Wait."})
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-mini-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000)) == "Wait."
    assert [c["model"] for c in calls] == ["gpt-4o-mini-transcribe", "whisper-1"]
    assert all(c["language"] == "en" and c["prompt"] for c in calls)


def test_still_wrong_script_becomes_silence(monkeypatch) -> None:
    _fake_client(monkeypatch, {"gpt-4o-mini-transcribe": "웨이", "whisper-1": "웨이"})
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-mini-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000)) == ""


def test_english_is_not_retried(monkeypatch) -> None:
    calls = _fake_client(monkeypatch, {"gpt-4o-mini-transcribe": "Wait, what about rice?"})
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-mini-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000)) == "Wait, what about rice?"
    assert len(calls) == 1


def test_minecraft_turns_get_the_game_word_prompt(monkeypatch) -> None:
    calls = _fake_client(monkeypatch, {"gpt-4o-mini-transcribe": "We should find a sheep to make a bed."})
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-mini-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000, minecraft=True)) == "We should find a sheep to make a bed."
    assert "Minecraft" in calls[0]["prompt"] and "sheep" in calls[0]["prompt"]
    asyncio.run(stt.transcribe(PCM, 16000))
    assert calls[1]["prompt"] == stt.TRANSCRIBE_PROMPT


@pytest.mark.parametrize(("text", "echo"), [
    ("Sheep, wool, bed, creeper, zombie.", True),
    ("crafting table and furnace", True),
    ("Sheep.", False),  # a real one-word answer
    ("Find a sheep for the bed.", False),
    ("Stop.", False),
    # Seen live: the whole prompt sentence, and with a "context:" header.
    ("The speaker is talking in English while playing Minecraft, so they may mention sheep, wool, bed.", True),
    ("context: ###\nThe speaker is talking in English while playing", True),
    ("The speaker is talking in English.", True),
    # A short piece of the prompt is an echo only when it is the whole transcript.
    ("In English.", True),
    ("the speaker", True),
    ("I'm playing Minecraft.", False),
    ("Talk to me in English please.", False),
    ("He speaker", False),  # not a whole-word piece of the prompt
    # A label and a colon is the request read back, a time is not.
    ("context: something", True),
    ("Prompt: hi", True),
    ("###", True),
    ("10", False),
    ("Wake me at 10:30.", False),
    ("Is it in the cave?", False),
    ("Can you mention the sheep to the speaker later?", False),
])
def test_prompt_echo(text: str, echo: bool) -> None:
    assert stt.is_prompt_echo(text) is echo


def test_echoed_game_prompt_becomes_silence(monkeypatch) -> None:
    _fake_client(monkeypatch, {"gpt-4o-mini-transcribe": "Sheep, wool, bed, creeper, zombie, skeleton.",
                               stt.ECHO_RETRY_MODEL: ""})
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-mini-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000, minecraft=True)) == ""


@pytest.mark.parametrize(("text", "fixed"), [
    ("Hey Jofiel, are you there?", "Hey Jophiel, are you there?"),
    ("Jofy what do you think?", "Jofy what do you think?"),
    ("Jo-fy-el, wait.", "Jophiel, wait."),
    ("jo fee el", "Jophiel"),
    ("Jophie, listen.", "Jofy, listen."),
    ("Hey Joffy", "Hey Jofy"),
    ("jofee?", "Jofy?"),
    ("Joffiel?", "Jophiel?"),
    ("Jophiel.", "Jophiel."),
    # Real words stay as they are.
    ("He was jovial about it.", "He was jovial about it."),
    ("Joe feels fine.", "Joe feels fine."),
    ("Josephine called.", "Josephine called."),
])
def test_fix_name(text: str, fixed: str) -> None:
    assert stt.fix_name(text) == fixed


def test_prompt_has_no_names(monkeypatch) -> None:
    # In noise the model falls back on its prompt: a name there was put in the user's mouth.
    calls = _fake_client(monkeypatch, {"gpt-4o-mini-transcribe": "Jophy, hi."})
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-mini-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000)) == "Jofy, hi."  # a real mention is still spelled
    asyncio.run(stt.transcribe(PCM, 16000, minecraft=True))
    for call in calls:
        assert "jophiel" not in call["prompt"].lower() and "jofy" not in call["prompt"].lower()


def test_logprobs_not_asked_of_whisper(monkeypatch) -> None:
    calls = _fake_client(monkeypatch, {"gpt-4o-transcribe": "喂", "whisper-1": "Wait."}, logprobs=[-0.1])
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-transcribe")
    asyncio.run(stt.transcribe(PCM, 16000))
    assert calls[0]["include"] == ["logprobs"] and "include" not in calls[1]


def test_trace_is_numbers_only(monkeypatch, _trace) -> None:
    import json
    import math

    _fake_client(monkeypatch, {"gpt-4o-transcribe": "Navigate to the boardroom."},
                 logprobs=[math.log(0.9), math.log(0.5)])
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000)) == "Navigate to the boardroom."
    row = json.loads(_trace.read_text().strip())
    assert row["outcome"] == "kept" and row["tokens"] == 2
    assert row["mean_p"] == 0.7 and row["min_p"] == 0.5
    assert "boardroom" not in _trace.read_text().lower()


def test_unsure_transcript_dropped_only_with_a_threshold(monkeypatch, _trace) -> None:
    import math

    _fake_client(monkeypatch, {"gpt-4o-transcribe": "Car."}, logprobs=[math.log(0.2)])
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000)) == "Car."  # no threshold yet: recorded, kept
    monkeypatch.setattr(stt, "MIN_MEAN_PROBABILITY", 0.5)
    assert asyncio.run(stt.transcribe(PCM, 16000)) == ""
    assert _trace.read_text().strip().splitlines()[-1].count('"unsure"') == 1


def test_whisper_without_probabilities_is_kept(monkeypatch) -> None:
    _fake_client(monkeypatch, {"whisper-1": "Okay."})
    monkeypatch.setattr(stt.get_settings(), "stt_model", "whisper-1")
    monkeypatch.setattr(stt, "MIN_MEAN_PROBABILITY", 0.5)
    assert asyncio.run(stt.transcribe(PCM, 16000)) == "Okay."


@pytest.mark.parametrize("echo", ["context:", "The speaker is talking in English.", "###"])
def test_echoed_clip_is_asked_again_without_a_prompt(monkeypatch, _trace, echo) -> None:
    import json

    calls = _fake_client(monkeypatch, {"gpt-4o-transcribe": echo, stt.ECHO_RETRY_MODEL: "Good morning."})
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000)) == "Good morning."
    assert [c["model"] for c in calls] == ["gpt-4o-transcribe", stt.ECHO_RETRY_MODEL]
    assert "prompt" in calls[0] and "prompt" not in calls[1]
    (row,) = [json.loads(line) for line in _trace.read_text().splitlines()]
    assert row["outcome"] == "kept" and row["retried"] == "echo" and row["model"] == stt.ECHO_RETRY_MODEL


def test_the_primary_model_reading_its_prompt_back_is_asked_again_without_it(monkeypatch) -> None:
    calls: list[dict] = []

    async def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(text="context:" if "prompt" in kwargs else "Good morning.", logprobs=None)

    client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)))
    monkeypatch.setattr(stt, "_client", lambda api_key: client)
    monkeypatch.setattr(stt.get_settings(), "stt_model", stt.ECHO_RETRY_MODEL)
    assert asyncio.run(stt.transcribe(PCM, 16000)) == "Good morning."
    assert [c["model"] for c in calls] == [stt.ECHO_RETRY_MODEL] * 2


@pytest.mark.parametrize("again", ["", "context:", "웨이"])
def test_echo_retry_without_words_stays_silence(monkeypatch, again) -> None:
    calls = _fake_client(monkeypatch, {"gpt-4o-transcribe": "context:", stt.ECHO_RETRY_MODEL: again})
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000)) == ""
    assert len(calls) == 2


def test_failed_echo_retry_is_silence_not_an_error(monkeypatch) -> None:
    # The fake has no answer for the retry model: the call raises, as a provider error would.
    _fake_client(monkeypatch, {"gpt-4o-transcribe": "context:"})
    monkeypatch.setattr(stt.get_settings(), "stt_model", "gpt-4o-transcribe")
    assert asyncio.run(stt.transcribe(PCM, 16000)) == ""
