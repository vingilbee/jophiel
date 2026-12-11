"""Recall by who comes up (PLAN_PEOPLE_P3.md, Q14/Q15).

Shown up front in her moment: the person she's with (on the phone the newest sender: services/mind_phone_scope.py;
in the app chat the owner, whose memories recall already brings) and anyone named in what was just said, with what
she remembers of them and her notes on them. Everyone else comes by search. In a group, members she has no reason to
think of are names only (the conversation lists them; nothing of theirs is put in front of her).

Who is named is a lookup of the names she already keeps for people (their name, earlier names, a phone display
name), as whole words: it finds who came up, it never decides two people are one (services/people.py). What's
shown is a model's to weigh; nothing here judges content.
"""
from __future__ import annotations

import logging
import re
import uuid

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.db.models import EpisodicMemory, MemoryEntity, PhonePerson, SemanticMemory

log = logging.getLogger(__name__)

NAMED_SHOWN = 4  # people named in one moment, at most
MEMORIES_SHOWN = 8  # per person
NOTES_SHOWN = 6  # per person
TEXT_CHARS = 240


def _clean(text: str | None, limit: int = TEXT_CHARS) -> str:
    words = " ".join((text or "").split())
    return words if len(words) <= limit else words[: limit - 1] + "…"


def _names(entity: MemoryEntity, phone: PhonePerson | None) -> set[str]:
    out = [entity.name, *((entity.metadata_ or {}).get("names") or [])]
    if phone is not None:
        out += [phone.display_name, *(phone.names or [])]
    return {" ".join(n.split()).casefold() for n in out if n and len(" ".join(n.split())) >= 2}


def named_in(db: Session, user_id: uuid.UUID, text: str, *, besides: set[uuid.UUID] = frozenset(),
             limit: int = NAMED_SHOWN) -> list[MemoryEntity]:
    """People (not the owner) whose name appears in ``text`` as a whole word, most recently touched first."""
    said = " ".join((text or "").split()).casefold()
    if not said:
        return []
    people = list(db.scalars(select(MemoryEntity).where(
        MemoryEntity.user_id == user_id, MemoryEntity.kind == "person", MemoryEntity.status == "active",
        MemoryEntity.is_owner.is_(False), MemoryEntity.is_self.is_(False)).order_by(MemoryEntity.updated_at.desc()).limit(500)))
    phones = {p.entity_id: p for p in db.scalars(select(PhonePerson).where(
        PhonePerson.entity_id.in_([e.id for e in people])))} if people else {}
    found = []
    for entity in people:
        if entity.id in besides:
            continue
        if any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", said) for name in _names(entity, phones.get(entity.id))):
            found.append(entity)
            if len(found) >= limit:
                break
    return found


def memories(db: Session, user_id: uuid.UUID, entity_ids: set[uuid.UUID], *,
             limit: int = MEMORIES_SHOWN) -> list[str]:
    """What she remembers about these people (a ``linked`` set) or that they told her: active, not let go, most
    important and newest first. Memories always shown with them are read elsewhere (``shown_always``)."""
    if not entity_ids:
        return []
    ids = list(entity_ids)
    rows: list[tuple[float, float, str]] = []
    for model, text_of in ((SemanticMemory, lambda r: r.content), (EpisodicMemory, lambda r: r.summary)):
        query = select(model).where(model.user_id == user_id, model.status == "active", model.let_go_at.is_(None),
                                    or_(model.entity_id.in_(ids), model.told_by_entity_id.in_(ids)))
        if model is SemanticMemory:
            query = query.where(SemanticMemory.always_shown.is_(False))
        for r in db.scalars(query.order_by(model.created_at.desc()).limit(limit * 3)):
            rows.append((float(r.importance or 0.5), r.created_at.timestamp(), _clean(text_of(r))))
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return [text for _, _, text in rows[:limit]]


def notes(db: Session, user_id: uuid.UUID, entity_ids: set[uuid.UUID], *, limit: int = NOTES_SHOWN) -> list[str]:
    """Her talk / person notes on these people (from looking back over conversations with them)."""
    from app.services import people

    return [_clean(n.text, 300) for n in people.note_rows(db, user_id, entity_ids, ("person", "talk"))
            if n.status != "removed"][:limit]


def about(db: Session, user_id: uuid.UUID, entity: MemoryEntity, *, with_notes: bool = True) -> list[str]:
    """One person, as she reads them when they come up: who they are, what she remembers, her notes."""
    from app.services import memory_entities, people

    linked = people.linked(db, user_id, entity.id)
    linked.discard(user_id)
    lines = [f"- {memory_entities.label(entity)}"]
    lines += [f"  - {m}" for m in memories(db, user_id, linked)] or ["  - You remember nothing about them yet."]
    if with_notes:
        found = notes(db, user_id, linked)
        if found:
            lines.append("  - Your notes on them, from looking back over conversations with them:")
            lines += [f"    - {n}" for n in found]
        from app.services import conversation_review

        watch = conversation_review.watch_lines(db, user_id, entity.id)
        if watch:
            lines.append("  - What you're still trying to understand about them:")
            lines += [f"    - {_clean(w, 200)}" for w in watch]
    return lines


def section(db: Session, user_id: uuid.UUID, text: str, *, besides: set[uuid.UUID] = frozenset()) -> list[str]:
    """People named in ``text`` (not ``besides``: the owner and whoever's shown already), each with what she
    remembers of them and her notes: her moment's "WHO COMES UP" lines, or nothing."""
    try:
        found = named_in(db, user_id, text, besides=set(besides) | {user_id})
        if not found:
            return []
        out = ["", "WHO COMES UP (named just now: what you remember of them; anyone else, search your memory)"]
        for entity in found:
            out += about(db, user_id, entity)
        return out
    except Exception:  # noqa: BLE001 - a moment never fails on it; memory search still reaches them
        log.exception("who_comes_up: reading the people named failed")
        return []
