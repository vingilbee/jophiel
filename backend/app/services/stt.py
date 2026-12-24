"""Speech-to-text for voice turns, via the OpenAI audio API.

The browser captures 16-bit mono PCM (no container -- an AudioWorklet has no
encoder). The transcription API needs a recognized audio format, so the raw
frames get a wav header here rather than shipping an encoder to the client.

Kept deliberately thin: one utterance in, one string out. Endpointing is the
client's job (VAD), so by the time audio arrives here the turn is already known
to be complete.
"""

from __future__ import annotations

import io
import json
import logging
import math
import re
import time
import wave
from functools import lru_cache
from pathlib import Path

from app.core.config import get_settings

# Guard rails around what we'll pay to transcribe. The client's VAD caps
# utterances well below this; these catch a stuck mic or a malicious client.
MIN_UTTERANCE_SECONDS = 0.25
MAX_UTTERANCE_SECONDS = 60.0
logger = logging.getLogger(__name__)

# `language="en"` is only a hint to the gpt-4o transcribe models: a short,
# quiet clip ("wait" over the tail of the assistant's own voice) can still come
# back as 喂 or 웨이, and the agent then answers in that language. A prompt
# biases the model far more strongly than the language code does.
# No example phrases and no names in it: in noise these models fall back on the
# prompt's words. Seen 2026-12-22 on a bus: every "Jofy" / "Jophiel" of the trip
# was invented, never said. Her name, when it is said, is spelled by fix_name.
TRANSCRIBE_PROMPT = "The speaker is talking in English."
# While the user plays Minecraft: game words the model would otherwise hear as
# everyday ones ("sheep" as "ship", "creeper" as "keeper"). Only nouns, and no
# command words or names, for the reasons above; a transcript made of nothing
# but these words is treated as an echo and dropped.
MINECRAFT_WORDS = (
    "sheep", "wool", "bed", "creeper", "zombie", "skeleton", "spider", "enderman",
    "pickaxe", "crafting table", "furnace", "torch", "cobblestone", "oak logs",
    "planks", "iron", "diamond", "village", "cave", "Nether",
)
MINECRAFT_PROMPT = (
    "The speaker is talking in English while playing Minecraft, so they may "
    "mention " + ", ".join(MINECRAFT_WORDS) + "."
)
_PROMPT_WORDS = {w for phrase in MINECRAFT_WORDS for w in phrase.lower().split()} | {
    "and", "the", "a", "an", "of", "or",
}
# A transcript sharing this many words in a row with a prompt is the prompt read
# back (seen live: "The speaker is talking in English while playing Minecraft,
# so they may mention sheep, ..." and "context: ### The speaker is ..."). A
# shorter run is an echo only when it is the whole transcript ("in English.").
_ECHO_RUN = 4
# A transcript that opens with a bare label and a colon ("context:", "prompt:")
# is the request read back, not speech. A time ("10:30") is not a label.
_LABEL = re.compile(r"^\s*[A-Za-z]+\s*:(?!\d)")
# How sure the transcriber was, from its own token log-probabilities: a measure
# of the audio, never of the words. Until a probe has set it (a week of
# var/stt.jsonl outside), nothing is dropped for it: None records only.
MIN_MEAN_PROBABILITY: float | None = None
TRACE = Path("var/stt.jsonl")
# Her name ("Jo-fy-el") and nickname ("Jofy") spelled the way the transcriber
# guesses them. Only spellings that aren't English words, so a real "jovial" is
# never rewritten.
_NAME_VARIANTS = re.compile(
    r"\bjo[\s-]?(?:ph|f|ff)(?:i|y|ee|ie)[\s-]?(?:e|ie)?l+e?\b", re.IGNORECASE,
)
_NICKNAME_VARIANTS = re.compile(r"\bjo(?:ph|f|ff)(?:y|ie|ey|ee)\b", re.IGNORECASE)
# whisper-1 enforces `language` strictly, so it is the retry when the primary
# model still returns another script. Slower, but only paid in that rare case.
FALLBACK_MODEL = "whisper-1"
# The retry for a clip whose transcript was only the request read back: what was said is
# still in the audio. Asked without a prompt, so there is nothing to read back (also when
# it is the primary model itself that read it back). Measured
# 2026-12-24 on 90 recorded sentences and 45 clips of room noise: this model never read
# the request back and answered nothing to the noise. gpt-4o-transcribe without its
# prompt, instead, invented words in other languages for both.
ECHO_RETRY_MODEL = "gpt-transcribe"
# Han, kana, and Hangul. A transcript mostly in these scripts is a language
# mis-detection for this English-only assistant, not something the user said.
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")


class STTError(Exception):
    """Transcription failed in a way the caller should surface to the user."""


@lru_cache(maxsize=1)
def _client(api_key: str | None):
    """One client per process, so each utterance reuses a warm HTTPS
    connection instead of paying a new TLS handshake on the critical path."""
    from openai import AsyncOpenAI

    return AsyncOpenAI(api_key=api_key)


def pcm_to_wav(pcm: bytes, sample_rate: int, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)  # 16-bit
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


async def transcribe(
    pcm: bytes, sample_rate: int, *, minecraft: bool = False, mic: dict | None = None,
) -> str:
    """Transcribe one complete utterance of 16-bit mono PCM.

    Returns "" for audio too short to be speech, so a stray VAD trigger is a
    no-op turn rather than an error the user has to see. ``minecraft``: the
    user is playing, so game words are expected. ``mic``: what the phone measured
    while recording it (numbers only), written on the clip's trace row.
    """
    settings = get_settings()

    seconds = len(pcm) / 2 / max(sample_rate, 1)
    if seconds < MIN_UTTERANCE_SECONDS:
        return ""
    if seconds > MAX_UTTERANCE_SECONDS:
        raise STTError(f"Utterance too long ({seconds:.0f}s).")

    try:
        client = _client(settings.openai_api_key)
    except ImportError as e:  # pragma: no cover
        raise STTError("The openai package is not installed.") from e

    audio = pcm_to_wav(pcm, sample_rate)

    prompt = MINECRAFT_PROMPT if minecraft else TRANSCRIBE_PROMPT
    model = settings.stt_model
    text, probs = await _create(client, model, audio, prompt=prompt)
    if is_wrong_script(text) and model != FALLBACK_MODEL:
        logger.warning("STT returned non-English script; retrying with %s", FALLBACK_MODEL)
        model = FALLBACK_MODEL
        text, probs = await _create(client, model, audio, prompt=prompt)
    outcome = _judge(text, probs)
    retried = outcome == "echo"
    if retried:
        logger.warning("STT echoed its prompt; retrying with %s", ECHO_RETRY_MODEL)
        try:
            text, probs = await _create(client, ECHO_RETRY_MODEL, audio, prompt=None)
        except STTError:
            pass  # as before the retry existed: an echo is silence
        else:
            model = ECHO_RETRY_MODEL
            outcome = _judge(text, probs)
    _trace({
        "at": time.time(), "model": model, "seconds": round(seconds, 2), "minecraft": minecraft,
        "tokens": len(probs), **confidence(probs), "outcome": outcome,
        **({"retried": "echo"} if retried else {}),
        **({"mic": mic} if mic else {}),
    })
    if outcome != "kept":
        return ""
    return fix_name(text)


def _judge(text: str, probs: list[float]) -> str:
    if not text:
        return "empty"
    if is_wrong_script(text):
        # Still not English: better to hear nothing than to switch languages.
        return "wrong_script"
    if is_prompt_echo(text):
        return "echo"
    mean = confidence(probs).get("mean_p")
    if MIN_MEAN_PROBABILITY is not None and mean is not None and mean < MIN_MEAN_PROBABILITY:
        return "unsure"
    return "kept"


def confidence(probs: list[float]) -> dict:
    """Mean and lowest token probability of a transcript; nothing when the model gave none (whisper-1)."""
    if not probs:
        return {}
    return {"mean_p": round(sum(probs) / len(probs), 4), "min_p": round(min(probs), 4)}


def note_no_clip(mic: dict) -> None:
    """The mic was open a while and was closed with no clip: what it heard."""
    _trace({"at": time.time(), "outcome": "no_clip", "mic": mic})


def _trace(row: dict) -> None:
    """Numbers only: never the transcript."""
    try:
        TRACE.parent.mkdir(parents=True, exist_ok=True)
        with TRACE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:  # noqa: BLE001 - a count is never worth a turn
        pass


def fix_name(text: str) -> str:
    """Write her name as Jophiel and her nickname as Jofy, however the
    transcriber spelled them."""
    return _NICKNAME_VARIANTS.sub("Jofy", _NAME_VARIANTS.sub("Jophiel", text))


def _runs(words: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


_PROMPT_TEXTS = tuple(" ".join(re.findall(r"[a-z]+", p.lower())) for p in (TRANSCRIBE_PROMPT, MINECRAFT_PROMPT))
_PROMPT_RUNS = set().union(*(_runs(p.split(), _ECHO_RUN) for p in _PROMPT_TEXTS))


def is_prompt_echo(text: str) -> bool:
    """True when a transcript is the model reading its prompt back on
    near-silent audio: several game-prompt words and nothing else, a stretch of
    the prompt's own sentence, the whole transcript a piece of it, a label and
    a colon, or no word or number at all ("###"). One word ("Sheep.") is a real
    answer and is kept."""
    if _LABEL.match(text) or not any(c.isalnum() for c in text):
        return True
    words = re.findall(r"[a-z]+", text.lower())
    if len(words) >= 3 and all(w in _PROMPT_WORDS for w in words):
        return True
    if _runs(words, _ECHO_RUN) & _PROMPT_RUNS:
        return True
    return len(words) >= 2 and any(f" {' '.join(words)} " in f" {p} " for p in _PROMPT_TEXTS)


def is_wrong_script(text: str) -> bool:
    """True when most letters are CJK/Hangul, i.e. the language was misheard."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    return sum(1 for c in letters if _CJK.match(c)) * 2 > len(letters)


async def _create(client, model: str, audio: bytes, *, prompt: str | None) -> tuple[str, list[float]]:
    """The transcript and, from the gpt models, each token's probability (whisper-1 gives none)."""
    extra: dict = {"include": ["logprobs"]} if model != FALLBACK_MODEL else {}
    if prompt:
        extra["prompt"] = prompt
    try:
        result = await client.audio.transcriptions.create(
            model=model,
            file=("utterance.wav", audio, "audio/wav"),
            # The assistant is English-only; see TRANSCRIBE_PROMPT for why
            # this alone isn't enough.
            language="en",
            **extra,
        )
    except Exception as e:  # openai raises a family of errors; treat alike
        logger.exception("Speech transcription failed")
        raise STTError("Transcription failed.") from e
    probs = []
    for token in getattr(result, "logprobs", None) or []:
        logprob = getattr(token, "logprob", None)
        if logprob is not None:
            probs.append(math.exp(logprob))
    return (getattr(result, "text", "") or "").strip(), probs
