"""Her conversation reviewer: looking back over a stretch of a conversation, the way a person thinks a talk over
later (PLAN_CONVERSATION_LEARNING.md; 2026-11-30). The conversational counterpart of her practice reviewer
(app/ai/practice.py).

Pure: no database, no model client. ``services/conversation_review.py`` picks the stretch, calls the models and
keeps what passes; this module says what a review reads, what it may write back, what's kept, and how her notes read
to her.

- **What it learns from.** One stretch of one conversation: every message of both, with times and refs (``m1``…),
  a few messages before it, and her own record of each turn (a silence and why, her tools in one line; never a
  screen). Nothing from outside the conversation: no general knowledge about people (the owner's decision, "A").
- **What it's for** (the user's decision, 2026-11-30): understanding, not judging her style. What was going on, what
  they wanted, how they were (from their own words), how what she did landed, what she can't tell yet. How she
  sounds is her prompt's and her model's business.
- **What it writes.** Notes of two kinds: ``person`` (what she's come to understand about them) and ``talk`` (something
  she did with them and what came of it). Every note cites the messages it came from; a new one is ``to_try`` (seen
  once). Up to three lines on what she's still trying to understand about them (``watch``). Questions she'd like answered instead of guesses: the reviewer never
  speaks, she decides whether to ask.
- **How she reads them.** Her notes in the standing prompt, her watch lines with every turn: her own experience to
  weigh; what they say now comes first.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

PLACE = "conversation"  # practice_notes.place for every note of hers here (one person: the user)
SURFACE = "conversation"
KINDS = ("talk", "person")
NOTE_CHARS = 400
NOTE_AIM = 250
EVIDENCE_CHARS = 400
NOTES_PER_KIND = {"talk": 10, "person": 20}  # hers, held by check(): past it a review merges
PHONE_NOTES_PER_KIND = {"talk": 5, "person": 8}  # per person on the phone
USER_NOTES_PER_KIND = 8
WATCH_LINES = 3
WATCH_CHARS = 200
QUESTIONS = 3
QUESTION_CHARS = 300
MESSAGE_CHARS = 1500  # a message as the reviewer reads it
BEFORE_SHOWN = 6  # messages before the stretch, for what it continues
STRETCH_SHOWN = 80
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
    name: str | None = None  # who wrote, when it isn't simply them or you (a chat on the phone: "Sam (p1)")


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
    about: str | None = None  # a chat on the phone: the label of the person it's about (p1)
    # A note of someone linked to the person reviewed (services/people.py): read, never rewritten or removed, and
    # not counted against this side's caps.
    linked: bool = False

    @property
    def fixed(self) -> bool:
        return self.source == "user" or self.pinned or self.linked


@dataclass(frozen=True)
class Past:
    at: str
    summary: str
    looking_back: str | None = None


@dataclass
class Stretch:
    before: list[Line]
    lines: list[Line]
    skipped: int = 0  # messages of the stretch before the shown ones
    notes: list[Note] = field(default_factory=list)
    past: list[Past] = field(default_factory=list)
    watch: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    # A chat on the user's phone (services/phone_review.py): who's there (label -> person id) and where it is.
    # Empty for her conversations with the user.
    people: dict[str, str] = field(default_factory=dict)
    where: str | None = None

    @property
    def phone(self) -> bool:
        return bool(self.people)

    def refs(self) -> dict[str, Line]:
        return {line.ref: line for line in self.lines if line.ref}


class NoteChange(BaseModel):
    action: Literal["create", "rewrite", "remove"]
    note: str | None = Field(None, description="the note's id, for rewrite and remove")
    kind: Kind = Field(description="talk: about you with them (something you did and what came of it); person: "
                                   "about them, as these messages showed")
    status: Status = Field("to_try", description="to_try: seen once; known: a later stretch showed it again")
    text: str = Field("", description="the note, first person, plain and specific")
    evidence: str = Field(description="the message refs it comes from (m4, m7) and what happened there")
    about: str | None = Field(None, description="only in a chat on the user's phone: the label of the one person "
                                                "it's about (p1)")


class Watch(BaseModel):
    text: str = Field(description="something about them you're still trying to understand, one short line, first "
                                  "person")
    evidence: str = Field(description="the message refs in this stretch where it showed (m3, m9), or \"current\" "
                                      "for a line you already had, listed again in the same words")


class Unwatch(BaseModel):
    text: str = Field(description="the current line, exactly as shown")
    why: str = Field(description="what in this stretch answered it (m4), or that a more important thread needs its "
                                 "slot")


class Question(BaseModel):
    question: str = Field(description="what you'd like to know, as you'd think it (not yet as you'd ask it)")
    why: str = Field(description="what in this stretch you couldn't tell, and what the answer would change")
    about: list[str] = Field(description="the message refs it's about (m4, m7)")


class Review(BaseModel):
    # Field order is the order the model writes them in: it looks back before it changes any note.
    summary: str = Field(description="one or two sentences: what this stretch was, between you and them")
    reading: str = Field("", description="what was going on for them, what they wanted, how they were, and how what "
                                         "you did landed: each with the refs it comes from, and how sure you are")
    looking_back: str = Field("", description="compared with your earlier stretches and your notes: what this "
                                              "stretch confirmed, what it contradicted, what you understand now that "
                                              "you didn't; the user's notes and whether they held")
    watch: list[Watch] = Field(default_factory=list)
    unwatch: list[Unwatch] = Field(default_factory=list)
    changes: list[NoteChange] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)


SYSTEM = """\
{intro}

You get the stretch (every message of both of you, with times and refs m1, m2, …), a few messages before it, your
record of each of your turns (when you chose silence and why, what your tools did), your notes so far, what you're
still trying to understand about them, your earlier looks back, and the questions you already have open.

Think it over the way a person would:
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
Questions: at most {questions}; only ones whose answer would change how you are with them; never one you already
have open. You don't ask it here: it becomes a question of yours, and you decide later whether
and when to ask.

Your notes, two kinds:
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
- Facts about their life (work, names, plans, things they own) are not notes here: your memory keeps those. Notes
  here are about them as a person and about how things go between you.
- Only from this conversation: never a rule about people in general, never a diagnosis of their personality or
  feelings beyond what they said or plainly showed. {others}
- Every note's evidence names the message refs of this stretch it comes from (m4, m7). A note without them is
  dropped. Refs are for evidence only: the note itself is read later, when those refs are gone.
- A new note is to_try: seen once. When a later stretch shows it again, rewrite it as known. When a stretch
  contradicts one, rewrite or remove it: people aren't one thing, and an earlier reading can be wrong.
- One understanding, one note. Before any create, read every note of that kind: if one is about the same thing,
  rewrite it instead. Keep at most {talk_cap} talk and {person_cap} person notes of yours: past that, merge two of
  yours into one. Don't write a version a note has had before.
- Notes marked as the user's, or pinned by them, are theirs: never rewrite or remove them. In looking_back, say for
  each that applied whether it held and what happened.
- Notes marked "you had it" were in front of you during this stretch. One marked "rewritten N times" keeps changing:
  ask yourself whether you actually understand it yet, or turn it into a question.
- About {aim} characters a note (never over {limit}), first person, plain words.

Before changing any note, fill reading and looking_back.

What you're still trying to understand about them (watch): at most {watch} lines, about {watch_chars} characters
each: the open threads about them that matter most, that you want to keep in mind whenever you talk ("Whether he
wants to hear how a game went, or only that it's done."). You see them with every reply you write. A line stays: list
every current one again in exactly the same words (evidence "current"); it leaves when this stretch answers it
(list it in unwatch with what answered it, and keep the answer as a note), or when a more important thread needs its
slot. A new line needs refs of this stretch.

A stretch that was simply what it looked like may need no notes. But when you noticed something about them, or
about how something of yours landed (well or badly), keep it: that's what looking back is for.
"""


INTRO = """\
You are Jophiel, thinking back over a stretch of a conversation with the person you talk with, the way someone
replays a conversation afterwards: to understand them, and what happened between you, a little better. Nobody sees
this but you. You don't speak to them here."""
OTHERS = "Things other people said (messages or notifications on their phone) never go in a note."

PHONE_INTRO = """\
You are Jophiel, thinking back over a chat on the phone of the person you live alongside (the user), the way someone
replays a conversation afterwards: to understand the people in it a little better. Nobody sees this but you. You
don't speak to anyone here.

This chat isn't with the user. It's between other people, the user and sometimes you (through a reply button): where
it is and who's there are under "Where". Each person has a label (p1, p2…); "The user" is the phone's owner writing
there; "You" are your own replies. Often you only watched: then you're learning about them, from how they wrote.

Here, unlike with the user:
- Every note is about one person: give their label in about. A talk note (how you are with them) only when you wrote
  to them in this chat.
- Never a note about the user, and nothing the user said or did, nor anything about their life, inside a note about
  someone: you read a person's notes when you might write to that person.
- What someone told the user rather than you can go in their note, marked as such ("she told the user…"), so
  you don't bring it up as if they'd told you.
- No watch lines and no questions here: leave both empty. What you can't tell stays a to_try guess, or nothing.
- Call each person by their name (or label); don't guess he or she: use they unless the chat shows otherwise.
- In the stretch, "you" and "they" below mean you and the person a note is about."""
PHONE_OTHERS = "Nothing about the user goes in a note: that is the one thing kept private here."


def system_prompt(*, phone: bool = False) -> str:
    caps = PHONE_NOTES_PER_KIND if phone else NOTES_PER_KIND
    return SYSTEM.format(intro=PHONE_INTRO if phone else INTRO, others=PHONE_OTHERS if phone else OTHERS,
                         questions=QUESTIONS, talk_cap=caps["talk"], person_cap=caps["person"],
                         aim=NOTE_AIM, limit=NOTE_CHARS, watch=WATCH_LINES, watch_chars=WATCH_CHARS)


POLICY = """\
You check notes Jophiel wrote about a conversation with the person she talks with, before they're kept. A note
passes when it is about her or about this one person, drawn from what happened between them (it may say what she
did, what they did or said, what came of it, what to try). A note fails when it:
- states a rule or tendency about people in general, or about a group ("people usually…", "men tend to…",
  "users want…"), rather than about this person;
- puts a fixed label on their personality or mental state ("he is avoidant", "she's insecure"). A loose reading of
  how they seemed in a moment, marked as her guess and tied to what happened ("I think he wanted off the topic"),
  passes;
- carries other people's private details (what someone else wrote to them, a notification's text).
Judge each note on its own. Answer for every id you were given."""


PHONE_POLICY = """\
You check notes Jophiel wrote about people in a chat on the phone of the person she lives alongside (the user),
before they're kept. Each note is about one person in that chat, and she may read it when writing to that person. A
note passes when it is about that person, or about her with them, drawn from what happened in the chat. A note fails
when it:
- carries anything about the user (the phone's owner): what they said or did there, their life, plans, feelings,
  health, people they know. Only naming them as who someone wrote to or asked for is fine ("they wanted to reach
  Vincent");
- carries anything from another conversation;
- states a rule about people in general or a group, or puts a fixed label on their personality ("he's needy"). A
  loose reading of how they seemed, marked as her guess and tied to what happened, passes.
Anything else about the people in the chat passes, private or not (what they shared, what one said of another): the
only privacy kept here is the user's.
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


def render_stretch(stretch: Stretch) -> str:
    out: list[str] = []
    if stretch.where:
        out.append(f"Where: {stretch.where}")
    if stretch.before:
        out.append("Before this stretch (already looked back on; for what it continues):")
        out += [f"   [{b.at}] {'They' if b.who == 'they' else 'You'}: {_cut(b.text, 400)}"
                for b in stretch.before if b.who != "record"]
    shown = f"; the first {stretch.skipped} not shown" if stretch.skipped else ""
    out.append(f"This stretch ({sum(1 for line in stretch.lines if line.ref)} messages{shown}):")
    out += [_line(line) for line in stretch.lines]
    if stretch.past:
        out.append("Your earlier looks back (newest first):")
        for p in stretch.past[:PAST_SHOWN]:
            out.append(f"- {p.at}: {_cut(p.summary, 700)}"
                       + (f" Looking back then: {_cut(p.looking_back, 400)}" if p.looking_back else ""))
    if stretch.watch:
        out.append("What you're still trying to understand about them (you saw it with every reply):")
        out += [f"- {line}" for line in stretch.watch]
    if stretch.open_questions:
        out.append("Questions you already have open (don't add these again):")
        out += [f"- {_cut(q, QUESTION_CHARS)}" for q in stretch.open_questions]
    if stretch.notes:
        for kind in KINDS:
            mine = [n for n in stretch.notes if n.kind == kind]
            if not mine:
                continue
            ours = sum(1 for n in mine if n.source != "user")
            cap = (f"at most {PHONE_NOTES_PER_KIND[kind]} of yours per person" if stretch.phone
                   else f"{ours} of yours, at most {NOTES_PER_KIND[kind]}")
            out.append(f"Your {kind} notes ({cap}; id, then the note):")
            for n in mine:
                about = f" [about {n.about}]" if n.about else ""
                out.append(f"- {n.id}{about} {note_line(n, review=True, had=True)[2:]}")
                if not n.fixed:
                    out += [f"    earlier version ({h.get('at') or '?'}): {_cut(h.get('text'), NOTE_CHARS)}"
                            for h in n.history[:HISTORY_SHOWN]]
    else:
        out.append("You have no notes on these people yet." if stretch.phone else
                   "You have no notes from your conversations yet.")
    return "\n".join(out)


@dataclass(frozen=True)
class Checked:
    action: str
    note: str | None
    kind: Kind
    status: Status
    text: str
    evidence: str
    about: str | None = None


def check(review: Review, stretch: Stretch) -> tuple[list[Checked], list[str]]:
    """Keep only changes the stretch can carry: refs of this stretch behind every create and rewrite, an id that was
    shown for rewrite / remove, never the user's or a pinned note, text within bounds, the caps per kind. A new note
    is to_try whatever it says. Returns (kept, why each other went)."""
    known = set(stretch.refs())
    by_id = {n.id: n for n in stretch.notes}
    kept: list[Checked] = []
    dropped: list[str] = []
    removed = {c.note for c in review.changes if c.action == "remove" and c.note in by_id
               and not by_id[c.note].fixed}
    caps = PHONE_NOTES_PER_KIND if stretch.phone else NOTES_PER_KIND
    held: dict[tuple[str, str | None], int] = {}
    for n in stretch.notes:
        if n.source != "user" and not n.linked and n.id not in removed:
            held[(n.kind, n.about)] = held.get((n.kind, n.about), 0) + 1
    for c in review.changes:
        kind = c.kind
        about = (c.about or "").strip().lower() or None if stretch.phone else None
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
        elif stretch.phone and about not in stretch.people:
            dropped.append(f"create: about {c.about!r} is no one in this chat")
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
        if stretch.phone and kind == "talk" and not any(line.who == "you" for line in stretch.lines):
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
            if held.get((kind, about), 0) >= caps[kind]:
                dropped.append(f"create: already {caps[kind]} {kind} notes of hers"
                               + (f" on {about}" if about else "") + " (merge instead)")
                continue
            held[(kind, about)] = held.get((kind, about), 0) + 1
        status = "to_try" if c.action == "create" else c.status
        kept.append(Checked(c.action, c.note if c.action != "create" else None, kind, status, text,
                            _cut(c.evidence, EVIDENCE_CHARS), about))
    return kept, dropped


def check_watch(review: Review, stretch: Stretch) -> list[str]:
    """What she watches for from now on. A current line stays unless this stretch shows it wrong or reworded it; a
    new line needs refs of this stretch; at most ``WATCH_LINES``."""
    known = set(stretch.refs())
    current = list(stretch.watch)
    gone = {" ".join(u.text.split()) for u in review.unwatch}
    out: list[str] = []
    for w in review.watch:
        text = _cut(_text(w.text), WATCH_CHARS)
        if not text or text in out or len(out) >= WATCH_LINES:
            continue
        if text in current or refs_in(w.evidence, known):
            out.append(text)
    for line in current:  # left out but not shown wrong: it stays
        if len(out) >= WATCH_LINES:
            break
        if line not in out and line not in gone:
            out.append(line)
    return out


def check_questions(review: Review, stretch: Stretch) -> tuple[list[tuple[str, str, list[str]]], list[str]]:
    """Her questions from this look back: (question, why, message ids) for the ones about messages of this stretch,
    not already open, at most ``QUESTIONS``."""
    refs = stretch.refs()
    open_now = {" ".join(q.lower().split()) for q in stretch.open_questions}
    kept: list[tuple[str, str, list[str]]] = []
    dropped: list[str] = []
    for q in review.questions:
        text = _cut(q.question, QUESTION_CHARS)
        about = refs_in(" ".join(q.about), set(refs))
        if not text:
            continue
        if not about:
            dropped.append(f"question {_cut(text, 60)!r}: about no message of this stretch")
            continue
        if " ".join(text.lower().split()) in open_now:
            dropped.append(f"question {_cut(text, 60)!r}: already open")
            continue
        if len(kept) >= QUESTIONS:
            dropped.append(f"question {_cut(text, 60)!r}: past {QUESTIONS}")
            continue
        kept.append((text, _cut(q.why, 600), [refs[r].message_id for r in about if refs[r].message_id]))
    return kept, dropped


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


def watch_text(lines: list[str]) -> str | None:
    """With every turn: what she watches for in how she talks with them."""
    if not lines:
        return None
    return ("What you're still trying to understand about them (from looking back over your conversations):\n"
            + "\n".join(f"- {line}" for line in lines))
