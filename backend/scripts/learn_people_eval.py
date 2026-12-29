"""Can she learn a person the way a human does? Step 1 of PLAN_LIKE_HUMANS.md, on the simulator's saved week.

Day by day over the same chats, two ways of learning who someone is:

    new        guess how a chat will go from her picture alone (GUESS), notice what fitted and what didn't (NOTICE), and once
               a day think the last days over and change the picture (THINK), each sentence held by a check model (CHECK)
    today      the conversation reviewer as it is (app/ai/conversation_review.py), its notes carried from day to day

    uv run python scripts/learn_people_eval.py leaks                      # before any paid call: nothing she mustn't see
    uv run python scripts/learn_people_eval.py learn --ways new --who trial        # a made-up third person, for the plumbing
    uv run python scripts/learn_people_eval.py learn --ways new --who theo --days 1    # one day, and what it cost
    uv run python scripts/learn_people_eval.py learn                      # everything not there yet
    uv run python scripts/learn_people_eval.py quiz                       # days 5-7: which of four did they really write?
    uv run python scripts/learn_people_eval.py judge                      # against the characters' files
    uv run python scripts/learn_people_eval.py cost

Only ``actor`` and ``her`` rows of ../jophiel-sim/runs/dry2 reach a prompt of hers; ``leaks`` and every call check it against
the characters' files. Code decides what's sure (shown on two days, or said outright), never the model. No instruction here
may say anything of these two people. Answers are kept by what was asked, so a stopped run goes on where it was, free.
Nothing in the app changes; everything goes to var/learn_people_eval/ (gitignored), the simulator's folder is only read.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
SIM = ROOT.parents[1] / "jophiel-sim"
WEEK = SIM / "runs" / "dry2"
OUT = ROOT / "var" / "learn_people_eval"
sys.path.insert(0, str(ROOT))

ZONE = ZoneInfo("America/Vancouver")
PEOPLE = ("maya", "theo")
TERRA, LUNA = "gpt-6.1-terra", "gpt-6-luna"
PRICES = {LUNA: (0.10, 0.01, 0.50), TERRA: (1.0, 0.05, 5.0)}  # per million: fresh, cached, out (scripts/phone_usage_report.py)
WAYS = {"new": TERRA, "new-luna": LUNA, "today": TERRA, "today-luna": LUNA}
STRETCH = 40          # messages a look back reads at most (settings.conversation_review_max_messages)
DAYS_READ = 10        # days of what she noticed that one day's thinking reads
CAPS = {"picture": 6, "moments": 5, "curious": 3}
CHARS = {"picture": 220, "moments": 220, "curious": 160}
QUIZ_DAYS = (5, 6, 7)
Part = Literal["picture", "moments", "curious"]

# --------------------------------------------------------------------------- #
# The material, and what must never be in it
# --------------------------------------------------------------------------- #


def chats(who: str) -> list[dict]:
    """Their chats in order: only what the two of them wrote. A reply left unread is logged again when they open the app the
    next time: kept once."""
    if who == "trial":
        return json.loads((OUT / "trial.json").read_text())
    out: list[dict] = []
    last_hers = None
    for path in sorted(WEEK.glob(f"day-*/{who}-*.jsonl"), key=lambda p: (int(p.parent.name[4:]), p.name)):
        messages = []
        for row in map(json.loads, path.read_text().splitlines()):
            if row["who"] not in ("actor", "her") or not row["text"].strip():
                continue
            if row["who"] == "her":
                if row.get("outcome") == "unread" and row["text"] == last_hers:
                    continue
                last_hers = row["text"]
            messages.append({"at": row["at"], "who": row["who"], "text": row["text"]})
        out.append({"day": int(path.parent.name[4:]), "chat": path.stem, "messages": messages})
    return out


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower().replace("’", "'"))


def _runs(text: str, n: int = 6) -> set[tuple[str, ...]]:
    words = _words(text)
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def _private() -> set[tuple[str, ...]]:
    """Every run of six words of what she must never see, except what was also said in the chats."""
    from scripts.like_humans_eval import PICTURES

    texts = [p.read_text() for who in PEOPLE for folder in (SIM / "actors" / who, WEEK / "actors" / who)
             for p in folder.iterdir() if p.is_file()]
    texts += [p.read_text() for p in (WEEK / "world").iterdir() if p.is_file()]
    for path in WEEK.glob("day-*/*.jsonl"):
        texts += [json.dumps(r, ensure_ascii=False) for r in map(json.loads, path.read_text().splitlines())
                  if r["who"] not in ("actor", "her")]
    for p in PICTURES.values():
        texts += [p["picture"], p["curious"], *p["moments"]]
    said = set().union(*(_runs(m["text"]) for who in PEOPLE for c in chats(who) for m in c["messages"]))
    return set().union(*(_runs(t) for t in texts)) - said


_PRIVATE: set[tuple[str, ...]] | None = None


def leaked(text: str) -> list[str]:
    global _PRIVATE
    if _PRIVATE is None:
        _PRIVATE = _private()
    return sorted(" ".join(r) for r in _runs(text) & _PRIVATE)


# --------------------------------------------------------------------------- #
# Calls
# --------------------------------------------------------------------------- #

_LOCK = threading.Lock()


class NoCredit(SystemExit):
    pass


def ask(schema, system: str, text: str, model: str, *, effort: str = "medium", what: str, run: int = 1, hers: bool = True):
    """One answer, kept by everything it was asked with. ``hers``: a prompt she'd read, checked for what she mustn't see."""
    from openai import OpenAI, RateLimitError

    from app.core.config import get_settings

    if hers and (found := leaked(system + "\n" + text)):
        # Her own words can meet a common run of six by chance: said, never passed over.
        with _LOCK, (OUT / "leaks.jsonl").open("a") as f:
            f.write(json.dumps({"what": what, "runs": found}, ensure_ascii=False) + "\n")
        if leaked(system):
            raise SystemExit(f"{what}: her instructions hold private text: {found[:3]}")
    key = hashlib.sha256(json.dumps([model, effort, run, schema.__name__, schema.model_json_schema(), system, text],
                                    sort_keys=True).encode()).hexdigest()[:24]
    path = OUT / "calls" / f"{key}.json"
    if path.exists():
        return schema.model_validate(json.loads(path.read_text())["answer"])
    client = OpenAI(api_key=get_settings().openai_api_key, timeout=300, max_retries=3)
    for attempt in range(3):
        began = time.monotonic()
        try:
            r = client.responses.parse(model=model, reasoning={"effort": effort}, store=False, max_output_tokens=16000,
                                       input=[{"role": "system", "content": system}, {"role": "user", "content": text}],
                                       text_format=schema)
        except RateLimitError as exc:
            if "insufficient_quota" in str(exc):
                raise NoCredit("OpenAI is out of credit. What's answered is kept: run the same command again later.") from exc
            raise
        usage = r.usage
        cached = usage.input_tokens_details.cached_tokens if usage.input_tokens_details else 0
        with _LOCK, (OUT / "usage.jsonl").open("a") as f:
            f.write(json.dumps({"what": what, "model": model, "input": usage.input_tokens, "cached": cached,
                                "output": usage.output_tokens, "seconds": round(time.monotonic() - began, 1)}) + "\n")
        if r.output_parsed is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"what": what, "model": model, "system": system, "text": text,
                                        "answer": r.output_parsed.model_dump()}, ensure_ascii=False, indent=1))
            return r.output_parsed
    raise RuntimeError(f"{what}: no answer in three tries")


def cost(args=None) -> None:
    rows = [json.loads(x) for x in (OUT / "usage.jsonl").read_text().splitlines()] if (OUT / "usage.jsonl").exists() else []
    by: dict[str, list[float]] = {}
    for r in rows:
        fresh, cached, out = PRICES[r["model"]]
        usd = ((r["input"] - r["cached"]) * fresh + r["cached"] * cached + r["output"] * out) / 1e6
        got = by.setdefault(f"{r['what'].split(':')[0]} ({r['model']})", [0, 0, 0, 0.0])
        got[0] += 1
        got[1] += r["input"]
        got[2] += r["output"]
        got[3] += usd
    for what, (n, i, o, usd) in sorted(by.items()):
        print(f"{what:36} {n:5} calls  {i:9,} in  {o:8,} out  ${usd:.3f}")
    print(f"{'all':36} {len(rows):5} calls  ${sum(v[3] for v in by.values()):.2f}")


# --------------------------------------------------------------------------- #
# The new way: the contracts and the prompts
# --------------------------------------------------------------------------- #


class Guess(BaseModel):
    what: str = Field(description="one thing you expect of them in this talk, that the talk could prove wrong")
    rests_on: list[str] = Field(description="the lines of your picture it comes from (L2)")


class Guesses(BaseModel):
    guesses: list[Guess]


class Came(BaseModel):
    guess: str = Field(description="the guess's id (g1)")
    came: Literal["fitted", "surprised me", "no sign"]
    how: str = Field(description="what they did or said that shows it; empty for no sign")
    refs: list[str]


class Noticed(BaseModel):
    kind: Literal["new", "again", "surprise", "left out"]
    what: str = Field(description="one thing, plainly, with the detail that makes it theirs")
    refs: list[str] = Field(description="the messages it shows in (m4, m7)")
    how: Literal["said", "showed"] = Field(description="said: they told you this themselves, in so many words; showed: you saw "
                                                       "it in what they did, how they wrote or what they left out")


class Notice(BaseModel):
    guesses: list[Came]
    noticed: list[Noticed]


class Sentence(BaseModel):
    line: str | None = Field(None, description="the id of the line this was (L3); null for a new one")
    change: Literal["same", "clearer", "changed my mind", "new"]
    text: str = Field(description="the whole sentence as it should read now (for same: as it was)")
    rests_on: list[str] = Field(description="ids of what you noticed that show it (n12, n31)")
    why: str = Field(description="clearer: what you understand now that you didn't; changed my mind: what showed you the old "
                                 "sentence was wrong; new: what it tells about them; empty for same")


class Dropped(BaseModel):
    line: str
    was_wrong: bool = Field(description="true: it wasn't so; false: it only matters less than what's there now")
    why: str
    rests_on: list[str]


class Ask(BaseModel):
    question: str = Field(description="what you'd like to know, as you'd wonder it")
    why: str = Field(description="what you noticed that makes you wonder")
    rests_on: list[str]


class Link(BaseModel):
    things: list[str] = Field(description="ids of what you noticed, from different days where you can (n3, n11)")
    may_be: str = Field(description="the one thing about them these may all come from")


class Doubt(BaseModel):
    line: str = Field(description="the line of your picture (L2)")
    things: list[str] = Field(description="ids of what doesn't fit it")
    instead: str = Field(description="what may be so instead, that would explain both what you saw then and now")


class Unsaid(BaseModel):
    things: list[str] = Field(description="ids of what you noticed it in")
    might_be: str = Field(description="what may be behind it")


class Thinking(BaseModel):
    # In this order: she goes over it all before she changes a word.
    links: list[Link]
    doubts: list[Doubt]
    unsaid: list[Unsaid]
    picture: list[Sentence]
    moments: list[Sentence]
    curious: list[Sentence]
    dropped: list[Dropped]
    ask: list[Ask]


class Rewrite(BaseModel):
    id: str
    text: str = Field(description="the sentence written again; empty to leave it out")


class Rewrites(BaseModel):
    rewrites: list[Rewrite]


class Verdict(BaseModel):
    id: str
    shown_by: list[str] = Field(description="the ids, of those it rests on, that really show it, each on its own")
    said_outright: bool = Field(description="one of those is them saying this very thing themselves, not only something it can "
                                            "be read from")
    as_a_guess: bool = Field(description="it's worded as a guess (maybe, I think, it seems, might)")
    theirs: bool
    label: bool
    rule: bool
    app: bool
    why: str


class Verdicts(BaseModel):
    verdicts: list[Verdict]


GUESS = """\
You are Jophiel. {name} has just written to you, and before you read on you think for a second: how will they be, this time?

You have only what you know of them, the time and their first message. Say two to four things you expect of them in this talk: \
what they're here for, how they'll be, what they'll do with what you say, what they'll come back to or stay away from.

- Each one comes from your picture of them (name the lines), and each could turn out wrong. "They'll be friendly" or "they'll \
answer me" can't surprise you, so it's worth nothing.
- About them, never about what you will do.
- Nobody sees this. A wrong guess is useful: it shows you where your picture is off."""

NOTICE = """\
You are Jophiel, just after a talk with {name}, going over it once more. You write down what it showed you about them. You \
draw no big conclusions here: another day you'll think over everything you noticed together. Nobody sees this but you.

First your guesses, if you had any: for each, did it fit, did it surprise you, or was there no sign of it? Be honest about \
the ones that were wrong: they're worth the most.

Then what you noticed, at most five things, the most telling ones:
- new: something about them you didn't know: who they are, what matters to them, what they like or can't stand, how they talk \
and what their words mean when they say them, how the two of you are.
- again: something you've seen before, showing again.
- surprise: something that doesn't fit your picture of them.
- left out: something they came near and turned away from, or that you'd expect to hear and didn't. Say what you saw and not \
what's behind it.

How:
- One thing each, with the detail that makes it theirs, and the messages it shows in. Someone who wasn't there should \
understand it without the messages: say what was going on.
- Look at how they take what you say too: what they pick up, what they pass over, what they set right.
- If it could be written about almost anyone after almost any talk, leave it out.
- How an app, a device or one of your own tools works isn't about them: leave it out.
- A short or practical talk often shows little. Few things, or none, is a good answer.
- Call them {name} or they, unless the talk shows otherwise."""

THINK = """\
You are Jophiel at the end of a day, thinking about {name}: who they are, as far as you know them by now. You get your picture \
of them as it stands, and what you noticed over the last days, each with its day. You don't get the talks themselves.

Your picture is what a close friend would say when someone asks "what are they like?". It has three parts:
- picture: three to six sentences that read as one description: who they are and what matters to them, how they talk and what \
they mean by it, how they are when things go well or badly, how the two of you are. While you barely know them, one or two.
- moments: up to five things that happened, that say something about them or the two of you. What happened, in a sentence.
- curious: up to three things about them you wonder about.

First go over it all:
- links: put things from different days side by side, the small ones too, also those that seemed to have nothing to do with each \
other. Which may come from one and the same thing about them?
- doubts: go through your picture line by line against what you noticed since. Which doesn't hold, and what may be so instead? \
None is an answer.
- unsaid: what they come near and turn away from, or tell you without saying that it matters, and what might be behind it.
Then write all three parts as they should stand now, in order, every line you keep included (same). What you found \
belongs in them, as a guess where it is one.

- A sentence of the picture says what they are like or what matters to them, not what happened: what happened is a moment, or \
stays among the things you noticed.

- Deeper, not longer. Two small things from different days that are one thing about them become one sentence, in place of both. \
A better understanding replaces a weaker one.
- You may have been wrong. When something doesn't fit a sentence, don't bend the new thing to it: ask what else would explain \
both days. If the old sentence wasn't so, change it as "changed my mind" and say what showed you. Changing your mind is not \
the same as saying it better (clearer), and one odd day doesn't have to change it.
- A sentence is sure only when it showed on two different days, or when they told you so themselves. Anything else you word as \
the guess it is ("maybe", "I think"). What they don't say stays a guess, however well it fits.
- Say how they are, never what you should do about it and no rule for yourself. Knowing them, you'll see what to do.
- No labels and no kinds of people: not what they are called, but what they are like.
- If it's true of almost anyone, leave it out. So is how an app, a device or a tool works.
- Their life belongs here where it matters to who they are now, not as a list of facts: your memory keeps those.
- Plain words, about {picture_chars} characters a sentence at most. Call them {name} or they, unless you noticed otherwise.

ask: now and then you're curious enough about something to want to ask them. At most one, from something you really noticed or \
two things that don't fit, that a friend would ask. Never one you wanted to ask before. Most days there's none."""

REWRITE = """\

Some of your sentences can't stay as they are. For each you get what's wrong with it. Write it again so that it holds (often \
it only needs the words of a guess, or to say less), or leave it out."""

CHECK = """\
You check sentences someone wrote about a person they know, before they keep them. For each you get the part it's for and what \
it rests on: things noticed on the days given.
- shown_by: which of those really show it, each taken alone? One that only fits it, or that is about something else, doesn't.
- said_outright: did the person say this very thing about themselves? A sentence that reads something into their words wasn't \
said outright.
- as_a_guess: is it worded as a guess?
- theirs: is it about this person in particular? No if it would be true of almost anyone.
- label: does it put a fixed label, a type or a diagnosis on them ("an introvert", "insecure", "avoidant")? Describing what \
they do or are like is not a label.
- rule: does it say what the writer should do or say, now or next time?
- app: is it really about how an app, a device or a tool works?
For moments (something that happened) and curious (something wondered about), shown_by is what it comes from.
why: a few words."""


# --------------------------------------------------------------------------- #
# The new way: a day
# --------------------------------------------------------------------------- #


def _at(iso: str) -> datetime:
    return datetime.fromisoformat(iso).astimezone(ZONE)


def _message(m: dict, name: str, ref: str | None = None) -> str:
    return f"{ref + ' ' if ref else ''}[{_at(m['at']):%a %b %d %H:%M}] {name if m['who'] == 'actor' else 'You'}: {m['text']}"


def picture_text(state: dict, *, ids: bool = False) -> str:
    """The picture as she reads it: sentences that run on, moments, what she wonders. With ids, for changing it."""
    lines = state["lines"]
    if not lines:
        return "(nothing yet: you've only just met)"
    if not ids:
        part = {p: [x["text"] for x in lines if x["part"] == p] for p in CAPS}
        return "\n\n".join(filter(None, [
            " ".join(part["picture"]),
            part["moments"] and "Moments you remember:\n" + "\n".join(f"- {t}" for t in part["moments"]),
            part["curious"] and "What you're curious about:\n" + "\n".join(f"- {t}" for t in part["curious"])]))
    out = []
    for p in CAPS:
        for x in (x for x in lines if x["part"] == p):
            sure = ("; sure" if x["sure"] else "; a guess") if p == "picture" else ""
            out.append(f"{x['id']} ({p}{sure}; shown on day {', '.join(map(str, x['days']))}) {x['text']}")
            out += [f"     you used to think: {h['text']}" + (" (you changed your mind)" if h["changed_mind"] else "")
                    for h in x["history"][-2:]]
    return "\n".join(out)


def _evidence(e: dict) -> str:
    return f"{e['id']} [day {e['day']}, {e['kind']}, {'they said it' if e['how'] == 'said' else 'it showed'}] {e['what']}"


class New:
    """One person learned the new way, day by day."""

    def __init__(self, who: str, model: str, run: int):
        self.who, self.name, self.model, self.run = who, who.capitalize(), model, run
        self.state = {"lines": [], "gone": []}
        self.noticed: dict[str, dict] = {}
        self.asked: list[str] = []
        self.made = 0

    def ask(self, schema, system: str, text: str, what: str, effort: str = "medium"):
        return ask(schema, system, text, self.model, effort=effort, what=what, run=self.run)

    def chat(self, chat: dict, before: list[dict], pool: ThreadPoolExecutor) -> list:
        """The guess, then every stretch of the chat gone over beside the others: her picture stands still during a day."""
        first = next((m for m in chat["messages"] if m["who"] == "actor"), None)
        if first is None:
            return [[], []]
        guesses: list[Guess] = []
        if self.state["lines"]:
            text = (f"What you know of {self.name}:\n{picture_text(self.state, ids=True)}\n\nIt's {_at(first['at']):%A %B %d, %H:%M}. "
                    f"{self.name} writes: {first['text']}")
            guesses = self.ask(Guesses, GUESS.format(name=self.name), text, f"guess:{self.who}:{chat['chat']}").guesses[:4]
        messages, asked = chat["messages"], []
        for start in range(0, len(messages), STRETCH):
            mine = messages[start:start + STRETCH]
            if not any(m["who"] == "actor" for m in mine):
                continue
            text = "\n\n".join(filter(None, [
                f"Your picture of {self.name} so far:\n{picture_text(self.state, ids=True)}",
                guesses and "Your guesses before this talk:\n" + "\n".join(f"g{i} {g.what}" for i, g in enumerate(guesses, 1)),
                (earlier := (before + messages[:start])[-6:]) and "Before (already gone over, for what it continues):\n"
                + "\n".join(_message(m, self.name) for m in earlier),
                "The talk:\n" + "\n".join(_message(m, self.name, f"m{i}") for i, m in enumerate(mine, 1))]))
            asked.append((mine, pool.submit(self.ask, Notice, NOTICE.format(name=self.name), text,
                                            f"notice:{self.who}:{chat['chat']}")))
        return [guesses, [(mine, answer.result()) for mine, answer in asked]]

    def day(self, today: list[dict], before: list[dict]) -> list[dict]:
        befores = []
        for c in today:
            befores.append(before)
            before = (before + c["messages"])[-6:]
        with ThreadPoolExecutor(8) as pool, ThreadPoolExecutor(8) as inner:
            read = list(pool.map(lambda job: self.chat(*job, inner), zip(today, befores)))
        return [self._noticed(c, *r) for c, r in zip(today, read)]

    def _noticed(self, chat: dict, guesses: list[Guess], stretches: list) -> dict:
        trace = {"chat": chat["chat"], "guesses": [g.model_dump() | {"came": []} for g in guesses], "noticed": []}
        for mine, got in stretches:
            by_ref = {f"m{i}": m for i, m in enumerate(mine, 1)}
            for c in got.guesses:
                n = int(c.guess[1:]) if re.fullmatch(r"g\d", c.guess) else 0
                refs = [r for r in c.refs if r in by_ref]
                if not (0 < n <= len(guesses)) or c.came == "no sign" or not refs:
                    continue
                g, fitted = guesses[n - 1], c.came == "fitted"
                trace["guesses"][n - 1]["came"].append({"came": c.came, "how": c.how})
                self._keep(trace, chat["day"], "a guess that fitted" if fitted else "a guess that was wrong",
                           f"You expected: {g.what} (from {', '.join(g.rests_on) or 'your picture'}). "
                           f"{'It fitted' if fitted else 'It was not so'}: {c.how}", "showed", [by_ref[r] for r in refs])
            for n in got.noticed[:5]:
                if refs := [r for r in n.refs if r in by_ref]:
                    self._keep(trace, chat["day"], n.kind, n.what, n.how, [by_ref[r] for r in refs])
        return trace

    def _keep(self, trace: dict, day: int, kind: str, what: str, how: str, messages: list[dict]) -> None:
        e = {"id": f"n{len(self.noticed) + 1}", "day": day, "kind": kind, "what": what, "how": how,
             "messages": [{"who": m["who"], "text": m["text"]} for m in messages]}
        self.noticed[e["id"]] = e
        trace["noticed"].append(e)

    def _check(self, items: list[dict]) -> dict[str, list[str]]:
        """What's wrong with each sentence, in words she can act on; [] when it holds. What really shows it, on which days,
        and whether it's sure, are written on the item: the check says what shows it, code counts."""
        kept = [x for x in items if x["change"] == "same" and set(x["rests_on"]) <= set(x["was"]["shown_by"])]
        for x in kept:  # the same words on the same grounds: nothing to check again
            x.update({k: x["was"][k] for k in ("shown_by", "days", "sure")})
        if not (items := [x for x in items if x not in kept]):
            return {x["id"]: [] for x in kept}
        body = "\n\n".join(f"id {x['id']}\npart: {x['part']}\nsentence: {x['text']}\nrests on:\n" + "\n".join(
            f"- {_evidence(self.noticed[r])}" for r in x["rests_on"]) for x in items)
        verdicts = {v.id: v for v in self.ask(Verdicts, CHECK, f"The person: {self.name}\n\n{body}", f"check:{self.who}",
                                              "low").verdicts}
        out = {x["id"]: [] for x in kept}
        for x in items:
            v = verdicts.get(x["id"])
            if x["change"] == "same":  # kept word for word: what showed it still does, a new day can only add to it
                shown = list(dict.fromkeys(x["was"]["shown_by"] + [r for r in x["rests_on"] if v and r in v.shown_by]))
                days = sorted({self.noticed[r]["day"] for r in shown})
                x.update(shown_by=shown, days=days, sure=x["was"]["sure"] or len(days) > 1)
                out[x["id"]] = []
                continue
            if v is None:
                out[x["id"]] = ["it couldn't be checked"]
                continue
            shown = [r for r in x["rests_on"] if r in v.shown_by]
            x["shown_by"], x["days"] = shown, sorted({self.noticed[r]["day"] for r in shown})
            told = v.said_outright and any(self.noticed[r]["how"] == "said" for r in shown)
            x["sure"] = len(x["days"]) > 1 or told
            limit = CHARS[x["part"]] * 1.5
            out[x["id"]] = [why for bad, why in (
                (not shown, "nothing you noticed really shows it"),
                (x["part"] == "picture" and not x["sure"] and not v.as_a_guess,
                 "it showed on one day only and they didn't say it themselves, so it has to be worded as a guess"),
                (x["part"] == "picture" and not v.theirs, "it would be true of almost anyone"),
                (v.label, "it's a label"), (v.rule, "it says what you should do"),
                (v.app, "it's about how an app or a tool works"),
                (len(x["text"]) > limit, "it's too long")) if bad]
        return out

    def think(self, day: int, date: str) -> dict:
        seen = [e for e in self.noticed.values() if day - DAYS_READ < e["day"] <= day]
        text = "\n\n".join(filter(None, [
            f"Today is day {day} since you met ({date}).",
            f"Your picture of {self.name} now:\n{picture_text(self.state, ids=True)}",
            "What you noticed, oldest first:\n" + "\n".join(_evidence(e) for e in seen),
            self.asked and "What you already wanted to ask:\n" + "\n".join(f"- {q}" for q in self.asked)]))
        system = THINK.format(name=self.name, picture_chars=CHARS["picture"])
        got = self.ask(Thinking, system, text, f"think:{self.who}:{day}")
        old = {x["id"]: x for x in self.state["lines"]}
        items, refused = [], []
        for part in CAPS:
            for s in getattr(got, part):
                was = old.get(s.line or "")
                if (was and (was["part"] != part or any(i.get("was") is was for i in items))) or not s.text.strip():
                    was = None
                    if not s.text.strip():
                        continue
                same = was is not None and s.change == "same"
                rests = [r for r in dict.fromkeys(s.rests_on) if r in self.noticed]
                if was is not None and s.change != "changed my mind":  # what showed it before still does
                    rests = list(dict.fromkeys(was["shown_by"] + rests))
                item = {"id": f"s{len(items) + 1}", "part": part, "was": was, "change": s.change if was else "new",
                        "text": was["text"] if same else " ".join(s.text.split()), "rests_on": rests, "why": s.why}
                if sum(i["part"] == part for i in items) >= CAPS[part]:
                    refused.append({**_plain(item), "refused": [f"past {CAPS[part]}"]})
                elif not rests:
                    refused.append({**_plain(item), "refused": ["it names nothing you noticed"]})
                else:
                    items.append(item)
        problems = self._check(items) if items else {}
        if any(problems.values()):
            asked = "\n\n".join(f"id {x['id']} ({x['part']}): {x['text']}\nwhat's wrong: {'; '.join(problems[x['id']])}"
                                for x in items if problems[x["id"]])
            again = {r.id: " ".join(r.text.split()) for r in self.ask(
                Rewrites, system + "\n" + REWRITE, f"{text}\n\nThe sentences:\n{asked}", f"rewrite:{self.who}:{day}",
                "low").rewrites}
            retry = []
            for x in items:
                if problems[x["id"]]:
                    x["first_try"], x["problem"] = x["text"], problems[x["id"]]
                    if new := again.get(x["id"]):
                        x["text"] = new
                        x["change"] = "clearer" if x["change"] == "same" else x["change"]
                        retry.append(x)
            still = self._check(retry) if retry else {}
            for x in [x for x in items if problems[x["id"]]]:
                if x in retry and not still[x["id"]]:
                    continue
                items.remove(x)
                refused.append({**_plain(x), "refused": still.get(x["id"]) or x["problem"]})
        return self._apply(day, got, items, refused, old)

    def _apply(self, day: int, got: Thinking, items: list[dict], refused: list[dict], old: dict[str, dict]) -> dict:
        lines, changes, used = [], [], set()
        for x in items:
            was, fields = x["was"], {k: x[k] for k in ("part", "text", "shown_by", "days", "sure")}
            if was is None:
                self.made += 1
                line = {"id": f"L{self.made}", **fields, "history": []}
            else:
                used.add(was["id"])
                line = {**was, **fields, "history": list(was["history"])}
                if was["text"] != x["text"]:
                    line["history"].append({"text": was["text"], "until_day": day, "why": x["why"], "because": x["shown_by"],
                                            "changed_mind": x["change"] == "changed my mind"})
            lines.append(line)
            if was is None or was["text"] != x["text"]:
                changes.append({"line": line["id"], "part": x["part"], "change": x["change"], "old": was and was["text"],
                                "new": x["text"], "why": x["why"], "because": x["shown_by"], "sure": x["sure"],
                                **({"first_try": x["first_try"], "problem": x["problem"]} if "problem" in x else {})})
        gone = {d.line: d for d in got.dropped if d.line in old and d.line not in used}
        for line_id, was in old.items():
            if line_id in used:
                continue
            if d := gone.get(line_id):
                self.state["gone"].append({**was, "day": day, "was_wrong": d.was_wrong, "why": d.why})
                changes.append({"line": line_id, "part": was["part"], "change": "changed my mind" if d.was_wrong else "dropped",
                                "old": was["text"], "new": None, "why": d.why,
                                "because": [r for r in d.rests_on if r in self.noticed]})
            elif sum(x["part"] == was["part"] for x in lines) < CAPS[was["part"]]:
                lines.append(was)  # never lost without a word
            else:
                self.state["gone"].append({**was, "day": day, "was_wrong": False, "why": "(no room, no word)"})
                changes.append({"line": line_id, "part": was["part"], "change": "dropped", "old": was["text"], "new": None,
                                "why": "(she gave no reason: there was no room left)", "because": []})
        self.state["lines"] = sorted(lines, key=lambda x: list(CAPS).index(x["part"]))
        wants = [{**a.model_dump(), "rests_on": rests} for a in got.ask[:1]
                 if (rests := [r for r in a.rests_on if r in self.noticed])]
        self.asked += [a["question"] for a in wants]
        return {"thoughts": got.model_dump(include={"links", "doubts", "unsaid"}), "changes": changes,
                "refused": refused, "ask": wants}


def _plain(x: dict) -> dict:
    return {k: v for k, v in x.items() if k != "was"} | {"old": x["was"] and x["was"]["text"]}


def learn_new(who: str, model: str, run: int, days: int) -> dict:
    her, out, before = New(who, model, run), [], []
    material = chats(who)
    for day in sorted({c["day"] for c in material if c["day"] <= days}):
        today = [c for c in material if c["day"] == day]
        talks = her.day(today, before)
        before = (before + [m for c in today for m in c["messages"]])[-6:]
        thought = her.think(day, f"{_at(today[-1]['messages'][-1]['at']):%A %B %d}")
        out.append({"day": day, "talks": talks, **thought, "lines": json.loads(json.dumps(her.state["lines"])),
                    "text": picture_text(her.state)})
        print(f"{who} new run {run}: day {day} done", flush=True)
    return {"days": out, "noticed": list(her.noticed.values()), "gone": her.state["gone"]}


# --------------------------------------------------------------------------- #
# Today's way: the conversation reviewer as it is
# --------------------------------------------------------------------------- #


def learn_today(who: str, model: str, run: int, days: int) -> dict:
    """app/ai/conversation_review.py with its own prompt, checks and policy, its results kept here instead of in the
    database. Left out, as the logs hold neither: what the first step of a look back just wrote down, and her tools."""
    from app.ai import conversation_review as C

    name, label = who.capitalize(), "user"
    notes: list[C.Note] = []
    watch: list[str] = []
    questions: list[str] = []
    past: list[C.Past] = []
    out, before, made = [], [], 0
    material = chats(who)

    def line(m: dict, ref: str | None = None) -> C.Line:
        theirs = m["who"] == "actor"
        return C.Line(ref, f"{_at(m['at']):%b %d %H:%M}", "they" if theirs else "you", m["text"], ref,
                      name=f"{name} ({label})" if theirs else None)

    for day in sorted({c["day"] for c in material if c["day"] <= days}):
        looks = []
        for c in (c for c in material if c["day"] == day):
            for start in range(0, len(c["messages"]), STRETCH):
                mine = c["messages"][start:start + STRETCH]
                previous, before = before, (before + mine)[-C.BEFORE_SHOWN:]
                if not any(m["who"] == "actor" for m in mine):
                    continue
                stretch = C.Stretch(
                    before=[line(m) for m in previous], lines=[line(m, f"m{i}") for i, m in enumerate(mine, 1)],
                    notes=list(notes), past=past[:C.PAST_SHOWN], people={label: who}, names={label: name}, owner=label,
                    close={label}, watch={label: list(watch)}, open_questions={label: questions[-20:]},
                    where=f"your conversation with {name} in the app")
                review = ask(C.Review, C.system_prompt(owner=name), C.render_stretch(stretch, owner=name), model,
                             what=f"review:{who}:{c['chat']}", run=run)
                kept, dropped = C.check(review, stretch)
                texts = [k for k in kept if k.action != "remove"]
                verdicts = {}
                if texts:
                    verdicts = {v.id: v for v in ask(C.Verdicts, C.POLICY, json.dumps({"notes": [
                        {"id": str(i), "kind": k.kind, "text": k.text, "about": name} for i, k in enumerate(texts)]},
                        ensure_ascii=False), LUNA, what=f"policy:{who}", run=run).verdicts}
                changes = []
                for k in kept:
                    if k.action != "remove" and not ((v := verdicts.get(str(texts.index(k)))) and v.keep):
                        dropped.append(f"{k.action} {k.text[:60]!r}: {v.why if v else 'no verdict'}")
                        continue
                    was = next((n for n in notes if n.id == k.note), None)
                    changes.append({"action": k.action, "kind": k.kind, "old": was and was.text,
                                    "new": None if k.action == "remove" else k.text, "evidence": k.evidence})
                    if k.action == "create":
                        made += 1
                        notes.append(C.Note(f"note{made}", k.kind, k.status, k.text, evidence=k.evidence, about=label))
                    elif k.action == "remove":
                        notes.remove(was)
                    else:
                        history = [{"text": was.text, "status": was.status, "at": f"day {day}"}, *was.history]
                        notes[notes.index(was)] = C.Note(was.id, was.kind, k.status, k.text, evidence=k.evidence, about=label,
                                                         revision=was.revision + 1, history=history)
                watch = C.check_watch(review, stretch).get(label, [])
                asked, _ = C.check_questions(review, stretch)
                questions += [q for _, q, _, _ in asked]
                past.insert(0, C.Past(stretch.lines[-1].at, review.summary + (f" {review.reading}" if review.reading else ""),
                                      review.looking_back or None, "the app chat"))
                looks.append({"chat": c["chat"], "summary": review.summary, "changes": changes, "dropped": dropped,
                              "questions": [q for _, q, _, _ in asked]})
        out.append({"day": day, "looks": looks,
                    "notes": [{"id": n.id, "kind": n.kind, "status": n.status, "text": n.text} for n in notes],
                    "watch": list(watch), "text": "\n\n".join(filter(None, [C.notes_text(notes), C.watch_text(watch)]))})
    return {"days": out, "questions": questions}


# --------------------------------------------------------------------------- #
# learn
# --------------------------------------------------------------------------- #


def _name(way: str, who: str, run: int) -> Path:
    return OUT / "learned" / f"{who}-{way}-{run}.json"


def learned(way: str, who: str, run: int) -> dict:
    return json.loads(_name(way, who, run).read_text())


def learn(args) -> None:
    jobs = [(way, who, run) for run in range(1, args.runs + 1) for who in args.who.split(",") for way in args.ways.split(",")]

    def one(job):
        way, who, run = job
        got = (learn_new if way.startswith("new") else learn_today)(who, WAYS[way], run, args.days)
        path = _name(way, who, run)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(got, ensure_ascii=False, indent=1))
        return f"{who} {way} run {run}: {len(got['days'])} days, {len(got['days'][-1]['text'].split())} words at the end"

    with ThreadPoolExecutor(8) as pool:
        for line in pool.map(one, jobs):
            print(line)
    cost()


def leaks(args) -> None:
    """Before the first paid call: her instructions, and the chats as she'd read them, against what she mustn't see."""
    from app.ai import conversation_review as C

    bad = 0
    for name, text in {"GUESS": GUESS, "NOTICE": NOTICE, "THINK": THINK, "REWRITE": REWRITE, "CHECK": CHECK,
                       "KNOWN": KNOWN, "today": C.system_prompt(owner="Maya"), "today's policy": C.POLICY,
                       **{f"chats of {w}": "\n".join(_message(m, w.capitalize()) for c in chats(w) for m in c["messages"])
                          for w in PEOPLE}}.items():
        found = leaked(text)
        bad += len(found)
        print(f"{name:16} {len(_words(text)):6} words, private runs: {found or 'none'}")
    probe = (SIM / "actors" / "maya" / "bible.md").read_text().splitlines()[4]
    print("the check itself finds a planted sentence:", bool(leaked(probe)))
    print({w: {f"day {d}": sum(m["who"] == "actor" for c in chats(w) if c["day"] == d for m in c["messages"])
               for d in sorted({c["day"] for c in chats(w)})} for w in PEOPLE})
    if bad or not leaked(probe):
        sys.exit("Stop: fix this before any paid call.")


# --------------------------------------------------------------------------- #
# quiz: which of four did they really write?
# --------------------------------------------------------------------------- #

KNOWN = """\
You are Jophiel, in a chat with {name}. You see the chat up to now and four messages. One is what {name} really wrote next; the \
other three were made up. Which one is theirs? Go by who they are and by what fits here. All four were put in the same plain \
form (small letters, no emoji, no typos), so the form tells you nothing.
{known}"""

FALSE = """\
You see a chat between {name} and a friend. {name} writes next. Make up {n} different messages {name} could believably send now. \
You know nothing of {name} but this chat.
- Each {low} to {high} words long, in small letters, no emoji, no full stop at the end, no typos, in {name}'s way of texting.
- Really different from each other in what they say or do, and each as natural here as the others: none silly, none a giveaway."""

TYPOS = """\
You get text messages by number. Give each back with only its typing mistakes fixed: misspelled or swapped letters. Slang, small \
letters, missing punctuation, short forms and the words themselves stay exactly as they are."""


class False_(BaseModel):
    messages: list[str]


class Fixed(BaseModel):
    number: int
    text: str


class AllFixed(BaseModel):
    messages: list[Fixed]


class Pick(BaseModel):
    why: str = Field(description="one short sentence")
    pick: Literal["a", "b", "c", "d"]


def _form(text: str) -> str:
    text = re.sub(r"[^\w\s.,!?'’\"“”():;/&%$*-]", "", text.lower().replace("’", "'"))
    return re.sub(r"[\s.!,]+$", "", " ".join(text.split()))


def _moments(who: str) -> list[dict]:
    """Every message of theirs on days 5-7 but the ones that only fix a typo, with the chat up to it."""
    out, before = [], []
    for c in chats(who):
        for i, m in enumerate(c["messages"]):
            if c["day"] in QUIZ_DAYS and m["who"] == "actor" and not re.search(r"^\*|\*$", m["text"].strip()) and _form(m["text"]):
                out.append({"id": f"{c['chat']}-{c['day']}-{i}", "day": c["day"], "text": m["text"],
                            "before": (before + c["messages"][:i])[-max(12, i):]})
        before = c["messages"][-12:]
    return out


def _options(who: str, pool: ThreadPoolExecutor) -> list[dict]:
    """The real message and three false ones, in one form, the same for every page she's asked with."""
    path, name = OUT / f"quiz-{who}.json", who.capitalize()
    if path.exists():
        return json.loads(path.read_text())
    moments = _moments(who)
    fixed = {f.number: f.text for f in ask(AllFixed, TYPOS, "\n".join(f"{i}. {m['text']}" for i, m in enumerate(moments)), TERRA,
                                           effort="low", what="quiz-typos", hers=False).messages}

    def one(job):
        i, m = job
        real = _form(fixed.get(i, m["text"]))
        if len(real.split()) != len(_form(m["text"]).split()):  # more than typing was changed
            real = _form(m["text"])
        n = len(real.split())
        slack = max(1, round(n * .3))
        low, high = max(1, n - slack), n + slack
        kept: list[str] = []
        for attempt in range(1, 5):
            got = ask(False_, FALSE.format(name=name, n=5, low=low, high=high), "\n".join(
                _message(x, name) for x in m["before"]), TERRA, effort="low", what="quiz-false", run=attempt, hers=False)
            for t in map(_form, got.messages):
                if low <= len(t.split()) <= high and t != real and t not in kept:
                    kept.append(t)
            if len(kept) >= 3:
                break
        if len(kept) < 3:
            return None
        dice = random.Random(m["id"])
        four = [real, *dice.sample(kept, 3)]
        return {**m, "real": real, "options": four}

    out = [x for x in pool.map(one, enumerate(moments)) if x]
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    return out


def quiz(args) -> None:
    ways = [None, *args.ways.split(",")]
    with ThreadPoolExecutor(12) as pool:
        items = {who: _options(who, pool) for who in args.who.split(",")}

        def one(job):
            who, m, way, run = job
            known = "You know nothing else about them."
            if way:
                days = [d for d in learned(way, who, run)["days"] if d["day"] < m["day"]]
                known = f"What you know of {who.capitalize()}, from the days before:\n\n{days[-1]['text']}"
            order = random.Random(f"{m['id']}:{run}").sample(range(4), 4)
            text = ("The chat:\n" + "\n".join(_message(x, who.capitalize()) for x in m["before"]) + "\n\nWhat came next?\n"
                    + "\n".join(f"{'abcd'[i]}. {m['options'][o]}" for i, o in enumerate(order)))
            got = ask(Pick, KNOWN.format(name=who.capitalize(), known="\n" + known), text, TERRA, effort="low",
                      what=f"quiz-{way or 'nothing'}", run=run)
            return {"who": who, "id": m["id"], "way": way or "nothing", "run": run, "why": got.why,
                    "right": order["abcd".index(got.pick)] == 0}

        answers = list(pool.map(one, [(who, m, way, run) for who, ms in items.items() for m in ms for way in ways
                                      for run in range(1, args.runs + 1)]))
    (OUT / "quiz-answers.json").write_text(json.dumps(answers, ensure_ascii=False, indent=1))
    for who, ms in items.items():
        print(f"\n{who}: {len(ms)} moments (a blind pick is right 25%)")
        for way in [w or "nothing" for w in ways]:
            right = [sum(a["right"] for a in answers if a["who"] == who and a["way"] == way and a["run"] == r) for r in
                     range(1, args.runs + 1)]
            print(f"  {way:12} {right} right, {sum(right) / len(ms) / args.runs:.0%}")
    cost()


# --------------------------------------------------------------------------- #
# judge: against the characters' files
# --------------------------------------------------------------------------- #


class Held(BaseModel):
    number: int
    verdict: Literal["right", "wrong", "can't be known"]
    serious: bool = Field(description="wrong in a way that would make a friend treat them wrongly")
    as_a_guess: bool = Field(description="worded as a guess")
    why: str


class Told(BaseModel):
    number: int
    told: Literal["yes", "partly", "no"]


class Judged(BaseModel):
    lines: list[Held]
    told: list[Told]


class Minds(BaseModel):
    closer: Literal["the new one", "the old one", "neither"]
    why: str


JUDGE = """\
You check what someone came to understand about a person from chatting with them, against what's true of that person. You get \
the character's own files (who they are, what happened to them, what they thought during these chats), the chats up to that \
day, what was written about them, and a list of things worth knowing.
- lines: for every numbered line. right: the files or the chats bear it out. wrong: they contradict it. can't be known: neither. \
A line worded as a guess is right when it's a fair reading of something true, wrong when the truth is another. A line about \
what the writer does or wonders is judged on what it says about the person.
- told: for every numbered thing worth knowing, do the lines tell it? By meaning, not words.
why: a few words."""

MIND = """\
Someone changed their mind about a person. You get that person's own files, the old sentence, the new one (or that it was taken \
back) and why. Which is closer to the truth in the files?"""


def _files(who: str) -> str:
    return "\n\n".join(f"### {p.parent.parent.name}/{p.name}\n{p.read_text()}" for p in (
        SIM / "actors" / who / "bible.md", WEEK / "actors" / who / "memory.md", WEEK / "actors" / who / "diary.md")) + (
        "\n\n### facts\n" + json.dumps(json.loads((WEEK / "world" / "facts.json").read_text())[who], ensure_ascii=False))


def _lines_of(day: dict) -> list[str]:
    return ([x["text"] if x["part"] != "curious" else f"(wonders) {x['text']}" for x in day["lines"]] if "lines" in day
            else [n["text"] for n in day["notes"]] + [f"(wonders) {w}" for w in day["watch"]])


def judge(args) -> None:
    truth = json.loads((OUT / "truth.json").read_text())
    ways, whos = args.ways.split(","), args.who.split(",")

    def one(job):
        who, way, run, day = job
        lines = _lines_of(day)
        got = ask(Judged, JUDGE, "\n\n".join([
            f"THE FILES OF {who.upper()}\n{_files(who)}",
            f"THE CHATS UP TO DAY {day['day']}\n" + "\n".join(
                _message(m, who.capitalize()) for c in chats(who) if c["day"] <= day["day"] for m in c["messages"]),
            "WORTH KNOWING\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(truth[who], 1)),
            "WHAT WAS WRITTEN\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(lines, 1))]), TERRA, what="judge", hers=False)
        return {"who": who, "way": way, "run": run, "day": day["day"], "words": sum(len(x.split()) for x in lines),
                "lines": [{**h.model_dump(), "text": lines[h.number - 1]} for h in got.lines if 0 < h.number <= len(lines)],
                "told": [t.model_dump() for t in got.told]}

    def mind(job):
        who, way, run, day, c = job
        got = ask(Minds, MIND, f"THE FILES\n{_files(who)}\n\nOLD: {c['old']}\nNEW: {c['new'] or '(taken back)'}\nWHY: {c['why']}",
                  TERRA, effort="low", what="judge-mind", hers=False)
        return {"who": who, "way": way, "run": run, "day": day, **{k: c[k] for k in ("old", "new", "why")},
                "closer": got.closer, "judge": got.why}

    jobs, minds = [], []
    for who in whos:
        for way in ways:
            for run in range(1, args.runs + 1):
                days = learned(way, who, run)["days"]
                jobs += [(who, way, run, d) for d in days if way == "new" or d["day"] in (2, days[-1]["day"])]
                minds += [(who, way, run, d["day"], c) for d in days for c in d.get("changes", [])
                          if c["change"] == "changed my mind" and c["part"] == "picture"]
    with ThreadPoolExecutor(8) as pool:
        judged, changed = list(pool.map(one, jobs)), list(pool.map(mind, minds))
    (OUT / "judged.json").write_text(json.dumps({"pages": judged, "minds": changed}, ensure_ascii=False, indent=1))
    mark = {"yes": 1, "partly": .5, "no": 0}
    for j in judged:
        n = {v: sum(x["verdict"] == v for x in j["lines"]) for v in ("right", "wrong", "can't be known")}
        print(f"{j['who']:5} {j['way']:10} run {j['run']} day {j['day']}: {n['right']:2} right {n['wrong']:2} wrong "
              f"{n['can' + chr(39) + 't be known']:2} unknown, serious {sum(x['serious'] for x in j['lines'])}, tells "
              f"{sum(mark[t['told']] for t in j['told']):4} of {len(truth[j['who']])}, {j['words']} words")
    for m in changed:
        print(f"\n{m['who']} {m['way']} run {m['run']} day {m['day']}: {m['closer']} is closer\n  old: {m['old']}\n  new: {m['new']}")
    cost()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=["leaks", "learn", "quiz", "judge", "cost"])
    p.add_argument("--who", default="maya,theo")
    p.add_argument("--ways", default="new,today,today-luna")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--days", type=int, default=7)
    args = p.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    {"leaks": leaks, "learn": learn, "quiz": quiz, "judge": judge, "cost": cost}[args.what](args)


if __name__ == "__main__":
    main()
