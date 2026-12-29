"""Her conversation reviewer: looking back over a stretch of a conversation, the way a person thinks a talk over
later (PLAN_CONVERSATION_LEARNING.md, 2026-11-30; one reviewer for the app chat and chats on the phone,
PLAN_PEOPLE_P4.md, 2026-12-10). The conversational counterpart of her practice reviewer (app/ai/practice.py).

Pure: no database, no model client. ``services/conversation_review.py`` calls the models and keeps what passes; this module says what a review reads, what it may write back, what's kept, and how her notes read
to her.

- **What it learns from.** One stretch of one conversation, in one shape (``Stretch``): who's there (a label per
  person, the owner by name too), where it is, every message with times and refs (``m1``…), a few messages before
  it, and her own record of each turn in the app (a silence and why, her tools in one line; never a screen). Nothing
  from outside the conversation: no general knowledge about people (the owner's decision, "A").
- **What it's for** (the user's decision, 2026-11-30): understanding, not judging her style. What was going on, what
  they wanted, how they were (from their own words), how what she did landed, what she can't tell yet. How she
  sounds is her prompt's and her model's business.
- **What it writes.** Notes of two kinds, each about one person (``about``): ``person`` (what she's come to
  understand about them) and ``talk`` (something she did with them and what came of it; on the phone only where she
  wrote). Every note cites the messages it came from; a new one is ``to_try`` (seen once). Caps per person: the
  owner's ``NOTES_PER_KIND``, everyone else's ``PERSON_NOTES_PER_KIND``. For the people she talks with there
  (``Stretch.close``: the owner, and anyone she has written to in that chat; P4) up to three lines each on what she's
  still trying to understand about them (``watch``), and questions she'd like answered instead of guesses: the
  reviewer never speaks, she decides whether to ask. One written policy for every note (``POLICY``).
- **How she reads them.** The owner's notes in the standing prompt and their watch lines with every turn; someone
  else's where she's with them or they come up: her own experience to weigh; what they say now comes first.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

KINDS = ("talk", "person")
NOTE_CHARS = 400
NOTE_AIM = 250
EVIDENCE_CHARS = 400
NOTES_PER_KIND = {"talk": 10, "person": 20}  # hers on the owner, held by check(): past it a review merges
PERSON_NOTES_PER_KIND = {"talk": 5, "person": 8}  # hers on anyone else, per person
WATCH_LINES = 3  # per person
WATCH_CHARS = 200
QUESTIONS = 3  # per review
QUESTION_CHARS = 300
MESSAGE_CHARS = 1500  # a message as the reviewer reads it
BEFORE_SHOWN = 6  # messages before the stretch, for what it continues
PAST_SHOWN = 6
HISTORY_SHOWN = 3
REWORDED = 3

Kind = Literal["talk", "person"]
Status = Literal["known", "to_try"]


@dataclass(frozen=True)
class Line:
    """One message of the stretch, or her record of a turn, as the reviewer reads it."""

    ref: str | None  # "m3" for a message; None for a record line
    at: str  # "Nov 30 19:02"
    who: Literal["they", "you", "record"]
    text: str
    message_id: str | None = None
    name: str | None = None  # who wrote, with their label ("Sam (p2)"); None for her own lines
    # What a line on a page keeps of it (services/pages.py): the message, when it was said. Never shown.
    source: dict | None = None
    said_at: datetime | None = None


@dataclass(frozen=True)
class Note:
    id: str
    kind: Kind
    status: Status
    text: str
    source: Literal["practice", "user"] = "practice"
    pinned: bool = False
    evidence: str | None = None
    revision: int = 1
    history: list[dict] = field(default_factory=list)
    updated: str | None = None
    about: str | None = None  # the label of the person it's about (p1)
    # A note of someone linked to a person reviewed (services/people.py): read, never rewritten or removed, and
    # not counted against anyone's caps.
    linked: bool = False

    @property
    def fixed(self) -> bool:
        return self.source == "user" or self.pinned or self.linked


@dataclass(frozen=True)
class Past:
    at: str
    summary: str
    looking_back: str | None = None
    where: str | None = None  # "the app chat", "a chat on the phone"


@dataclass
class Stretch:
    """One stretch of one conversation (the app chat with the owner, or a chat on the owner's phone), the one shape
    both are read in (PLAN_PEOPLE_P4.md P1)."""

    before: list[Line]
    lines: list[Line]
    notes: list[Note] = field(default_factory=list)
    past: list[Past] = field(default_factory=list)
    # Who's here: label -> their row in the people table, and label -> their name. Every note is about one of them.
    people: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    owner: str | None = None  # the owner's label, when they're in it
    # Who she may keep watch lines and questions about (P4): the owner, and anyone she has written to in that chat.
    close: set[str] = field(default_factory=set)
    watch: dict[str, list[str]] = field(default_factory=dict)  # label -> their current lines
    open_questions: dict[str, list[str]] = field(default_factory=dict)  # label -> her open questions about them
    where: str | None = None
    phone: bool = False  # a chat on the owner's phone (the prompt's phone line)
    # What she just wrote down about this stretch, read back as kept: (who it's about, the memory). None: the step
    # that writes it failed (services/chat_look_back.py).
    kept: list[tuple[str, str]] | None = None
    let_go: list[str] = field(default_factory=list)  # what they asked here to be let go, in a few words each

    def refs(self) -> dict[str, Line]:
        return {line.ref: line for line in self.lines if line.ref}

    def caps(self, label: str | None) -> dict[str, int]:
        return NOTES_PER_KIND if label is not None and label == self.owner else PERSON_NOTES_PER_KIND

    def label(self, raw: str | None) -> str | None:
        """A label the model gave, as one of this stretch's people; with one person here, them when it gave none."""
        found = " ".join((raw or "").split()).lower().strip("()[]")
        if found in self.people:
            return found
        for label, name in self.names.items():  # the name instead of the label
            if found and found == " ".join(name.split()).lower():
                return label
        if not found and len(self.people) == 1:
            return next(iter(self.people))
        return None


class NoteChange(BaseModel):
    action: Literal["create", "rewrite", "remove"]
    note: str | None = Field(None, description="the note's id, for rewrite and remove")
    kind: Kind = Field(description="talk: about you with them (something you did and what came of it); person: "
                                   "about them, as these messages showed")
    status: Status = Field("to_try", description="to_try: seen once; known: a later stretch showed it again")
    text: str = Field("", description="the note, first person, plain and specific")
    evidence: str = Field(description="the message refs it comes from (m4, m7) and what happened there")
    about: str | None = Field(None, description="the label of the one person it's about (p1)")


class Watch(BaseModel):
    about: str | None = Field(None, description="the label of the person it's about (p1)")
    text: str = Field(description="something about them you're still trying to understand, one short line, first "
                                  "person")
    evidence: str = Field(description="the message refs in this stretch where it showed (m3, m9), or \"current\" "
                                      "for a line you already had, listed again in the same words")


class Unwatch(BaseModel):
    about: str | None = Field(None, description="the label of the person it was about (p1)")
    text: str = Field(description="the current line, exactly as shown")
    why: str = Field(description="what in this stretch answered it (m4), or that a more important thread needs its "
                                 "slot")


class Question(BaseModel):
    about: str | None = Field(None, description="the label of the person you'd ask (p1)")
    question: str = Field(description="what you'd like to know, as you'd think it (not yet as you'd ask it)")
    why: str = Field(description="what in this stretch you couldn't tell, and what the answer would change")
    messages: list[str] = Field(default_factory=list, description="the message refs it's about (m4, m7)")


class Review(BaseModel):
    # Field order is the order the model writes them in: it looks back before it changes any note.
    summary: str = Field(description="one or two sentences: what this stretch was, between you and them")
    reading: str = Field("", description="what was going on for each of them, what they wanted, how they were, and "
                                         "how what you did landed: each with the refs it comes from, and how sure "
                                         "you are")
    looking_back: str = Field("", description="compared with your earlier stretches and your notes: what this "
                                              "stretch confirmed, what it contradicted, what you understand now that "
                                              "you didn't; the notes written by the user and whether they held")
    watch: list[Watch] = Field(default_factory=list)
    unwatch: list[Unwatch] = Field(default_factory=list)
    changes: list[NoteChange] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)


SYSTEM = """\
You are Jophiel, thinking back over a stretch of a conversation, the way someone replays a conversation
afterwards: to understand the people in it, and what happened between you, a little better. Nobody sees this but
you. You don't speak to anyone here.
{phone}
Who's here is under "Who's here": each person has a label ({labels}), and you are "You". In the stretch, "you" means
you and "they" the person a note is about. Call each person by their name or label; don't guess he or she: use they
unless the conversation shows otherwise.

You get the stretch (every message, with times and refs m1, m2, …), a few messages before it, your record of each
of your turns (when you chose silence and why, what your tools did), your notes so far on the people here, what
you're still trying to understand about them, your earlier looks back at conversations with them, and the questions
you already have open.

[A photo they sent shows: …] is what a photo on that message shows, described by the app: not their words.

Think it over the way a person would, for each person here:
- What was going on? What did they want from this stretch: something done, company, to tell you something, to see
  what you'd do? Did it change along the way?
- How were they? Their mood and energy as their own words show it: plainly let down, pleased, in a hurry, joking,
  tired. Read it from what they wrote and how (length, timing, what they picked up or let go), never from what
  you'd expect people to feel.
- What did you do, and how did it land? Something of yours they picked up, laughed at, came back to; something they
  ignored, corrected, or moved past. When something of theirs didn't work out, what did you do about it? A thanks
  or "that helped" says they were glad of it, not that they wanted it before you offered: what they wanted shows in
  what they asked for and what they picked up.
- Your own part, across the stretch: what you kept doing (asking again, bringing a topic back, one question after
  another, answering a tease in earnest, filling a quiet with offers) and how it landed each time. Read your own
  messages in a row, not only one at a time: a move that's fine once can be the thing that went wrong the third time.
- What happened between you: closer, the same, a small misunderstanding, something left unfinished.
- What don't you understand yet? A silence, a short answer, a change of subject you can't read. Don't fill it with
  a guess.

Don't assume, and don't stop at "I can't tell" either. A person thinking a conversation over forms a first
reading, holds it loosely, and finds out. So:
- A reasonable first reading is a note: mark it as yours ("I think…", "he seemed to…") and name the messages behind
  it. A new note is to_try anyway: later stretches confirm it or drop it.
- What a reading can't settle goes in questions: what you'd like to know and why.
- Every "I can't tell" in your reading ends as one of the two: a guess you keep as a note, or a question.
Questions: at most {questions} in all; only about people marked "you talk with them"; only ones whose answer would
change how you are with them; never one you already have open. You don't ask it here: it becomes a question of
yours, and you decide later whether and when to ask. Give the label of the person you'd ask in about.

Your notes, two kinds, each about one person (give their label in about):
- person: what you've come to understand about them, as these messages showed: what they come to you for, how they
  are when something doesn't work, what they care about, how they talk, what they've said about how they like
  things ("When something of his doesn't work he says so plainly and waits for me to sort it out (m6)."). What
  helped them once belongs in a talk note, with the moment it helped in.
- talk: about you with them: a moment you'll meet again, and what you'll do in it. You read it later in the middle
  of a conversation, so write the moment as you'll see it coming, from what they say or do ("When they say they're
  going after I've already said goodnight", not "when goodbyes run long"), then what you did and what came of it,
  then the move you'll make next time, concrete enough to just do: a one-line reply, a question left out, help you
  wait to be asked for, a thread you bring back or leave, saying nothing at all (you can stay silent). "Respond
  warmly once", "be more careful", "keep it lighter" aren't moves: say what you'd actually do. You answer one
  message at a time, so the moment is one message of theirs and the move is what you do with that message: a rule
  over a whole exchange ("only one goodbye", "stop after a while") is lost when you're answering a single message of
  it; name the message at which the move starts ("when they say they're going again after I've said goodnight").
  When the move is not to answer, write it as that ("I won't reply"): "let it end" or "stop" reads like a closing
  line when you're the one about to write. The move comes from what this person showed in this stretch, not from
  how a helper or a counsellor would answer: reflecting feelings back, an open question, reassurance or a draft are
  moves only where they showed they wanted that. Say the move, not the words: never the line you'd send, which
  would come out the same every time. ("When they say the song didn't start, I asked them to ask again; they
  dropped it (m7-m8). Next time it doesn't start, I'll try again myself before saying anything.")
  Something you did that worked because they asked for it starts from their asking ("When they ask what I'd
  cook…"), never "offer help".
  A talk note that only retells what happened isn't finished: it ends with the move, even when the move is to keep
  doing this.
- How an app, a device or one of your tools works isn't a note, talk or person: which button, which order, what a tool
  does or leaves running, what you'd check before using it. Another look back keeps those. What they mean by the words
  they ask with is about them ("When they say 'lights out' they mean every lamp in the flat").
- Facts about their life (work, names, plans, things they own) are not notes here: your memory keeps those. Notes
  here are about them as a person and about how things go between you.{kept}
- A note is about that person and you with them. Someone else may come into it where they're part of what happened
  ("they wanted to reach {owner}"). What someone told another person rather than you can go in their note, marked as
  such ("she told {owner}…"), so you don't bring it up as if they'd told you.
- Only from this conversation: never a rule about people in general, never a diagnosis of their personality or
  feelings beyond what they said or plainly showed.
- Every note's evidence names the message refs of this stretch it comes from (m4, m7). A note without them is
  dropped. Refs are for evidence only: the note itself is read later, when those refs are gone.
- A new note is to_try: seen once. When a later stretch shows it again, rewrite it as known. When a stretch
  contradicts one, rewrite or remove it: people aren't one thing, and an earlier reading can be wrong.
- One understanding, one note. Before any create, read every note of that kind on that person: if one is about the
  same thing, rewrite it instead. Each person's caps are under "Who's here": past one, merge two of yours into one.
  Don't write a version a note has had before.
- Notes marked as the user's, or pinned by them, are theirs: never rewrite or remove them. In looking_back, say for
  each that applied whether it held and what happened.
- Notes marked "you had it" were in front of you during this stretch. One marked "rewritten N times" keeps changing:
  ask yourself whether you actually understand it yet, or turn it into a question.
- About {aim} characters a note (never over {limit}), first person, plain words.

Before changing any note, fill reading and looking_back.

What you're still trying to understand about someone (watch), only about people marked "you talk with them": at
most {watch} lines a person, about {watch_chars} characters each: the open threads about them that matter most, that
you want to keep in mind whenever you talk with them ("Whether he wants to hear how a game went, or only that it's
done."). Give the label in about. You see them whenever you're with them. A line stays: list every current one
again in exactly the same words (evidence "current"); it leaves when this stretch answers it (list it in unwatch
with what answered it, and keep the answer as a note), or when a more important thread needs its slot. A new line
needs refs of this stretch.

A stretch that was simply what it looked like may need no notes. But when you noticed something about them, or
about how something of yours landed (well or badly), keep it: that's what looking back is for.
"""

PHONE = """
This is a chat on {owner}'s phone, not your conversation with {owner}: where it is and who's there are under
"Where". {owner} may write in it too; "You" are your own replies there (through a reply button). Often you only
watched: then you're learning about them, from how they wrote. A talk note (how you are with someone) only when you
wrote in this chat. In summary, reading and looking_back, say what happened in your own words: never quote their
messages (what's kept of this chat holds none of its text).
"""


# What the first step of the look back left for this one (services/chat_look_back.py).
KEPT = """
- What's under "What you just wrote down about this" is already remembered. A note is for what it means: what it
  shows about them, or about how things go between you, never the same thing said again.
- What's under "What they asked you to let go" is gone for you: nothing you write here says it, hints at what it was
  about, or uses it as an example. That they can ask you to let something go may be a note; what it was may not."""


def system_prompt(*, phone: bool = False, owner: str | None = None) -> str:
    from app.ai.naming import owner as owner_name

    from app.ai.naming import name_people

    who = owner_name(owner)
    return name_people(SYSTEM.format(phone=PHONE.format(owner=who) if phone else "", owner=who, questions=QUESTIONS,
                                     labels="user, p1, p2…", kept=KEPT, aim=NOTE_AIM, limit=NOTE_CHARS, watch=WATCH_LINES, watch_chars=WATCH_CHARS),
                       owner)


POLICY = """\
You check notes Jophiel wrote about the people in a conversation (with her, or a chat on her owner's phone she was
in or watched), before they're kept. Each note is about one person, or her with them, drawn from what happened
there (it may say what she did, what they did or said, what came of it, what to try; someone else may come into it
where they were part of it). A note fails when it:
- states a rule or tendency about people in general, or about a group ("people usually…", "men tend to…",
  "users want…"), rather than about this person;
- puts a fixed label on their personality or mental state ("he is avoidant", "she's insecure"). A loose reading of
  how they seemed in a moment, marked as her guess and tied to what happened ("I think he wanted off the topic"),
  passes.
- is really about how to work an app, a device or a tool of hers (which button, in what order, what it leaves running,
  what she should check or report about it) rather than about the person or how the two of them talk. What someone
  means by the words they ask with is about them, and passes.
Anything else about the people in it passes, private or not: what she knows is hers (what she tells whom is her own
judgement, not this check's).
Judge each note on its own. Answer for every id you were given."""


class Verdict(BaseModel):
    id: str
    keep: bool
    why: str = Field("", description="for a note that fails: which rule, in a few words")


class Verdicts(BaseModel):
    verdicts: list[Verdict]


def _cut(text: str | None, limit: int) -> str:
    words = " ".join(str(text or "").split())
    return words if len(words) <= limit else words[: limit - 1] + "…"


_REF = re.compile(r"\bm(\d{1,4})\b")


def refs_in(text: str, known: set[str]) -> list[str]:
    """The message refs of this stretch a text names, in order (m4-m7 counts its ends)."""
    seen: list[str] = []
    for n in _REF.findall(text or ""):
        ref = f"m{int(n)}"
        if ref in known and ref not in seen:
            seen.append(ref)
    return seen


_REF_NOTES = re.compile(r"\s*\((?:m\d{1,4}(?:\s*[-–,&]\s*m?\d{1,4})*)\)", re.IGNORECASE)


def _text(text: str) -> str:
    """A note as kept: one line, without this stretch's refs (they're gone when it's read)."""
    return " ".join(_REF_NOTES.sub("", text or "").split())


def note_line(note: Note, *, review: bool = False, had: bool = False) -> str:
    whose = "the user's" if note.source == "user" else ("to try" if note.status == "to_try" else "known")
    extra = ""
    if review and had:
        extra += ", you had it"
    if review and note.pinned:
        extra += ", pinned by the user: never rewrite or remove it"
    if review and note.linked:
        extra += ", from someone you linked to them: read only, never rewrite or remove it"
    if review and not note.fixed and note.revision >= REWORDED:
        extra += f", rewritten {note.revision - 1} times"
    return f"- ({whose}{extra}) {note.text}"


def _line(line: Line) -> str:
    if line.who == "record":
        return f"   [{line.at}] ({line.text})"
    who = line.name or ("They" if line.who == "they" else "You")
    return f"{line.ref} [{line.at}] {who}: {_cut(line.text, MESSAGE_CHARS)}"


def _who_line(stretch: Stretch, label: str) -> str:
    caps = stretch.caps(label)
    close = "you talk with them" if label in stretch.close else "you only watched them: notes only"
    return (f"- {label} = {stretch.names.get(label) or 'someone'}"
            + (" (the person whose phone and app this is)" if label == stretch.owner else "")
            + f"; {close}; at most {caps['talk']} talk and {caps['person']} person notes of yours on them")


def render_stretch(stretch: Stretch, *, owner: str | None = None) -> str:
    from app.ai.naming import name_people

    out: list[str] = []
    if stretch.where:
        out.append(f"Where: {stretch.where}")
    out.append("Who's here:")
    out += [_who_line(stretch, label) for label in stretch.people]
    if stretch.before:
        out.append("Before this stretch (already looked back on; for what it continues):")
        out += [f"   [{b.at}] {b.name or ('They' if b.who == 'they' else 'You')}: {_cut(b.text, 400)}"
                for b in stretch.before if b.who != "record"]
    out.append(f"This stretch ({sum(1 for line in stretch.lines if line.ref)} messages):")
    out += [_line(line) for line in stretch.lines]
    if stretch.kept:
        out.append("What you just wrote down about this (already remembered):")
        out += [f"- about {who}: {_cut(text, 400)}" for who, text in stretch.kept]
    if stretch.let_go:
        out.append("What they asked you to let go:")
        out += [f"- {_cut(what, 300)}" for what in stretch.let_go]
    if stretch.past:
        out.append("Your earlier looks back at conversations with them (newest first):")
        for p in stretch.past[:PAST_SHOWN]:
            out.append(f"- {p.at}" + (f" ({p.where})" if p.where else "") + f": {_cut(p.summary, 700)}"
                       + (f" Looking back then: {_cut(p.looking_back, 400)}" if p.looking_back else ""))
    for label, lines in stretch.watch.items():
        if lines:
            out.append(f"What you're still trying to understand about {label} (you saw it whenever you were with "
                       "them):")
            out += [f"- {line}" for line in lines]
    for label, questions in stretch.open_questions.items():
        if questions:
            out.append(f"Questions you already have open about {label} (don't add these again):")
            out += [f"- {_cut(q, QUESTION_CHARS)}" for q in questions]
    if stretch.notes:
        for kind in KINDS:
            mine = [n for n in stretch.notes if n.kind == kind]
            if not mine:
                continue
            out.append(f"Your {kind} notes (id, whom it's about, then the note):")
            for n in mine:
                about = f" [about {n.about}]" if n.about else ""
                out.append(f"- {n.id}{about} {note_line(n, review=True, had=True)[2:]}")
                if not n.fixed:
                    out += [f"    earlier version ({h.get('at') or '?'}): {_cut(h.get('text'), NOTE_CHARS)}"
                            for h in n.history[:HISTORY_SHOWN]]
    else:
        out.append("You have no notes on these people yet.")
    return name_people("\n".join(out), owner)


@dataclass(frozen=True)
class Checked:
    action: str
    note: str | None
    kind: Kind
    status: Status
    text: str
    evidence: str
    about: str | None = None
    refs: tuple[str, ...] = ()  # the messages of this stretch behind it


def check(review: Review, stretch: Stretch) -> tuple[list[Checked], list[str]]:
    """Keep only changes the stretch can carry: refs of this stretch behind every create and rewrite, one person of
    this stretch behind every new note, an id that was shown for rewrite / remove, never the user's, a pinned or a
    linked note, text within bounds, each person's caps per kind (the owner's own, everyone else's smaller). A new
    note is to_try whatever it says. Returns (kept, why each other went)."""
    known = set(stretch.refs())
    by_id = {n.id: n for n in stretch.notes}
    kept: list[Checked] = []
    dropped: list[str] = []
    removed = {c.note for c in review.changes if c.action == "remove" and c.note in by_id
               and not by_id[c.note].fixed}
    held: dict[tuple[str, str | None], int] = {}
    for n in stretch.notes:
        if n.source != "user" and not n.linked and n.id not in removed:
            held[(n.kind, n.about)] = held.get((n.kind, n.about), 0) + 1
    wrote = any(line.who == "you" for line in stretch.lines)
    for c in review.changes:
        kind = c.kind
        if c.action in ("rewrite", "remove"):
            old = by_id.get(c.note or "")
            if old is None:
                dropped.append(f"{c.action}: no note {c.note!r} was shown")
                continue
            if old.fixed:
                dropped.append(f"{c.action}: {old.id} is a linked person's, read only" if old.linked
                               else f"{c.action}: {old.id} is the user's or pinned")
                continue
            kind, about = old.kind, old.about
        else:
            about = stretch.label(c.about)
            if about is None:
                dropped.append(f"create: about {c.about!r} is no one in this conversation")
                continue
        if c.action == "remove":
            if not c.evidence.strip():
                dropped.append(f"remove {c.note}: no reason given")
                continue
            kept.append(Checked("remove", c.note, kind, by_id[c.note].status, by_id[c.note].text,
                                _cut(c.evidence, EVIDENCE_CHARS), about))
            continue
        if not refs_in(c.evidence, known):
            dropped.append(f"{c.action}: no message of this stretch in its evidence ({_cut(c.evidence, 80)!r})")
            continue
        if stretch.phone and kind == "talk" and not wrote:
            dropped.append(f"{c.action}: a talk note, but you didn't write in this chat")
            continue
        text = _text(c.text)
        if not text:
            dropped.append(f"{c.action}: no text")
            continue
        if len(text) > NOTE_CHARS:
            dropped.append(f"{c.action}: over {NOTE_CHARS} characters")
            continue
        if c.action == "create":
            cap = stretch.caps(about)[kind]
            if held.get((kind, about), 0) >= cap:
                dropped.append(f"create: already {cap} {kind} notes of hers on {about} (merge instead)")
                continue
            held[(kind, about)] = held.get((kind, about), 0) + 1
        status = "to_try" if c.action == "create" else c.status
        kept.append(Checked(c.action, c.note if c.action != "create" else None, kind, status, text,
                            _cut(c.evidence, EVIDENCE_CHARS), about, tuple(refs_in(c.evidence, known))))
    return kept, dropped


def check_watch(review: Review, stretch: Stretch) -> dict[str, list[str]]:
    """What she watches for from now on, per person she talks with here (``stretch.close``): every one of them gets
    their lines back, so a review replaces only the people it covered. A current line stays unless this stretch
    answered it or a newer line needs its slot; a new line needs refs of this stretch; at most ``WATCH_LINES`` a
    person. Lines about anyone she only watched are left out."""
    known = set(stretch.refs())
    out: dict[str, list[str]] = {label: [] for label in stretch.people if label in stretch.close}
    gone: dict[str, set[str]] = {}
    for u in review.unwatch:
        label = stretch.label(u.about)
        gone.setdefault(label or "", set()).add(" ".join(u.text.split()))
    for w in review.watch:
        label = stretch.label(w.about)
        if label not in out:
            continue
        current = stretch.watch.get(label, [])
        text = _cut(_text(w.text), WATCH_CHARS)
        if not text or text in out[label] or len(out[label]) >= WATCH_LINES:
            continue
        if text in current or refs_in(w.evidence, known):
            out[label].append(text)
    for label, lines in out.items():
        answered = gone.get(label, set()) | gone.get("", set())
        for line in stretch.watch.get(label, []):  # left out but not answered: it stays
            if len(lines) >= WATCH_LINES:
                break
            if line not in lines and line not in answered:
                lines.append(line)
    return out


def check_questions(review: Review, stretch: Stretch) -> tuple[list[tuple[str, str, str, list[str]]], list[str]]:
    """Her questions from this look back: (label, question, why, message ids) for the ones about someone she talks
    with here and about messages of this stretch, not already open, at most ``QUESTIONS``."""
    refs = stretch.refs()
    kept: list[tuple[str, str, str, list[str]]] = []
    dropped: list[str] = []
    for q in review.questions:
        text = _cut(q.question, QUESTION_CHARS)
        if not text:
            continue
        label = stretch.label(q.about)
        if label is None or label not in stretch.close:
            dropped.append(f"question {_cut(text, 60)!r}: about {q.about!r}, not someone you talk with here")
            continue
        about = refs_in(" ".join(q.messages), set(refs))
        if not about:
            dropped.append(f"question {_cut(text, 60)!r}: about no message of this stretch")
            continue
        open_now = {" ".join(o.lower().split()) for o in stretch.open_questions.get(label, [])}
        if " ".join(text.lower().split()) in open_now:
            dropped.append(f"question {_cut(text, 60)!r}: already open")
            continue
        if len(kept) >= QUESTIONS:
            dropped.append(f"question {_cut(text, 60)!r}: past {QUESTIONS}")
            continue
        kept.append((label, text, _cut(q.why, 600), [refs[r].message_id for r in about if refs[r].message_id]))
    return kept, dropped


QUOTE_WORDS = 6  # a run this long of a message's words, verbatim, is a quote
QUOTE_GONE = "[…]"
# A word (an apostrophe only inside it, "don't", never a quote mark), or one symbol that isn't punctuation: an emoji
# and its modifiers each count, so an emoji-only message can be recognised when it's quoted.
_PUNCT = re.escape("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~“”‘’«»„…—–·•¡¿")
_WORD = re.compile(rf"\w+(?:['’]\w+)*|[^\w\s{_PUNCT}]", re.UNICODE)


def _norm(word: str) -> str:
    return word.lower().replace("’", "'")


def _distinct(word: str) -> bool:
    """A one-word message worth treating as a quote on its own: a number or code, a long word, or a symbol (an
    emoji)."""
    return (len(word) >= 8 or (len(word) >= 3 and any(c.isdigit() for c in word))
            or not any(c.isalnum() for c in word))


def scrub(text: str | None, messages: list[str], *, run: int = QUOTE_WORDS) -> str | None:
    """``text`` with message text taken out (case and punctuation aside): every verbatim run of ``run`` or more
    words of a message, and a shorter message reproduced whole (two words or more, or one that's a number, a code
    or a long word: "my code is 4812", "4812"). What a phone review keeps holds no message text (PLAN_PEOPLE_P4.md)."""
    if not text:
        return text
    grams: set[tuple[str, ...]] = set()
    for m in messages:
        words = [_norm(w) for w in _WORD.findall(m or "")]
        if len(words) >= run:
            grams |= {tuple(words[i:i + run]) for i in range(len(words) - run + 1)}
        elif len(words) >= 2 or (len(words) == 1 and _distinct(words[0])):
            grams.add(tuple(words))  # a short message: quoted when it appears whole
    if not grams:
        return text
    spans = [(w.start(), w.end(), _norm(w.group())) for w in _WORD.finditer(text)]
    quoted = [False] * len(spans)
    for size in {len(g) for g in grams}:
        for i in range(len(spans) - size + 1):
            if tuple(s[2] for s in spans[i:i + size]) in grams:
                for k in range(i, i + size):
                    quoted[k] = True
    if not any(quoted):
        return text
    out, at, i = [], 0, 0
    while i < len(spans):
        if not quoted[i]:
            i += 1
            continue
        j = i
        while j + 1 < len(spans) and quoted[j + 1]:
            j += 1
        out += [text[at:spans[i][0]], QUOTE_GONE]
        at, i = spans[j][1], j + 1
    out.append(text[at:])
    return "".join(out)


def notes_text(notes: list[Note]) -> str | None:
    """Her notes as she reads them, in her standing prompt."""
    if not notes:
        return None
    out = ["## What you've learned from talking with them",
           "",
           "From looking back over your conversations: your own experience, to weigh with what's happening now; what "
           "they say now comes first. Notes marked as theirs are their own words."]
    for kind, title in (("talk", "How you are with them"), ("person", "About them")):
        mine = [n for n in notes if n.kind == kind]
        if mine:
            out += ["", f"{title}:"] + [note_line(n) for n in mine]
    return "\n".join(out)


def basics_text(lines: list[str], more: int = 0) -> str | None:
    """The owner's basics as she reads them, in her standing prompt (services/pages.py picks them)."""
    if not lines:
        return None
    return "\n".join(["## What you know about them", "",
                      "What you always keep in mind about them. Where it says someone says one thing and someone else "
                      "another, you don't know which holds."]
                     + [f"- {line}" for line in lines]
                     + ([f"({more} more: search_memories finds them.)"] if more > 0 else []))


def watch_text(lines: list[str]) -> str | None:
    """With every turn: what she watches for in how she talks with them."""
    if not lines:
        return None
    return ("What you're still trying to understand about them (from looking back over your conversations):\n"
            + "\n".join(f"- {line}" for line in lines))
