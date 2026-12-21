"""How her practice reviewer investigates (pure): what it may look at, what it answers, and what code checks. What it
looks for and what a note may be is ``app/ai/practice.py``.

Each action is first looked at on its own: a small call sees only the screen before and after it and says what changed, without knowing what
she meant or said (measured 2026-12-20: the same model saw a harvest in 11 of 12 such looks that it missed when the
pair came among all the others with her story). The reviewer reads those lines, sees every picture of the stretch small, goes back to the ones that matter (tools: ``services/practice_look.py``), says for each action
what it did and which picture shows it, and only then writes its review. Counts are code's, from those verdicts.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

from app.ai import practice as P

Outcome = Literal["worked", "failed", "cant_tell"]

ROUNDS_MAX = 14  # model calls while it looks
LOOKS_MAX = 40  # pictures it may open, zoom or compare
CHANGED_CHARS = 500
TALLIES_MAX = 6


class Verdict(BaseModel):
    step: int = Field(description="the step's number")
    kind: str = Field(description="the kind of action, in a few words, the same words for every action of that kind "
                                  "(\"tap a crop to open its tool\", \"drag to harvest\", \"move the view\"); the words your "
                                  "earlier counts use for it, if they have it")
    meant: str = Field(description="what you meant it to do, in a few words")
    changed: str = Field(description="what is different on the screen after it, as the pictures show, whether you "
                                     "meant it or not; \"nothing visible\" when you compared and nothing is")
    outcome: Outcome = Field(description="worked: the picture after it shows what you meant, even partly; failed: the "
                                         "picture after it shows it didn't happen; cant_tell: no picture settles it")
    pictures: list[int] = Field(default_factory=list, description="the pictures that show it, the one after the "
                                                                  "action included")


class Change(P.NoteChange):
    steps: list[int] = Field(default_factory=list, description="the steps whose verdicts this note rests on")


class Review(P.Review):
    changes: list[Change] = Field(default_factory=list)  # type: ignore[assignment]


CHANGED = """\
You see one screen before and after a single action on a phone: first the two whole screens side by side, then the part
around where the finger went, larger. The action: {did}.
Say what is different, in at most three short sentences. Go over the enlarged part piece by piece before you answer:
something that appeared, went, was emptied or filled, moved or opened, a number that changed. The whole view may have
moved or zoomed: say which way (things bigger and closer, or smaller with more around them), and then say what changed
besides that. Say how a thing looks and where it is; give it a name only if
the picture leaves no doubt what it is. Drifting clouds, sparkles and moving animals don't count. If nothing else is
different, say "Nothing visible changed." Never guess why.
"""

LOOKING = """\

How you look back this time:
- Every picture of the stretch is attached small, six to a sheet, in order, each with its number and your marks. They
  are for finding where to look, not for reading details. A mark on a picture is the action made from it, so what an
  action did shows on the next one.
- Under "What changed" you get, for each action, what someone saw who was shown only the screen before and after it,
  without knowing what you meant. They can misname a thing or miss one, but they weren't told your story: where they
  saw a change and you said nothing happened, look yourself before you decide.
- open_picture, zoom_picture and compare_pictures show you any of them closer, as often as you need within the
  limit. Go back to what looks different, what you can't make out, and every place where what you said happened and
  what the pictures show might not be the same. What you said during play is what you believed then: check it.
- The view may have moved between two pictures. Find the same things in both before you say what changed among them.
- Name a thing only when the picture shows what it is. When you can't tell what an icon or a control is, say how it
  looks and that you don't know; what appears when you touch something, and what follows, says more than its look.
- Then call judge_actions once, with a verdict for every step listed as an action. An action can do part of what
  you meant: say what it did. "Failed" is a claim that needs a picture too; without one it's cant_tell.
"""

WRITE = """\
Now write the review, from the verdicts below as code kept them. They replace what you said during play wherever the
two differ. Leave tallies empty: they are counted from the verdicts. Compare the actions of one kind that worked with
those that didn't (where each started and ended, what was on the screen when it did) before you write a note about
them. In each change, steps lists the steps it rests on; a note resting on none that worked or failed is only to try.
"""


def system_prompt() -> str:
    return P.system_prompt() + LOOKING


def plain(did: str) -> str:
    """A step as the comparing model reads it: a pinch without which way it was meant, so it says what it sees."""
    return "2-finger gesture" if did.startswith("pinched two fingers") else did


def actions(steps: list[P.Step]) -> dict[int, P.Step]:
    """The steps that need a verdict, by the number the reviewer reads (from 1)."""
    first = max(0, len(steps) - P.STEPS_REVIEWED)
    return {i: s for i, s in enumerate(steps, 1) if i > first and s.tool not in P.LOOKING and s.tool.startswith("phone_")
            and s.tool != "phone_zoom"}


def check_verdicts(verdicts: list[Verdict], steps: list[P.Step], pictures: int) -> tuple[dict[int, Verdict], list[str]]:
    """One verdict per action. Worked or failed stands only on a picture later than the one the action was aimed on
    (or any cited picture, for an action with none of its own); otherwise it's cant_tell. An action left out is
    cant_tell too. Returns (by step, what was changed and why)."""
    wanted = actions(steps)
    out: dict[int, Verdict] = {}
    notes: list[str] = []
    for v in verdicts:
        if v.step not in wanted or v.step in out:
            continue
        cited = sorted({p for p in v.pictures if 0 <= p < pictures})
        aimed = wanted[v.step].picture
        if v.outcome != "cant_tell" and not any(aimed is None or p > aimed for p in cited):
            notes.append(f"step {v.step}: {v.outcome} without a picture after it")
            v = v.model_copy(update={"outcome": "cant_tell"})
        out[v.step] = v.model_copy(update={"pictures": cited})
    for n, step in wanted.items():
        if n not in out:
            notes.append(f"step {n}: no verdict")
            out[n] = Verdict(step=n, kind="not judged", meant="", changed="", outcome="cant_tell")
    return dict(sorted(out.items())), notes


def tallies(verdicts: dict[int, Verdict]) -> list[P.Tally]:
    """The kinds of action repeated most, counted. One that can't be told isn't counted as tried and failed."""
    groups: dict[str, list[Verdict]] = {}
    for v in verdicts.values():
        if v.outcome != "cant_tell":
            groups.setdefault(" ".join(v.kind.lower().split()), []).append(v)
    most = sorted(groups.values(), key=len, reverse=True)[:TALLIES_MAX]
    return [P.Tally(what=g[0].kind, tried=len(g), worked=sum(v.outcome == "worked" for v in g)) for g in most]


def verdicts_text(verdicts: dict[int, Verdict]) -> str:
    out = []
    for n, v in verdicts.items():
        shown = f" (pictures {', '.join(map(str, v.pictures))})" if v.pictures else ""
        out.append(f"{n}. {v.kind}: {v.outcome}. Meant: {v.meant}. Changed: {v.changed}{shown}")
    counts = "; ".join(f"{t.what}: {t.worked} of {t.tried}" for t in tallies(verdicts))
    return "Verdicts:\n" + "\n".join(out) + f"\nCounts (worked of those that can be told): {counts or 'none'}."


def check_changes(review: Review, verdicts: dict[int, Verdict]) -> list[str]:
    """A note is known only on steps whose verdict says worked or failed; otherwise it's to try. In place."""
    notes = []
    for c in review.changes:
        told = [n for n in c.steps if n in verdicts and verdicts[n].outcome != "cant_tell"]
        if c.action != "remove" and c.status == "known" and not told:
            c.status = "to_try"
            notes.append(f"{c.action}: no judged step behind it, kept as to try: {re.sub(r'\\s+', ' ', c.text)[:80]}")
    return notes
