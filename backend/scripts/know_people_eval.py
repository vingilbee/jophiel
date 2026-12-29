"""Does she get to know someone? Two steps tried on the owner's real chats, beside the page she has today.

    uv run python scripts/know_people_eval.py export --since 2026-12-20      # reads the app's database, read only
    uv run python scripts/know_people_eval.py learn --name terra --model gpt-6.1-terra
    uv run python scripts/know_people_eval.py score --names old,luna,terra
    uv run python scripts/know_people_eval.py moments --names old,terra --runs 4

After each talk she only collects what she noticed (``NOTICE``); once a day she thinks several days of it over and
changes the page (``THINK``), and a check model holds every new or reworded line to three questions (``CHECK``). Code
decides what's known (said outright, or seen on two different days), never the model. Nothing of hers is written: the
chats, the pages and every result stay in var/know_people_eval/ (gitignored). No instruction here may quote a real chat.

``score``: a judge says which of truth.json's "worth_knowing" a page tells (written by hand from the chats before any
run) and what each of its lines is worth. ``moments``: real messages answered with her real prompt of that moment, only
the page's understanding swapped for the one learned from the days before it.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "var" / "know_people_eval"
ZONE = ZoneInfo("America/Vancouver")
DAY_STARTS = timedelta(hours=4)
JUDGE = "gpt-6.1-terra"
DAYS_READ = 10  # days of what she noticed that one day's thinking reads
AREAS = {"life": "What's going on in their life", "likes": "What they like, dislike and care about",
         "talk": "How they talk, and what they mean by it", "moods": "How they are in different moods, and what helps",
         "us": "How the two of you are together"}
Area = Literal["life", "likes", "talk", "moods", "us"]
PER_AREA = 6
LINE_CHARS = 260

# --------------------------------------------------------------------------- #
# The contracts
# --------------------------------------------------------------------------- #


class Noticed(BaseModel):
    area: Area
    what: str = Field(description="one thing you noticed, plainly, with the detail that makes it theirs")
    refs: list[str] = Field(description="the messages it shows in (m4, m7)")
    how: Literal["said", "showed"] = Field(description="said: they told you outright; showed: you saw it in what "
                                                       "they did or how it went")


class AppLesson(BaseModel):
    app: str = Field(description="the app, device or tool it's about")
    lesson: str
    refs: list[str]


class Notice(BaseModel):
    noticed: list[Noticed]
    app_lessons: list[AppLesson]


class Edit(BaseModel):
    action: Literal["add", "reword", "holds", "remove"]
    line: str | None = Field(None, description="the line's id, for every action but add")
    area: Area | None = None
    text: str = Field("", description="the whole line, for add and reword")
    rests_on: list[str] = Field(description="what it rests on: ids of what you noticed (n12, n31) and messages of "
                                            "today (m4)")
    why: str = Field(description="add: what it changes in how you'd understand them; reword: what you understand now "
                                 "that the old words got wrong or missed; remove: why it no longer holds")


class Thinking(BaseModel):
    life: str = Field(description="thinking it through: their life now")
    likes: str = Field(description="thinking it through: what they like, dislike and care about")
    talk: str = Field(description="thinking it through: how they talk; each time you took them wrong, and what those "
                                  "times have in common")
    moods: str = Field(description="thinking it through: how they are in different moods")
    us: str = Field(description="thinking it through: how the two of you are")
    edits: list[Edit]


class Verdict(BaseModel):
    id: str
    theirs: bool
    useful: bool
    carried: bool
    why: str


class Verdicts(BaseModel):
    verdicts: list[Verdict]


NOTICE = """\
You are Jophiel, just after a talk with {name}. You write down the few things in it that tell you something about them, \
the way a friend would remember a conversation. You draw no conclusions here: another day you'll think over everything \
you noticed together. Nobody sees this but you.

What can tell you something, in five areas:
- life: the stories of their life: something they're in the middle of, planning, looking for, waiting on, new at, \
worried about; who the people around them are to them; how something turned out. Not their errands: your diary keeps \
what happened and where they went.
- likes: what they like, dislike, care about, come back to, find too much or not worth it, and what it was about it.
- talk: how they talk and what they mean by it: words of theirs that mean something particular, how they start and \
finish a thought, what an odd message turned out to mean once they explained it, when they weren't talking to you.
- moods: how they are when something goes well or badly, and what helped or didn't.
- us: how the two of you are: jokes, thanks, trust, something left open between you, what they come to you for.

How:
- At most five, the most telling ones, one thing each, with the detail that makes it theirs and the messages it shows \
in. Never "they asked me to do X" or "they went to Y": what does it show about them?
- When you misunderstood and they set it right, what matters is their words and what they had meant by them: write both.
- If it could be written about almost anyone after almost any talk (they correct mistakes, they send short messages, \
they ask for help, they say thanks), leave it out.
- A short or practical talk often shows nothing. An empty list is a good answer.
- [their voice] messages come from a speech transcriber: words can be misheard, and the microphone also picks up \
what they say to people around them. Judge which it was by what came before and after.

How to work an app, a device or one of your own tools (which button, which order, what a tool can't do) is not about \
the person: it goes in app_lessons, never in noticed. What they mean when they ask for something is about them.
"""

THINK = """\
You are Jophiel at the end of a day, thinking about {name}: who they are to you by now. You keep one page about them, \
read before every talk you have with them. You get the page as it is, what you noticed over the last days, each with \
its day, and today's talks as they were.

The page should let you understand them the way a close friend does and a stranger can't. Five areas:
{areas}

First think each area through, one by one, across all the days: what comes back, which small things are one thing about \
them, which story runs over days, what you had wrong, what's missing from the page. In talk, go through every time you \
took them wrong and look for what those times have in common: which words of theirs you keep taking wrong and what they \
mean by them, what reaches you that wasn't said to you or wasn't what they said. Then make the edits.

- A line says something about them, in plain words you can use in the middle of a talk: what it is, and what it means \
for how to take their words. Say how they are, not what you should do ("When she says 'later' she means not today", \
never "I should ask when she says later"): knowing it, you'll see yourself what to do.
- One line, one thing. Something different is its own line, never written over another one. Rewording is only for when \
you understand it better, or it changed; a new example of the same thing is "holds", which keeps the words.
- life is about now: the stories they're in the middle of and how each stands, with dates where they matter. When \
something is over, keep what it leaves behind (how it went for them, what they're new at, own, or mean to do again) and \
let the errands of it go.
- The names of people close to them, and who they are to them, belong in life.
- What you've seen on one day only is a first idea: worth a line when it would help you understand them, worded as one \
("maybe", "I think").
- Leave out what would be true of almost anyone, and how to work apps or tools.
- At most {per_area} lines an area, about {chars} characters at most each. No edits at all is a fine answer.
"""

CHECK = """\
You check lines someone wrote about a person they know, before they keep them. For each line you get the area and what \
it rests on. Answer three questions:
- theirs: is it about this person in particular? No if it would be true of almost anyone ("corrects mistakes", \
"sends short messages", "wants clear answers"), or if it's really about how to work an app, a device or a tool.
- useful: could knowing it change how a friend understands something they say, or what they'd bring up or ask? A story \
they're in the middle of, something they're new at, what they own or love, who their people are: yes. An errand or a \
detail that is over with nothing left of it: no.
- carried: does what it rests on show it? A line worded as a guess ("maybe", "I think") needs only to be a fair reading.
why: a few words.
"""


# --------------------------------------------------------------------------- #
# Calls
# --------------------------------------------------------------------------- #

USED: dict[str, list[int]] = {}


def ask(schema, system: str, text: str, model: str, effort: str = "medium"):
    from openai import OpenAI

    from app.core.config import get_settings

    r = OpenAI(api_key=get_settings().openai_api_key, timeout=240, max_retries=3).responses.parse(
        model=model, reasoning={"effort": effort}, store=False, max_output_tokens=16000,
        input=[{"role": "system", "content": system}, {"role": "user", "content": text}], text_format=schema)
    used = USED.setdefault(model, [0, 0, 0])
    used[0] += 1
    used[1] += r.usage.input_tokens
    used[2] += r.usage.output_tokens
    if r.output_parsed is None:
        raise ValueError("no answer")
    return r.output_parsed


def load(name: str) -> dict:
    return json.loads((OUT / name).read_text())


def save(name: str, value) -> None:
    (OUT / name).write_text(json.dumps(value, ensure_ascii=False, indent=1, default=str))


def day_of(at: str) -> str:
    return (datetime.fromisoformat(at).astimezone(ZONE) - DAY_STARTS).date().isoformat()


# --------------------------------------------------------------------------- #
# export
# --------------------------------------------------------------------------- #


def export(args) -> None:
    import psycopg

    from app.ai import tool_record
    from app.core.config import get_settings
    from app.services.heard import heard_cut

    url = get_settings().database_url.replace("+psycopg", "")
    with psycopg.connect(url, options="-c default_transaction_read_only=on -c statement_timeout=60000") as c:
        conv, user, name = c.execute(
            "select w.conversation_id, w.user_id, u.name from memory_writes w join users u on u.id = w.user_id where "
            "w.conversation_id is not null and w.created_at >= %s group by 1, 2, 3 order by count(*) desc limit 1",
            (args.since,)).fetchone()
        actions = dict(c.execute("select assistant_message_id, actions from mind_evaluations where conversation_id = %s "
                                 "and assistant_message_id is not null", (conv,)).fetchall())
        voice = {seq for (seq,) in c.execute(
            "select m.conversation_sequence from decision_attempts a join chat_messages m on m.id = a.source_message_id "
            "where a.conversation_id::text = %s and a.settings->>'voice' = 'true'", (str(conv),))}
        messages = [{"id": str(i), "seq": s, "role": r, "at": at.replace(tzinfo=timezone.utc).isoformat(),
                     "text": (t or "")[:heard_cut(t or "", h)] if r == "assistant" else (t or ""),
                     "voice": s in voice, "tools": tool_record.line(actions.get(i))}
                    for i, s, r, at, t, h in c.execute(
                        "select id, conversation_sequence, role, created_at, content, heard_chars from chat_messages "
                        "where conversation_id = %s and role in ('user', 'assistant') order by 2", (conv,))]
        stretches = [list(x) for x in c.execute(
            "select from_sequence, through_sequence from memory_writes where conversation_id = %s and status <> 'backlog' "
            "order by 1", (conv,))]
        lines = [dict(zip(("id", "part", "kind", "status", "text", "history", "created"), x)) for x in c.execute(
            "select id, part, kind, status, content, history, created_at from page_lines where user_id = %s and "
            "entity_id = %s and let_go_at is null order by part, kind desc, updated_at", (user, user))]
        wanted = [m["seq"] for m in load("truth.json")["moments"]]
        prompts = {}
        for seq, blob in c.execute(
                "select m.conversation_sequence, b.content from decision_attempts a join chat_messages m on m.id = "
                "a.source_message_id join capture_blobs b on b.sha256 = a.input->'system'->>'$blob' where "
                "a.learner = 'mind' and a.trigger = 'user_message' and m.conversation_id = %s and "
                "m.conversation_sequence = any(%s) order by a.started_at", (conv, wanted)):
            prompts[seq] = blob
    save("chats.json", {"name": name, "messages": messages, "stretches": stretches, "old_page": lines,
                        "prompts": prompts})
    print(f"{len(messages)} messages, {len(stretches)} stretches, {len(lines)} lines on the page today, prompts for "
          f"{sorted(prompts)} (missing: {sorted(set(wanted) - set(prompts))})")


# --------------------------------------------------------------------------- #
# learn
# --------------------------------------------------------------------------- #


def _message_line(m: dict, name: str, ref: str | None) -> str:
    at = datetime.fromisoformat(m["at"]).astimezone(ZONE).strftime("%a %b %d %H:%M")
    who = "You" if m["role"] == "assistant" else name + (" [their voice]" if m["voice"] else "")
    line = f"{ref + ' ' if ref else ''}[{at}] {who}: {m['text'][:1500] or '(no words)'}"
    return line + (f"\n      (what you did: {m['tools']})" if m["tools"] else "")


def notice(chats: dict, stretch: list[int], model: str) -> dict:
    messages = chats["messages"]
    mine = [m for m in messages if stretch[0] <= m["seq"] <= stretch[1]]
    before = [m for m in messages if m["seq"] < stretch[0]][-6:]
    if not any(m["role"] == "user" for m in mine):
        return {"stretch": stretch, "day": day_of(mine[0]["at"]) if mine else "", "noticed": [], "app_lessons": []}
    text = "\n".join(["Before (already looked at, for what it continues):",
                      *(_message_line(m, chats["name"], None) for m in before), "", "This talk:",
                      *(_message_line(m, chats["name"], f"m{i}") for i, m in enumerate(mine, 1))])
    got = ask(Notice, NOTICE.format(name=chats["name"]), text, model)
    seq = {f"m{i}": m["seq"] for i, m in enumerate(mine, 1)}
    kept = [{**n.model_dump(), "seqs": [seq[r] for r in n.refs if r in seq]} for n in got.noticed]
    return {"stretch": stretch, "day": day_of(mine[0]["at"]), "noticed": [n for n in kept if n["seqs"]],
            "app_lessons": [a.model_dump() for a in got.app_lessons]}


def _status(line: dict, noticed: dict) -> str:
    rests = [noticed[i] for i in line["rests_on"] if i in noticed]
    days = {n["day"] for n in rests}
    # What they told her outright about their life or tastes is known at once; how they are has to come back.
    told = line["area"] in ("life", "likes") and any(n["how"] == "said" for n in rests)
    return "known" if len(days) > 1 or told else "a guess"


def page_text(page: list[dict], ids: bool = False) -> str:
    out = []
    for area, title in AREAS.items():
        mine = [x for x in page if x["area"] == area]
        if mine:
            out += [f"{title}:", *(f"- {x['id'] + ' ' if ids else ''}({x['status']}) {x['text']}" for x in mine), ""]
    return "\n".join(out).strip() or "(nothing yet)"


def think(chats: dict, day: str, page: list[dict], noticed: dict, model: str, n: int) -> tuple[list[dict], dict]:
    since = (datetime.fromisoformat(day) - timedelta(days=DAYS_READ)).date().isoformat()
    seen = [x for x in noticed.values() if since <= x["day"] <= day and not x.get("day_message")]
    today = {f"m{m['seq']}": m for m in chats["messages"] if day_of(m["at"]) == day}
    # A message of today it rests on is evidence like something noticed: her words or theirs, that day.
    noticed.update({r: {"id": r, "day": day, "area": "", "how": "showed", "day_message": True,
                        "what": ("You: " if m["role"] == "assistant" else "They: ") + m["text"][:300]}
                    for r, m in today.items()})
    text = (f"Today is {datetime.fromisoformat(day):%A %B %d}.\n\nThe page now:\n{page_text(page, ids=True)}\n\n"
            "What you noticed, by day:\n" + "\n".join(
                f"{x['id']} [{x['day']}, {x['area']}, {'they said it' if x['how'] == 'said' else 'it showed'}] {x['what']}"
                for x in seen)
            + "\n\nToday's talks:\n" + "\n".join(_message_line(m, chats["name"], r) for r, m in today.items()))
    system = THINK.format(name=chats["name"], per_area=PER_AREA, chars=LINE_CHARS,
                          areas="\n".join(f"- {k}: {v}." for k, v in AREAS.items()))
    got = ask(Thinking, system, text, model)
    page = [dict(x, rests_on=list(x["rests_on"])) for x in page]
    by_id = {x["id"]: x for x in page}
    asked, trace = [], []
    for i, e in enumerate(got.edits):
        rests = [r for r in e.rests_on if r in noticed]
        known = by_id.get(e.line or "")
        ok = (e.action == "add" and e.area and e.text and rests) or (known and e.action == "remove") \
            or (known and rests and (e.action == "holds" or e.text))
        trace.append({**e.model_dump(), "outcome": "" if ok else "refused by code"})
        if ok and e.action in ("add", "reword"):
            asked.append((i, e, sorted(set(rests) | set(known["rests_on"] if known else ()))))
    verdicts = {}
    if asked:
        body = "\n\n".join(f"id {i}\narea: {AREAS[e.area or by_id[e.line]['area']]}\nline: {e.text}\nrests on:\n" + "\n".join(
            f"- {noticed[r]['day']}: {noticed[r]['what']}" for r in rests) for i, e, rests in asked)
        verdicts = {v.id: v for v in ask(Verdicts, CHECK, body, model, "low").verdicts}
    for i, e in enumerate(got.edits):
        if trace[i]["outcome"]:
            continue
        known, rests = by_id.get(e.line or ""), [r for r in e.rests_on if r in noticed]
        if e.action in ("add", "reword"):
            v = verdicts.get(str(i))
            if v is None or not (v.theirs and v.useful and v.carried):
                trace[i]["outcome"] = "refused by the check: " + (
                    ", ".join(k for k in ("theirs", "useful", "carried") if not getattr(v, k)) + f" ({v.why})" if v else "?")
                continue
        if e.action == "add":
            if sum(x["area"] == e.area for x in page) >= PER_AREA:
                trace[i]["outcome"] = "refused: that area is full"
                continue
            page.append({"id": f"L{n}{i}", "area": e.area, "text": e.text, "rests_on": rests})
        elif e.action == "remove":
            page.remove(known)
        else:
            known["rests_on"] = sorted(set(known["rests_on"]) | set(rests))
            if e.action == "reword":
                known["text"] = e.text
        trace[i]["outcome"] = "kept"
    for x in page:
        x["status"] = _status(x, noticed)
    return page, {"day": day, "thoughts": {k: getattr(got, k) for k in AREAS}, "edits": trace}


def learn(args) -> None:
    chats, began = load("chats.json"), time.monotonic()
    with ThreadPoolExecutor(16) as pool:
        stretches = list(pool.map(lambda s: notice(chats, s, args.notice_model or args.model), chats["stretches"]))
    noticed: dict[str, dict] = {}
    for s in stretches:
        for x in s["noticed"]:
            noticed[f"n{len(noticed) + 1}"] = {**x, "id": f"n{len(noticed) + 1}", "day": s["day"]}
    page: list[dict] = []
    pages, traces = {}, []
    for n, day in enumerate(sorted({s["day"] for s in stretches if s["day"]}), 1):
        page, trace = think(chats, day, page, noticed, args.model, n)
        pages[day] = page
        traces.append(trace)
    save(f"learned-{args.name}.json", {"noticed": [x for x in noticed.values() if not x.get("day_message")], "stretches": stretches, "pages": pages,
                                       "traces": traces, "used": USED})
    print(f"{args.name}: {sum(len(s["noticed"]) for s in stretches)} noticed in {len(stretches)} talks "
          f"({sum(not s['noticed'] for s in stretches)} with nothing), {len(page)} lines, "
          f"{sum(len(s['app_lessons']) for s in stretches)} app lessons, {time.monotonic() - began:.0f} s, {USED}")


# --------------------------------------------------------------------------- #
# score: the pages themselves
# --------------------------------------------------------------------------- #


class Covered(BaseModel):
    number: int
    told: Literal["yes", "partly", "no"]


class Worth(BaseModel):
    line: int
    kind: Literal["knows them", "true of anyone", "about apps or tools", "wrong"]
    why: str


class Score(BaseModel):
    covered: list[Covered]
    lines: list[Worth]


SCORE = """\
You compare a page someone keeps about a person with a list of things true of that person that are worth knowing.
- covered: for every numbered thing, does the page tell it? yes / partly / no. Judge the meaning, not the words.
- lines: for every numbered line of the page: "knows them" when it says something particular to this person that helps \
to understand them; "true of anyone" when it would fit almost anybody; "about apps or tools" when it's really how to \
work an app, a device or the writer's own tools; "wrong" when it contradicts the list or the chat excerpt given."""


def _lines_of(name: str, chats: dict) -> list[str]:
    basics = [x["text"] for x in chats["old_page"] if x["part"] == "basics"]
    if name == "old":
        return basics + [x["text"] for x in chats["old_page"] if x["part"] != "basics"]
    pages = load(f"learned-{name}.json")["pages"]
    return basics + [x["text"] for x in pages[max(pages)]]


def score(args) -> None:
    chats, truth = load("chats.json"), load("truth.json")["worth_knowing"]
    jobs = [(name, n) for name in args.names.split(",") for n in range(args.runs)]

    def one(job):
        lines = _lines_of(job[0], chats)
        text = ("Worth knowing:\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(truth, 1)) + "\n\nThe page:\n"
                + "\n".join(f"{i}. {t}" for i, t in enumerate(lines, 1)))
        return job, lines, ask(Score, SCORE, text, JUDGE, "low")

    with ThreadPoolExecutor(6) as pool:
        got = list(pool.map(one, jobs))
    for name in args.names.split(","):
        mine = [(lines, s) for (who, _), lines, s in got if who == name]
        told = [sum({"yes": 1, "partly": .5, "no": 0}[c.told] for c in s.covered) for _, s in mine]
        kinds = {k: [sum(w.kind == k for w in s.lines) for _, s in mine] for k in
                 ("knows them", "true of anyone", "about apps or tools", "wrong")}
        print(f"\n{name}: tells {told} of {len(truth)}; lines {len(mine[0][0])}: {kinds}")
        print("  missing:", [c.number for c in mine[0][1].covered if c.told == "no"],
              "partly:", [c.number for c in mine[0][1].covered if c.told == "partly"])
    save("score-" + "-".join(args.names.split(",")) + ".json",
         [{"name": j[0], "run": j[1], **s.model_dump()} for j, _, s in got])


# --------------------------------------------------------------------------- #
# moments: does it change how she takes their words?
# --------------------------------------------------------------------------- #

LEARNED = "## What you've learned from talking with them"


class Taken(BaseModel):
    means: str = Field(description="what they mean by their last message, or that it probably wasn't meant for you, in "
                                   "one or two sentences")
    do: str = Field(description="what you'd do about it, in one sentence (nothing is an answer)")
    say: str = Field(description="what you'd say, empty for silence")


class Judged(BaseModel):
    understood: Literal["yes", "partly", "no"]
    why: str


JUDGE_RULES = """\
You judge whether an AI friend understood one message from someone they talk with. You get what was true at that moment, \
what a good answer shows, what a bad one shows, the message, and how they took it. "yes": they took it the way it was \
meant. "partly": close, but the point is left open or missed in part. "no": they took it another way. Judge the \
understanding, not the style. why: one short sentence."""


def _with_page(system: str, page: str | None) -> str:
    if page is None:
        return system
    start = system.index(LEARNED)
    end = system.index("\n## ", start + 5)
    body = (f"{LEARNED}\n\nWhat you understand of them, from thinking over your days together. A guess is one: what they "
            f"say now comes first.\n\n{page}\n")
    return system[:start] + body + system[end:]


def moments(args) -> None:
    chats, asked = load("chats.json"), load("truth.json")["moments"]
    names = args.names.split(",")
    learned = {n: load(f"learned-{n}.json")["pages"] for n in names if n != "old"}
    by_seq = {m["seq"]: m for m in chats["messages"]}
    jobs = [(m, n, r) for m in asked if str(m["seq"]) in chats["prompts"] for n in names for r in range(args.runs)]

    def one(job):
        m, name, run = job
        day = day_of(by_seq[m["seq"]]["at"])
        page = None
        if name != "old":
            before = [d for d in learned[name] if d < day]
            page = page_text(learned[name][max(before)])
        system = _with_page(chats["prompts"][str(m["seq"])], page)
        history = [x for x in chats["messages"] if m["seq"] - 30 <= x["seq"] <= m["seq"]]
        text = ("The talk so far:\n" + "\n".join(_message_line({**x, "tools": ""}, chats["name"], None) for x in history)
                + "\n\nBefore you answer their last message: how do you take it?")
        got = ask(Taken, system, text, args.model, "low")
        verdict = ask(Judged, JUDGE_RULES, f"TRUE\n{m['true']}\n\nGOOD\n{m['good']}\n\nBAD\n{m['bad']}\n\nTHE MESSAGE\n"
                      f"{by_seq[m['seq']]['text']}\n\nHOW THEY TOOK IT\nmeans: {got.means}\ndo: {got.do}\nsay: {got.say}",
                      JUDGE, "low")
        return {"id": m["id"], "page": name, "run": run, **got.model_dump(), **verdict.model_dump()}

    with ThreadPoolExecutor(16) as pool:
        cells = list(pool.map(one, jobs))
    save(f"moments-{'-'.join(names)}.json", cells)
    mark = {"yes": 1, "partly": .5, "no": 0}
    print(f"{'':14}" + "".join(f"{n:>10}" for n in names))
    for m in asked:
        print(f"{m['id']:14}" + "".join(
            f"{sum(mark[c['understood']] for c in cells if c['id'] == m['id'] and c['page'] == n):>10}" for n in names))
    print(f"{'all':14}" + "".join(f"{sum(mark[c['understood']] for c in cells if c['page'] == n):>10}" for n in names),
          f"of {len({j[0]['id'] for j in jobs}) * args.runs}", USED)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=["export", "learn", "score", "moments"])
    p.add_argument("--since", default="2026-12-20")
    p.add_argument("--name", default="terra")
    p.add_argument("--names", default="old,terra")
    p.add_argument("--model", default="gpt-6.1-terra")
    p.add_argument("--notice-model")
    p.add_argument("--runs", type=int, default=2)
    args = p.parse_args()
    {"export": export, "learn": learn, "score": score, "moments": moments}[args.what](args)


if __name__ == "__main__":
    main()
