"""One page per person (PLAN_MEMORY_SIMPLE.md, step 2): the one module that writes what she knows about someone, and
the one that reads it whole. A page is short lines (``page_lines``), each changed on its own:

- **Basics** ("Nora lives in Porto."): looking back's first call (services/memory_writer.py) and the owner's
  corrections, at once (services/long_term_memory.py).
- **Understanding** ("They go quiet when they're stressed."): looking back's second call
  (services/conversation_review.py).

**How a line changes.** Its old wording stays behind it (``history``). Older words never overwrite newer ones
(``said_at``: a look back may read messages from before a correction already made). A pinned line never changes, and
one that was let go is never written again.

**A disagreement** is one line with both sides: "Ana says Nora lives in Lisbon; Theo says Nora lives in Porto. I
don't know which." Each side is kept apart (who, their words, when, the message) and code builds the sentence, so
erasing someone or letting go takes one side out cleanly. It stays until a message settles it: the newest claim
never wins for being newest.

**Whose it is.** Each source says who sent it (``by``); ``tellers`` is everyone a line rests on. ``strip`` takes some
of them out of a line: what only they told her goes, what someone else told her too stays.

Every writer runs in its caller's transaction, under the user's memory lock (``lock``). Whether two lines say the
same thing, or disagree, is a model's judgement, never this module's.
"""
from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db.models import MemoryEntity, PageLine
from app.schemas.long_term_memory import MemoryCandidate

log = logging.getLogger(__name__)

SHOWN = 20  # basics always shown of someone she's with
NAMED_SHOWN = 10  # ...of someone only named
HISTORY_KEPT = 10  # earlier wordings behind a line
SOURCES_KEPT = 20  # messages a line rests on, newest kept
BASICS, UNDERSTANDING = "basics", "understanding"
DONT_KNOW = "I don't know which."
_WORD = re.compile(r"\w+")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(when: datetime | None) -> datetime | None:
    if when is None:
        return None
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)


def _plain(text: str | None) -> str:
    return " ".join((text or "").split())


def _same(a: str | None, b: str | None) -> bool:
    return _plain(a).rstrip(".").casefold() == _plain(b).rstrip(".").casefold()


def _embed(text: str) -> list[float] | None:
    from app.services.long_term_memory import _embedding

    return _embedding(text)


def lock(db: Session, user_id: uuid.UUID) -> None:
    db.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"memory:{user_id}"))))


# --------------------------------------------------------------------------- #
# Who a line rests on
# --------------------------------------------------------------------------- #


def _id(value) -> uuid.UUID | None:
    return uuid.UUID(str(value)) if value else None


def tellers(line: PageLine) -> set[uuid.UUID]:
    """Everyone whose words this line rests on as it stands."""
    if line.sides:
        return {i for s in line.sides for i in (_id(s.get("who")), _id(s.get("by"))) if i is not None}
    out = {i for s in line.sources or [] if (i := _id(s.get("by"))) is not None}
    if line.told_by_entity_id is not None:
        out.add(line.told_by_entity_id)
    return out


def cited(source: dict | None, by: uuid.UUID | None) -> dict | None:
    """A source as a line keeps it: the message, and who sent it (None: her)."""
    return {**source, "by": str(by) if by else None} if source else None


def _add_sources(have: Iterable[dict] | None, new: Iterable[dict]) -> list[dict]:
    out = list(have or [])
    for source in new:
        out = [s for s in out if s != source] + [source]
    return out[-SOURCES_KEPT:]


def _basis(entity_id: uuid.UUID, told_by: uuid.UUID | None) -> str:
    return "saw" if told_by is None else "said" if told_by == entity_id else "told"


# --------------------------------------------------------------------------- #
# Both sides of a disagreement
# --------------------------------------------------------------------------- #


def side(who: uuid.UUID | None, says: str, *, by: uuid.UUID | None, at: datetime | None, source: dict | None,
         instead: bool = False) -> dict:
    """One side: ``who`` holds it, ``by`` told her (the same person unless someone quoted them). ``instead``: they
    changed what they said themselves, so it takes their earlier side's place."""
    return {"who": str(who) if who else None, "by": str(by) if by else None, "says": _plain(says),
            "at": _aware(at).isoformat() if at else None, "source": source, **({"instead": True} if instead else {})}


def _side_at(s: dict) -> datetime | None:
    return _aware(datetime.fromisoformat(s["at"])) if s.get("at") else None


def _name(db: Session, user_id: uuid.UUID, who: uuid.UUID | None) -> str:
    from app.services import memory_entities

    if who is None:
        return "I"
    if who == user_id:
        return "The user"
    entity = db.get(MemoryEntity, who)
    if entity is None:
        return "Someone"
    return entity.name or memory_entities.label(entity)


def compose(db: Session, user_id: uuid.UUID, sides: list[dict]) -> str:
    """The sentence, from the sides. The same person twice is told apart by when they said it."""
    counts: dict[str | None, int] = {}
    for s in sides:
        counts[s.get("who")] = counts.get(s.get("who"), 0) + 1
    parts = []
    for s in sides:
        name, at = _name(db, user_id, _id(s.get("who"))), _side_at(s)
        verb = "saw" if name == "I" else "says"
        if counts[s.get("who")] > 1 and at is not None:
            verb = f"{'saw' if name == 'I' else 'said'} on {at:%d %b %Y}"
        parts.append(f"{name} {verb} {_plain(s['says']).rstrip('.')}")
    return "; ".join(parts) + f". {DONT_KNOW}"


def _merge(sides: list[dict], new: list[dict]) -> list[dict]:
    out = list(sides)
    for s in new:
        if s.get("instead"):
            out = [o for o in out if o["who"] != s["who"]]
        kept = {k: v for k, v in s.items() if k != "instead"}
        if not any(o["who"] == s["who"] and _same(o["says"], s["says"]) for o in out):
            out.append(kept)
    out.sort(key=lambda s: s.get("at") or "")
    return out


# --------------------------------------------------------------------------- #
# Changing a line
# --------------------------------------------------------------------------- #


def _remember(line: PageLine, reason: str, **more) -> None:
    """Keep the wording a line is about to lose, with whom it rested on."""
    entry = {"content": line.content, "status": line.status, "revision": line.revision,
             "told_by": str(line.told_by_entity_id) if line.told_by_entity_id else None, "basis": line.basis,
             "sources": list(line.sources or []), "sides": list(line.sides) if line.sides else None,
             "said_at": _aware(line.said_at).isoformat() if line.said_at else None,
             "replaced_at": _now().isoformat(), "reason": reason, **{k: v for k, v in more.items() if v is not None}}
    line.history = [entry, *(line.history or [])][:HISTORY_KEPT]


def _say(line: PageLine, content: str) -> None:
    line.content = _plain(content)
    line.embedding = _embed(line.content)
    line.revision = (line.revision or 0) + 1


def _evidence(db: Session, line: PageLine, sources: Iterable[dict], role: str) -> None:
    from app.services import memory_manager

    for source in sources:
        if "app" in source:  # a phone message is on its trail only, never a row to point at
            memory_manager.link_target(db, line.user_id, role=role,
                                       source=memory_manager.Source("message", uuid.UUID(source["app"])),
                                       line_id=line.id)


_TIME = ("time_words", "time_start", "time_end", "time_precision", "time_inferred", "time_zone", "time_repeats",
         "time_said_at")


def _set_time(line: PageLine, when: dict, *, clear: bool = False) -> None:
    if when or clear:
        for name in _TIME:
            setattr(line, name, when.get(name, False if name == "time_inferred" else None))


@dataclass(frozen=True)
class Wrote:
    """What became of it: ``new`` / ``changed`` / ``same`` (said again) / ``disputed`` (a side added), or left as it
    was: ``older`` (newer words are there), ``pinned``, ``let_go``, ``open`` (a disagreement nothing settled)."""

    line: PageLine
    how: str

    @property
    def kept(self) -> bool:
        return self.how in ("new", "changed", "same", "disputed")


def _frozen(line: PageLine, said_at: datetime | None) -> str | None:
    if line.let_go_at is not None:
        return "let_go"
    if line.pinned:
        return "pinned"
    newest = _aware(line.said_at)
    return "older" if newest is not None and said_at is not None and said_at < newest else None


def find(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID, key: str | None) -> PageLine | None:
    """The line the writer names the same way, on this person's own page (never someone else's of that name)."""
    if not key:
        return None
    return db.scalar(select(PageLine).where(
        PageLine.user_id == user_id, PageLine.entity_id == entity_id, PageLine.part == BASICS,
        PageLine.normalized_key == key).order_by(PageLine.let_go_at.is_(None).desc(), PageLine.updated_at.desc())
        .limit(1))


def keep(db: Session, user_id: uuid.UUID, candidate: MemoryCandidate, *, entity_id: uuid.UUID,
         existing: PageLine | None, told_by: uuid.UUID | None, basis: str | None, sources: list[dict],
         user_text: str, said_at: datetime, zone: str | None = None, corrects: bool = False) -> Wrote:
    """One basics line: a new one, or ``existing`` said again or changed. ``said_at``: when the newest message it
    rests on was said. ``corrects``: their words say the earlier one was wrong or has changed. Someone else's
    different words with neither that nor the old ones still in them don't replace a line: both sides stay."""
    from app.services import memory_time

    said_at = _aware(said_at)
    content = _plain(candidate.content)
    when = memory_time.ground(candidate.time, user_text=user_text, said_at=said_at, zone=zone, role="any")
    if existing is None:
        line = PageLine(id=uuid.uuid4(), user_id=user_id, entity_id=entity_id, part=BASICS, kind=candidate.kind,
                        normalized_key=candidate.normalized_key or None, content=content, embedding=_embed(content),
                        importance=candidate.importance, confidence=candidate.confidence, status="known",
                        historical=bool(candidate.historical), told_by_entity_id=told_by,
                        basis=basis or _basis(entity_id, told_by), sources=_add_sources([], sources),
                        said_at=said_at, history=[], revision=1)
        _set_time(line, when)
        db.add(line)
        db.flush()
        _evidence(db, line, sources, "origin")
        return Wrote(line, "new")
    line = existing
    if _same(line.content, content) and line.let_go_at is None:
        line.sources = _add_sources(line.sources, sources)
        line.said_at = max(filter(None, (_aware(line.said_at), said_at)))
        _evidence(db, line, sources, "support")
        db.flush()
        return Wrote(line, "same")
    frozen = _frozen(line, said_at)
    if frozen is not None:
        return Wrote(line, frozen)
    if line.sides:
        return Wrote(line, "open")
    if line.source == "user" and told_by != user_id:
        corrects = False  # the owner wrote it: only their own new words replace it
    extends = set(_WORD.findall(line.content.casefold())) <= set(_WORD.findall(content.casefold()))
    if told_by not in tellers(line) and tellers(line) and not corrects and not extends:
        return dispute(db, line, [side(told_by, content, by=told_by, at=said_at,
                                       source=sources[-1] if sources else None)])
    _remember(line, "correction" if corrects else "restated")
    _say(line, content)
    line.kind, line.importance, line.confidence = candidate.kind, candidate.importance, candidate.confidence
    line.historical = bool(candidate.historical) or (line.historical and not corrects)
    line.told_by_entity_id, line.basis = told_by, basis or _basis(line.entity_id, told_by)
    # What it says now rests on the new words alone when they replaced the old; else on both.
    line.sources = _add_sources([] if corrects else line.sources, sources)
    line.said_at = said_at
    _set_time(line, when, clear=corrects)
    db.flush()
    _evidence(db, line, sources, "correction" if corrects else "restated")
    return Wrote(line, "changed")


def keep_request(db: Session, user_id: uuid.UUID, *, entity_id: uuid.UUID, key: str, content: str,
                 sources: list[dict], said_at: datetime) -> PageLine | None:
    """What someone asked of her, in their words, on their page and always shown with them (a request for space).
    None when it's there already."""
    lock(db, user_id)
    if find(db, user_id, entity_id, key) is not None:
        return None
    line = PageLine(id=uuid.uuid4(), user_id=user_id, entity_id=entity_id, part=BASICS, kind="constraint",
                    normalized_key=key, content=_plain(content), importance=0.95, confidence=1.0, status="known",
                    told_by_entity_id=entity_id, basis="said", always_shown=True, sources=_add_sources([], sources),
                    said_at=_aware(said_at), history=[], revision=1)
    line.embedding = _embed(line.content)
    db.add(line)
    db.flush()
    return line


def corrections(db: Session, user_id: uuid.UUID, since: datetime, message_ids: Iterable[uuid.UUID]) -> list[dict]:
    """The owner's corrections made in these messages or after ``since``, oldest first, from behind the lines they
    changed."""
    asked, out = {str(m) for m in message_ids}, []
    for line in db.scalars(select(PageLine).where(PageLine.user_id == user_id,
                                                  PageLine.history.contains([{"reason": "correction"}]))):
        for entry in line.history:
            at = entry.get("corrected_at")
            if entry.get("reason") == "correction" and at and (
                    datetime.fromisoformat(at) >= _aware(since) or (entry.get("by_source") or {}).get("app") in asked):
                out.append({"at": datetime.fromisoformat(at), "line": line, **entry})
    return sorted(out, key=lambda c: c["at"])


def new_dispute(db: Session, user_id: uuid.UUID, *, entity_id: uuid.UUID, kind: str, key: str | None,
                importance: float, sides: list[dict]) -> PageLine | None:
    """A disagreement about something she had no line for (None when there's only one side to it)."""
    sides = _merge([], sides)
    if len(sides) < 2:
        return None
    line = PageLine(id=uuid.uuid4(), user_id=user_id, entity_id=entity_id, part=BASICS, kind=kind,
                    normalized_key=key or None, content=compose(db, user_id, sides), importance=importance,
                    confidence=0.5, status="known", told_by_entity_id=None, basis="told", sides=sides, history=[],
                    sources=_add_sources([], [s["source"] for s in sides if s["source"]]),
                    said_at=max((a for s in sides if (a := _side_at(s))), default=None), revision=1)
    line.embedding = _embed(line.content)
    db.add(line)
    db.flush()
    _evidence(db, line, line.sources, "origin")
    return line


def dispute(db: Session, line: PageLine, new: list[dict]) -> Wrote:
    """Someone says otherwise and nothing settles it: the line keeps both sides."""
    if line.let_go_at is not None or line.pinned:
        return Wrote(line, "let_go" if line.let_go_at is not None else "pinned")
    if line.sides:
        before = list(line.sides)
    else:
        sources = list(line.sources or [])
        before = [side(line.told_by_entity_id, line.content, by=line.told_by_entity_id, at=line.said_at,
                       source=sources[-1] if sources else None)]
        # ``instead`` is for a side of a disagreement: here it would be a plain change, which ``keep`` makes.
        new = [{k: v for k, v in s.items() if k != "instead"} for s in new]
    sides = _merge(before, new)
    if sides == before or len(sides) < 2:
        return Wrote(line, "open" if line.sides else "same")
    _remember(line, "disagreement")
    line.sides = sides
    line.told_by_entity_id, line.basis = None, "told"
    sources = [s["source"] for s in new if s["source"]]
    line.sources = _add_sources(line.sources, sources)
    line.said_at = max((a for s in sides if (a := _side_at(s))), default=line.said_at)
    _say(line, compose(db, line.user_id, sides))
    db.flush()
    _evidence(db, line, sources, "support")
    return Wrote(line, "disputed")


def settle(db: Session, line: PageLine, content: str, *, told_by: uuid.UUID | None, sources: list[dict],
           said_at: datetime, reason: str = "settled", was: str | None = None, now: str | None = None,
           words: str | None = None) -> Wrote:
    """How it stands, on a message that says so: a disagreement's end, or the owner's correction (``was`` / ``now``: the
    values it changed; ``words``: the owner's). A simple line again, with what it said before behind it."""
    said_at = _aware(said_at)
    frozen = _frozen(line, said_at)
    if frozen is not None:
        return Wrote(line, frozen)
    if not line.sides and _same(line.content, content):
        return Wrote(line, "same")
    _remember(line, reason, was=was, now=now, words=words, corrected_at=said_at.isoformat() if reason == "correction" else None,
              by_source=sources[-1] if sources else None)
    line.sides = None
    _say(line, content)
    line.told_by_entity_id, line.basis = told_by, _basis(line.entity_id, told_by)
    line.sources = _add_sources([], sources)
    line.said_at, line.confidence, line.historical = said_at, 1.0, False
    _set_time(line, {}, clear=True)
    db.flush()
    _evidence(db, line, sources, "correction")
    return Wrote(line, "changed")


# --------------------------------------------------------------------------- #
# Understanding
# --------------------------------------------------------------------------- #


def add_note(db: Session, user_id: uuid.UUID, *, entity_id: uuid.UUID, kind: str, status: str, text: str,
             evidence: str | None, sources: list[dict], said_at: datetime | None) -> PageLine:
    line = PageLine(id=uuid.uuid4(), user_id=user_id, entity_id=entity_id, part=UNDERSTANDING, kind=kind,
                    status=status, content=_plain(text), evidence=evidence or None, told_by_entity_id=None,
                    basis="saw", sources=_add_sources([], sources), said_at=_aware(said_at), history=[], revision=1)
    line.embedding = _embed(line.content)
    db.add(line)
    db.flush()
    _evidence(db, line, sources, "basis")
    return line


def rewrite_note(db: Session, line: PageLine, *, status: str, text: str, evidence: str | None, sources: list[dict],
                 said_at: datetime | None) -> bool:
    """False when it isn't hers to change: pinned, the owner's, or let go."""
    if line.pinned or line.source == "user" or line.let_go_at is not None:
        return False
    _remember(line, "rewritten")
    if not _same(line.content, text):
        _say(line, text)
    line.status, line.evidence = status, evidence or line.evidence
    line.sources = _add_sources(line.sources, sources)
    line.said_at = max(filter(None, (_aware(line.said_at), _aware(said_at))), default=None)
    db.flush()
    _evidence(db, line, sources, "basis")
    return True


def remove_note(db: Session, line: PageLine) -> bool:
    if line.pinned or line.source == "user" or line.let_go_at is not None:
        return False
    db.delete(line)
    db.flush()
    return True


# --------------------------------------------------------------------------- #
# Taking someone's words out: letting go, erasing
# --------------------------------------------------------------------------- #


def _strip_sides(sides: list[dict], group: set[uuid.UUID]) -> list[dict]:
    return [s for s in sides if not {_id(s.get("who")), _id(s.get("by"))} & group]


def _from_side(entity_id: uuid.UUID, s: dict) -> dict:
    """What a line says when one side is all that's left of it."""
    by = _id(s.get("by"))
    return {"content": _plain(s["says"]).rstrip(".") + ".", "sides": None, "told_by": by,
            "basis": _basis(entity_id, by), "sources": [s["source"]] if s.get("source") else [], "said_at": _side_at(s)}


def _strip(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID, state: dict, group: set[uuid.UUID]) -> dict | None:
    """One wording (a line's, or one behind it) without what these people told her; None when nothing is left."""
    if state["sides"]:
        left = _strip_sides(state["sides"], group)
        if len(left) == len(state["sides"]):
            return state
        if not left:
            return None
        if len(left) == 1:
            return _from_side(entity_id, left[0])
        return {"content": compose(db, user_id, left), "sides": left, "told_by": None, "basis": "told",
                "sources": [s["source"] for s in left if s.get("source")],
                "said_at": max((a for s in left if (a := _side_at(s))), default=None)}
    sources = [s for s in state["sources"] if _id(s.get("by")) not in group]
    others = [i for s in sources if (i := _id(s.get("by"))) is not None]
    if state["told_by"] in group:
        if not others:
            return None
        return {**state, "sources": sources, "told_by": others[-1], "basis": _basis(entity_id, others[-1])}
    if state["sources"] and not others and state["told_by"] is None and len(sources) < len(state["sources"]):
        return None  # something she came to see only from their words
    return {**state, "sources": sources}


def _state(line: PageLine) -> dict:
    return {"content": line.content, "sides": line.sides, "told_by": line.told_by_entity_id, "basis": line.basis,
            "sources": list(line.sources or []), "said_at": _aware(line.said_at)}


def _entry_state(entry: dict) -> dict:
    return {"content": entry["content"], "sides": entry.get("sides"), "told_by": _id(entry.get("told_by")),
            "basis": entry.get("basis") or "told", "sources": list(entry.get("sources") or []),
            "said_at": datetime.fromisoformat(entry["said_at"]) if entry.get("said_at") else None}


def _entry(entry: dict, state: dict) -> dict:
    return {**{k: v for k, v in entry.items() if k not in ("was", "now", "words", "by_source")},
            "content": state["content"], "sides": state["sides"], "basis": state["basis"],
            "told_by": str(state["told_by"]) if state["told_by"] else None, "sources": state["sources"],
            "said_at": state["said_at"].isoformat() if state["said_at"] else None}


def strip(db: Session, line: PageLine, group: set[uuid.UUID]) -> bool:
    """Take what these people told her out of a line and out of the wordings behind it. What someone else told her
    too stays; when only their words held it up, it goes back to the newest wording that rests on someone else.
    False when nothing of it is left (the caller deletes it, or lets it go)."""
    history, changed = [], False
    for entry in line.history or []:
        was = _entry_state(entry)
        left = _strip(db, line.user_id, line.entity_id, was, group)
        if left is None:
            changed = True
        elif left != was or _id((entry.get("by_source") or {}).get("by")) in group:
            history.append(_entry(entry, left))
            changed = True
        else:
            history.append(entry)
    now = _strip(db, line.user_id, line.entity_id, _state(line), group)
    back = now is None and bool(history)
    if back:
        now, history = _entry_state(history[0]), history[1:]
    if now is None:
        return False
    if changed or back:
        line.history = history
    if now["content"] != line.content:
        _say(line, now["content"])
        if back:
            _set_time(line, {}, clear=True)  # its time was read from the words that went
    line.sides, line.told_by_entity_id, line.basis = now["sides"], now["told_by"], now["basis"]
    line.sources, line.said_at = now["sources"], now["said_at"]
    db.flush()
    return True


def let_go(db: Session, line: PageLine, *, by: uuid.UUID, source: dict, group: set[uuid.UUID] | None,
           now: datetime | None = None) -> PageLine | None:
    """Let a line go: kept, not brought up. ``group`` None: the owner asked, the whole line. Else whose words it may
    cover: only the part that rests on them alone; their side of a shared line becomes a line of its own that's let
    go, and the rest stays. Returns the line let go, or None when there's nothing it may cover."""
    if line.let_go_at is not None:
        return None
    now = now or _now()
    if group is not None and not tellers(line) <= group:
        theirs = [s for s in line.sides or [] if _id(s.get("by")) in group]
        if not theirs:
            return None  # someone else told her too: not theirs to take back
        last = _from_side(line.entity_id, theirs[-1])
        apart = PageLine(id=uuid.uuid4(), user_id=line.user_id, entity_id=line.entity_id, part=line.part,
                         kind=line.kind, normalized_key=line.normalized_key, content=last["content"],
                         importance=line.importance, confidence=line.confidence, status=line.status,
                         told_by_entity_id=last["told_by"], basis=last["basis"], sources=last["sources"],
                         said_at=last["said_at"], history=[], revision=1)
        apart.embedding = _embed(apart.content)
        db.add(apart)
        strip(db, line, {i for s in theirs if (i := _id(s.get("by"))) is not None})
        line = apart
    line.let_go_at, line.let_go_by, line.let_go_source = now, by, source
    db.flush()
    return line


def erase_person(db: Session, user_id: uuid.UUID, entity_id: uuid.UUID) -> int:
    """Everything about someone and everything known only from them, gone (the owner's privacy switch): their page,
    and their words in everyone else's. A shared line keeps the other side. Returns how many lines went."""
    gone = 0
    for line in db.scalars(select(PageLine).where(PageLine.user_id == user_id).with_for_update()):
        if line.entity_id == entity_id:
            db.delete(line)
            gone += 1
            continue
        touched = entity_id in tellers(line) or any(
            str(entity_id) in (e.get("told_by"), (e.get("by_source") or {}).get("by"),
                               *(s.get("by") for s in e.get("sources") or []),
                               *(v for s in e.get("sides") or [] for v in (s.get("who"), s.get("by"))))
            for e in line.history or [])
        if touched and not strip(db, line, {entity_id}):
            db.delete(line)
            gone += 1
    db.flush()
    return gone


# --------------------------------------------------------------------------- #
# The owner's hand (the System page)
# --------------------------------------------------------------------------- #


def get(db: Session, user_id: uuid.UUID, line_id: uuid.UUID) -> PageLine | None:
    return db.scalar(select(PageLine).where(PageLine.id == line_id, PageLine.user_id == user_id).with_for_update())


def edit(db: Session, line: PageLine, content: str) -> bool:
    """The owner rewords a line. A basics line still changes when they tell her something new. Never one on her own
    page: what she thinks is hers (PLAN_HER_LIFE.md)."""
    from app.services import people

    content = _plain(content)
    if not content or people.is_self(line.user_id, line.entity_id):
        return False
    if not line.sides and _same(line.content, content):
        return True
    _remember(line, "edited")
    line.sides = None
    _say(line, content)
    line.source, line.status = "user", "known"
    line.told_by_entity_id, line.basis, line.sources = line.user_id, _basis(line.entity_id, line.user_id), []
    line.said_at = _now()
    _set_time(line, {}, clear=True)
    db.flush()
    return True


def pin(db: Session, line: PageLine, pinned: bool) -> bool:
    from app.services import people

    if people.is_self(line.user_id, line.entity_id):
        return False
    line.pinned = pinned
    db.flush()
    return True


# --------------------------------------------------------------------------- #
# Reading a page
# --------------------------------------------------------------------------- #


def live(now: datetime | None = None):
    """What's in front of her: not let go, not expired."""
    return (PageLine.let_go_at.is_(None)) & or_(PageLine.expires_at.is_(None), PageLine.expires_at > (now or _now()))


def must_respect(line: PageLine) -> bool:
    """What holds whatever the topic: a request for space, an allergy, a hard boundary."""
    return bool(line.always_shown) or line.kind == "constraint"


def _order(line: PageLine):
    # Nothing here depends on recent use: the page stays the same from turn to turn, so the prompt stays cached.
    return (not must_respect(line), line.historical, -line.importance, line.created_at, str(line.id))


def basics(db: Session, user_id: uuid.UUID, entity_ids: Iterable[uuid.UUID], *,
           limit: int | None = SHOWN) -> list[PageLine]:
    """The basics of one person (a ``people.linked`` set) she always sees: what must be respected first, all of it,
    then the most important, up to ``limit`` (None: all)."""
    ids = list(entity_ids)
    if not ids:
        return []
    rows = sorted(db.scalars(select(PageLine).where(
        PageLine.user_id == user_id, PageLine.entity_id.in_(ids), PageLine.part == BASICS, live())), key=_order)
    if limit is None:
        return rows
    return rows[:max(limit, sum(1 for r in rows if must_respect(r)))]


def notes(db: Session, user_id: uuid.UUID, entity_ids: Iterable[uuid.UUID],
          kinds: tuple[str, ...] = ("talk", "person"), *, let_go: bool = False) -> list[PageLine]:
    """Her understanding of these people, the owner's own words and the pinned first. ``let_go``: only those let go."""
    ids = list(entity_ids)
    if not ids:
        return []
    return list(db.scalars(select(PageLine).where(
        PageLine.user_id == user_id, PageLine.entity_id.in_(ids), PageLine.part == UNDERSTANDING,
        PageLine.kind.in_(kinds), PageLine.let_go_at.is_not(None) if let_go else live())
        .order_by(PageLine.source.desc(), PageLine.pinned.desc(), PageLine.created_at, PageLine.id)))


def text(db: Session, line: PageLine) -> str:
    """A basics line as she reads it on a page: the line, who told her when it wasn't the person themselves, and
    when. Nothing that changes from day to day."""
    from app.services import memory_time

    extra = []
    if line.told_by_entity_id not in (None, line.entity_id, line.user_id) and not line.sides:
        extra.append(f"{_name(db, line.user_id, line.told_by_entity_id)} told you")
    if line.historical:
        extra.append("how things were, not how they are now")
    span = memory_time.span(line)
    if span is not None:
        said = f" said on {_aware(span.said_at):%d %b %Y}" if span.said_at else ""
        extra.append(f'"{span.words}"{said}')
    return line.content + (f" ({'; '.join(extra)})" if extra else "")


def count(db: Session, user_id: uuid.UUID, entity_ids: Iterable[uuid.UUID]) -> int:
    return db.scalar(select(func.count()).select_from(PageLine).where(
        PageLine.user_id == user_id, PageLine.entity_id.in_(list(entity_ids)), PageLine.part == BASICS, live())) or 0


def nearest(lines: list[PageLine], query: str, limit: int) -> list[PageLine]:
    """Up to ``limit`` of these lines: all when they fit, else the ones always shown and then the closest in meaning
    to ``query`` (by importance when meaning can't be read just now)."""
    from app.services.long_term_memory import _cosine

    if len(lines) <= limit:
        return lines
    ranked = sorted(lines, key=_order)
    first, rest = ranked[:min(SHOWN, limit)], ranked[min(SHOWN, limit):]
    vector = _embed(query[-8000:]) if query.strip() else None
    if vector is not None:
        rest.sort(key=lambda line: _cosine(vector, line.embedding), reverse=True)
    return first + rest[:limit - len(first)]


__all__ = ["PageLine", "Wrote", "lock", "tellers", "cited", "side", "compose", "find", "keep", "keep_request",
           "new_dispute",
           "dispute", "settle", "add_note", "rewrite_note", "remove_note", "strip", "let_go", "erase_person", "get",
           "edit", "pin", "live", "must_respect", "basics", "notes", "text", "count", "nearest"]
