"""Her practice notes as the System page reads and edits them (api/routes/practice.py)."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PracticeNoteOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    surface: str
    place: str
    tool: str | None
    kind: Literal["tool", "strategy", "thing", "talk", "person"]
    status: Literal["known", "to_try"]
    source: Literal["practice", "user"]
    text: str
    evidence: str | None
    revision: int
    pinned: bool
    basis: Literal["seen", "general"] = "seen"
    person_id: uuid.UUID | None = None  # talk / person notes: whom it's about (the people table)
    created_at: datetime
    updated_at: datetime


class PracticeNoteCreate(BaseModel):
    place: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=800)
    tool: str | None = Field(None, max_length=40)
    # strategy: free text on how to play there, read by her planner; thing: what one thing there is and does
    # talk / person: how she is with you and what she knows of you, from her conversation reviews
    # (services/conversation_review.py); always on surface "conversation", place = the owner's id (their row in the
    # people table: PLAN_PEOPLE_P4.md P11; everyone's talk / person notes have place = their person id there)
    kind: Literal["tool", "strategy", "thing", "talk", "person"] = "tool"
    surface: Literal["phone", "conversation"] = "phone"


class PracticeNoteUpdate(BaseModel):
    text: str | None = Field(None, min_length=1, max_length=800)
    status: Literal["known", "to_try"] | None = None
    pinned: bool | None = None  # pin or unpin: a review never changes a pinned note


class PlaceEntryOut(BaseModel):
    """One thing she knows of a place that holds next time (services/place_memory.py)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    world: str
    kind: str
    text: str
    near_id: uuid.UUID | None
    revision: int
    seen_at: datetime


class PlaceLayoutOut(BaseModel):
    """A place she uses, with what she knows of it that holds next time (services/place_memory.py)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    surface: str
    place: str
    her_layout: str
    revision: int
    created_at: datetime
    updated_at: datetime
    entries: list[PlaceEntryOut]


class PlaceLayoutUpdate(BaseModel):
    her_layout: str | None = Field(None, max_length=400)


class PlaceEntryUpdate(BaseModel):
    text: str = Field(min_length=1, max_length=240)
