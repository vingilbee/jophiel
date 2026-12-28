"""Turning the agent's reply into Jophiel speech.

Two jobs:

1. Chunking. The agent streams tokens, but TTS needs whole clauses -- feeding it
   word fragments produces garbage prosody. `clause_chunker` accumulates tokens
   and emits at clause boundaries so synthesis for clause N overlaps generation
   of clause N+1.

2. Synthesis. Streams 16-bit mono PCM from the sidecar (tts_sidecar/server.py).

Latency context, measured on the M1: RTF is 0.63 -- synthesis outruns playback,
so once audio starts it never stutters. But time-to-first-chunk is ~1.9s and
flat regardless of length, because it's fixed setup cost. That onset is what the
user experiences as lag, and `pick_filler` is how it gets covered.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import re
import time
import unicodedata
import wave
from collections.abc import AsyncIterator, Iterable
from functools import lru_cache
from pathlib import Path

import httpx

from app.ai import delivery
from app.core.config import get_settings

FILLER_DIR = Path(__file__).resolve().parent.parent / "ai" / "voice" / "fillers"

# Clause-final punctuation. Splitting on these rather than sentence-final ones
# gets audio started sooner on long replies, and GPT-SoVITS handles a clause as
# a prosodic unit fine.
_CLAUSE_END = re.compile(r"[.!?;:,\n]")
# Below this, a clause is too short to synthesize well -- let it accumulate.
_MIN_CLAUSE_CHARS = 12
# Do not wait forever for punctuation. Model output can begin with a long
# sentence or markdown-free explanation; emitting at a word boundary keeps
# time-to-first-speech bounded without feeding TTS broken word fragments.
_MAX_CLAUSE_CHARS = 96
# After the first clause: long enough that its audio covers the next clause's
# setup time (measured ~0.7-1.4 s on the M1, RTF ~0.85 with other load).
_LATER_MIN_CLAUSE_CHARS = 60
_LATER_MAX_CLAUSE_CHARS = 220

def _sample_aligned(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Re-chunk a byte stream so every yielded piece has an even length.

    HTTP chunk boundaries are arbitrary and can split a 16-bit PCM sample in
    half. Each chunk here becomes its own websocket frame downstream, and the
    client does `new Int16Array(frame)` per frame -- an odd-length frame either
    throws (dropping audio) or, worse, shifts every subsequent frame's parity,
    turning the rest of the stream into noise. Carry any leftover odd byte
    forward and prepend it to the next chunk instead.
    """
    async def gen():
        carry = b""
        async for chunk in chunks:
            data = carry + chunk
            if len(data) % 2:
                yield data[:-1]
                carry = data[-1:]
            else:
                yield data
                carry = b""
    return gen()

def clause_chunker(
    min_chars: int = _MIN_CLAUSE_CHARS,
    max_chars: int = _MAX_CLAUSE_CHARS,
    later_min_chars: int = _LATER_MIN_CLAUSE_CHARS,
    later_max_chars: int = _LATER_MAX_CLAUSE_CHARS,
):
    """Accumulate streamed tokens, yielding whole clauses.

    The first clause is short so audio starts soon. Later ones are longer:
    each clause pays ~1 s of fixed sidecar setup before its first byte, and
    clauses are synthesized one after another, so a short clause's audio runs
    out before the next one starts and the reply plays in cut-up pieces.

    Usage:
        feed, flush = clause_chunker()
        for token in stream:
            for clause in feed(token):
                ...
        for clause in flush():
            ...
    """
    buf = ""
    emitted = 0

    def feed(token: str) -> Iterable[str]:
        nonlocal buf, emitted
        buf += token
        while True:
            lo, hi = (min_chars, max_chars) if emitted == 0 else (later_min_chars, later_max_chars)
            # The first boundary that makes a long enough clause. Shorter ones
            # (an abbreviation, a decimal point, a brief phrase) are skipped.
            end = next(
                (m.end() for m in _CLAUSE_END.finditer(buf) if len(buf[: m.end()].strip()) >= lo),
                None,
            )
            if end is None:
                if len(buf) >= hi:
                    split = buf.rfind(" ", 0, hi + 1)
                    if split < lo:
                        split = hi
                    clause = buf[:split].strip()
                    buf = buf[split:].lstrip()
                    if clause:
                        emitted += 1
                        yield clause
                    continue
                return
            clause = buf[:end].strip()
            buf = buf[end:]
            if clause:
                emitted += 1
                yield clause

    def flush() -> Iterable[str]:
        nonlocal buf
        tail = buf.strip()
        buf = ""
        if tail:
            yield tail

    return feed, flush


# Sentence mode (Breeze): the end of a sentence, closing quotes included. What follows decides: more of the same
# sentence ("Hmm... maybe", "3.5") isn't an end, so one at the very end of the buffer waits for the next token.
_SENTENCE_END = re.compile(r"[.!?\u2026]+[\"'\u201d\u2019)\]]*(?=\s+(\S))|\n+")
# A full stop that's part of the word. Not cutting there is always safe: the sentence only comes out longer.
_ABBREVIATION = re.compile(r"(?:\b(?:Mr|Mrs|Ms|Dr|St|Ave|vs|etc|e\.g|i\.e|a\.m|p\.m)|(?:^|\s)\d+)\.$", re.IGNORECASE)
_PHRASE_END = re.compile(r"[,;:\u2014](?=\s)")
_FIRST_SENTENCE_MAX_CHARS = 180
_LATER_SENTENCE_MAX_CHARS = 300


def sentence_chunker(
    min_chars: int = _MIN_CLAUSE_CHARS,
    max_chars: int = _FIRST_SENTENCE_MAX_CHARS,
    later_min_chars: int = _LATER_MIN_CLAUSE_CHARS,
    later_max_chars: int = _LATER_SENTENCE_MAX_CHARS,
):
    """``clause_chunker`` for an engine that reads a whole sentence's shape: only whole sentences, never cut at a
    comma, so a question rises where it ends and a pause is the voice's own. The first piece goes as soon as a
    sentence is complete; later ones gather short sentences up to ``later_min_chars``. A sentence longer than the
    maximum is cut at its last comma, else at a space."""
    buf = ""
    emitted = 0

    def ends(text: str) -> Iterable[int]:
        for m in _SENTENCE_END.finditer(text):
            following = m.group(1)
            if following is not None and (following.islower() or _ABBREVIATION.search(text[: m.end()])):
                continue
            yield m.end()

    def feed(token: str) -> Iterable[str]:
        nonlocal buf, emitted
        buf += token
        while True:
            lo, hi = (min_chars, max_chars) if emitted == 0 else (later_min_chars, later_max_chars)
            end = next((e for e in ends(buf) if len(buf[:e].strip()) >= lo), None)
            if end is None:
                if len(buf) < hi:
                    return
                end = next((m.end() for m in reversed(list(_PHRASE_END.finditer(buf, 0, hi)))
                            if m.end() >= lo), None) or buf.rfind(" ", lo, hi + 1)
                if end < lo:
                    end = hi
            piece, buf = buf[:end].strip(), buf[end:].lstrip()
            if piece:
                emitted += 1
                yield piece

    def flush() -> Iterable[str]:
        nonlocal buf
        tail, buf = buf.strip(), ""
        if tail:
            yield tail

    return feed, flush


def reply_chunker():
    """How a reply is cut for the engine speaking it."""
    return sentence_chunker() if get_settings().tts_engine == "breeze" else clause_chunker()


class SpokenReply:
    """Cuts a reply into ``(piece, note)`` for the voice: her words in pieces, each with how she wants it said
    (``app/ai/delivery.py``). Fed the reply's events in order, or a stored one with ``read``."""

    def __init__(self) -> None:
        self._feed, self._flush = reply_chunker()
        self._note: str | None = None

    def words(self, text: str) -> list[tuple[str, str | None]]:
        return [(piece, self._note) for piece in self._feed(text)]

    def delivery(self, event: dict) -> list[tuple[str, str | None]]:
        if "sound" in event:
            return self.words(delivery.SOUND_MARKS[event["sound"]])
        before = self.end()  # the words before it are said the way they were meant
        self._note = event["voice"]
        return before

    def end(self) -> list[tuple[str, str | None]]:
        return [(piece, self._note) for piece in self._flush()]

    @classmethod
    def read(cls, text: str, notes: Iterable[dict] = ()) -> list[tuple[str, str | None]]:
        """A whole message with her notes beside it, each with the place in the text it stands at (``at``)."""
        spoken, pieces, done = cls(), [], 0
        for note in notes:
            pieces += [*spoken.words(text[done:note["at"]]), *spoken.delivery(note)]
            done = note["at"]
        return [*pieces, *spoken.words(text[done:]), *spoken.end()]


@lru_cache
def _fillers() -> list[dict]:
    manifest = FILLER_DIR / "manifest.json"
    if not manifest.exists():
        return []
    try:
        return json.loads(manifest.read_text())
    except (OSError, json.JSONDecodeError):
        return []


# Measured time-to-first-chunk. A filler shorter than this leaves dead air.
_TARGET_FILLER_SECONDS = 1.5


def pick_filler(min_seconds: float = _TARGET_FILLER_SECONDS) -> tuple[bytes, int] | None:
    """Pre-rendered filler as (pcm_s16le, sample_rate), or None.

    Played the instant the user stops speaking, to cover TTS onset. Returns raw
    PCM (header stripped) so it can go down the same path as streamed audio.

    Chooses at random *among fillers long enough to actually cover the gap* --
    picking uniformly across all of them lands on a 0.8s clip a third of the
    time and leaves a second of silence, which is worse than no filler at all.
    Falls back to the longest available when nothing meets the bar.
    """
    if not get_settings().tts_fillers_enabled:
        return None
    choices = _fillers()
    if not choices:
        return None
    long_enough = [c for c in choices if c.get("seconds", 0) >= min_seconds]
    if long_enough:
        entry = random.choice(long_enough)
    else:
        entry = max(choices, key=lambda c: c.get("seconds", 0))
    path = FILLER_DIR / entry["file"]
    if not path.exists():
        return None
    try:
        with wave.open(str(path), "rb") as w:
            return w.readframes(w.getnframes()), w.getframerate()
    except (OSError, wave.Error):
        return None


class SpeechReport:
    """How one clause's synthesis went, for callers that must know whether it was all said aloud (phone
    pushes skip only what was). ``failed``: the sidecar errored, before or after some audio. ``unreachable``: the
    engine's machine is off or away, so trying the reply's next piece would only keep them waiting."""

    __slots__ = ("failed", "unreachable")

    def __init__(self) -> None:
        self.failed = False
        self.unreachable = False


OPENAI_SAMPLE_RATE = 24000  # the speech API's "pcm": 16-bit signed little-endian mono at 24 kHz, no header
OPENAI_SPEECH_URL = "https://api.openai.com/v1/audio/speech"


def sample_rate() -> int:
    """The rate of the PCM ``synthesize`` yields: announced in ``audio_start`` (the phone plays what it's told)."""
    settings = get_settings()
    if settings.tts_engine == "openai":
        return OPENAI_SAMPLE_RATE
    return BREEZE_SAMPLE_RATE if settings.tts_engine == "breeze" else settings.tts_sample_rate


@lru_cache(maxsize=1)
def _openai_client() -> httpx.AsyncClient:
    # Pooled per event loop and kept alive between clauses (app/ai/openai_http.py): no TLS handshake per clause.
    from app.ai import openai_http
    return openai_http.async_client()


BREEZE_SAMPLE_RATE = 24000  # Breeze's PCM: 16-bit signed little-endian mono at 24 kHz, no header
BREEZE_CONNECT_SECONDS = 3.0  # the laptop asleep or off answers nothing at all: say it as text instead
# The server makes one piece at a time and answers 409 meanwhile (a trip's lines being made, a reply cut off a
# moment ago that it is still letting go of).
BREEZE_BUSY_SECONDS = 20.0
BREEZE_RETRY_SECONDS = 0.05
BREEZE_DROPS = 2  # connections lost before any sound, tried again


@lru_cache(maxsize=1)
def _breeze_client() -> httpx.AsyncClient:
    from app.ai import openai_http
    return openai_http.async_client()


# The breath between two pieces of a reply. Breeze ends a piece almost where its last word does (0-90 ms of quiet,
# measured 2026-12-27) while its own pause at a comma is 150-440 ms, so the next sentence came in on top of the last.
PAUSE_MS = {"?": 550, "\u2026": 550, ".": 420, "!": 420}
PAUSE_MID_SENTENCE_MS = 150


def pause_after(piece: str) -> bytes:
    """The silence to play before whatever follows ``piece``, as PCM at ``sample_rate()``. Only for Breeze: the
    other engines' pieces keep their own."""
    if get_settings().tts_engine != "breeze":
        return b""
    said = delivery.without_sounds(piece).rstrip(" \t\r\n\"')]\u201d\u2019")
    last = "\u2026" if said.endswith("...") else said[-1:]
    return bytes(2 * (BREEZE_SAMPLE_RATE * PAUSE_MS.get(last, PAUSE_MID_SENTENCE_MS) // 1000))


async def ping_breeze() -> None:
    """Keep the way to the laptop open between turns."""
    await _breeze_client().get(f"{get_settings().tts_breeze_url.rstrip('/')}/health",
                               timeout=BREEZE_CONNECT_SECONDS)


def breeze_text(text: str) -> str:
    """A piece of her reply as Breeze should read it. Round brackets are its sound effects ("(laugh)"), so an
    aside in brackets is set off with commas instead; pictures and markup aren't words."""
    text = re.sub(r"\s*\(([^()]*)\)", r", \1,", text)
    text = "".join(c for c in text if unicodedata.category(c) != "So" and c not in "()*`\ufe0f\u200d")
    text = re.sub(r"([.!?;:])\s*,", r"\1", re.sub(r",\s*([,.!?;:])", r"\1", text))
    return re.sub(r"\s+", " ", text).strip().lstrip(",").rstrip(",").strip()


async def _breeze(text: str, report: SpeechReport, note: str | None = None) -> AsyncIterator[bytes]:
    settings = get_settings()
    text = " ".join(delivery.with_sounds(breeze_text(text)).split())
    if not text:
        return
    form = {"text": text, "voice_id": settings.tts_breeze_voice, "cfg_scale": str(settings.tts_breeze_cfg_scale),
            "seed": str(settings.tts_breeze_seed), "instruction": note or settings.tts_breeze_instruction}
    url = f"{settings.tts_breeze_url.rstrip('/')}/v1/audio/speech"
    timeout = httpx.Timeout(settings.tts_timeout_seconds, connect=BREEZE_CONNECT_SECONDS)
    give_up = time.monotonic() + BREEZE_BUSY_SECONDS
    drops = 0
    while True:
        heard = False
        try:
            async with _breeze_client().stream("POST", url, data=form, timeout=timeout) as resp:
                if resp.status_code != 409 or time.monotonic() >= give_up:
                    resp.raise_for_status()
                    async for aligned in _sample_aligned(_chunks(resp)):
                        heard = True
                        yield aligned
                    return
        except (httpx.ConnectError, httpx.ConnectTimeout):
            report.failed = report.unreachable = True
            return
        except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError):
            # A kept connection the other side had let go of, or a reset on the way: ask again, unless some of
            # it was already said (it would be said twice).
            drops += 1
            if heard or drops > BREEZE_DROPS:
                report.failed = True
                return
        except (httpx.HTTPError, OSError):
            report.failed = True
            return
        await asyncio.sleep(BREEZE_RETRY_SECONDS)


async def synthesize(text: str, report: SpeechReport | None = None, note: str | None = None) -> AsyncIterator[bytes]:
    """Stream PCM for `text`, at ``sample_rate()``: from the sidecar, from OpenAI's speech API when
    ``tts_engine`` is "openai", or from Breeze on the GPU laptop when it is "breeze". ``note``: how she wants it said (Breeze only;
    her usual voice without one).

    Yields nothing more if the engine is down or errors -- voice degrades to a
    text-only reply rather than breaking the turn. The stream still ends
    quietly; ``report`` (when given) records that it failed.
    """
    settings = get_settings()
    text = text.strip()
    if settings.tts_engine != "breeze":
        text = delivery.without_sounds(text).strip()
    if not text:
        return

    if settings.tts_engine == "breeze":
        async with contextlib.aclosing(_breeze(text, report or SpeechReport(), note)) as chunks:
            async for chunk in chunks:
                yield chunk
        return

    if settings.tts_engine == "openai":
        if not settings.openai_api_key:
            if report is not None:
                report.failed = True
            return
        request = dict(method="POST", url=OPENAI_SPEECH_URL,
                       headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                       json={"model": settings.tts_openai_model, "voice": settings.tts_openai_voice,
                             "input": text, "response_format": "pcm"},
                       timeout=settings.tts_timeout_seconds)
        try:
            async with _openai_client().stream(**request) as resp:
                resp.raise_for_status()
                async for aligned in _sample_aligned(_chunks(resp)):
                    yield aligned
        except (httpx.HTTPError, OSError):
            if report is not None:
                report.failed = True
        return

    url = f"{settings.tts_sidecar_url.rstrip('/')}/tts"
    try:
        async with httpx.AsyncClient(timeout=settings.tts_timeout_seconds) as client:
            async with client.stream(
                "POST", url, json={"text": text, "streaming": True}
            ) as resp:
                resp.raise_for_status()
                async def raw_chunks():
                    async for chunk in resp.aiter_bytes():
                        if chunk:
                            yield chunk

                async for aligned in _sample_aligned(raw_chunks()):
                    yield aligned
    except (httpx.HTTPError, OSError):
        if report is not None:
            report.failed = True
        return


async def _chunks(resp: httpx.Response) -> AsyncIterator[bytes]:
    async for chunk in resp.aiter_bytes():
        if chunk:
            yield chunk
