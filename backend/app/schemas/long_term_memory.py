"""Validated output contract for the memory consolidation model."""
from typing import Literal

from pydantic import BaseModel, Field


_DATE = r"^\d{4}-\d{2}-\d{2}$"
Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class TimeReading(BaseModel):
    """When a memory is about, as the model read the user's words (services/memory_time.py checks it: the
    words must be the user's, the dates must fit the precision, and what can't be placed has no bounds)."""

    words: str = Field(min_length=1, max_length=200)  # copied exactly from the latest USER message
    start: str | None = Field(default=None, pattern=_DATE)  # first day, on the user's calendar
    end: str | None = Field(default=None, pattern=_DATE)  # last day, inclusive
    precision: Literal["day", "days", "week", "month", "season", "year", "unknown", "repeating"]
    year_inferred: bool = False  # the year wasn't said: you chose it ("in December")
    repeats: Literal["daily", "weekly", "monthly"] | None = None  # a schedule ("Thursdays at 7pm")
    weekdays: list[Weekday] = Field(default_factory=list, max_length=7)
    local_time: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


class EntityMention(BaseModel):
    """Who or what a memory is about. ``ref`` is a KNOWN ENTITIES id ("e2") only when the message makes clear
    it's that one; otherwise null, and code keeps it a new one (services/memory_entities.py)."""

    ref: str | None = Field(default=None, max_length=8)
    kind: Literal["person", "pet", "place", "organization", "activity", "thing", "other"]
    name: str | None = Field(default=None, max_length=120)  # "Nora", if the user named them
    relation: str | None = Field(default=None, max_length=120)  # what it is to the user: "sister", "dog"


class MemoryCandidate(BaseModel):
    kind: Literal["fact", "preference", "goal", "constraint", "episode", "plan"]
    normalized_key: str = Field(min_length=3, max_length=255)
    content: str = Field(min_length=3, max_length=1000)
    importance: float = Field(ge=0, le=1)
    confidence: float = Field(ge=0, le=1)
    # One claim (stage 3): who or what it's about, which detail, its value, and in what respect.
    entity: EntityMention | None = None
    attribute: str | None = Field(default=None, max_length=120)  # "name", "lives_in", "dislikes"
    value: str | None = Field(default=None, max_length=300)  # "Pretzel"
    qualifier: str | None = Field(default=None, max_length=200)  # "as a child", "at work"
    historical: bool = False  # how things were, not how they are now
    time: TimeReading | None = None
    # A plan or an episode: who else it involves, and where.
    participants: list[EntityMention] = Field(default_factory=list, max_length=4)
    # A plan: its words, copied exactly from the latest USER message.
    user_words: str | None = Field(default=None, max_length=500)
    # A plan already KNOWN (its key reused): what became of it.
    plan_status: Literal["planned", "happened", "cancelled"] = "planned"


class LineCorrection(BaseModel):
    """The owner explicitly corrects or updates one line of a page (services/long_term_memory.py). Code checks the
    line is one that was shown and the words are theirs."""

    line: str = Field(min_length=1, max_length=12)  # its id as shown ("l4")
    content: str = Field(min_length=3, max_length=1000)  # the whole line as it stands now
    previous: str | None = Field(default=None, max_length=300)  # the value it had
    value: str = Field(min_length=1, max_length=300)  # the value it has now
    user_words: str = Field(min_length=3, max_length=500)  # copied exactly from the latest USER message


class TurnCheck(BaseModel):
    """The per-turn pass: only what must take effect at once, the owner's explicit corrections. Everything else waits
    for the look back (PLAN_MEMORY_SIMPLE.md, step 2)."""

    corrections: list[LineCorrection] = Field(default_factory=list, max_length=4)
