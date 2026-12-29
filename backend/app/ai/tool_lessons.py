"""What she learns about her own tools from a talk (pure): the third step of looking back on a chat
(services/tool_lessons.py). Kept apart from what she understands of people (app/ai/conversation_review.py), which
used to fill up with it: how Spotify's previous button behaves says nothing about the person who asked for the song.

- **What it reads.** The talk, and between its messages every call of the tools in ``TOOLS`` (what she passed, the
  first line of the answer), numbered a1, a2… Her hands on the phone's screen aren't here: they have their own reviewer,
  with pictures (services/practice.py).
- **What it can't see.** Only the first line of an answer is on her record (app/ai/tool_record.py): on 2026-12-27 it
  "learned" from that that get_route gives no steps and where_am_i no heading. Both do, on later lines.
- **What it keeps.** Short lessons, each about one of those tools in one app, resting on calls of this talk. ``check``
  holds them. A lesson that comes true again only ``holds``: its words stay. One day's lesson is ``to_try``; the service
  makes it ``known`` when another day bears it out, never the model.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

# Her tools that act or look without her hands on the screen.
TOOLS = ("phone_action", "guide_trip", "say_at", "get_route", "search_places", "where_am_i")
LESSONS = 12  # all of hers together: they're in her standing prompt
LESSON_CHARS = 260
EVIDENCE_CHARS = 300
APP_CHARS = 80


@dataclass(frozen=True)
class Lesson:
    id: str
    app: str
    tool: str | None
    status: str
    text: str
    fixed: bool = False  # the user's own, or pinned: read, never changed


@dataclass
class Talk:
    lines: list[str]  # messages and calls, in order, as shown
    calls: dict[str, str] = field(default_factory=dict)  # a1 -> the tool called
    lessons: list[Lesson] = field(default_factory=list)


class Change(BaseModel):
    action: Literal["create", "holds", "rewrite", "remove"]
    lesson: str | None = Field(None, description="the lesson's id, for every action but create")
    app: str = Field("", description="the app it's about (Spotify, Maps), for create")
    tool: str = Field("", description="the tool it's about, for create")
    text: str = Field("", description="the whole lesson, for create and rewrite")
    calls: list[str] = Field(description="the calls of this talk that show it (a3, a7)")
    why: str = Field(description="what in those calls, or in what they said after them, shows it")


class Lessons(BaseModel):
    # In the order the model writes them: it looks before it changes anything.
    looking: str = Field(description="the calls that didn't do what was wanted, and what happened instead; and which "
                                     "of your lessons held or didn't")
    changes: list[Change] = Field(default_factory=list)


SYSTEM = """\
You are Jophiel, looking back at what your own tools did during a talk, to use them better next time. You get the \
talk, with every call you made between the messages (a1, a2…: the tool, what you passed, the first line of its answer), and the \
lessons you already have.

A lesson is about a tool in an app: what it really does, which way of using it did what was wanted. It's worth keeping \
when it would have saved a wrong step here.

You see only the first line of each answer, cut short; at the time you read all of it, and each tool's own description \
too. So never write that a tool or its answer doesn't give something (steps, a direction, a detail): it may stand in \
the lines you don't see. What a tool did is shown by what they said or what happened after it. What any use of the \
tool would tell you by itself is no lesson either.

- Look first for calls that didn't do what the person wanted: they said so, asked again, or you had to do it another \
way. What did the tool really do? What worked in the end?
- What was asked can say which effect was wanted ("asked to stop the music, pausing one app left the other playing"). \
The person themselves is not your subject here: how they are, talk or feel is kept elsewhere.
- Say what the tool does and what to do instead, so that it can be used as it stands: no "be careful", no "check first" \
without what to check.
- Only from these calls. One that failed once for no reason you can see is no lesson. A place, an address, a song or a \
time of that day isn't one either.
- Read your lessons before you create one. The same thing again is "holds" (its words stay). "rewrite" only when these \
calls show the words wrong or incomplete. Something different is its own lesson, never written over another one. \
"remove" when the calls show it isn't so.
- At most {most} lessons in all, about 160 characters each and never over {chars}. No changes is a fine answer, and the \
usual one when everything worked.
"""


def system_prompt() -> str:
    return SYSTEM.format(most=LESSONS, chars=LESSON_CHARS)


def _cut(text: str | None, limit: int) -> str:
    words = " ".join(str(text or "").split())
    return words if len(words) <= limit else words[: limit - 1].rstrip() + "…"


def render(talk: Talk) -> str:
    out = ["The talk:", *talk.lines, "", f"Your lessons ({len(talk.lessons)}, at most {LESSONS}):"]
    out += [f"- {x.id} [{x.app}{', ' + x.tool if x.tool else ''}, {'to try' if x.status == 'to_try' else 'known'}"
            f"{', never changed' if x.fixed else ''}] {x.text}" for x in talk.lessons] or ["(none yet)"]
    return "\n".join(out)


def check(result: Lessons, talk: Talk) -> tuple[list[Change], list[str]]:
    """Keep the changes these calls can carry. Returns (kept, why each other went)."""
    by_id = {x.id: x for x in talk.lessons}
    kept: list[Change] = []
    dropped: list[str] = []
    touched: set[str] = set()
    count = len(talk.lessons) - sum(1 for c in result.changes if c.action == "remove" and c.lesson in by_id
                                    and not by_id[c.lesson].fixed)
    for c in result.changes:
        calls = [a for a in dict.fromkeys(c.calls) if a in talk.calls]
        text, app = " ".join(c.text.split()), _cut(c.app, APP_CHARS)
        if not calls:
            dropped.append(f"{c.action}: no call of this talk behind it")
        elif c.action != "create" and (c.lesson not in by_id or c.lesson in touched):
            dropped.append(f"{c.action}: no lesson {c.lesson!r} to change")
        elif c.action in ("rewrite", "remove") and by_id[c.lesson].fixed:
            dropped.append(f"{c.action}: {c.lesson} is the user's or pinned")
        elif c.action in ("create", "rewrite") and not 0 < len(text) <= LESSON_CHARS:
            dropped.append(f"{c.action}: no text, or over {LESSON_CHARS} characters")
        elif c.action == "create" and (not app or c.tool not in {talk.calls[a] for a in calls}):
            dropped.append(f"create: no app, or {c.tool!r} isn't the tool of its calls")
        elif c.action == "create" and count >= LESSONS:
            dropped.append(f"create: already {LESSONS} lessons")
        else:
            count += c.action == "create"
            if c.lesson:
                touched.add(c.lesson)
            kept.append(c.model_copy(update={"calls": calls, "text": text, "app": app,
                                             "why": _cut(c.why, EVIDENCE_CHARS)}))
    return kept, dropped


def lessons_text(lessons: list[Lesson]) -> str | None:
    """As she reads them, in her standing prompt."""
    if not lessons:
        return None
    return "\n".join(["## What you've learned about your own tools", "",
                      "From what they did when you used them. What a tool answers now comes first.",
                      *(f"- ({'to try' if x.status == 'to_try' else 'known'}, {x.app}{', ' + x.tool if x.tool else ''}) "
                        f"{x.text}" for x in lessons)])
