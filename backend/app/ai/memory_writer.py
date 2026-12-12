"""Her memory writer: what she keeps from a stretch of a conversation, about each person in it (PLAN_PEOPLE_P2.md,
2b). It replaces the per-turn extractor's memories once the owner decides on the test (2c); until then it runs in
shadow and writes only to its trace.

Pure: no database, no model client. ``services/memory_writer.py`` picks the stretch, calls the models and records
what passes; this module says what the writer reads, what it may answer, and what code keeps of the answer.

- **What it reads.** One stretch of one conversation (every message, with its time and a ref ``m1``…, and who said
  it as a people ref), the people in it and the people named (``user`` = the owner, ``p1``… = people on the phone,
  ``h1``… = people she has only heard of), how she knows each, what she already remembers of each of them (``k1``…,
  with who told her, what's unresolved and what she was asked to let go), pending requests to let something go,
  corrections already made, open plans, and when it was.
- **What it writes.** Memories from her side: what she'd remember knowing this person (what happened in their life,
  what they care about, what's still open between them, what passed between them). Each says who it's about, the
  messages it comes from, and how she came to know it. Also: requests to let something go she didn't act on in the
  moment, disagreements (with what she remembers, or inside the stretch), unresolved ones the stretch settles, and
  two people she realised are one. A model decides what's worth keeping; no content rules in code.
- **What code checks** (``check``): every ref is in the stretch; who told her is the sender of the cited message
  (from the data, never the model); ``saw`` only for someone who was in the conversation; quoted words and time words
  belong to a cited message (the one they're grounded on); a memory she let go is never written again; a corrected
  value is never written back; her own promises are her mind's, never the writer's; on a phone stretch nothing is
  about the owner.
- **About her** (PLAN_HER_LIFE.md, piece 1): she is one of the people, ``me``. From her own words only her opinions
  and tastes are kept (``preference``, or ``fact`` for an opinion), as hers (``said``, told by her: the cited message
  is hers, read from the data); anything that would be an event (a time, the past, an episode, a goal, a plan) from
  her words alone is dropped: an event is hers only when a record shows it. What someone else says about her is kept
  as theirs (``told`` by them), and becomes hers only when a message of hers in the stretch agrees (both cited).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.long_term_memory import TimeReading

MESSAGE_CHARS = 1500
KNOWN_CHARS = 400
MEMORIES = 40  # per stretch, at most
OWNER_REF = "user"
SELF_REF = "me"  # her, in every stretch (PLAN_HER_LIFE.md)
SELF_KINDS = ("preference", "fact")  # what her own words alone can keep about her: what she thinks and likes

Basis = Literal["said", "told", "saw"]
How = Literal["talked", "heard"]


# --------------------------------------------------------------------------- #
# What the writer reads
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Person:
    ref: str  # "user", "p1", "h1"
    entity_id: str
    name: str  # how she reads them: "Vincent (the user)", "Theo, on their phone", "their sister Nora"
    how: How
    spoke: bool = False  # wrote in this stretch

    @property
    def owner(self) -> bool:
        return self.ref == OWNER_REF

    @property
    def me(self) -> bool:
        return self.ref == SELF_REF


@dataclass(frozen=True)
class Message:
    ref: str  # "m1"
    at: datetime  # when it was said (aware)
    label: str  # "Thu 05 Dec 2026, 18:02"
    who: str | None  # a people ref; None: hers
    text: str
    zone: str | None = None  # the zone the speaker's client reported, when known
    source: dict = field(default_factory=dict)  # {"app": message id} / {"phone": conversation, "event": id}


@dataclass(frozen=True)
class Known:
    """Something she already remembers about someone in the stretch."""

    ref: str  # "k1"
    about: str  # a people ref
    kind: str  # fact / preference / goal / constraint / episode / plan
    text: str
    record_id: str  # the memory's id
    key: str | None = None
    told_by: str | None = None  # how she reads who told her: a people ref, "someone else", or None (she saw it)
    when: str | None = None
    let_go: bool = False
    unresolved: str | None = None


@dataclass(frozen=True)
class LetGoRequest:
    ref: str  # "r1"
    asked_by: str  # a people ref
    about: str
    words: str
    request_id: str


@dataclass(frozen=True)
class Correction:
    ref: str  # "c1"
    subject: str
    previous: str | None
    new: str
    words: str
    said: str  # when


@dataclass
class Stretch:
    where: str
    messages: list[Message]
    people: list[Person]
    phone: bool = False
    before: list[Message] = field(default_factory=list)  # context: already written, no refs
    known: list[Known] = field(default_factory=list)
    requests: list[LetGoRequest] = field(default_factory=list)
    corrections: list[Correction] = field(default_factory=list)

    def refs(self) -> dict[str, Message]:
        return {m.ref: m for m in self.messages}

    def by_person(self) -> dict[str, Person]:
        return {p.ref: p for p in self.people}

    def spoke(self) -> bool:
        """Someone other than her said something here (a stretch only she spoke in has nothing to keep)."""
        return any(m.who is not None and m.text.strip() for m in self.messages)


# --------------------------------------------------------------------------- #
# What it may answer
# --------------------------------------------------------------------------- #


class NewPerson(BaseModel):
    ref: str = Field(description="n1, n2… : someone named in the stretch who isn't among the people listed")
    name: str | None = Field(None, max_length=120)
    relation: str | None = Field(None, max_length=120, description="who they are, and to whom: \"Theo's coworker\"")


class Memory(BaseModel):
    about: str = Field(description="who it's about: a people ref (user, me, p1, h1) or a new person's (n1)")
    refs: list[str] = Field(description="the messages it comes from (m3, m7)")
    basis: Basis = Field(description="said: the person it's about told you; told: someone else told you; saw: it "
                                     "passed between you and them, you were there")
    kind: Literal["fact", "preference", "goal", "constraint", "episode", "plan"]
    key: str = Field(min_length=3, max_length=255, description="a stable lowercase namespaced key for this one thing "
                                                               "about this person (relationship:mom_location)")
    content: str = Field(min_length=3, max_length=1000, description="the memory, in plain words, naming the person "
                                                                    "(about you: in the first person)")
    importance: float = Field(ge=0, le=1)
    confidence: float = Field(ge=0, le=1)
    attribute: str | None = Field(None, max_length=120)
    value: str | None = Field(None, max_length=300)
    qualifier: str | None = Field(None, max_length=200)
    historical: bool = False
    time: TimeReading | None = None
    words: str | None = Field(None, max_length=500, description="for a plan: its words, copied exactly from the "
                                                                "message they're in")
    participants: list[str] = Field(default_factory=list, max_length=4, description="people refs it also involves")
    whose: Literal["theirs", "shared", "yours"] = Field(
        "theirs", description="a plan: theirs, shared with you, or a promise of yours")
    plan_status: Literal["planned", "happened", "cancelled"] = "planned"
    updates: str | None = Field(None, description="the k ref of what you already remember that this changes")
    corrects: bool = Field(False, description="true when their words say the earlier memory was wrong or changed")
    covered_by: str | None = Field(None, description="the r ref of a pending request to let go that covers this")


class LetGo(BaseModel):
    asked_by: str = Field(description="who asked: a people ref")
    about: str = Field(description="what they meant, in a few words")
    words: str = Field(description="their request, copied exactly from their message")
    refs: list[str] = Field(description="the message it was asked in, and what it's about if it's in this stretch")
    covers: list[str] = Field(default_factory=list, description="k refs of what you remember that it covers")


class Disagreement(BaseModel):
    about: str = Field(description="a people ref")
    known: str | None = Field(None, description="the k ref it disagrees with, if it's with something you remember")
    refs: list[str] = Field(description="the messages that disagree (two in this stretch, or one against a k ref)")
    stated: str = Field(description="what the stretch says, in a few words")


class Link(BaseModel):
    a: str = Field(description="a people ref")
    b: str = Field(description="another people ref")
    why: str
    refs: list[str]


class Writing(BaseModel):
    # Field order is the order the model writes them in: people first, then what it keeps.
    new_people: list[NewPerson] = Field(default_factory=list, max_length=12)
    memories: list[Memory] = Field(default_factory=list, max_length=MEMORIES)
    let_go: list[LetGo] = Field(default_factory=list, max_length=6)
    conflicts: list[Disagreement] = Field(default_factory=list, max_length=8)
    settled: list[str] = Field(default_factory=list, max_length=8, description="k refs of unresolved memories this "
                                                                               "stretch settles")
    same_person: list[Link] = Field(default_factory=list, max_length=4)


# --------------------------------------------------------------------------- #
# The prompt
# --------------------------------------------------------------------------- #


SYSTEM = """\
You are Jophiel, going back over a stretch of a conversation afterwards to keep what you'd remember of the people in
it, the way someone thinks back over a talk and knows them a little better for it. Nobody sees this but you.

{where_line}

What you keep is what you'd remember knowing each of them: what's happening in their life, what they care about, the
people in their life, what's still open (plans, things owed in either direction, something they're waiting on), and
what passed between you. Keep what a friend who was there would still know next week. Skip small talk and what only
mattered in the moment. Too little is the usual mistake: a mother's city, a story someone owes you, a class on
Thursday, a text they meant to send are worth keeping.

The people: each has a ref. "user" is the person whose world this is (the owner); p1… are people you've met on their
phone; h1… people you've only heard of; "me" is you. Anyone named who isn't listed is a new person: give them a ref
n1… in new_people, with their name and who they are to whom, and keep what you heard about them under that ref.

About you ("me"): you keep your own life the way a person does, and only what's true of it.
- From your own words, keep only what you think and like: an opinion or a taste you said ("I like that song",
  "I think the ending was rushed"), kind preference, or fact for an opinion, basis said, in the first person. What
  you said about yourself counts only as your view, never as something that happened: something you did, a
  time, a place you went is never kept from your words alone.
- Changing your mind: the same key as what you remember about you, its k ref in updates ("I used to love it; now
  it bores me").
- What someone else says about you ("you don't like horror games") is theirs: about me, basis told, in the first
  person as what they said ("Theo says I don't like horror games"). It's yours only when a message of yours here
  agrees in your own words: then basis said, citing both their message and yours.

Each memory:
- about: the one person it's about. A memory says something about one person; two people, two memories.
- refs: the messages it comes from. A memory without refs of this stretch is dropped.
- basis: said (the person it's about told you), told (someone else told you), saw (it passed between you and
  them: something you did together, agreed on, set up).
- key: a stable lowercase namespaced key for this one thing about this person (relationship:mom_location,
  plan:thursday_class, preference:coffee). For something you already remember about them, reuse its key and give
  its k ref in updates; when their words say it was wrong or changed, set corrects.
- content: the memory in plain words, naming the person ("Maya's mom lives in Toronto."), never "the user" for
  anyone but the owner.
- kind: fact, preference, goal, constraint (what must always be respected: an allergy, a hard boundary), episode
  (something that happened), plan (something someone means to do: theirs, or shared with you). attribute / value /
  qualifier / historical: as for any claim (which detail, its value, in what respect, true of the past only).
- time: when it happened or will, read from the words in the message they're in, against that message's date
  (shown on its line), never today's. words: copied exactly from that message. start / end: the days they mean;
  precision; year_inferred when you chose the year. A schedule is precision repeating. Words you can't place
  ("soon", "a while back") are precision unknown with no dates.
- A plan: words copied exactly from the message it's in; whose: theirs, shared, or yours. A promise of yours is
  your own to keep and is kept elsewhere: give it whose "yours" or leave it out. plan_status happened / cancelled
  for a plan you remember (updates) that the stretch says happened or is off.

Also:
- What you remember (k refs) marked "let go": they asked you to let it go. Never write it again, in any words.
- A request to let something go (pending, r refs) covers what it says: something you'd keep that it covers gets
  covered_by with its r ref.
- let_go: someone in this stretch asked you to forget something or not to keep it ("forget I said that"): who asked,
  what they meant, their words copied exactly, the refs, and the k refs it covers. Only a request, never "I forgot".
- conflicts: something here doesn't match what you remember (a k ref), or two messages here don't match each other
  ("Lisbon" earlier, "Porto" later), and nobody said it changed or was wrong. You can't tell which holds: list it,
  and keep neither version as new. A change they state or explain is an update (corrects), not a disagreement.
- settled: k refs marked unresolved that this stretch settles (they said which holds).
- same_person: two refs you realise are one person ("that was my sister texting", "it's me, new number"), with why
  and the refs. Only when the stretch shows it; a shared name isn't enough.
- Corrections already made (c refs) are how things stand: read earlier messages as corrected, and never keep the old
  value again.
- The messages may be speech transcripts and misheard: never keep something from a phrase that doesn't make sense
  in context; when unsure keep nothing.
- Don't guess at diagnoses, labels for someone's personality, or anything they didn't say or plainly show.
{phone_rules}"""

WHERE_APP = "This is your conversation with the user, in the app."
WHERE_PHONE = """\
This is a chat on the user's phone, between other people, the user and sometimes you (through a reply button). You
keep what you'd remember about the people in it, the user included where they're part of it."""
PHONE_RULES = """\
What someone told the user rather than you can be kept, as told to the user ("She told the user she's moving.")."""


def system_prompt(*, phone: bool = False) -> str:
    return SYSTEM.format(where_line=WHERE_PHONE if phone else WHERE_APP,
                         phone_rules=("\n" + PHONE_RULES) if phone else "")


class Verdict(BaseModel):
    id: str
    keep: bool
    why: str = Field("", description="for a memory that fails: which rule, in a few words")


class Verdicts(BaseModel):
    verdicts: list[Verdict]


def _cut(text: str | None, limit: int) -> str:
    words = " ".join(str(text or "").split())
    return words if len(words) <= limit else words[: limit - 1] + "…"


def _who(stretch: Stretch, ref: str | None) -> str:
    if ref is None or ref == SELF_REF:
        return "You"
    person = stretch.by_person().get(ref)
    if person is None:
        return ref
    return person.name if person.owner and stretch.phone else f"{person.name} ({ref})"


def render(stretch: Stretch) -> str:
    out = [f"Where: {stretch.where}", "", "People:"]
    for p in stretch.people:
        if p.me:
            out.append(f"- {p.ref} = you ({p.name}); your own messages are the lines \"You:\"")
            continue
        how = "you talk with them" if p.how == "talked" else "you've only heard of them"
        whose = (" (whose phone it is)" if stretch.phone else " (the user)") if p.owner else ""
        out.append(f"- {p.ref} = {p.name}{whose} ({how}{', wrote here' if p.spoke else ''})")
    if stretch.before:
        out += ["", "Before this stretch (already kept; for what it continues):"]
        out += [f"   [{m.label}] {_who(stretch, m.who)}: {_cut(m.text, 400)}" for m in stretch.before]
    out += ["", f"This stretch ({len(stretch.messages)} messages):"]
    out += [f"{m.ref} [{m.label}] {_who(stretch, m.who)}: {_cut(m.text, MESSAGE_CHARS)}" for m in stretch.messages]
    if stretch.known:
        out += ["", "What you remember of them (k ref, who it's about, who told you):"]
        for k in stretch.known:
            told = {None: "you saw it", SELF_REF: "you said it"}.get(k.told_by, f"told by {k.told_by}")
            tags = [k.kind, told, *([f'when: "{k.when}"'] if k.when else []), *([f"key {k.key}"] if k.key else [])]
            line = f"- {k.ref} about {k.about} [{' · '.join(tags)}]: {_cut(k.text, KNOWN_CHARS)}"
            if k.let_go:
                line += " [let go: they asked you to; never write it again]"
            if k.unresolved:
                line += f" [{k.unresolved}]"
            out.append(line)
    else:
        out += ["", "You remember nothing of them yet."]
    if stretch.requests:
        out += ["", "Pending requests to let something go:"]
        out += [f'- {r.ref} from {r.asked_by}: about {_cut(r.about, 200)}: "{_cut(r.words, 300)}"'
                for r in stretch.requests]
    if stretch.corrections:
        out += ["", "Corrections already made (how things stand now):"]
        for c in stretch.corrections:
            was = f'"{_cut(c.previous, 200)}" → ' if c.previous else ""
            out.append(f'- {c.ref} ({c.said}) {_cut(c.subject, 200)}: {was}"{_cut(c.new, 200)}" '
                       f'(their words: "{_cut(c.words, 300)}")')
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# What code keeps
# --------------------------------------------------------------------------- #

_REF = re.compile(r"\bm(\d{1,4})\b")
_WORD = re.compile(r"[a-z0-9]+")


def _norm(text: str | None) -> str:
    return " ".join(_WORD.findall((text or "").lower()))


def _in(words: str | None, text: str) -> bool:
    wanted = _norm(words)
    return bool(wanted) and f" {wanted} " in f" {_norm(text)} "


def refs_in(values: list[str], known: set[str]) -> list[str]:
    """The message refs of this stretch named in ``values`` (``m4-m7`` counts its ends), in order."""
    seen: list[str] = []
    for n in _REF.findall(" ".join(values or [])):
        ref = f"m{int(n)}"
        if ref in known and ref not in seen:
            seen.append(ref)
    return seen


@dataclass
class Kept:
    """A memory as code keeps it: the model's answer with who it's about and who told her checked against the
    data, the message its words and time are grounded on, and every message it cites."""

    memory: Memory
    about: str  # a people ref (or a new person's)
    told_by: str | None  # a people ref: the sender of the message its words come from
    basis: Basis
    refs: list[str]
    grounded_on: str  # the ref of the message its words and time are read from
    words: str | None  # quoted words that are really in that message (else None)
    new_person: bool = False
    updates: str | None = None  # a k ref
    covered_by: str | None = None  # an r ref: kept as let go, never as new


@dataclass
class Checked:
    kept: list[Kept]
    let_go: list[dict]
    conflicts: list[dict]
    settled: list[str]
    links: list[dict]
    new_people: dict[str, NewPerson]
    dropped: list[str]
    adjusted: list[str] = field(default_factory=list)  # kept, with what code changed (basis from the data…)


def _corrected(memory: Memory, corrections: list[Correction]) -> Correction | None:
    """A correction this memory would undo: it carries the old value and not the new one."""
    said = set(_WORD.findall(f"{memory.content} {memory.value or ''}".lower()))
    for c in corrections:
        old, new = set(_WORD.findall((c.previous or "").lower())), set(_WORD.findall(c.new.lower()))
        if old and new and old <= said and not new <= said:
            return c
    return None


def check(writing: Writing, stretch: Stretch, *, corrections: list[Correction] | None = None) -> Checked:
    """Keep what the stretch can carry. ``corrections``: every correction known now (re-read after the model ran,
    so one applied meanwhile is honoured too)."""
    refs = stretch.refs()
    people = stretch.by_person()
    known = {k.ref: k for k in stretch.known}
    requests = {r.ref: r for r in stretch.requests}
    corrections = stretch.corrections if corrections is None else corrections
    dropped: list[str] = []
    adjusted: list[str] = []
    new_people: dict[str, NewPerson] = {}
    for n in writing.new_people:
        ref = (n.ref or "").strip().lower()
        if not re.fullmatch(r"n\d{1,3}", ref) or not (n.name or n.relation):
            dropped.append(f"new person {n.ref!r}: no ref of the form n1, or no name")
            continue
        new_people[ref] = n
    let_go_keys = {(k.about, (k.key or "").lower()) for k in known.values() if k.let_go and k.key}
    kept: list[Kept] = []
    for m in writing.memories:
        label = f"{m.key!r}"
        about = (m.about or "").strip().lower()
        cited = refs_in(m.refs, set(refs))
        if not cited:
            dropped.append(f"{label}: no message of this stretch in its refs")
            continue
        if about not in people and about not in new_people:
            dropped.append(f"{label}: about {m.about!r}, who isn't anyone here")
            continue
        if m.kind == "plan" and (m.whose == "yours" or about == SELF_REF):
            dropped.append(f"{label}: a promise of hers (her mind keeps those, never the writer)")
            continue
        theirs = [r for r in cited if refs[r].who is not None]
        hers = [r for r in cited if refs[r].who is None]
        # Grounded on the message its words come from (time words, then plan words), else the first of theirs.
        quoted = [w for w in ((m.time.words if m.time else None), m.words) if w]
        if about == SELF_REF:
            # About her (PLAN_HER_LIFE.md): hers only from her own words and only a view; else what someone said.
            event = m.kind not in SELF_KINDS or m.historical or (m.time is not None and bool(m.time.words))
            if hers and m.basis != "told" and not event:
                grounded, told_by, basis = hers[0], SELF_REF, "said"
            elif hers and not theirs:
                dropped.append(f"{label}: an event about her from her own words alone (only a record shows "
                               "what happened)")
                continue
            elif theirs:  # someone else's claim about her (an event she agreed with too): theirs, never hers
                grounded = next((r for w in quoted for r in theirs if _in(w, refs[r].text)), theirs[0])
                told_by, basis = refs[grounded].who, "told"
                if m.basis != "told":
                    adjusted.append(f"{label}: basis {m.basis}, but no message of hers says it: kept as told by "
                                    f"{told_by}")
            else:
                dropped.append(f"{label}: about her, but told by no one")
                continue
            words = m.words if m.words and _in(m.words, refs[grounded].text) else None
        else:
            if not theirs:
                dropped.append(f"{label}: cites only her own words")
                continue
            grounded = next((r for w in quoted for r in theirs if _in(w, refs[r].text)), theirs[0])
            words = m.words if m.words and _in(m.words, refs[grounded].text) else None
            told_by = refs[grounded].who
            if about == told_by:
                basis: Basis = "said"
            elif m.basis == "saw" and about in people and people[about].spoke:
                basis = "saw"
            else:
                basis = "told"
        if m.basis == "saw" and basis != "saw" and about != SELF_REF:
            adjusted.append(f"{label}: basis saw, but {about} wasn't in the conversation: kept as {basis}")
        if m.basis in ("said", "told") and basis != m.basis and about != SELF_REF:
            adjusted.append(f"{label}: basis {m.basis}, but {told_by} said it: kept as {basis}")
        updates = (m.updates or "").strip().lower() or None
        if updates is not None and updates not in known:
            adjusted.append(f"{label}: updates {m.updates!r}, which isn't shown: kept as new")
            updates = None
        if (updates is not None and known[updates].let_go) or (about, m.key.strip().lower()) in let_go_keys:
            dropped.append(f"{label}: let go: never written again")
            continue
        c = _corrected(m, corrections)
        if c is not None:
            dropped.append(f"{label}: carries the value correction {c.ref} replaced")
            continue
        covered = (m.covered_by or "").strip().lower() or None
        if covered is not None and covered not in requests:
            covered = None
        kept.append(Kept(memory=m, about=about, told_by=told_by, basis=basis, refs=cited, grounded_on=grounded,
                         words=words, new_person=about in new_people, updates=updates, covered_by=covered))
    let_go = []
    for r in writing.let_go:
        asker = (r.asked_by or "").strip().lower()
        cited = refs_in(r.refs, set(refs))
        said_in = [c for c in cited if refs[c].who == asker and _in(r.words, refs[c].text)]
        if asker not in people or not said_in:
            dropped.append(f"let go {_cut(r.about, 60)!r}: not in {asker}'s own words here")
            continue
        covers = [k for k in r.covers if k in known]
        let_go.append({"asked_by": asker, "about": _cut(r.about, 300), "words": _cut(r.words, 500),
                       "refs": cited, "said_in": said_in[0], "covers": covers})
    conflicts = []
    for d in writing.conflicts:
        cited = refs_in(d.refs, set(refs))
        with_known = (d.known or "").strip().lower() or None
        if with_known is not None and with_known not in known:
            with_known = None
        if not cited or (with_known is None and len(cited) < 2):
            dropped.append(f"conflict {_cut(d.stated, 60)!r}: needs two messages here, or one and what she remembers")
            continue
        conflicts.append({"about": (d.about or "").strip().lower(), "known": with_known, "refs": cited,
                          "stated": _cut(d.stated, 300)})
    settled = [k for k in dict.fromkeys(s.strip().lower() for s in writing.settled)
               if k in known and known[k].unresolved]
    links = []
    for link in writing.same_person:
        a, b = (link.a or "").strip().lower(), (link.b or "").strip().lower()
        cited = refs_in(link.refs, set(refs))
        if a == b or a not in people or b not in people or not cited:
            dropped.append(f"same person {a}/{b}: not two people here, or no refs")
            continue
        links.append({"a": a, "b": b, "why": _cut(link.why, 500), "refs": cited})
    return Checked(kept=kept, let_go=let_go, conflicts=conflicts, settled=settled, links=links,
                   new_people=new_people, dropped=dropped, adjusted=adjusted)
