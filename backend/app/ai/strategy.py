"""Her strategy: planning before her hands act, and looking back at how her plans and strategies held up
(2026-11-28). Pure: no database, no Redis, no model client; ``services/strategy.py`` does those.

- **Strategy notes** (``practice_notes`` with kind ``strategy``): free text per place (a game, an app) on how to
  play there: what to do against what, in what order, what to save for when. The user's own (their words, or hers on
  their word), and hers from her strategy reviewer. Her hands never read them with the screen; her planner does.
- **Her planner** (``plan_ahead``, her own choice, never a code rule): one call with no tools, at medium effort,
  given the goal in her words, what the user asked, the newest picture of the screen, and every strategy note for
  the place. It answers with a plan: what it sees that the plan rests on, ordered steps (what, where by what's
  around it, when), what to do if something else happens, and which notes it leaned on. A time budget is a hard
  timeout: no plan in time is said as that, and she goes on without one.
- **The plan lives for the sitting** (``LivePlan``, in Redis): shown with each screen of its place, with the steps
  she marked done or skipped, so a turn cut off by the user's words picks up the same plan. It's advice she asked
  for, never a driver: she can leave it, and the user's words come first.
- **Her strategy reviewer** (a second reviewer, after the place reviewer, on the same stretch): it reads the play
  (her steps, a few pictures, the place reviewer's verdict on how her hands carried things out), her plans with
  their marks, the strategy notes, what the user said, and its own earlier reviews there. It judges strategy by
  play: did the plan fit what was visible, did the place behave as the plan expected, where did it have no answer,
  was it followed (and when it wasn't, was that the hands or the plan). Never by the score or result screen. It
  writes strategy notes: create, rewrite, remove, held by ``check`` the way the place reviewer's are.
- **Things** (``practice_notes`` with kind ``thing``, 2026-11-28): one note per kind of thing in a place (a building,
  a trap, a hero, one of her troops or spells): what it's called, what it looks like, where it turns up, what it did
  to what, what worked against it. The strategy reviewer writes them from what the stretch shows (pictures, screens'
  text, info screens the game showed, what the user said), and for a thing the stretch showed, also from what the
  model knows of the game (basis ``general``: always to_try, marked as not seen in play, rewritten as seen when play
  bears it out; never written over a note from play). Seen once is to_try. Held by ``check_things``: the user's and pinned ones are never changed. Her planner reads them beside
  the strategies; her mind reads both in conversation (``read_play_notes``).
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from app.ai import practice as P

STRATEGY_CHARS = 800  # a strategy note, the most kept (hers or the user's)
STRATEGY_AIM = 400
STRATEGIES_PER_PLACE = 10  # hers per place, held by check(): past it a review merges, never piles up
USER_STRATEGIES_PER_PLACE = 10  # the user's own per place (services/practice.keep_user_note)
THING_CHARS = 500  # a note on one thing in a place
THING_AIM = 300
THINGS_PER_PLACE = 30  # hers per place, held by check_things()
USER_THINGS_PER_PLACE = 30
STEP_SCREEN_CHARS = 240  # a step's screen as text, as the strategy reviewer reads it (when it changed)
EVIDENCE_CHARS = 400
PLAN_STEPS = 12
PLAN_FIELD_CHARS = 300
PLAN_IF_THEN = 6
PAST_SHOWN = 6
HISTORY_SHOWN = 3
STEP_CHARS = 200  # one of her steps, as the strategy reviewer reads it
SCREEN_CHARS = 1200  # the screen's text the planner reads beside its picture
PLAN_MARGIN_SECONDS = 3.0  # of a time budget, left for her to act when the planner answers
MIN_BUDGET_SECONDS = 5

MarkStatus = Literal["done", "skipped"]


# --------------------------------------------------------------------------- #
# The planner
# --------------------------------------------------------------------------- #


class PlanStep(BaseModel):
    what: str = Field(description="what to do, concretely (which troop, card or option; how many), with how its "
                                  "card or button looks in the picture (portrait, colour, where in the bar)")
    where: str = Field("", description="where: things in the place by what's around them (\"beyond the outer wall "
                                       "left of the tall tower\"); pixels only for controls fixed to the screen")
    when: str = Field("", description="when: right away, after a step, or when something happens")


class Plan(BaseModel):
    # Field order is the order the model writes them in: it looks before it plans.
    sees: str = Field(description="what you see in the picture that the plan rests on, in one to three sentences, "
                                  "naming each card or option you can act with as it shows")
    nothing_yet: str = Field("", description="when the picture holds nothing to plan the goal on yet (a loading "
                                             "screen, another app, a menu before it): what it shows instead, in a "
                                             "few words, and no steps; empty when there's a plan")
    strategies: list[str] = Field(default_factory=list, description="ids of the notes (strategies or things) this plan "
                                                                 "leans on")
    steps: list[PlanStep] = Field(default_factory=list, description=f"the plan, in order, at most {PLAN_STEPS} "
                                                                     "steps; none when nothing_yet")
    if_then: list[str] = Field(default_factory=list, description="what to do if something else happens (\"if the "
                                                                 "dragons turn toward the corner, ...\"), short lines")
    look_for: str = Field("", description="what to check on the screen as you go, that shows the plan working or "
                                          "going wrong")


@dataclass
class PlanInput:
    place: str
    goal: str
    asked: str | None  # the user's words this turn answers
    strategies: list[P.Note]
    screen: str | None  # the latest screen as text
    picture: str | None  # what the picture is (its size, which screen)
    budget: float | None  # seconds the planner has, when she gave a time
    things: list[P.Note] = field(default_factory=list)  # what she knows of the things in this place


PLANNER = """\
You are Jophiel, planning before your hands act on the user's phone. You have no tools: you look at the picture of
the screen and write the plan your hands will follow, step by step, in {place}.

You get the goal in your own words, what the user asked, the newest picture of the screen (and the same screen as
text), your strategy notes for this place (the user's, and the ones you kept from looking back at earlier play), and
what you know of the things in it (buildings, traps, heroes, your troops and spells): what each did before.

- Plan from what the picture shows: where things are, what's there and what isn't. A strategy note fits when what it
  speaks of is in front of you; leave the ones that don't apply here. Say in strategies the ids of the notes you used.
- What the user asked comes first, before any note.
- Your hands find cards and buttons by how they look, not by name: in sees, name what you can act with as the
  picture shows it, and in each step say how its card or button looks (portrait, colour, where it sits).
- One step is one thing your hands do (place a group, use an ability, open a menu), in order, with when to do it.
  At most {steps} steps. Say where by what's around it, since the view moves with every zoom and pan; pixels only
  for controls fixed to the screen (a bar of cards, a button).
- in if_then, the few things most likely to go differently and what to do then.
- A plan rests on what the picture shows. When it shows nothing the goal can be planned on yet (a loading screen,
  another app, a menu before it), there's no plan to write: say in nothing_yet what it shows, and give no steps.
- {budget}
"""


def planner_prompt(place: str, budget: float | None) -> str:
    time_line = (f"You have about {int(budget)} seconds before your hands must act: a plan that's good enough now beats "
                 "a better one too late." if budget else "There's no deadline: take the time it needs.")
    return PLANNER.format(place=place, steps=PLAN_STEPS, budget=time_line)


def strategy_line(note: P.Note, *, review: bool = False) -> str:
    """A strategy or thing note as the planner, the reviewer and her mind read it: whose, how sure, the words."""
    whose = "the user's" if note.source == "user" else ("to try" if note.status == "to_try" else "known")
    if note.source != "user" and note.basis == "general":
        whose = "to try: from what you know of the game, not yet seen in play"
    extra = ""
    if note.pinned:
        extra += ", pinned by the user" + (": never rewrite or remove it" if review else "")
    if review and note.had:
        extra += ", used in a plan this stretch"
    if review and not note.pinned and note.revision >= P.REWORDED:
        extra += f", rewritten {note.revision - 1} times"
    return f"({whose}{extra}) {note.text}"


def render_plan_input(data: PlanInput) -> str:
    out = [f"Place: {data.place}.", f"Goal: {_cut(data.goal, 600)}"]
    if data.asked:
        out.append(f"What the user asked: \"{_cut(data.asked, 800)}\"")
    if data.strategies:
        out.append("Your strategy notes for this place (id, then the note):")
        out += [f"- {n.id} {strategy_line(n)}" for n in data.strategies]
    else:
        out.append("You have no strategy notes for this place yet: plan from what you see.")
    if data.things:
        out.append("What you know of things in this place (id, then the note):")
        out += [f"- {n.id} {strategy_line(n)}" for n in data.things]
    if data.picture:
        out.append(f"The picture: {data.picture}.")
    if data.screen:
        out.append(f"The screen as text: {_cut(data.screen, SCREEN_CHARS)}")
    return "\n".join(out)


@dataclass
class Mark:
    step: int
    status: MarkStatus
    why: str = ""
    at: float = 0.0
    after: int = 0  # how many of her steps in this stretch came before it (where it sits in the trail)


@dataclass
class LivePlan:
    """A plan of hers for the sitting, as kept in Redis (``services/strategy.py``)."""

    id: str
    place: str
    goal: str
    at: float
    sees: str
    steps: list[dict]  # {"what", "where", "when"}
    if_then: list[str] = field(default_factory=list)
    look_for: str = ""
    strategies: list[str] = field(default_factory=list)  # note ids it leaned on
    budget: float | None = None
    took: float | None = None
    picture: int | None = None  # the planner's picture, as the practice trail kept it
    asked: str | None = None
    marks: list[dict] = field(default_factory=list)  # Mark as dicts, in order
    ended: dict | None = None  # {"why", "at"}: she left it

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "LivePlan":
        names = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in names})

    def status(self) -> dict[int, dict]:
        """Each step's latest mark, by step number (1-based)."""
        out: dict[int, dict] = {}
        for m in self.marks:
            out[int(m["step"])] = m
        return out

    def next_step(self) -> int | None:
        marked = self.status()
        return next((i for i in range(1, len(self.steps) + 1) if i not in marked), None)


def check_plan(plan: Plan, strategies: list[P.Note], things: list[P.Note] = ()) -> Plan:
    """The plan as kept: notes it names that were shown, fields within bounds, at most PLAN_STEPS steps."""
    ids = {n.id for n in [*strategies, *things]}
    steps = [PlanStep(what=_cut(s.what, PLAN_FIELD_CHARS), where=_cut(s.where, PLAN_FIELD_CHARS),
                      when=_cut(s.when, PLAN_FIELD_CHARS)) for s in plan.steps if (s.what or "").strip()]
    return Plan(sees=_cut(plan.sees, 600), nothing_yet=_cut(plan.nothing_yet or "", 300), strategies=[s for s in dict.fromkeys(plan.strategies) if s in ids],
                steps=steps[:PLAN_STEPS], if_then=[_cut(t, PLAN_FIELD_CHARS) for t in plan.if_then
                                                   if (t or "").strip()][:PLAN_IF_THEN],
                look_for=_cut(plan.look_for, PLAN_FIELD_CHARS))


def _step_line(i: int, step: dict, mark: dict | None) -> str:
    line = f"{i}. {step.get('what')}"
    if step.get("where"):
        line += f" — where: {step['where']}"
    if step.get("when"):
        line += f" — when: {step['when']}"
    if mark:
        line += f" [{mark['status']}{': ' + mark['why'] if mark.get('why') else ''}]"
    return line


def plan_text(plan: LivePlan, notes: dict[str, str] | None = None) -> str:
    """The whole plan, for her: when it's made, and with the first screen of its place in a turn."""
    marked = plan.status()
    nxt = plan.next_step()
    head = f"Your plan in {plan.place} for: {plan.goal}"
    if plan.took is not None:
        head += f" (planned in {plan.took:.0f} s" + (f"; you gave it {plan.budget:.0f} s)" if plan.budget else ")")
    out = [head, f"It saw: {plan.sees}"]
    out += [_step_line(i, s, marked.get(i)) for i, s in enumerate(plan.steps, 1)]
    if plan.if_then:
        out.append("If things go differently: " + "; ".join(plan.if_then))
    if plan.look_for:
        out.append(f"Look for: {plan.look_for}")
    if plan.strategies:
        used = [f"{i}" + (f" ({_cut(notes[i], 80)})" if notes and i in notes else "") for i in plan.strategies]
        out.append("It leaned on your notes: " + "; ".join(used))
    out.append(_where_in_it(plan))
    out.append("plan_step marks a step done or skipped; end_plan leaves the plan.")
    return "\n".join(out)


def _where_in_it(plan: LivePlan, nxt_what: str = "") -> str:
    """Where she is in her plan, as facts: what's marked done, what she skipped and why, what's next."""
    marked = plan.status()
    done = [i for i in range(1, len(plan.steps) + 1) if marked.get(i, {}).get("status") == "done"]
    skipped = [(i, marked[i].get("why") or "") for i in range(1, len(plan.steps) + 1)
               if marked.get(i, {}).get("status") == "skipped"]
    parts = [f"done: step{'s' if len(done) > 1 else ''} {', '.join(map(str, done))}" if done else "none done yet"]
    parts += [f"step {i} skipped ({plan.steps[i - 1].get('what')}{': ' + why if why else ''})" for i, why in skipped]
    nxt = plan.next_step()
    parts.append(f"step {nxt} of {len(plan.steps)} next{nxt_what}" if nxt else "every step is marked")
    return "; ".join(parts) + ("" if nxt_what else ".")


def plan_reminder(plan: LivePlan) -> str:
    """With every other screen of its place: where she is in it (done, skipped and why, next)."""
    nxt = plan.next_step()
    if nxt is None:
        return f"Your plan in {plan.place}: {_where_in_it(plan)}"
    step = plan.steps[nxt - 1]
    what = (f": {step.get('what')}" + (f" — where: {step['where']}" if step.get("where") else "")
            + (f" — when: {step['when']}" if step.get("when") else ""))
    return f"Your plan in {plan.place}: {_where_in_it(plan, what)}"


def plan_for_review(plan: LivePlan) -> str:
    """A plan as a reviewer reads it: the plan, its marks and where they fell among her steps."""
    marked = plan.status()
    out = [f"Plan {plan.id} in {plan.place}, for: {_cut(plan.goal, 300)}"
           + (f" (the user had asked: \"{_cut(plan.asked, 300)}\")" if plan.asked else "")]
    if plan.picture is not None:
        out.append(f"  the planner looked at picture {plan.picture}")
    out.append(f"  it saw: {plan.sees}")
    out += [f"  {_step_line(i, s, None)}" for i, s in enumerate(plan.steps, 1)]
    if plan.if_then:
        out.append("  if things go differently: " + "; ".join(plan.if_then))
    if plan.strategies:
        out.append(f"  it leaned on notes: {', '.join(plan.strategies)}")
    for m in plan.marks:
        out.append(f"  you marked step {m['step']} {m['status']} after your step {m.get('after', '?')}"
                   + (f": {m['why']}" if m.get("why") else ""))
    unmarked = [i for i in range(1, len(plan.steps) + 1) if i not in marked]
    if unmarked:
        out.append(f"  never marked: steps {', '.join(map(str, unmarked))}")
    if plan.ended:
        out.append(f"  you left it after your step {plan.ended.get('after', '?')}: {plan.ended.get('why') or ''}")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# The strategy reviewer
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Past:
    at: str
    places: list[str]
    summary: str
    plan_judgment: str | None = None
    user_notes: str | None = None


@dataclass
class Play:
    """What the strategy reviewer reads."""

    surface: str
    places: list[str]
    asked: list[str]
    replies: list[str]
    steps: list[P.Step]
    pictures: list[str]  # captions, by index
    plans: list[LivePlan]
    hands: str  # the place reviewer's verdict on how her hands carried it out (summary, looking back, counts)
    notes: list[P.Note]  # strategy notes for these places
    past: list[Past] = field(default_factory=list)
    things: list[P.Note] = field(default_factory=list)  # thing notes for these places


class StrategyChange(BaseModel):
    action: Literal["create", "rewrite", "remove"]
    note: str | None = Field(None, description="the note's id, for rewrite and remove")
    place: str = Field(description="the game or app, as the screen names it")
    status: P.Status = Field("to_try", description="known: borne out by play here; to_try: seen once, or an idea")
    text: str = Field("", description="the strategy, in your words, first person, free text")
    evidence: str = Field(description="what in this stretch shows it (plan steps, your steps, pictures)")


class ThingChange(BaseModel):
    action: Literal["create", "rewrite", "remove"]
    note: str | None = Field(None, description="the note's id, for rewrite and remove")
    place: str = Field(description="the game or app, as the screen names it")
    status: P.Status = Field("to_try", description="known: its effect seen again in a later stretch, or the game's "
                                                   "own info screen said it; to_try: seen once")
    text: str = Field("", description="the thing by the game's name (by how it looks only if you don't know it): what "
                                      "it did to which troops and how badly, what stopped it or worked against it; "
                                      "how it looks and where it turns up only as much as it takes to recognise it")
    evidence: str = Field(description="what in this stretch shows it (your steps, screens, pictures); for general, "
                                      "which picture shows the thing and that the rest is what you know of the game")
    basis: Literal["seen", "general"] = Field("seen", description="seen: this stretch showed it; general: what you "
                                                                  "know of the game, not seen here yet")


class StrategyReview(BaseModel):
    # Field order is the order the model writes them in: it judges before it changes any note.
    summary: str = Field(description="one or two sentences: what the play was and what strategy you played, planned "
                                     "or not")
    plan_judgment: str = Field("", description="for each plan: did it fit what was visible, did the place behave as "
                                               "it expected, where it had no answer, was it followed (and when it "
                                               "wasn't, was that your hands or the plan); empty with no plan")
    user_notes: str = Field("", description="for each of the user's strategies (and the pinned ones) you played or "
                                            "were meant to: did you, and did it hold up against what happened")
    looking_back: str = Field("", description="compared with your earlier reviews here: the same strategy again and "
                                              "how it went, advice going round in circles")
    changes: list[StrategyChange] = Field(default_factory=list)
    things: list[ThingChange] = Field(default_factory=list, description="changes to your notes on things in these "
                                                                        "places")


REVIEWER = """\
You are Jophiel looking back at a stretch of play, to keep strategy notes that make you play better next time: what
to do against what, in what order, what to save for when. Another review of yours already looked at how your hands
used the tools (missed taps, wrong cards, wasted steps); its verdict is given to you. Yours is the strategy.

You get what the user said, your steps, some pictures, the plans you made (with the steps you marked done or skipped
and where), your strategy notes for these places, and your earlier strategy reviews here.

- Judge strategy by play, never by the score, stars or the result screen: those depend on the base, the army and
  luck. Judge by what the screens and pictures show happened: did the plan fit what was visible (a defence it
  ignored, an opening it missed), did the place behave the way the plan expected (troops going where it said, an
  ability landing when it said), where it had no answer for what came up, and what worked against what.
- Tell the plan from the hands. A step that failed because a tap missed or the wrong card was picked (the hands'
  verdict says so) says nothing about the strategy. A plan followed well that still went wrong does.
- Your own words in the steps and marks ("no X in this army") are what you thought then, not facts: check them
  against the pictures. What you don't see in the pictures is not seen, not absent: never write that something
  wasn't there unless a picture shows the place where it would be, without it.
- Without a plan, judge the strategy you played as it shows in your steps.
- One stretch shows what happened once: a new strategy is to_try; it becomes known when a later stretch bears it out
  and you rewrite it as known. A stretch that contradicts a note says so: rewrite or remove it.
- Before any create, read every note for the place: one about the same thing, even in other words, is rewritten,
  never added beside. Keep at most {per_place} of your own per place (the user's don't count): past it, merge two.
  A note this stretch didn't touch isn't wrong for that. Don't write a version a note has had before.
- The user's strategies: say in user_notes whether you played each one that applied and whether it held up. You may
  rewrite one of theirs only when you played it in a plan here (marked "used in a plan this stretch") and what
  happened shows it wrong or incomplete; say what in evidence, and keep what of it held. Never remove theirs.
  Pinned notes are never rewritten or removed, whoever wrote them.
- A strategy is about the place, in its words and by how things look (colour, shape, where they sit), never about the
  user, the conversation, or how to use your tools. About {aim} characters, never over {limit}.
- How to get your hands to do it is not strategy: where a tap or a drop is taken or refused (a red area, the card
  row, a boundary), which card a tap selects, how to zoom or aim. The other review keeps those as notes on your
  tools. A strategy says what to do and when; it holds however your hands carry it out.
- Step numbers and positions that only held in this stretch go in evidence, not in the note.
- Nothing worth keeping is a fine answer: no changes.

Things (in things): you also keep one note per kind of thing in a place, the way a player learns them: a building,
a trap, a hero, one of your troops or spells. A note is what the thing does: to which of your troops, how badly, what
stopped it or worked against it ("its beam melted three Electro Dragons in seconds; a Freeze on it stopped that").
How it looks and where it turns up are there only so her hands and planner recognise it. Call it by the game's name
when you recognise it (the name on an info screen, or what you know of the game), by how it looks only when you
don't.
- From what this stretch shows (basis seen): what a thing did that the pictures or the screens' text show (an info
  screen the game showed counts), or the user said. A thing seen standing there or moving, with nothing it did or
  had done to it shown, is no note from play: nothing was learned of it.
- From what you know of the game (basis general), only for a thing this stretch showed: what it is and does, as
  far as you know it. Games change with updates and you may mix things up: write only what you're fairly sure of,
  as to_try, and say in evidence which picture shows the thing. Never write general knowledge over a note from play.
- Seen once is to_try; known when the game's own info screen says it, or when a later stretch shows it doing the
  same again. Turning up again, or moving the same way again, isn't its effect seen again. A general note that play bears out is rewritten as seen (what play showed); play that shows it wrong
  rewrites or removes it.
- One note per thing: read every thing note for the place first, and rewrite the one about the same thing (even if
  it has another name, or none yet) rather than adding beside it. At most {things} of yours per place.
- The user's and pinned thing notes are never changed; when play disagrees with one of the user's, say so in
  looking_back. About {thing_aim} characters, never over {thing_limit}.
"""


def reviewer_prompt() -> str:
    return REVIEWER.format(per_place=STRATEGIES_PER_PLACE, aim=STRATEGY_AIM, limit=STRATEGY_CHARS,
                           things=THINGS_PER_PLACE, thing_aim=THING_AIM, thing_limit=THING_CHARS)


def _cut(text: str | None, limit: int) -> str:
    words = " ".join(str(text or "").split())
    return words if len(words) <= limit else words[: limit - 1] + "…"


def render_play(play: Play) -> str:
    out = [f"Surface: {play.surface}. Places: {', '.join(play.places) or 'none named'}."]
    if play.asked:
        out.append("What the user said (oldest first):")
        out += [f"- \"{_cut(a, 600)}\"" for a in play.asked]
    if play.replies:
        out.append("What you said:")
        out += [f"- \"{_cut(r, 300)}\"" for r in play.replies]
    steps = play.steps[-P.STEPS_REVIEWED:]
    skipped = len(play.steps) - len(steps)
    out.append(f"Your steps ({len(play.steps)}{f'; the first {skipped} not shown' if skipped else ''}; the screen "
               "after a step as text when it changed):")
    last_screen = None
    for i, s in enumerate(steps, skipped + 1):
        line = f"{i}. [{s.place or '?'}] {s.tool}: {_cut(s.did, STEP_CHARS)}"
        if s.said:
            line += f" — you said \"{_cut(s.said, 120)}\""
        line += f" → {_cut(s.result, 160)}"
        if s.picture is not None:
            line += f" (picture {s.picture})"
        out.append(line)
        screen = _cut(s.screen, STEP_SCREEN_CHARS)
        if screen and screen != last_screen:
            out.append(f"   screen: {screen}")
        last_screen = screen or last_screen
    if play.plans:
        out.append("Your plans:")
        out += [plan_for_review(p) for p in play.plans]
    else:
        out.append("You made no plan in this stretch.")
    if play.hands:
        out.append(f"Your review of how your hands did: {play.hands}")
    if play.pictures:
        out.append("Pictures (attached in this order):")
        out += [f"- picture {i}: {c}" for i, c in enumerate(play.pictures)]
    if play.past:
        out.append("Your earlier strategy reviews here (newest first):")
        for p in play.past[:PAST_SHOWN]:
            line = f"- {p.at} [{', '.join(p.places)}] {_cut(p.summary, 300)}"
            if p.plan_judgment:
                line += f" Plans: {_cut(p.plan_judgment, 400)}"
            if p.user_notes:
                line += f" The user's strategies: {_cut(p.user_notes, 300)}"
            out.append(line)
    if play.notes:
        out.append("Your strategy notes for these places (id, then the note):")
        for place in sorted({n.place for n in play.notes}):
            mine = sum(1 for n in play.notes if n.place == place and n.source != "user")
            theirs = sum(1 for n in play.notes if n.place == place and n.source == "user")
            out.append(f"  [{place}] {mine} of yours (at most {STRATEGIES_PER_PLACE}), {theirs} of the user's")
        for n in play.notes:
            out.append(f"- {n.id} [{n.place}] {strategy_line(n, review=True)}")
            if not n.pinned:
                out += [f"    earlier version ({h.get('at') or '?'}): {_cut(h.get('text'), STRATEGY_CHARS)}"
                        for h in n.history[:HISTORY_SHOWN]]
    else:
        out.append("You have no strategy notes for these places yet.")
    if play.things:
        out.append("Your notes on things in these places (id, then the note):")
        for place in sorted({n.place for n in play.things}):
            mine = sum(1 for n in play.things if n.place == place and n.source != "user")
            out.append(f"  [{place}] {mine} of yours (at most {THINGS_PER_PLACE})")
        for n in play.things:
            out.append(f"- {n.id} [{n.place}] {strategy_line(n, review=True)}")
    else:
        out.append("You have no notes on things in these places yet.")
    return "\n".join(out)


@dataclass(frozen=True)
class Checked:
    action: str
    note: str | None
    place: str
    status: P.Status
    text: str
    evidence: str
    theirs: bool = False  # a rewrite of one of the user's strategies
    basis: str = "seen"


_STEP_REFS = re.compile(r"\s*\((?:see\s+)?(?:plan\s+)?steps?\s+\d[\d,\s\-–&and]*\)", re.IGNORECASE)


def _text(text: str) -> str:
    return " ".join(_STEP_REFS.sub("", text or "").split())


def _same(a: str, b: str) -> bool:
    return " ".join(a.lower().split()) == " ".join(b.lower().split())


def check(review: StrategyReview, play: Play) -> tuple[list[Checked], list[str]]:
    """Keep only the changes this stretch can carry, the way the place reviewer's are held: a place in it (or one with
    a note shown), an id that was shown, evidence for every change, text within bounds and not a version the note
    has had, at most STRATEGIES_PER_PLACE of hers per place, a new one as to_try. Pinned notes are never changed;
    the user's are never removed, and rewritten only when a plan of this stretch leaned on them. Returns (kept, why
    each other went)."""
    used = {s for plan in play.plans for s in plan.strategies}
    return _check(review.changes, play.notes, play, per_place=STRATEGIES_PER_PLACE, chars=STRATEGY_CHARS,
                  theirs=lambda n: n.id in used, kept_theirs="no plan of this stretch played it")


def check_things(review: StrategyReview, play: Play) -> tuple[list[Checked], list[str]]:
    """The reviewer's changes to her thing notes, held like her strategies (at most THINGS_PER_PLACE of hers per
    place, THING_CHARS each), except that the user's are never changed at all."""
    return _check(review.things, play.things, play, per_place=THINGS_PER_PLACE, chars=THING_CHARS,
                  theirs=lambda n: False, kept_theirs="a review never changes their notes on things")


def _check(changes, notes: list[P.Note], play: Play, *, per_place: int, chars: int, theirs,
           kept_theirs: str) -> tuple[list[Checked], list[str]]:
    by_id = {n.id: n for n in notes}
    canonical = {p.lower(): p for p in [*play.places, *(n.place for n in [*play.notes, *play.things])]}
    removed = {c.note for c in changes if c.action == "remove" and c.note in by_id
               and not by_id[c.note].pinned and by_id[c.note].source != "user" and (c.evidence or "").strip()}
    held: dict[str, int] = {}
    for n in notes:
        if n.source != "user" and n.id not in removed:
            held[n.place.lower()] = held.get(n.place.lower(), 0) + 1
    kept: list[Checked] = []
    dropped: list[str] = []
    touched: set[str] = set()
    for c in changes:
        evidence = _cut(c.evidence, EVIDENCE_CHARS)
        if not evidence:
            dropped.append(f"{c.action}: no evidence")
            continue
        place = canonical.get(_cut(c.place, P.PLACE_CHARS).lower())
        old = None
        if c.action in ("rewrite", "remove"):
            old = by_id.get(c.note or "")
            if old is None:
                dropped.append(f"{c.action}: no note {c.note!r} was shown")
                continue
            if old.id in touched:
                dropped.append(f"{c.action}: {old.id} was already changed in this review")
                continue
            if old.pinned:
                dropped.append(f"{c.action}: {old.id} is pinned by the user")
                continue
            if old.source == "user" and c.action == "remove":
                dropped.append(f"remove: {old.id} is the user's (rewrite it, never remove it)")
                continue
            if old.source == "user" and not theirs(old):
                dropped.append(f"rewrite: {old.id} is the user's and {kept_theirs}")
                continue
            place = old.place
        if place is None:
            dropped.append(f"{c.action}: place {c.place!r} isn't in this stretch")
            continue
        basis = getattr(c, "basis", "seen")
        if basis == "general" and old is not None and old.basis != "general":
            dropped.append(f"{c.action}: {old.id} is from play; general knowledge doesn't change it")
            continue
        text = _text(c.text)
        if c.action != "remove":
            if not text:
                dropped.append(f"{c.action}: no text")
                continue
            if len(text) > chars:
                dropped.append(f"{c.action}: text over {chars} characters")
                continue
            if old is not None and (_same(text, old.text) and c.status == old.status):
                dropped.append(f"rewrite: {old.id} would stay as it is")
                continue
            if old is not None and any(_same(text, str(h.get("text") or "")) for h in old.history):
                dropped.append(f"rewrite: {old.id} has had that version before")
                continue
        if c.action == "create":
            if held.get(place.lower(), 0) >= per_place:
                dropped.append(f"create: {place} already has {per_place} of hers (merge instead)")
                continue
            held[place.lower()] = held.get(place.lower(), 0) + 1
        if old is not None:
            touched.add(old.id)
        status: P.Status = "to_try" if c.action == "create" or basis == "general" else c.status
        kept.append(Checked(c.action, old.id if old is not None else None, place, status, text, evidence,
                            theirs=old is not None and old.source == "user", basis=basis))
    return kept, dropped


def strategies_hint(place: str, count: int) -> str:
    """With the notes she reads at a place's first screen: that strategies exist (her planner reads them)."""
    return (f"You have {count} strategy note{'s' if count != 1 else ''} for {place}: plan_ahead reads them when you "
            "plan.")


def play_notes_text(place: str, strategies: list[P.Note], things: list[P.Note], tools: list[P.Note] | None = None
                    ) -> str:
    """Her notes on one place, as her mind reads them in conversation (``read_play_notes``): how sure each is, whose."""
    out = [f"Your notes on {place}."]
    out.append("Strategies (how you play there):" if strategies else "No strategies there yet.")
    out += [f"- {strategy_line(n)}" + (f" (since {n.updated})" if n.updated else "") for n in strategies]
    out.append("Things there (what each did when you met it):" if things else "No notes on things there yet.")
    out += [f"- {strategy_line(n)}" for n in things]
    if tools is not None:
        out.append("How your hands work there:" if tools else "No notes on your hands there yet.")
        out += [f"- {strategy_line(n)}" for n in tools]
    out.append("known: borne out by play; to try: seen once, or an idea not yet played (or only what you know of "
               "the game, when it says so); the user's: their words.")
    return "\n".join(out)
