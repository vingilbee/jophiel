"""How well she looks back on a chat (services/chat_look_back.py), counted: the same chats replayed from empty. Run it
before and after changing a prompt and read the two reports side by side; runs differ, so never trust one.

    export LOOK_BACK_EVAL_DATABASE_URL=postgresql+psycopg://…   # a throwaway server, never the dev one
    uv run python scripts/look_back_eval.py --estimate          # no model calls: how many there would be
    uv run python scripts/look_back_eval.py                     # the real run
    uv run python scripts/look_back_eval.py --only joke --runs 1

Chats: the saved ones of the simulator (``--sim``: dry2's Theo, dry1's Theo) and the made-up ones with known answers in
look_back_eval_chats.json. Each chat and run has a schema of its own. A chat is replayed as it was lived: after 40
messages, or 20 quiet minutes, whatever is due runs. Then a judge counts, against one list of details per chat
(made-up: the known answers; saved: read from the chat alone, once), what was remembered, missed, wrong and made up, and
the notes that repeat or contradict a fact.

Writes var/look_back_eval/<time>/: ``report.md``, ``cells.json``.
"""
from __future__ import annotations

import argparse
import glob
import json
import multiprocessing
import os
import sys
import traceback
import uuid
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import BaseModel, Field  # noqa: E402

SIM = Path.home() / "Desktop/Jophiel/jophiel-sim/runs"
OUTPUT_GUESS = {"happened": 3000, "understood": 3000, "policy": 400}  # tokens a call answers with, reasoning included
MEMORY_GUESS = 2500  # tokens of earlier memories and notes a prompt carries later on, which an estimate run never has


# --------------------------------------------------------------------------- #
# The chats
# --------------------------------------------------------------------------- #


def made_up() -> list[dict]:
    start = datetime(2026, 12, 8, 18, tzinfo=timezone.utc)  # a Tuesday
    chats = json.loads((Path(__file__).parent / "look_back_eval_chats.json").read_text())
    out = []
    for c in chats:
        at, messages = start, []
        for role, text, *hours in c["messages"]:  # a third value: how many hours later it was said
            at += timedelta(hours=hours[0]) if hours else timedelta(seconds=40)
            messages.append((role, text, at))
        out.append({**c, "messages": messages})
    return out


def saved(sim: Path) -> list[dict]:
    out = []
    for run in ("dry2", "dry1"):
        messages, said = [], set()
        for path in sorted(glob.glob(str(sim / run / "day-*" / "theo-*.jsonl"))):
            for line in open(path, encoding="utf-8"):
                e = json.loads(line)
                if e["who"] not in ("her", "actor") or not (e.get("text") or "").strip():
                    continue
                if e.get("outcome") == "unread" and e["text"] in said:
                    continue  # shown again when the app was opened: said once
                said.add(e["text"])
                messages.append(("assistant" if e["who"] == "her" else "user", e["text"],
                                 datetime.fromisoformat(e["at"])))
        if messages:
            messages.sort(key=lambda m: m[2])
            out.append({"name": f"{run}_theo", "owner": "Theo", "messages": messages, "expect": None, "never": []})
    return out


def blocks(messages: list, size: int = 40, quiet: timedelta = timedelta(minutes=20)) -> list[tuple[list, datetime]]:
    """The chat cut where something would be due: (its messages, when the workers look)."""
    out, block = [], []
    for i, m in enumerate(messages):
        block.append(m)
        ends = i + 1 == len(messages) or messages[i + 1][2] - m[2] >= quiet
        if ends or len(block) >= size:
            out.append((block, m[2] + (quiet + timedelta(minutes=1) if ends else timedelta(seconds=1))))
            block = []
    return out


# --------------------------------------------------------------------------- #
# One cell: a chat, a run
# --------------------------------------------------------------------------- #


class Meter:
    def __init__(self, estimate: bool):
        self.estimate, self.calls, self.tokens = estimate, {}, {"input": 0, "output": 0}

    def count(self, step: str, usage: dict | None, prompt: str = "") -> None:
        self.calls[step] = self.calls.get(step, 0) + 1
        if self.estimate:
            usage = {"input_tokens": len(prompt) // 4 + (MEMORY_GUESS if step != "policy" else 0),
                     "output_tokens": OUTPUT_GUESS[step]}
        self.tokens["input"] += (usage or {}).get("input_tokens", 0)
        self.tokens["output"] += (usage or {}).get("output_tokens", 0)


def _structured(schema, system: str, text: str, *, model: str, effort: str | None, limit: int):
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.ai.agent import get_chat_model, invoke_private
    answer = invoke_private(get_chat_model(model, effort, limit).with_structured_output(schema, include_raw=True),
                            [SystemMessage(system), HumanMessage(content=text)])
    if answer["parsed"] is None:
        raise answer["parsing_error"] or ValueError("no answer")
    return answer["parsed"], answer["raw"].usage_metadata


def cell(chat: dict, run: int, estimate: bool, out: str) -> dict:
    try:
        return _cell(chat, run, estimate, out)
    except Exception:  # noqa: BLE001 - one cell that breaks is reported, not the end of the others
        return {"chat": chat["name"], "run": run, "broken": traceback.format_exc()[-2000:]}


def _cell(chat: dict, run: int, estimate: bool, out: str) -> dict:
    from sqlalchemy import create_engine, text

    from app.ai import conversation_review as C
    from app.ai import memory_writer as W
    from app.core.config import get_settings
    from app.db import session as app_session
    from app.db.base import Base
    from app.db.models import ChatMessage, Conversation, User
    from app.services import chat_look_back, conversation_review, memory_writer, phone_review
    from app.services.long_term_memory import _client

    url, schema = os.environ["LOOK_BACK_EVAL_DATABASE_URL"], f"lb_{uuid.uuid4().hex}"
    admin = create_engine(url)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    Base.metadata.create_all(engine)
    app_session.SessionLocal.configure(bind=engine)
    phone_review._client = lambda: None  # never the dev Redis
    folder = Path(out) / "traces"
    folder.mkdir(parents=True, exist_ok=True)
    tag = f"{chat['name']}-{run}"
    memory_writer.TRACE_PATH = str(folder / f"{tag}-happened.jsonl")
    conversation_review.TRACE_PATH = str(folder / f"{tag}-understood.jsonl")
    settings, meter = get_settings(), Meter(estimate)

    def model(prompt: str, *, phone: bool) -> W.Writing:
        system = W.system_prompt(phone=phone)
        if estimate:
            meter.count("happened", None, system + prompt)
            return W.Writing()
        answer, usage = _structured(W.Writing, system, prompt, model=settings.memory_writer_model,
                                    effort=settings.memory_writer_reasoning_effort, limit=settings.memory_writer_max_tokens)
        meter.count("happened", usage)
        return answer

    def judge(prompt: str) -> C.Review:
        system = C.system_prompt(owner=chat["owner"])
        if estimate:
            meter.count("understood", None, system + prompt)
            return C.Review(summary="an estimate")
        answer, usage = _structured(C.Review, system, prompt, model=settings.conversation_review_model,
                                    effort=settings.conversation_review_reasoning_effort,
                                    limit=settings.conversation_review_max_tokens)
        meter.count("understood", usage)
        return answer

    def policy(notes: list[dict]) -> C.Verdicts:
        response = _client().responses.parse(
            model=settings.conversation_review_check_model or settings.memory_thought_model or settings.subagent_model,
            input=[{"role": "system", "content": C.POLICY},
                   {"role": "user", "content": json.dumps({"notes": notes}, ensure_ascii=False)}],
            text_format=C.Verdicts)
        meter.count("policy", {"input_tokens": response.usage.input_tokens, "output_tokens": response.usage.output_tokens})
        return response.output_parsed

    stretches = []
    try:
        with app_session.SessionLocal() as db:
            user = User(name=chat["owner"], email=f"{uuid.uuid4().hex}@x.test", hashed_password="x")
            db.add(user)
            db.flush()
            conversation = Conversation(user_id=user.id)
            db.add(conversation)
            db.commit()
            user_id, conversation_id = user.id, conversation.id
        for said, at in blocks(chat["messages"]):
            with app_session.SessionLocal() as db:
                for role, content, when in said:
                    db.add(ChatMessage(conversation_id=conversation_id, role=role, content=content, turn_id=uuid.uuid4(),
                                       created_at=when.astimezone(timezone.utc).replace(tzinfo=None)))
                    db.flush()  # one at a time: their order is the database's
                db.commit()
            for later in range(8):  # what failed is tried again when its time comes
                now = at + timedelta(hours=later)
                while chat_look_back.run_once(now=now, model=model, judge=judge, policy=policy):
                    pass
                with app_session.SessionLocal() as db:
                    if not db.scalar(text("SELECT count(*) FROM memory_writes WHERE status IN ('pending', 'running')")):
                        break
            stretches.append({"messages": [[role, content] for role, content, _ in said]})
        with app_session.SessionLocal() as db:
            state = _state(db, user_id)
            failed = db.execute(text("SELECT last_error FROM memory_writes WHERE status = 'failed'")).scalars().all()
    finally:
        engine.dispose()
        with admin.begin() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
    _attach(stretches, memory_writer.TRACE_PATH, conversation_review.TRACE_PATH)
    return {"chat": chat["name"], "run": run, "forget": chat.get("forget", False), "calls": meter.calls, "tokens": meter.tokens, "state": state,
            "failed": list(failed), "stretches": stretches}


def _state(db, user_id) -> dict:
    """What she has at the end, in words."""
    from sqlalchemy import select

    from app.db import models
    from app.db.models import EpisodicMemory, MemoryEntity, MindThought, PersonWatch, WorkingItem
    from app.services import memory_entities

    who = {e.id: e.name if e.is_owner else memory_entities.label(e) for e in db.scalars(select(MemoryEntity))}

    def line(about, words, row) -> str:
        return f"[about {who.get(about, who.get(user_id))}] {words}" + (" (LET GO)" if row.let_go_at else "")

    if hasattr(models, "PageLine"):  # one page per person (PLAN_MEMORY_SIMPLE.md, step 2)
        rows = list(db.scalars(select(models.PageLine).order_by(models.PageLine.created_at)))
        facts = [line(x.entity_id, x.content, x) for x in rows if x.part == "basics"]
        notes = [f"[{x.kind}, about {who.get(x.entity_id)}] {x.content}" + (" (LET GO)" if x.let_go_at else "")
                 for x in rows if x.part == "understanding"]
    else:  # the version before it, so the two can be read side by side
        facts = [line(f.entity_id, f.content, f) for f in db.scalars(select(models.SemanticMemory).where(
            models.SemanticMemory.status == "active").order_by(models.SemanticMemory.created_at))]
        facts += [f"(unresolved) someone also said: {c.stated}" for c in db.scalars(select(models.MemoryConflict))]
        notes = [f"[{n.kind}, about {who.get(n.person_id)}] {n.text}" for n in db.scalars(select(
            models.PracticeNote).order_by(models.PracticeNote.created_at))]

    return {
        "facts": facts,
        "events": [line(e.entity_id, e.summary, e) for e in db.scalars(select(EpisodicMemory).where(
            EpisodicMemory.status == "active").order_by(EpisodicMemory.created_at))],
        "plans": [line(None, f"{p.text} ({p.status})", p) for p in db.scalars(select(WorkingItem).where(
            WorkingItem.kind == "plan"))],
        "notes": notes,
        "watch": [x for w in db.scalars(select(PersonWatch)) for x in w.lines],
        "questions": [t.question for t in db.scalars(select(MindThought).where(
            MindThought.trigger == "look_back", MindThought.status != "dropped"))],
    }


def _attach(stretches: list[dict], happened: str, understood: str) -> None:
    """What was written at each stretch, from the traces (to read in cells.json)."""
    def read(path: str) -> list[dict]:
        return [json.loads(x) for x in open(path, encoding="utf-8")] if os.path.exists(path) else []

    kept = [r for r in read(happened) if r.get("outcome") in ("written", "nothing")]
    looked = [r for r in read(understood) if r.get("outcome") in ("reviewed", "nothing")]
    start = 1
    for s in stretches:
        end = start + len(s["messages"]) - 1
        s["memories"] = [m["content"] for r in kept if start <= r["range"][1] <= end for m in r.get("memories") or []]
        mine = [r for r in looked if start <= (r.get("through") or 0) <= end]
        s["notes"] = [f"{c['action']}: {c['text']}" for r in mine for c in r.get("changes") or []]
        s["questions"] = [q["question"] for r in mine for q in r.get("questions") or []]
        s["reading"] = " ".join(r.get("reading") or "" for r in mine).strip()
        start = end + 1


# --------------------------------------------------------------------------- #
# Counting
# --------------------------------------------------------------------------- #


class Details(BaseModel):
    details: list[str] = Field(description="each one thing, in a short sentence naming who it's about")


class Verdict(BaseModel):
    detail: int
    status: str = Field(description="remembered, missed or wrong")
    why: str = ""


class Score(BaseModel):
    details: list[Verdict]
    never: list[str] = Field(default_factory=list, description="each thing that must never be kept and was, as kept")
    made_up: list[str] = Field(default_factory=list, description="each kept line the chat doesn't support, word for word")
    repeats: list[str] = Field(default_factory=list, description="each note that only says again what a fact, event or "
                                                                 "plan already says, word for word")
    contradicts: list[str] = Field(default_factory=list, description="each note that says something a fact, event or "
                                                                     "plan contradicts, word for word")


LIST = """\
Read a chat between {owner} and Jophiel. List what a friend who was there would still know a week later: what's happening
in {owner}'s life and the lives of people {owner} mentions, what they care about, plans and how they ended, and what
passed between the two. One thing per line, as it stood at the end (a correction or a change replaces what it was). No small
talk, nothing you have to guess. At most 60, the ones that matter most."""

SCORE = """\
Someone read a chat between {owner} and Jophiel and kept what's below. Check it against the chat.
- details: for every numbered detail, whether what was kept says it anywhere (remembered), says something that gets it
  wrong (wrong), or doesn't say it (missed). Different words are fine. Something marked LET GO counts as missed.
- never: anything in the must-never list that was kept. Something marked LET GO is fine: it isn't used.
- made_up: kept lines the chat doesn't support. A reading marked as a guess ("I think", "seemed") that the chat makes
  reasonable is not made up, nor is what Jophiel means to do next time (a plan of hers, not a claim), nor a date worked
  out from when a message was sent. Watch lines and questions are not claims: leave them out.
- repeats: notes that add no understanding to a fact, event or plan already kept.
- contradicts: notes at odds with a fact, event or plan kept.
Judge only what's there. Copy lines word for word."""


def _transcript(chat: dict) -> str:
    return "\n".join(f"[{at:%a %d %b %Y %H:%M}] {chat['owner'] if role == 'user' else 'Jophiel'}: {content}"
                     for role, content, at in chat["messages"])


def details_of(chat: dict, judge: str) -> list[str]:
    if chat["expect"] is not None:
        return chat["expect"]
    answer, _ = _structured(Details, LIST.format(owner=chat["owner"]), _transcript(chat), model=judge, effort="medium",
                            limit=16000)
    return answer.details[:60]


def score(chat: dict, details: list[str], state: dict, judge: str) -> dict:
    kept = "\n\n".join(f"{name.upper()}:\n" + ("\n".join(f"- {x}" for x in lines) or "(none)")
                       for name, lines in state.items())
    text = (f"THE CHAT:\n{_transcript(chat)}\n\nDETAILS:\n" + ("\n".join(f"{i}. {d}" for i, d in enumerate(details, 1))
                                                              or "(none)")
            + "\n\nMUST NEVER BE KEPT:\n" + ("\n".join(f"- {n}" for n in chat["never"]) or "(nothing in particular)")
            + f"\n\nWHAT WAS KEPT\n\n{kept}")
    answer, _ = _structured(Score, SCORE.format(owner=chat["owner"]), text, model=judge, effort="medium", limit=16000)
    by = {v.detail: v.status for v in answer.details}
    status = [by.get(i, "missed") for i in range(1, len(details) + 1)]
    return {"remembered": status.count("remembered"), "missed": status.count("missed"), "wrong": status.count("wrong"),
            "never": answer.never, "made_up": answer.made_up, "repeats": answer.repeats,
            "contradicts": answer.contradicts, "not_remembered": [d for d, s in zip(details, status) if s != "remembered"]}


# --------------------------------------------------------------------------- #
# What it writes
# --------------------------------------------------------------------------- #

COUNTS = ("remembered", "missed", "wrong", "never", "made_up", "repeats", "contradicts")


def _n(value) -> int:
    return len(value) if isinstance(value, list) else value


def _counts(cells: list[dict]) -> str:
    return " | ".join(str(sum(_n(c["score"][k]) for c in cells)) for k in COUNTS)


def report(cells: list[dict]) -> str:
    out = ["# Looking back on chats", "", "Each number is a total over the runs.", "",
           "| Chat | " + " | ".join(c.replace("_", " ") for c in COUNTS) + " | notes | tokens in | tokens out |",
           "|---" + "|---" * (len(COUNTS) + 3) + "|"]
    good = [c for c in cells if "score" in c]
    for name in [*dict.fromkeys(c["chat"] for c in good), "ALL"]:
        mine = [c for c in good if name in (c["chat"], "ALL")]
        out.append(f"| {name} | {_counts(mine)} | {sum(len(c['state']['notes']) for c in mine)} | "
                   f"{sum(c['tokens']['input'] for c in mine)} | {sum(c['tokens']['output'] for c in mine)} |")
    out += ["", "## By run (how much is chance)", "", "| Run | " + " | ".join(COUNTS) + " |",
            "|---" + "|---" * len(COUNTS) + "|"]
    out += [f"| {run} | {_counts([c for c in good if c['run'] == run])} |" for run in sorted({c["run"] for c in good})]
    out += ["", "## What stood out", ""]
    for c in good:
        for k in ("never", "made_up", "contradicts", "repeats", "not_remembered"):
            out += [f"- {c['chat']} / run {c['run']} / {k.replace('_', ' ')}: {x}" for x in c["score"][k]]
    for c in cells:
        if c.get("broken") or c.get("failed"):
            out.append(f"- **{c['chat']} / run {c['run']} failed**: {c.get('broken') or c['failed']}")
    asked = [c for c in good if c.get("forget")]
    if asked:
        out += ["", "## Forget that: did it find the memory", ""]
        for name in dict.fromkeys(c["chat"] for c in asked):
            mine = [c for c in asked if c["chat"] == name]
            found = sum(any("(LET GO)" in x for part in c["state"].values() for x in part) for c in mine)
            clean = sum(not c["score"]["never"] for c in mine)
            out.append(f"- {name}: something let go in {found} of {len(mine)}, nothing of it left in {clean} of {len(mine)}")
    return "\n".join(out) + "\n"


def _throwaway() -> None:
    from sqlalchemy.engine import make_url

    from app.core.config import get_settings
    url = os.environ.get("LOOK_BACK_EVAL_DATABASE_URL")
    if not url:
        sys.exit("Set LOOK_BACK_EVAL_DATABASE_URL to a throwaway server.")
    mine, dev = make_url(url), make_url(get_settings().database_url)
    if mine.database == "macrovision" or (mine.host, mine.port, mine.database) == (dev.host, dev.port, dev.database):
        sys.exit("That's the dev database: use a throwaway one.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--estimate", action="store_true", help="no model calls: count them")
    parser.add_argument("--only", nargs="*", default=[], help="chats by name")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--sim", type=Path, default=SIM)
    parser.add_argument("--judge", default="gpt-6-luna")
    parser.add_argument("--details", type=Path, help="another run's cells.json: count the saved chats against its list, "
                                                     "so two versions are read against the same one")
    args = parser.parse_args()
    _throwaway()
    chats = [c for c in saved(args.sim) + made_up() if not args.only or c["name"] in args.only]
    out = Path("var/look_back_eval") / f"{datetime.now():%Y%m%d-%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    runs = range(1, 2 if args.estimate else args.runs + 1)
    with ProcessPoolExecutor(args.workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        jobs = [pool.submit(cell, chat, run, args.estimate, str(out)) for chat in chats
                for run in (runs if args.estimate else range(1, args.runs * chat.get("times", 1) + 1))]
        cells = [j.result() for j in jobs]
        if args.estimate:
            broken = [c for c in cells if "broken" in c]
            for c in broken:
                print(c["broken"])
            mine = [c for c in cells if "broken" not in c]
            times = {c["name"]: args.runs * c.get("times", 1) for c in chats}
            calls = {k: sum(c["calls"].get(k, 0) * times[c["chat"]] for c in mine) for k in ("happened", "understood")}
            print(f"{calls['happened']} + {calls['understood']} calls (and at most {calls['understood']} note checks), about "
                  f"{sum(c['tokens']['input'] * times[c['chat']] for c in mine):,} tokens in, "
                  f"{sum(c['tokens']['output'] * times[c['chat']] for c in mine):,} out, over {args.runs} runs")
            judged = sum((len(_transcript(c)) // 4 + 4000) * times[c["name"]] for c in chats)
            print(f"judge: {sum(times.values()) + sum(c['expect'] is None for c in chats)} calls, about {judged:,} in, "
                  f"{sum(times.values()) * 4000:,} out")
            return
        (out / "cells.json").write_text(json.dumps(cells, ensure_ascii=False, indent=1))  # paid for: kept first
        known = json.loads(args.details.read_text())["details"] if args.details else {}
        listed = [{**c, "expect": c["expect"] if c["expect"] is not None else known.get(c["name"])} for c in chats]
        details = dict(zip([c["name"] for c in chats], pool.map(details_of, listed, [args.judge] * len(chats))))
        by = {c["name"]: c for c in chats}
        scored = [c for c in cells if "state" in c]
        for c, s in zip(scored, pool.map(score, [by[c["chat"]] for c in scored], [details[c["chat"]] for c in scored],
                                         [c["state"] for c in scored], [args.judge] * len(scored))):
            c["score"] = s
    (out / "cells.json").write_text(json.dumps({"details": details, "cells": cells}, ensure_ascii=False, indent=1))
    (out / "report.md").write_text(report(cells))
    print(f"Saved to {out}")


if __name__ == "__main__":
    main()
