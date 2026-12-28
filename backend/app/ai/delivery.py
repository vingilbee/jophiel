"""How she says it: the notes she writes for her own voice inside a spoken reply (pure).

``[[voice: quiet, a little worried]]`` holds for the words after it until the next one, ``[[sound: laugh]]`` is a
sound made there. Free words, her choice: no list of feelings, and nothing in code picks one. They are taken out
where her words leave the model (``app/ai/chat.py``), so what is stored, shown, pushed and remembered is only the
words; the voice gets them as events beside the text, in order.
"""
from __future__ import annotations

import re

VOICE_PROMPT = """\

## How you sound

Your voice can carry how you mean something. [[voice: ...]] sets how the words after it are said, until the next \
one: the feeling, the pace, how loud, in a few plain words of your own. [[sound: ...]] makes a sound right there: \
laugh, sigh, cough or clears throat. They only shape the sound: they're never shown or read out, and they aren't \
kept, so your earlier replies show none. Words with no note before them come out in your usual voice, sweet, \
gentle and playful, whatever they say. That voice suits ordinary \
talk; it does not suit everything you say."""

# The sounds the voice makes reliably; another word there would be read out loud.
SOUNDS = {"laugh": "laugh", "laughs": "laugh", "laughing": "laugh", "chuckle": "laugh", "chuckles": "laugh",
          "giggle": "laugh", "giggles": "laugh", "sigh": "sigh", "sighs": "sigh", "cough": "cough",
          "coughs": "cough", "clears throat": "clears throat", "clear throat": "clears throat"}
NOTE_CHARS = 160
# Stands for a sound inside the text on its way to the voice: one private-use character each, so cutting the reply
# into pieces keeps it where she put it.
SOUND_MARKS = {name: chr(0xE000 + i) for i, name in enumerate(dict.fromkeys(SOUNDS.values()))}
_MARKS = {mark: name for name, mark in SOUND_MARKS.items()}

_MARKER = re.compile(r"\[\[\s*(voice|sound)\s*:\s*([^\[\]\n]*?)\s*\]\]", re.IGNORECASE)
_OPENING = re.compile(r"\[\[\s*(?:voice|sound)\s*:", re.IGNORECASE)
_MAY_OPEN = re.compile(r"\[(?:\[\s*(?:v(?:o(?:i(?:ce?)?)?)?|s(?:o(?:u(?:nd?)?)?)?)?\s*)?$", re.IGNORECASE)


def sound_of(value: str) -> str | None:
    """The sound she named, however she put it ("happy laugh", "sighs softly")."""
    words = " ".join(re.findall(r"[a-z]+", value.lower()))
    return next((sound for name, sound in SOUNDS.items() if re.search(rf"\b{name}\b", words)), None)


class Notes:
    """Splits a streamed reply into her words and her notes. ``feed`` / ``end`` give events: ``token`` (words) and
    ``delivery`` (``voice`` or ``sound``). A marker split across tokens is held back; one never finished is dropped,
    never shown."""

    def __init__(self) -> None:
        self._held = ""
        self._after_space = True  # the words so far end in a space (or there are none): a marker leaves no second one
        self._eat = False

    def feed(self, text: str) -> list[dict]:
        self._held += text
        events: list[dict] = []
        while (m := _MARKER.search(self._held)) is not None:
            self._words(events, self._held[:m.start()])
            self._held = self._held[m.end():]
            self._eat = self._after_space
            kind, value = m.group(1).lower(), " ".join(m.group(2).split())[:NOTE_CHARS]
            if kind == "voice" and value:
                events.append({"type": "delivery", "voice": value})
            elif kind == "sound" and (sound := sound_of(value)) is not None:
                events.append({"type": "delivery", "sound": sound})
        opened = _OPENING.search(self._held)
        if opened is not None:
            rest = self._held[opened.start():]
            self._words(events, self._held[:opened.start()])
            broken = "\n" in rest or len(rest) > NOTE_CHARS + 40
            self._held = rest.partition("\n")[2] if broken else rest
            return events
        partial = _MAY_OPEN.search(self._held)
        cut = partial.start() if partial else len(self._held)
        self._words(events, self._held[:cut])
        self._held = self._held[cut:]
        return events

    def end(self) -> list[dict]:
        events: list[dict] = []
        if _OPENING.search(self._held) is None:
            self._words(events, self._held)
        self._held = ""
        return events

    def _words(self, events: list[dict], text: str) -> None:
        if self._eat:
            text = text.lstrip(" ")
        if text:
            self._eat = False
            self._after_space = text[-1].isspace()
            events.append({"type": "token", "content": text})


def words_only(text: str) -> str:
    notes = Notes()
    return "".join(e["content"] for e in [*notes.feed(text), *notes.end()] if e["type"] == "token")


def without_sounds(piece: str) -> str:
    return "".join(c for c in piece if c not in _MARKS)


def with_sounds(piece: str) -> str:
    """Marks as Breeze's own tags ("(laugh)")."""
    return "".join(f" ({_MARKS[c]}) " if c in _MARKS else c for c in piece)
