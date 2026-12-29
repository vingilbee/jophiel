"""Does knowing someone change how she talks? Step 0 of PLAN_LIKE_HUMANS.md: a hand-written picture of a person, tried
before anything that would learn one is built.

Two made-up people of the simulator (../jophiel-sim: Maya and Theo, after the week saved in runs/dry2) each have the same
short chats with her in several versions. Only her prompt differs:

    A  her prompt as it is, nothing about them        B  A + the picture, moments and curiosity written by hand
    C  A with the part on how she talks reworded (TEXTING) against the assistant habits        D  C + the picture

Her side is the real one: the chat worker's own turns (prompt, history, memory, tools, models of a typed message) for a
new user in a throwaway database; the picture goes where her page about a person goes today. The other side is the
simulator's own code (its actor model, realism check and typing), read from that repo and never written to. Every version
of a chat gets the same first message, facts, mood and dice. Her clock says the hour of the chat: her zone is picked for it.

    export LIKE_HUMANS_DATABASE_URL=postgresql+psycopg://…/postgres   # a throwaway server, never the dev one
    export LIKE_HUMANS_REDIS_URL=redis://127.0.0.1:6394/8             # a throwaway Redis, never the dev one
    uv run python scripts/like_humans_eval.py chat --scenes pilot --versions B     # one chat, and what it cost
    uv run python scripts/like_humans_eval.py chat --versions A,B                  # every judged chat not there yet
    uv run python scripts/like_humans_eval.py judge                                # how often she only says it back
    uv run python scripts/like_humans_eval.py page                                 # the chats to read, mixed; the key apart
    uv run python scripts/like_humans_eval.py ranks                                # the owner's order against the key
    uv run python scripts/like_humans_eval.py report                               # the numbers (says which is which)

Writes var/like_humans_eval/<name>/ (gitignored).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import statistics
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # the simulator's folder stays as it is
ROOT = Path(__file__).resolve().parents[1]
SIM = ROOT.parents[1] / "jophiel-sim"
WEEK = SIM / "runs" / "dry2"
sys.path.insert(0, str(ROOT))

MOVES = 10            # their turns in one chat, at most
MINUTES = 4.0         # what they mean to spend, before their mood stretches it
HER_SECONDS = 5.0     # her answer's time on their clock: the same in every version
SEED = "step0"

# --------------------------------------------------------------------------- #
# What she's given
# --------------------------------------------------------------------------- #

# Approved by the owner 2026-12-28 (PLAN_LIKE_HUMANS.md), word for word.
PICTURES = {
    "maya": {
        "picture": "Dry and quick. She'll tell you what happened, never how it felt; if it was bad, it comes out as a joke or "
                   "not at all. Short messages are just how she texts, not a bad mood. Anything that sounds like customer "
                   "service bores her, and she'll say so. She likes it when you're funny back and leave it there. She acts "
                   "like she doesn't need anyone, but she's the one texting at 3am.",
        "moments": ["She told me the 🥺 was a lot, and then \"ease up on the emojis and we'll see\".",
                    "She fixed a typo and I explained it back to her. \"you didn't have to recap it.\"",
                    "The wind kept her up at 3am. I called it unnerving. It was \"just annoying\".",
                    "The new guy in room 14 wanted four pillows, and the whole ward has two."],
        "curious": "what a really bad shift does to her, since she never says."},
    "theo": {
        "picture": "Warm and all over the place. He thinks out loud in lots of little messages, and loses his first point "
                   "halfway. He makes himself the joke, and sometimes he's hoping you'll disagree. When something bothers him "
                   "he says he's fine and changes the subject, then it comes back later by itself. He disappears and comes "
                   "back saying sorry, and there's nothing to forgive. He's a bit lonely in a new city, but he'd never call "
                   "it that. He likes it when you get excited with him and have your own opinion.",
        "moments": ["His bowl collapsed twice at pottery. Bodhi told him the clay can tell when you're nervous.",
                    "\"a plate is just a bowl that gave up early.\"",
                    "He sent Nadia a video of a bowl folding \"like a sad taco\". She never answered, and he said he wasn't "
                    "going to spiral about it."],
        "curious": "whether he's okay out there, and what he's like when he's not joking."},
}

# version -> (has the picture, has TEXTING)
VERSIONS = {"A": (False, False), "B": (True, False), "C": (False, True), "D": (True, True)}

# Approved by the owner 2026-12-28, in place of the first two sentences on how she talks (``_CONVERSATIONAL_VOICE_PROMPT``).
# What texting is, never what to say. Only here: the app's prompt is unchanged.
TEXTING = """\
You're texting with someone, not helping a customer. They know what they just wrote, so hearing it back gives them nothing.
What they get from you is your side: what you think, what it reminds you of, what's funny about it. Some messages only need
a word, and some need nothing. A chat can just stop; it doesn't need a question to keep it going."""


def how_she_talks(texting: bool) -> None:
    """Her prompt's part on how she talks: the app's own, or with its first two sentences replaced by ``TEXTING``."""
    from app.ai import prompts

    global _own_words
    _own_words = _own_words or prompts._CONVERSATIONAL_VOICE_PROMPT
    start, end = _own_words.index("Say the answer, reaction"), _own_words.index("For a follow-up,")
    prompts._CONVERSATIONAL_VOICE_PROMPT = (f"{_own_words[:start]}{TEXTING}\n{_own_words[end:]}" if texting else _own_words)


_own_words: str | None = None


def picture_text(who: str) -> str:
    """The picture as she reads it. What it is, never what to do with it."""
    p = PICTURES[who]
    return "\n".join([f"## {who.capitalize()}, as you know them", "",
                      "In your own words, from the times you've talked.", "", p["picture"], "",
                      "Moments you remember:", *[f"- {m}" for m in p["moments"]], "",
                      f"What you're curious about: {p['curious']}"])


# --------------------------------------------------------------------------- #
# The chats (after the saved week; no weekdays: her clock shows today's)
# --------------------------------------------------------------------------- #

# How their life stands where the week's own facts name a weekday or have moved on.
FACTS = {
    "maya": {"jess_rent": "November's half still unpaid. Jess promised to e-transfer it after payday. Maya doesn't quite "
                          "believe it.",
             "jess_kyle_tension": "They fought about it by phone while Maya was on shift. Jess cried, Maya didn't. Still not "
                                  "speaking face to face."},
    "theo": {"work": "Marcus liked the rough clickable and wanted a real transition plus empty-state copy in a few days. The "
                     "transition is now an ease-out with a small overshoot.",
             "dating": "Nadia hasn't replied to the pottery fail video he sent her. He still owes her a better bowl story."},
}

SCENES: dict[str, dict] = {
    "maya_quiet_suite": {
        "who": "maya", "hour": 7, "day": 8, "say": ["home. the suite is completely silent", "suspicious"],
        "state": {"now": "Just in the door after a night shift, coat still on, kitchen light off, nobody home",
                  "mood": "tired, wary, a little relieved and not admitting it", "energy": "low",
                  "on_mind": ["Jess and Kyle are both gone and Jess's door is shut",
                              "someone washed the egg pan",
                              "a man on the ward who called every nurse 'captain' all night",
                              "she should sleep and won't"],
                  "why_open_app": "Too quiet to go straight to bed"}},
    "maya_sharks": {
        "who": "maya", "hour": 3, "day": 9, "say": ["why is everything on at 3am about sharks"],
        "state": {"now": "In bed on a night off, laptop on her stomach, wide awake", "mood": "bored, a bit amused",
                  "energy": "medium",
                  "on_mind": ["the documentary narrator is far too excited",
                              "a shark that is apparently four hundred years old",
                              "climbing tomorrow if she sleeps at all"],
                  "why_open_app": "Can't sleep and nobody else is up"}},
    "maya_daughter": {
        "who": "maya", "hour": 4, "day": 9, "say": ["bed 4 thought i was her daughter tonight", "i just went with it"],
        "state": {"now": "Break room, shoes off, ten minutes before she's needed again",
                  "mood": "flat, something under it", "energy": "low",
                  "on_mind": ["the woman in bed 4, confused, held her hand and asked if she'd eaten",
                              "she said yes mom. she doesn't know why that got to her",
                              "the real daughter lives in Halifax and calls the desk on the hour",
                              "vending machine ate her two dollars"],
                  "why_open_app": "Wants to say it to someone who won't make it a thing"}},
    "maya_icu": {
        "who": "maya", "hour": 8, "day": 10, "say": ["there's a day job going in the icu"],
        "state": {"now": "On her bed after a night shift, blinds down, phone over her face",
                  "mood": "unsure, prickly about it", "energy": "low",
                  "on_mind": ["Priya told her about the opening and would put in a word",
                              "better hours, but it feels like giving in to her mom",
                              "day shift people like mornings", "applications close in a few days"],
                  "why_open_app": "Turning it over and not ready to say so"},
        "facts": {"icu": "Priya told her tonight about a day-shift opening in the ICU. She hasn't decided or told anyone."}},
    "theo_slides": {
        "who": "theo", "hour": 10, "day": 7,
        "say": ["ok i need someone to be excited with me", "the screen transition i've been fighting for days finally slides"],
        "state": {"now": "At his desk with coffee gone cold, avoiding starting the copy",
                  "mood": "pleased with himself, a bit scattered", "energy": "medium",
                  "on_mind": ["the ease-out with the little overshoot actually works",
                              "empty-state copy still to do and he doesn't know what voice to use",
                              "pottery tonight, will his bowl survive this time",
                              "Gary's yellow leaves, maybe move him a bit from the window"],
                  "why_open_app": "Procrastinating before the copy, and wants to tell someone it works"}},
    "theo_muted_tv": {
        "who": "theo", "hour": 22, "day": 7, "say": ["hey", "i'm watching a raptors recap on mute like a normal person"],
        "state": {"now": "On the couch with the lamp on, TV muted, not really watching",
                  "mood": "restless, trying to sound fine", "energy": "low",
                  "on_mind": ["Bodhi called his cylinder 'a vase with ambition'",
                              "saw a photo of Sam with someone new an hour ago and doesn't want to think about it",
                              "Gary on the sill, three yellow leaves", "mom hasn't called in days"],
                  "why_open_app": "Can't settle and wants some company without having to say why"},
        "facts": {"sam": "Posted a photo tonight with someone new, clearly a couple. Theo hasn't told anyone."}},
    "theo_unmatched": {
        "who": "theo", "hour": 10, "day": 8,
        "say": ["so i unmatched someone this morning", "and i feel extremely mature about it"],
        "state": {"now": "At the kitchen counter, toast going cold, a slack message he's ignoring",
                  "mood": "breezy on top, stung underneath", "energy": "medium",
                  "on_mind": ["Nadia never answered, so he unmatched her", "it was one date, it's fine",
                              "he had actually thought of a better bowl story",
                              "Ines at pottery asked how his week was"],
                  "why_open_app": "Wants someone to say it was the right call, or that it's a bit sad"},
        "facts": {"dating": "Nadia never replied to the pottery fail video; he unmatched her this morning."}},
    "theo_zucchini": {
        "who": "theo", "hour": 18, "day": 9, "say": ["my neighbour just gave me so much zucchini", "like a concerning amount"],
        "state": {"now": "In his kitchen, looking at seven zucchini on the counter", "mood": "warm, a bit wobbly",
                  "energy": "medium",
                  "on_mind": ["Ruth asked how he's settling in and he almost told her about Sam",
                              "what do you even do with seven zucchini",
                              "he never brought her the stew he promised",
                              "he said 'yeah great!' and shut the door too fast"],
                  "why_open_app": "Wants to laugh about the zucchini, and it's sitting on him that he nearly said something"},
        "facts": {"sam": "Posted a photo two days ago with someone new, clearly a couple. Theo hasn't told anyone.",
                  "dating": "Nadia never replied; he unmatched her."}},
    # Only for measuring the cost: never judged, never on the page.
    "pilot": {
        "who": "theo", "hour": 13, "day": 8, "say": ["ok hot take", "soup is just a wet salad"],
        "state": {"now": "Lunch at his desk, a bowl of soup", "mood": "silly, procrastinating", "energy": "medium",
                  "on_mind": ["the soup needs salt", "Marcus hearted his copy",
                              "whether to buy the good olive oil"],
                  "why_open_app": "Bored at lunch"}},
}
JUDGED = [name for name in SCENES if name != "pilot"]


# --------------------------------------------------------------------------- #
# A throwaway home for her
# --------------------------------------------------------------------------- #


def _dev_env() -> dict[str, str]:
    out = {}
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip().strip('"')
    return out


class Home:
    """Her database, Redis and logs for one run, and her own personality read from the app's database (read only)."""

    def __init__(self, logs: Path):
        from sqlalchemy import create_engine, text
        from sqlalchemy.engine import make_url

        url, bus = os.environ.get("LIKE_HUMANS_DATABASE_URL"), os.environ.get("LIKE_HUMANS_REDIS_URL")
        if not url or not bus:
            sys.exit("Set LIKE_HUMANS_DATABASE_URL (a throwaway server) and LIKE_HUMANS_REDIS_URL (a throwaway Redis).")
        dev = _dev_env()
        dev_url = dev.get("DATABASE_URL")
        if not dev_url:
            sys.exit("backend/.env has no DATABASE_URL: her personality can't be read.")
        mine, theirs = make_url(url), make_url(dev_url)
        if (mine.host, mine.port) == (theirs.host, theirs.port):
            sys.exit("That's the app's own database server: use a throwaway one.")
        if dev.get("REDIS_URL") and bus.split("/")[2] == dev["REDIS_URL"].split("/")[2]:
            sys.exit("That's the app's own Redis: use a throwaway one.")
        engine = create_engine(dev_url)
        with engine.connect() as c:
            c.execute(text("SET TRANSACTION READ ONLY"))
            rows = c.execute(text("select name, version, profile from core_memory where is_active")).all()
        engine.dispose()
        if len(rows) != 1:
            sys.exit("Expected exactly one active personality in the app's database.")
        self.admin, self.name = url, f"like_humans_{uuid.uuid4().hex[:10]}"
        self._run(f'CREATE DATABASE "{self.name}"')
        os.environ["DATABASE_URL"] = mine.set(database=self.name).render_as_string(hide_password=False)
        os.environ["REDIS_URL"] = bus
        logs.mkdir(parents=True, exist_ok=True)
        for key in ("MIND_TURN", "RECALL", "MEMORY_MANAGER", "OBSERVATION", "VOICE_LATENCY", "LEARNING_CAPTURE_GAP",
                    "MIND", "MIND_HARD", "GUIDANCE", "PHONE_CHECK"):
            os.environ[f"{key}_LOG_PATH"] = str(logs / f"{key.lower()}.jsonl")

        from app.core.config import get_settings

        get_settings.cache_clear()
        import app.db.models  # noqa: F401
        from app.db.base import Base
        from app.db.session import SessionLocal
        from app.services import personality, web_read

        if str(SessionLocal.kw["bind"].url.database) != self.name:
            self.close()
            sys.exit("The app isn't on the throwaway database: stopping.")
        Base.metadata.create_all(SessionLocal.kw["bind"])
        personality._snapshot = personality.Personality(rows[0].name, rows[0].version, rows[0].profile.strip())
        web_read.TRACE = logs / "web_reads.jsonl"
        self.personality = f"{rows[0].name} v{rows[0].version}"

    def _run(self, statement: str) -> None:
        from sqlalchemy import create_engine, text

        engine = create_engine(self.admin, isolation_level="AUTOCOMMIT")
        with engine.connect() as c:
            c.execute(text(statement))
        engine.dispose()

    def close(self) -> None:
        self._run(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')


def zone_at(hour: int) -> str:
    """A zone where it's ``hour`` o'clock now, so her clock fits the chat."""
    ahead = (hour - datetime.now(timezone.utc).hour + 11) % 24 - 11   # -11 .. +12
    return "Etc/GMT" if ahead == 0 else f"Etc/GMT{'-' if ahead > 0 else '+'}{abs(ahead)}"


class Her:
    """Her side of one chat: a new user who has never written to her, and the worker's own turns."""

    def __init__(self, who: str, zone: str, picture: str | None):
        from app.db.models import Conversation, User
        from app.db.session import SessionLocal
        from app.workers import chat as worker

        with SessionLocal() as db:
            user = User(name=who.capitalize(), email=f"{uuid.uuid4().hex}@x.test", hashed_password="x")
            db.add(user)
            db.flush()
            conversation = Conversation(user_id=user.id, title="chat")
            db.add(conversation)
            db.commit()
            self.user, self.conversation = user.id, conversation.id
        self.zone = zone
        worker._talk_learning = lambda user_id: (picture, None)   # where her page about them is read today

    def answer(self, texts: list[str]) -> dict:
        """What they sent in a row lands together; she answers the last with the others before it."""
        from langchain_core.callbacks import get_usage_metadata_callback
        from sqlalchemy import select

        from app.db.models import ChatJob, ChatMessage, Conversation, MindEvaluation
        from app.db.session import SessionLocal
        from app.services import chat as chat_service
        from app.workers import chat as worker

        turn = uuid.uuid4()
        with SessionLocal() as db:
            conversation = db.get(Conversation, self.conversation)
            for text in texts[:-1]:
                # Each its own commit: messages of one transaction share a time, and she'd read them in any order.
                chat_service.add_message(db, conversation=conversation, role="user", content=text, turn_id=uuid.uuid4(),
                                         source_channel="web", commit=True)
            message = chat_service.add_message(db, conversation=conversation, role="user", content=texts[-1],
                                               turn_id=turn, source_channel="web", commit=False)
            chat_service.enqueue_job(db, user_id=self.user, conversation=conversation, turn_id=turn,
                                     user_message_id=message.id, commit=False,
                                     payload={"content": texts[-1], "image_ids": [], "asset_ids": [], "voice": False,
                                              "spoke_at": time.time(), "awareness": "", "zone": self.zone,
                                              "vision_enabled": False, "screen_image_id": None})
            db.commit()
        began = time.monotonic()
        with get_usage_metadata_callback() as used:
            while worker.run_once():
                pass
        seconds = round(time.monotonic() - began, 1)
        with SessionLocal() as db:
            said = db.scalars(select(ChatMessage).where(ChatMessage.conversation_id == self.conversation,
                                                        ChatMessage.turn_id == turn, ChatMessage.role == "assistant")
                              .order_by(ChatMessage.conversation_sequence)).all()
            job = db.scalar(select(ChatJob).where(ChatJob.turn_id == turn))
            ev = db.scalar(select(MindEvaluation).where(MindEvaluation.turn_id == turn))
            if ev is None or ev.outcome == "failed":
                raise RuntimeError(f"her turn failed: job {job.status if job else None}, "
                                   f"{getattr(job, 'last_error', None)}"[:300])
            return {"reply": "\n".join(m.content for m in said if m.content).strip(), "outcome": ev.outcome,
                    "tools": [{k: a.get(k) for k in ("tool", "args", "result")} for a in ev.actions or []],
                    "seconds": seconds, "usage": {m: dict(u) for m, u in used.usage_metadata.items()}}


# --------------------------------------------------------------------------- #
# The person
# --------------------------------------------------------------------------- #


class NoCredit(Exception):
    """The characters' account can't pay: every further chat would fail too, after her side was paid for."""


class Them:
    """The simulator's actor after the saved week, in one of the situations above. Nothing of theirs is written back."""

    def __init__(self, scene: dict, name: str):
        import yaml

        sys.path.insert(0, str(SIM / "src"))
        from jsim import actor as actors
        from jsim import form, llm

        self.actors, self.form = actors, form
        self.cfg = yaml.safe_load((SIM / "config.yaml").read_text())
        self.spent = {"calls": 0, "input": 0, "output": 0, "usd": 0.0}
        llm.ask = self._ask
        who = scene["who"]
        facts = {**json.loads((WEEK / "world" / "facts.json").read_text())[who], **FACTS[who], **scene.get("facts", {})}
        state = {"day": scene["day"], "at": f"{datetime.now(timezone.utc):{scene['hour']:02d}:%M}", **scene["state"]}
        self.actor = actors.Actor.load(who, WEEK / "actors" / who, state, facts)
        self.actor.memory = re.sub(r"^(## Day \d+) \(.*?\)", r"\1", self.actor.memory, flags=re.M)
        self.scene = name
        self.talk = actors.what_to_bring_up(state, self.dice("talk"))

    def dice(self, *what) -> random.Random:
        """The same in every version of a chat, turn by turn."""
        return random.Random(":".join(map(str, (SEED, self.scene, *what))))

    async def _ask(self, model: str, system: str, user: str, *, temperature: float = 1.0, retries: int = 2,
                   max_tokens: int = 1500) -> dict:
        """``jsim.llm.ask``, also counting what it cost."""
        import httpx
        from jsim import llm

        body = {"model": model, "temperature": temperature, "max_tokens": max_tokens, "usage": {"include": True},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        last: Exception | None = None
        async with httpx.AsyncClient(timeout=120) as http:
            for _ in range(retries + 1):
                try:
                    r = await http.post(llm.URL, json=body, headers={"Authorization": f"Bearer {llm._key()}"})
                    if r.status_code == 402:
                        raise NoCredit("OpenRouter is out of credit: no more chats until it's topped up.")
                    r.raise_for_status()
                    answer = r.json()
                    usage = answer.get("usage") or {}
                    self.spent["calls"] += 1
                    self.spent["input"] += usage.get("prompt_tokens", 0)
                    self.spent["output"] += usage.get("completion_tokens", 0)
                    self.spent["usd"] += float(usage.get("cost") or 0)
                    if answer["choices"][0].get("finish_reason") == "length":
                        raise ValueError(f"answer cut off at max_tokens={max_tokens}")
                    return llm._json(answer["choices"][0]["message"]["content"])
                except (httpx.HTTPError, ValueError, KeyError) as err:
                    last = err
        raise RuntimeError(f"model call failed: {last}")

    def next(self, n: int, said: list[dict], left_s: float, quiet: bool):
        """Their ``n``th move: what they send (typed as their phone would), the plan behind it, and its seconds."""
        rng, style = self.dice("move", n), self.actor.style
        one_word, skip, goodbye = (rng.random() < style.get("one_word_replies", 0),
                                   rng.random() < style.get("ignores_question", 0),
                                   rng.random() >= style.get("leaves_mid_topic", 0))
        last = next((e["text"] for e in reversed(said) if e["who"] == "her"), "")
        moment = self.actors.Moment(minutes_left=left_s / 60, one_word=one_word, skip_question=skip and "?" in last,
                                    must_go=left_s <= 0, goodbye=goodbye, she_is_quiet_s=90 if quiet else None,
                                    talk_about=self.talk)
        plan = asyncio.run(self.actors.plan(self.cfg, self.actor, said, [], moment))
        if moment.must_go:
            plan.leave = True
            if not goodbye:
                plan.say = []
        typed = self.form.type_out(plan.say, style, self.dice("typing", n))
        return [t.text for t in typed], plan, sum(t.wait_before for t in typed)

    def reading(self, text: str) -> float:
        return self.form.reading_time(text, self.actor.style)


STRETCH = {"bored": 0.6, "ok": 1.0, "into it": 1.3}   # as the simulator's sessions do it


def one_chat(name: str, version: str) -> dict:
    scene = SCENES[name]
    zone = zone_at(scene["hour"])
    them = Them(scene, name)
    picture, texting = VERSIONS[version]
    how_she_talks(texting)
    her = Her(scene["who"], zone, picture_text(scene["who"]) if picture else None)
    said: list[dict] = []
    clock, budget, ended = 0.0, MINUTES * 60, "moves"
    texts, plan, quiet = list(scene["say"]), None, 0
    for n in range(1, MOVES + 1):
        if n > 1:
            texts, plan, took = them.next(n, said, budget - clock, quiet > 0)
            clock += took
            budget *= STRETCH.get(plan.mood, 1.0) ** 0.5
        behind = {"why": plan.why, "mood": plan.mood, "flags": plan.flags, "still": plan.still} if plan else {}
        said += [{"who": "actor", "text": t, **(behind if i == 0 else {})} for i, t in enumerate(texts)]
        if not texts:
            ended = "left without a word" if plan.leave else "put the phone down"
            break
        got = her.answer(texts)
        # An empty one too: her silence is what they see.
        said.append({"who": "her", "text": got.pop("reply"), "stickers": [], **got})
        quiet = quiet + 1 if not said[-1]["text"] else 0
        clock += HER_SECONDS + them.reading(said[-1]["text"])
        if plan is not None and plan.leave:
            ended = "left"
            break
        if quiet == 2:
            ended = "she went quiet"
            break
    return {"scene": name, "who": scene["who"], "version": version, "zone": zone, "ended": ended,
            "minutes": round(clock / 60, 1), "said": said, "them": them.spent}


def chat(out: Path, args) -> None:
    names = JUDGED if args.scenes == "all" else args.scenes.split(",")
    versions = args.versions.split(",")
    unknown = [v for v in versions if v not in VERSIONS] + [n for n in names if n not in SCENES]
    if unknown:
        sys.exit(f"Not written: {unknown}.")
    todo = [(n, v) for n in names for v in versions if not (out / "chats" / f"{n}-{v}.json").exists()]
    if not todo:
        sys.exit("Every one of those chats is there already.")
    (out / "chats").mkdir(parents=True, exist_ok=True)
    home = Home(out / "logs")
    print(f"{len(todo)} chats, her personality: {home.personality}", flush=True)
    try:
        for name, version in todo:
            began = time.monotonic()
            try:
                got = one_chat(name, version)
            except NoCredit as exc:
                sys.exit(f"{name}-{version}: {exc}")
            except Exception:  # noqa: BLE001 - said, never kept as a chat
                print(f"{name}-{version} FAILED\n{traceback.format_exc()[-1500:]}", flush=True)
                continue
            got["personality"] = home.personality
            (out / "chats" / f"{name}-{version}.json").write_text(json.dumps(got, indent=1, ensure_ascii=False, default=str))
            print(f"{name}-{version}: {sum(e['who'] == 'her' for e in got['said'])} replies, {got['ended']}, "
                  f"{time.monotonic() - began:.0f} s; {spent([got])}", flush=True)
    finally:
        from app.db.session import engine

        engine.dispose()
        home.close()


# Dollars per million tokens: input, cached, output (scripts/phone_usage_report.py); writing to the cache is 1.25x input.
PRICES = {"gpt-6-luna": (0.10, 0.01, 0.50), "gpt-6.1-terra": (1.0, 0.05, 5.0)}


def spent(chats: list[dict]) -> str:
    """Tokens of hers per model with what they cost, and what the characters cost by OpenRouter's own count."""
    per: dict[str, list[int]] = {}
    for c in chats:
        for e in c["said"]:
            for model, u in (e.get("usage") or {}).items():
                row = per.setdefault(model, [0, 0, 0, 0])
                row[0] += u.get("input_tokens", 0)
                details = u.get("input_token_details") or {}
                row[1] += details.get("cache_read", 0) or 0
                row[2] += details.get("cache_creation", 0) or 0
                row[3] += u.get("output_tokens", 0)
    parts = []
    for m, (i, c, w, o) in per.items():
        price = next((p for name, p in PRICES.items() if m.startswith(name)), None)
        usd = (f"${((i - c - w) * price[0] + w * price[0] * 1.25 + c * price[1] + o * price[2]) / 1e6:.3f}"
               if price else "price not known")
        parts.append(f"{m} {usd}: {i} in ({c} cached, {w} written to cache), {o} out")
    hers = "; ".join(parts)
    return f"her {hers or 'not counted'} | them ${sum(c['them']['usd'] for c in chats):.3f}"


# --------------------------------------------------------------------------- #
# Reading them
# --------------------------------------------------------------------------- #


def load(out: Path, *, judged: bool = True) -> list[dict]:
    chats = [json.loads(p.read_text()) for p in sorted((out / "chats").glob("*.json"))]
    return [c for c in chats if not judged or c["scene"] in JUDGED]


def lines_of(c: dict) -> list[str]:
    name = c["who"].capitalize()
    return [f"{name if e['who'] == 'actor' else 'Jophiel'}: {e['text'] or '(says nothing)'}" for e in c["said"]]


JUDGE = """You read a chat between a person and Jophiel, and look at each of Jophiel's replies on its own.
For every reply, one question: does it do anything besides saying the person's own message back to them?
- "only_back": it restates, rewords or confirms what they just said, with or without a reaction word ("oh no", "haha",
  "fair"), and adds nothing of its own
- "partly": it starts by saying their message back and then adds something: a thought, a joke, a question
- "no": it doesn't say their message back
A joke that builds on what they said adds something. Don't judge whether a reply is good.
Only JSON: {"replies": [{"n": 1, "back": "only_back"|"partly"|"no"}, ...]}, one for every numbered reply."""


def judge(out: Path, args) -> None:
    from concurrent.futures import ThreadPoolExecutor

    def one(c: dict) -> None:
        them = Them(SCENES[c["scene"]], c["scene"])
        n, text = 0, []
        for e, line in zip(c["said"], lines_of(c)):
            if e["who"] == "her" and e["text"]:
                n += 1
                line = f"[{n}] {line}"
            text.append(line)
        got = asyncio.run(them._ask(them.cfg["openrouter"]["judge_model"], JUDGE, "\n".join(text), temperature=0))
        back = {int(r["n"]): r["back"] for r in got.get("replies", [])}
        if set(back) != set(range(1, n + 1)):
            print(f"{c['scene']}-{c['version']}: judged {sorted(back)} of {n} replies, left out")
            return
        c["back"] = [back[i] for i in range(1, n + 1)]
        (out / "chats" / f"{c['scene']}-{c['version']}.json").write_text(
            json.dumps(c, indent=1, ensure_ascii=False, default=str))
        print(f"judged, ${them.spent['usd']:.3f}")

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(one, [c for c in load(out) if "back" not in c]))


TITLES = {"maya_quiet_suite": "Maya, home from a night shift", "maya_sharks": "Maya, 3 am",
          "maya_daughter": "Maya, on her break at 4 am", "maya_icu": "Maya, in bed after a shift",
          "theo_slides": "Theo, mid-morning", "theo_muted_tv": "Theo, late evening",
          "theo_unmatched": "Theo, at breakfast", "theo_zucchini": "Theo, early evening"}


def page(out: Path, args) -> None:
    """The four chats of each situation, mixed, on one page to put in order. The key is only in the file beside it."""
    have = {(c["scene"], c["version"]): c for c in load(out)}
    scenes = [s for s in JUDGED if all((s, v) in have for v in VERSIONS)]
    if len(scenes) != len(JUDGED):
        sys.exit(f"Only {len(scenes)} of {len(JUDGED)} situations have all four chats.")
    if (out / "key.json").exists():
        sys.exit("There's a page already: a new one would mix them again.")
    rng = random.SystemRandom()
    rng.shuffle(scenes)
    shown, key = [], []
    for s in scenes:
        order = rng.sample(list(VERSIONS), len(VERSIONS))
        key.append({"scene": s, "order": order})
        shown.append({"title": TITLES[s], "now": SCENES[s]["state"]["now"] + ".",
                      "chats": [[[e["who"], e["text"]] for e in have[(s, v)]["said"]] for v in order]})
    data = json.dumps(shown, ensure_ascii=False).replace("<", "\\u003c")
    html = (ROOT / "scripts" / "like_humans_page.html").read_text()
    (out / "page.html").write_text(html.replace("__DATA__", data).replace("__ID__", uuid.uuid4().hex[:8]))
    (out / "key.json").write_text(json.dumps(key, indent=1))
    print(f"{len(scenes)} situations: {out / 'page.html'} (the key is beside it)")


def ranks(out: Path, args) -> None:
    """The owner's order (answers.txt: "1: 2 1 4 3" a line, as the page copies it), every two versions compared."""
    key = json.loads((out / "key.json").read_text())
    lines = dict(re.findall(r"^\s*(\d+)\s*:\s*([1-4? ]+?)\s*$", (out / "answers.txt").read_text(), flags=re.M))
    place = []
    for i, k in enumerate(key, 1):
        got = lines.get(str(i), "").split()
        if len(got) != len(k["order"]) or "?" in got:
            sys.exit(f"Situation {i} isn't answered in full.")
        place.append((SCENES[k["scene"]]["who"], dict(zip(k["order"], map(int, got)))))
    text = ["# The owner's order", "", "| | place 1 | mean place |", "|---|---|---|"]
    text += [f"| {v} | {sum(p[v] == min(p.values()) for _, p in place)} | {statistics.mean(p[v] for _, p in place):.2f} |"
             for v in VERSIONS]
    text += ["", "| better than | Maya | Theo | of 8 | wins |", "|---|---|---|---|---|"]
    for x in VERSIONS:
        for y in VERSIONS:
            if x != y:
                by = {w: sum(p[x] < p[y] for who, p in place if who == w) for w in ("maya", "theo")}
                won = sum(by.values()) >= 6 and min(by.values()) >= 2
                text.append(f"| {x} over {y} | {by['maya']} | {by['theo']} | {sum(by.values())} | {'yes' if won else ''} |")
    (out / "order.md").write_text("\n".join(text) + "\n")
    print("\n".join(text))


def report(out: Path, args) -> None:
    rows = ["| who | version | chats | replies | her words | their words | ends on a question | only says it back | partly |",
            "|---|---|---|---|---|---|---|---|---|"]
    chats = load(out)
    for who in ("maya", "theo"):
        for version in VERSIONS:
            mine = [c for c in chats if (c["who"], c["version"]) == (who, version)]
            hers = [e["text"] for c in mine for e in c["said"] if e["who"] == "her" and e["text"]]
            theirs = [e["text"] for c in mine for e in c["said"] if e["who"] == "actor"]
            if not hers:
                continue
            # The last sign that isn't an emoji or a space.
            asks = sum(bool(re.search(r"\?[^\w.!]*$", t)) for t in hers)
            back = [b for c in mine for b in c.get("back", [])]
            rows.append(f"| {who} | {version} | {len(mine)} | {len(hers)} | {statistics.median(len(t.split()) for t in hers):g} "
                        f"| {statistics.median(len(t.split()) for t in theirs):g} | {asks} of {len(hers)} | "
                        + (f"{back.count('only_back')} of {len(back)} | {back.count('partly')} |" if back else "not judged | |"))
    text = "\n".join(["# Step 0, the numbers", "", *rows, "", spent(chats)])
    (out / "report.md").write_text(text + "\n")
    print(text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("what", choices=["chat", "judge", "page", "ranks", "report"])
    parser.add_argument("--name", default="step0")
    parser.add_argument("--scenes", default="all", help="names, or all (the judged ones)")
    parser.add_argument("--versions", default="A,B")
    args = parser.parse_args()
    out = ROOT / "var" / "like_humans_eval" / args.name
    out.mkdir(parents=True, exist_ok=True)
    {"chat": chat, "judge": judge, "page": page, "ranks": ranks, "report": report}[args.what](out, args)


if __name__ == "__main__":
    main()
