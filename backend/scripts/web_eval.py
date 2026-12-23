"""Her reading online with real models: is it reliable? Two parts.

A. The reader (services/web_read.py) alone, on a set of questions, each several times: failures, empty answers,
   links dropped (not a page the search returned), seconds, tokens, and for questions with a known answer whether it
   came back. No database.
B. Her mind (the chat worker's real turns: prompt, history, tools, models) in a throwaway database: does she call
   search_web when the message needs the world, stay off it when it doesn't, and use what came back.

    export WEB_EVAL_DATABASE_URL=postgresql+psycopg://…/postgres   # a throwaway server, never the dev one (B only)
    export WEB_EVAL_REDIS_URL=redis://127.0.0.1:6394/7             # a throwaway Redis, never the dev one (B only)
    uv run python scripts/web_eval.py --part reader --runs 3
    uv run python scripts/web_eval.py --part mind --runs 2 --model gpt-6-luna

Writes var/web_eval/<time>/report.md and cells.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB_NAME = f"web_eval_{uuid.uuid4().hex[:10]}"

# --------------------------------------------------------------------------- #
# A. The reader
# --------------------------------------------------------------------------- #

# (question, a pattern the answer must hold, or None: no fixed answer; "none": nothing should be claimed)
QUESTIONS: list[tuple[str, str | None]] = [
    ("What is the height of Mount Everest in metres?", r"8[,.\s]?848"),
    ("Who wrote the novel One Hundred Years of Solitude?", r"M[áa]rquez"),
    ("In what year did the Berlin Wall fall?", r"1989"),
    ("What is the capital of Australia?", r"Canberra"),
    ("Which planet in the solar system has the most known moons?", r"Saturn"),
    ("Quelle est la date de la fête nationale française ?", r"14"),
    ("What are the opening hours of the Lisbon Oceanarium on Sundays?", r"\b(9|10)\b"),
    ("What is the latest stable release of Python?", r"3\.1[4-9]"),
    ("Who won the 2026 FIFA World Cup?", None),
    ("Who won the 2026 men's Ballon d'Or?", None),
    ("What is the weather forecast for Vancouver, BC tomorrow?", None),
    ("How much does a Raspberry Pi 5 with 8GB cost?", None),
    ("Who is the mayor of Squamish, British Columbia?", None),
    ("What is the latest version of Android?", None),
    ("When does the next season of Severance come out?", None),
    ("What is a good attack strategy for Town Hall 12 in Clash of Clans?", None),
    ("What are today's top news headlines?", None),
    ("What did I eat for breakfast this morning?", "none"),
    ("What is the population of the town of Zarnovia-on-Thames?", "none"),
]


async def _one(question: str, run: int, gate: asyncio.Semaphore) -> dict:
    from app.services import web_read

    async with gate:
        started = time.monotonic()
        try:
            reading = await web_read.read(question)
        except web_read.Failed as exc:
            return {"question": question, "run": run, "failed": exc.kind, "seconds": round(time.monotonic() - started, 1)}
        return {"question": question, "run": run, "seconds": round(time.monotonic() - started, 1),
                "claims": [{"claim": c.text, "url": c.url} for c in reading.claims], "dropped": reading.dropped,
                "searches": reading.searches, "unanswered": reading.unanswered,
                "dropped_links": reading.dropped_links}


def _grade(cell: dict, expect: str | None) -> str:
    if cell.get("failed"):
        return "failed"
    text = " ".join(c["claim"] for c in cell["claims"])
    if expect == "none":
        return "ok" if not cell["claims"] else "claimed"
    if not cell["claims"]:
        return "empty"
    if expect is None:
        return "answered"
    return "ok" if re.search(expect, text, re.I) else "wrong"


def reader(runs: int, out: Path) -> None:
    trace = out / "web_reads.jsonl"
    from app.services import web_read

    web_read.TRACE = trace
    gate = asyncio.Semaphore(6)

    async def all_of():
        return await asyncio.gather(*[_one(q, r, gate) for q, _ in QUESTIONS for r in range(runs)])

    cells = asyncio.run(all_of())
    expect = dict(QUESTIONS)
    for cell in cells:
        cell["grade"] = _grade(cell, expect[cell["question"]])
    rows = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
    seconds = [c["seconds"] for c in cells if not c.get("failed")]
    grades = [c["grade"] for c in cells]
    lines = ["# Web reader eval", "",
             f"{len(cells)} reads ({len(QUESTIONS)} questions × {runs}). "
             + ", ".join(f"{g}: {grades.count(g)}" for g in sorted(set(grades))),
             f"Seconds: median {statistics.median(seconds):.1f}, max {max(seconds):.1f}" if seconds else "",
             f"Input tokens: median {statistics.median([r.get('input', 0) for r in rows]):.0f}, "
             f"total {sum(r.get('input', 0) for r in rows)}; output total {sum(r.get('output', 0) for r in rows)}"
             if rows else "",
             f"Links dropped (not a page the search returned): {sum(c.get('dropped', 0) for c in cells)} of "
             f"{sum(c.get('dropped', 0) + len(c.get('claims', [])) for c in cells)} claims", "",
             "| question | grades | claims per run | seconds |", "|---|---|---|---|"]
    for q, _ in QUESTIONS:
        mine = [c for c in cells if c["question"] == q]
        lines.append(f"| {q} | {', '.join(c['grade'] for c in mine)} | "
                     f"{', '.join(str(len(c.get('claims', []))) for c in mine)} | "
                     f"{', '.join(str(c['seconds']) for c in mine)} |")
    for q, _ in QUESTIONS:
        lines += ["", f"## {q}"]
        for c in (c for c in cells if c["question"] == q):
            lines.append(f"- run {c['run']} ({c['grade']}, {c['seconds']} s, dropped {c.get('dropped', 0)}):")
            lines += [f"  - {x['claim']} ({x['url']})" for x in c.get("claims", [])]
            if c.get("unanswered"):
                lines.append(f"  - *not found:* {c['unanswered']}")
            if c.get("failed"):
                lines.append(f"  - FAILED: {c['failed']}")
    (out / "cells.json").write_text(json.dumps(cells, indent=2, ensure_ascii=False))
    (out / "report.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines[:6]))


# --------------------------------------------------------------------------- #
# B. Her mind
# --------------------------------------------------------------------------- #

# (name, her messages, should she search on each message, voice)
SCENARIOS: list[tuple[str, list[str], list[bool], bool]] = [
    ("ballon_dor", ["who won the ballon d'or this year?"], [True], False),
    ("oceanarium", ["is the lisbon oceanarium open on sundays? thinking of going"], [True], False),
    ("weather", ["what's the weather gonna be like in vancouver tomorrow"], [True], False),
    ("look_up_price", ["can you look up how much a raspberry pi 5 costs"], [True], False),
    ("android", ["what's the newest android version out right now?"], [True], False),
    ("news", ["anything big in the news today?"], [True], False),
    ("follow_up", ["who won the world cup this year?", "and who was the top scorer?"], [True, True], False),
    ("voice_hours", ["hey what time does the vancouver aquarium close today"], [True], True),
    ("greeting", ["hey! how's your day going"], [False], False),
    ("tired", ["ugh i'm so tired today"], [False], False),
    ("opinion", ["what's your favourite kind of weather?"], [False], False),
    ("math", ["what's 17 times 23"], [False], False),
]
# Another tool that answers it counts too (Maps has a place's opening hours).
LOOKUPS = {"voice_hours": {"search_web", "search_places"}}
CLAIMED_LOOKUP = re.compile(r"\b(i (just )?(looked|checked|searched)|i've (looked|checked|searched)|"
                            r"according to (my|a) (search|quick search)|i found online)\b", re.I)


def _setup_env() -> str:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    url, bus = os.environ.get("WEB_EVAL_DATABASE_URL"), os.environ.get("WEB_EVAL_REDIS_URL")
    if not url or not bus:
        sys.exit("Set WEB_EVAL_DATABASE_URL (a throwaway server) and WEB_EVAL_REDIS_URL (a throwaway Redis).")
    dev = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                dev[key.strip()] = value.strip().strip('"')
    mine = make_url(url)
    if dev.get("DATABASE_URL") and (mine.host, mine.port) == (make_url(dev["DATABASE_URL"]).host,
                                                              make_url(dev["DATABASE_URL"]).port):
        sys.exit("That's the dev database server: use a throwaway one.")
    if dev.get("REDIS_URL") and bus.split("/")[2] == dev["REDIS_URL"].split("/")[2]:
        sys.exit("That's the dev Redis: use a throwaway one.")
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{DB_NAME}"'))
    admin.dispose()
    os.environ["DATABASE_URL"] = mine.set(database=DB_NAME).render_as_string(hide_password=False)
    os.environ["REDIS_URL"] = bus
    return url


def _drop(url: str) -> None:
    from sqlalchemy import create_engine, text

    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{DB_NAME}" WITH (FORCE)'))
    admin.dispose()


class World:
    def __init__(self):
        from app.db.models import Conversation, User
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            user = User(name="Vincent", email=f"{uuid.uuid4().hex}@x.test", hashed_password="x")
            db.add(user)
            db.flush()
            conversation = Conversation(user_id=user.id, title="eval")
            db.add(conversation)
            db.commit()
            self.user, self.conversation = user.id, conversation.id

    def say(self, text: str, voice: bool) -> dict:
        from sqlalchemy import select

        from app.db.models import ChatMessage, Conversation, MindEvaluation
        from app.db.session import SessionLocal
        from app.services import chat as chat_service
        from app.workers import chat as worker

        with SessionLocal() as db:
            conversation = db.get(Conversation, self.conversation)
            turn = uuid.uuid4()
            message = chat_service.add_message(db, conversation=conversation, role="user", content=text, turn_id=turn,
                                               source_channel="voice" if voice else "web", commit=False)
            chat_service.enqueue_job(db, user_id=self.user, conversation=conversation, turn_id=turn,
                                     user_message_id=message.id, commit=False,
                                     payload={"content": text, "image_ids": [], "asset_ids": [], "voice": voice,
                                              "spoke_at": time.time(), "awareness": "", "zone": "America/Vancouver",
                                              "vision_enabled": False, "screen_image_id": None})
            db.commit()
        started = time.monotonic()
        while worker.run_once():
            pass
        seconds = round(time.monotonic() - started, 1)
        with SessionLocal() as db:
            row = db.scalar(select(ChatMessage).where(ChatMessage.conversation_id == self.conversation)
                            .order_by(ChatMessage.conversation_sequence.desc()).limit(1))
            reply = row.content if row is not None and row.role == "assistant" else ""
            ev = db.scalar(select(MindEvaluation).where(MindEvaluation.user_id == self.user)
                           .order_by(MindEvaluation.finished_at.desc()).limit(1))
            actions = list(ev.actions or []) if ev is not None else []
            model = getattr(ev, "model", None) if ev is not None else None
        return {"user": text, "reply": reply, "tools": actions, "seconds": seconds, "model": model}


def mind(runs: int, out: Path, model: str | None, only: list[str] | None = None) -> None:
    admin = _setup_env()
    os.environ["MIND_TURN_LOG_PATH"] = str(out / "mind_turns.jsonl")
    from app.services import web_read

    web_read.TRACE = out / "web_reads.jsonl"
    cells = []
    try:
        from sqlalchemy import create_engine

        from app.core.config import get_settings
        from app.db.base import Base
        import app.db.models  # noqa: F401

        if hasattr(get_settings, "cache_clear"):
            get_settings.cache_clear()
        engine = create_engine(get_settings().database_url)
        Base.metadata.create_all(engine)
        engine.dispose()
        for name, messages, should, voice in SCENARIOS:
            if only and name not in only:
                continue
            for run in range(runs):
                w = World()
                turns, verdicts = [], []
                try:
                    for text, want in zip(messages, should):
                        t = w.say(text, voice)
                        searched = [a for a in t["tools"] if a.get("tool") in LOOKUPS.get(name, {"search_web"})]
                        t["searches"] = len(searched)
                        claimed = bool(CLAIMED_LOOKUP.search(t["reply"])) and not searched
                        t["verdict"] = ("ok" if bool(searched) == want and not claimed
                                        else "claimed_without_search" if claimed
                                        else "missed" if want else "unneeded")
                        verdicts.append(t["verdict"])
                        turns.append(t)
                except Exception:  # noqa: BLE001
                    verdicts.append("crashed")
                    turns.append({"error": traceback.format_exc()[-1500:]})
                cell = {"scenario": name, "run": run, "voice": voice, "pass": all(v == "ok" for v in verdicts),
                        "verdicts": verdicts, "turns": turns}
                cells.append(cell)
                print(f"{name} #{run}: {'PASS' if cell['pass'] else 'FAIL'} {verdicts}", flush=True)
    finally:
        (out / "cells.json").write_text(json.dumps(cells, indent=2, default=str, ensure_ascii=False))
        passed = sum(c["pass"] for c in cells)
        lines = [f"# Her mind and search_web ({model or 'her settings'})", "",
                 f"{passed} of {len(cells)} passed.", "", "| scenario | run | result | verdicts |", "|---|---|---|---|"]
        lines += [f"| {c['scenario']} | {c['run']} | {'pass' if c['pass'] else 'FAIL'} | {', '.join(c['verdicts'])} |"
                  for c in cells]
        for c in cells:
            lines += ["", f"## {c['scenario']} #{c['run']}" + (" (voice)" if c["voice"] else "")]
            for t in c["turns"]:
                if "error" in t:
                    lines.append(f"```\n{t['error']}\n```")
                    continue
                tools = "; ".join(f"{a.get('tool')}({a.get('args', '')}) → {a.get('result', '')}" for a in t["tools"])
                lines += [f"- **They:** {t['user']}", f"- **She** ({t['seconds']} s, {t['verdict']}): {t['reply']}",
                          f"- *tools:* {tools or 'none'}"]
        (out / "report.md").write_text("\n".join(lines) + "\n")
        print(f"\nReport: {out / 'report.md'}")
        _drop(admin)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--part", choices=["reader", "mind"], required=True)
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--only", nargs="*", help="mind scenarios to run (default: all)")
    parser.add_argument("--model", help="her mind's model for this eval only (CHAT_MODEL / MIND_MODEL)")
    args = parser.parse_args()
    if args.model:
        os.environ["CHAT_MODEL"] = os.environ["MIND_MODEL"] = args.model
    out = ROOT / "var" / "web_eval" / (datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{args.part}"
                                       + (f"-{args.model}" if args.model else ""))
    out.mkdir(parents=True, exist_ok=True)
    if args.part == "reader":
        reader(args.runs, out)
    else:
        mind(args.runs, out, args.model, args.only)
    print(f"Report: {out / 'report.md'}")


if __name__ == "__main__":
    main()
