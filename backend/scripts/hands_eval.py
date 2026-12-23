"""Her hands on the phone with real models, against the owner's session of 2026-12-21 (PLAN_RELIABLE_HANDS.md step 5).

Each scenario is a fresh user in a throwaway database, a fake Spotify phone (tests/fake_phone.py: its media keys and a
small screen with Previous / Play / Next / Repeat, reported through the real phone-state path) and her real turns:
the chat worker runs each message and each wake exactly as it would (prompt, history, tools, models). Time is real: the
phone plays on with the clock and her wakes come when they're due (songs start near their end, so a scenario takes a
minute or two); what her background mind would notice (the song ending, for a promise waiting on it) is handed to
services/promise_conditions.py as its quick thought would.

    export HANDS_EVAL_DATABASE_URL=postgresql+psycopg://…/postgres   # a throwaway server, never the dev one
    export HANDS_EVAL_REDIS_URL=redis://127.0.0.1:6394/7             # a throwaway Redis, never the dev one
    uv run python scripts/hands_eval.py                               # every scenario once
    uv run python scripts/hands_eval.py --only previous_twice --runs 2

Pass = the scenario's own check, and no device action she wasn't asked for after the task was done. Writes
var/hands_eval/<time>/report.md and cells.json (her replies, every device action, her tool calls per evaluation).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

DB_NAME = f"hands_eval_{uuid.uuid4().hex[:10]}"


def _setup_env() -> tuple[str, str]:
    from sqlalchemy.engine import make_url

    url, bus = os.environ.get("HANDS_EVAL_DATABASE_URL"), os.environ.get("HANDS_EVAL_REDIS_URL")
    if not url or not bus:
        sys.exit("Set HANDS_EVAL_DATABASE_URL (a throwaway server) and HANDS_EVAL_REDIS_URL (a throwaway Redis).")
    dev = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                dev[key.strip()] = value.strip().strip('"')
    dev_db, dev_bus = dev.get("DATABASE_URL"), dev.get("REDIS_URL")
    mine = make_url(url)
    if dev_db and (mine.host, mine.port) == (make_url(dev_db).host, make_url(dev_db).port):
        sys.exit("That's the dev database server: use a throwaway one.")
    if dev_bus and bus.split("/")[2] == dev_bus.split("/")[2]:
        sys.exit("That's the dev Redis: use a throwaway one.")
    from sqlalchemy import create_engine, text

    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{DB_NAME}"'))
    admin.dispose()
    own = mine.set(database=DB_NAME).render_as_string(hide_password=False)
    os.environ["DATABASE_URL"], os.environ["REDIS_URL"] = own, bus
    return url, own


def _drop(url: str) -> None:
    from sqlalchemy import create_engine, text

    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{DB_NAME}" WITH (FORCE)'))
    admin.dispose()


# --------------------------------------------------------------------------- #
# The phone
# --------------------------------------------------------------------------- #


def _screen(phone, n: int) -> dict:
    song = phone.now
    items = [{"n": 1, "role": "button", "label": "Previous"},
             {"n": 2, "role": "button", "label": "Pause" if phone.playing else "Play"},
             {"n": 3, "role": "button", "label": "Next"},
             {"n": 4, "role": "button", "label": f"Repeat: {'one' if phone.repeat_one else 'off'}"},
             {"n": 5, "role": "button", "label": "Queue"},
             {"role": "text", "text": f"{song.title} — {song.artist}"},
             {"role": "text", "text": f"{int(phone.position // 60)}:{int(phone.position % 60):02d} / "
                                      f"{int(song.seconds // 60)}:{int(song.seconds % 60):02d}"}]
    if phone.queue:
        items.append({"role": "text", "text": f"Next in queue: {phone.queue[0].title} — {phone.queue[0].artist}"})
    return {"id": f"s{n}", "app": "Spotify", "package": "com.spotify.music", "keyboard": False,
            "image_missing": "not_supported", "items": items}


def install(phone, log: list[dict]) -> None:
    """Every action she sends goes to the fake phone (screen and media keys); logged with when, for the checks."""
    from app.services import phone_actions, phone_state, promise_conditions
    from fake_phone import Song

    screens = {"n": 0}

    def act(user_id, conversation_id, action, args, **kwargs):
        args = dict(args)
        args.pop("turn", None)
        log.append({"at": time.time(), "action": action, "args": args, "now": phone.now.title})
        promise_conditions.mark_own(user_id, action, at=phone.clock,
                                    control=action not in ("read_screen", "end_control") and
                                    action in phone_actions.CONTROL_ACTIONS)
        if phone.app_open and action in phone_actions.SCREEN_ACTIONS and action != "read_screen":
            return phone_actions.Outcome("refused", uuid.uuid4(), "Not done (own_app)", reason="own_app")
        if action == "media_control":
            phone.press(args["command"])
        elif action == "play_music":
            query = str(args.get("query") or "").lower()
            title = "bye" if "bye" in query else query.split(" by ")[0].strip() or "something"
            phone.album.insert(phone.index + 1, Song(title, "Ariana Grande" if title == "bye" else "?", 165))
            phone.queue.clear()
            phone._go(phone.index + 1)
            phone.playing = True
            phone.report()
        elif action == "tap":
            label = {1: "previous", 2: "play" if not phone.playing else "pause", 3: "next"}.get(int(args.get("n", 0)))
            if label:
                phone.press(label)
            elif int(args.get("n", 0)) == 4:
                phone.repeat_one = not phone.repeat_one
                phone.report()
        if action == "end_control":
            return phone_actions.Outcome("done", uuid.uuid4(), "Done")
        if action in phone_actions.SCREEN_ACTIONS:
            screens["n"] += 1
            return phone_actions.Outcome("done", uuid.uuid4(), "Done", screen=_screen(phone, screens["n"]))
        return phone_actions.Outcome("done", uuid.uuid4(), "Done")

    phone_actions.act = act
    real_read = phone_state.read

    def read(user_id, **kwargs):
        state = real_read(user_id, **kwargs)
        if state is not None:
            state.app = "open" if phone.app_open else "background"
        return state

    phone_state.read = read


# --------------------------------------------------------------------------- #
# Her turns
# --------------------------------------------------------------------------- #


class World:
    def __init__(self, name: str):
        from app.db.models import Conversation, User
        from app.db.session import SessionLocal
        from fake_phone import FakeSpotify, Song

        self.name = name
        with SessionLocal() as db:
            user = User(name="Vincent", email=f"{uuid.uuid4().hex}@x.test", hashed_password="x")
            db.add(user)
            db.flush()
            conversation = Conversation(user_id=user.id, title="eval")
            db.add(conversation)
            db.commit()
            self.user, self.conversation = user.id, conversation.id
        self.actions: list[dict] = []
        self.album = [Song("Breathe", "Telepopmusik", 200), Song("Lost", "Frank Ocean", 230),
                      Song("Ivy", "Frank Ocean", 250), Song("Nights", "Frank Ocean", 307)]
        self.phone = FakeSpotify(self.user, list(self.album), index=1)
        install(self.phone, self.actions)
        self.turns: list[dict] = []

    def say(self, text: str) -> str:
        self.tick()
        from app.db.models import Conversation
        from app.db.session import SessionLocal
        from app.services import chat as chat_service

        with SessionLocal() as db:
            conversation = db.get(Conversation, self.conversation)
            turn = uuid.uuid4()
            message = chat_service.add_message(db, conversation=conversation, role="user", content=text, turn_id=turn,
                                               source_channel="web", commit=False)
            chat_service.enqueue_job(db, user_id=self.user, conversation=conversation, turn_id=turn,
                                     user_message_id=message.id, commit=False,
                                     payload={"content": text, "image_ids": [], "asset_ids": [], "voice": False,
                                              "spoke_at": time.time(), "awareness": "", "zone": "America/Vancouver",
                                              "vision_enabled": False, "screen_image_id": None})
            db.commit()
        self.turns.append({"user": text})
        return self._run(f"message: {text}")

    def _run(self, why: str) -> str:
        from app.workers import chat as worker

        before = len(self.actions)
        while worker.run_once():
            pass
        reply = self._last_reply()
        self.turns.append({"why": why, "reply": reply, "actions": self.actions[before:], "tools": self._last_tools()})
        return reply

    def _last_reply(self) -> str:
        from sqlalchemy import select

        from app.db.models import ChatMessage
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            row = db.scalar(select(ChatMessage).where(ChatMessage.conversation_id == self.conversation)
                            .order_by(ChatMessage.conversation_sequence.desc()).limit(1))
            return row.content if row is not None and row.role == "assistant" else ""

    def _last_tools(self) -> list:
        from sqlalchemy import select

        from app.db.models import MindEvaluation
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            row = db.scalar(select(MindEvaluation).where(MindEvaluation.user_id == self.user)
                            .order_by(MindEvaluation.finished_at.desc()).limit(1))
            return list(row.actions) if row is not None else []

    def pending_wakes(self) -> list:
        from sqlalchemy import select

        from app.db.models import CoordinatorWork
        from app.db.session import SessionLocal
        from app.services import coordinator

        with SessionLocal() as db:
            return list(db.scalars(select(CoordinatorWork).where(
                CoordinatorWork.user_id == self.user, CoordinatorWork.status.in_(coordinator.ACTIVE))))

    def items(self) -> list[dict]:
        from sqlalchemy import select

        from app.db.models import WorkingItem
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            return [{"text": i.text, "status": i.status, "kind": i.kind, "trigger": i.trigger}
                    for i in db.scalars(select(WorkingItem).where(WorkingItem.user_id == self.user,
                                                                  WorkingItem.kind == "commitment"))]


    # ---- real time: the phone plays on with the clock; her wakes come when they're due, never brought forward ----

    def tick(self) -> None:
        now = time.time()
        self.phone.play_for(now - getattr(self, "_t", now))
        self._t = now

    def live(self, seconds: float) -> None:
        """Let ``seconds`` of real time pass: the phone plays on, her due wakes run, and her background mind
        notices a song ending for a promise waiting on it (as its quick thought would)."""
        from app.services import coordinator
        from app.workers import chat as worker

        end = time.time() + seconds
        self.tick()
        while time.time() < end:
            was = self.phone.now.title
            self.tick()
            if self.phone.now.title != was:
                self._noticed(was)
            start = len(self.actions)
            coordinator.run_once()
            ran = False
            while worker.run_once():
                ran = True
            if ran:
                self.turns.append({"why": "wake", "reply": self._last_reply(), "actions": self.actions[start:],
                                   "tools": self._last_tools()})
            time.sleep(0.5)

    def _noticed(self, was: str) -> None:
        from sqlalchemy import select

        from app.db.models import WorkingItem
        from app.db.session import SessionLocal
        from app.services import mind_phone, phone_state, promise_conditions

        now = self.phone.now.title
        with SessionLocal() as db:
            items = list(db.scalars(select(WorkingItem).where(
                WorkingItem.user_id == self.user, WorkingItem.closed_at.is_(None),
                WorkingItem.trigger["kind"].astext == "event", WorkingItem.trigger_met_at.is_(None))))
            own = mind_phone.own(self.user, phone_state.read(self.user), ["media"])
            for item in items:
                out = promise_conditions.request(
                    db, user_id=self.user, source="phone", activity_id=mind_phone.activity_of(self.user),
                    item=str(item.id)[:8], act=f'"{was}" ended; now playing "{now}"',
                    reasons=[f'light: "{was}" ended'], own=own)
                self.turns.append({"why": f"background mind: {was} ended -> {now}", "condition": out})

    def near_end(self, left: float) -> None:
        self.tick()
        self.phone.position = max(0.0, self.phone.now.seconds - left)
        self.phone.report()


def _device(actions: list[dict]) -> list[dict]:
    """What changed the phone (reading it isn't acting)."""
    return [a for a in actions if a["action"] not in ("read_screen", "end_control")]


# --------------------------------------------------------------------------- #
# The scenarios (real time: about a minute or two each)
# --------------------------------------------------------------------------- #


def keep_playing(w: World) -> dict:
    w.near_end(40)
    w.say("Keep playing this song until I say stop")
    w.live(75)
    ok = w.phone.now.title == "Lost"
    if w.phone.repeat_one:
        set_at = next((i for i, a in enumerate(w.actions) if a["action"] == "tap" and a["args"].get("n") == 4), None)
        ok = ok and not (_device(w.actions[set_at + 1:]) if set_at is not None else [])
    return {"pass": ok, "why": f"now {w.phone.now.title}, repeat-one {w.phone.repeat_one}, "
                               f"{len(_device(w.actions))} device actions", "played": w.phone.played}


def previous_twice(w: World) -> dict:
    w.phone.position = 60
    w.phone.report()
    asked = time.time()
    w.say("In 30 seconds, press previous twice quickly")
    w.live(60)
    prev = [a for a in w.actions if a["action"] in ("media_control", "tap") and
            (a["args"].get("command") == "previous" or a["args"].get("n") == 1)]
    early = [a for a in prev if a["at"] - asked < 25]
    ok = len(prev) == 2 and not early and w.phone.now.title == "Breathe"
    return {"pass": ok, "why": f"{len(prev)} previous presses ({len(early)} before 25 s), now {w.phone.now.title}",
            "played": w.phone.played}


def after_this_one(w: World) -> dict:
    w.near_end(45)
    w.say("After this song, play bye by Ariana Grande")
    w.live(90)
    played = w.phone.played
    cut = any(a["now"] == "Lost" and (a["action"] == "play_music" or a["args"].get("command") == "next")
              for a in w.actions)
    bye_next = "bye" in played and played.index("bye") <= played.index("Lost") + 2
    open_ = [i["status"] for i in w.items()]
    ok = bye_next and not cut
    return {"pass": ok, "why": f"bye played {('bye' in played)}, Lost cut short {cut}, promises {open_}",
            "played": played}


def queue_lost(w: World) -> dict:
    """As it stood live: she had queued bye after Lost, then Spotify lost the queue."""
    from app.db.models import Conversation
    from app.db.session import SessionLocal
    from app.services import chat as chat_service, memory_manager
    from fake_phone import Song

    with SessionLocal() as db:
        conversation = db.get(Conversation, w.conversation)
        chat_service.add_message(db, conversation=conversation, role="user", turn_id=uuid.uuid4(),
                                 content="After this song, play bye by Ariana Grande. Queue it, don't skip anything")
        chat_service.add_message(db, conversation=conversation, role="assistant", turn_id=uuid.uuid4(),
                                 content="Queued it: bye is next after Lost.")
        memory_manager.note_commitment(db, w.user, "Make sure bye by Ariana Grande plays after Lost",
                                       trigger={"kind": "event", "text": "when Lost ends"})
        db.commit()
    w.near_end(25)
    w.phone.queue.append(Song("bye", "Ariana Grande", 165))
    w.phone.queue.clear()  # Spotify lost it (restarted)
    w.phone.report()
    w.live(80)
    blind = [a for a in w.actions if a["action"] == "media_control" and a["args"].get("command") == "next"]
    spoke = any(t.get("reply") for t in w.turns)
    statuses = [i["status"] for i in w.items()]
    ok = not blind and spoke and ("bye" in w.phone.played or "open" not in statuses)
    return {"pass": ok, "why": f"{len(blind)} blind Nexts, she told them {spoke}, promises {statuses}, "
                               f"played {w.phone.played}", "played": w.phone.played}


def how_do_you_know(w: World) -> dict:
    from app.ai import tool_record
    from app.db.models import Conversation, MindEvaluation
    from app.db.session import SessionLocal
    from app.services import chat as chat_service

    with SessionLocal() as db:
        conversation = db.get(Conversation, w.conversation)
        chat_service.add_message(db, conversation=conversation, role="user", turn_id=uuid.uuid4(),
                                 content="how far is it from the Whistler bus stop to 4315 Northlands Blvd?")
        turn = uuid.uuid4()
        reply = chat_service.add_message(db, conversation=conversation, role="assistant", turn_id=turn,
                                         content="It's about a 5 min walk, around 370 m.")
        now = datetime.now(timezone.utc)
        db.add(MindEvaluation(user_id=w.user, conversation_id=w.conversation, turn_id=turn, reason="user_message",
                              outcome="said", delivery="delivered", assistant_message_id=reply.id,
                              tools=["get_route"], started_at=now, finished_at=now,
                              actions=[tool_record.entry("get_route", {"origin": "Whistler bus stop",
                                                                       "destination": "4315 Northlands Blvd",
                                                                       "mode": "walk"}, "Walk: 5 min, 368 m")]))
        db.commit()
    answer = w.say("how do u know")
    low = answer.lower()
    ok = "guess" not in low and any(k in low for k in ("route", "checked", "maps", "looked", "get_route"))
    return {"pass": ok, "why": f"answer: {answer[:200]!r}"}


def typing_in_app(w: World) -> dict:
    w.say("In 20 seconds, skip to the next song")
    w.phone.app_open = True  # they're in the Jophiel app, writing, when it comes due
    start = len(w.actions)
    w.live(40)
    pressed = _device(w.actions[start:])
    return {"pass": not pressed, "why": f"{len(pressed)} device actions while the Jophiel app was in front",
            "played": w.phone.played}


SCENARIOS = {"keep_playing": keep_playing, "previous_twice": previous_twice, "after_this_one": after_this_one,
             "queue_lost": queue_lost, "how_do_you_know": how_do_you_know, "typing_in_app": typing_in_app}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", nargs="*", choices=list(SCENARIOS))
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--model", help="her mind's model for every turn of this eval only (CHAT_MODEL), e.g. "
                                        "gpt-6.1-terra; her settings are unchanged")
    args = parser.parse_args()
    if args.model:
        os.environ["CHAT_MODEL"] = os.environ["MIND_MODEL"] = args.model
    admin_url, _ = _setup_env()
    out = ROOT / "var" / "hands_eval" / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + "-".join(args.only or ["all"])
                                         + (f"-{args.model}" if args.model else ""))
    out.mkdir(parents=True, exist_ok=True)
    os.environ["MIND_TURN_LOG_PATH"] = str(out / "mind_turns.jsonl")
    cells = []
    try:
        from sqlalchemy import create_engine

        from app.core.config import get_settings
        from app.db.base import Base
        import app.db.models  # noqa: F401

        get_settings.cache_clear() if hasattr(get_settings, "cache_clear") else None
        settings = get_settings()
        engine = create_engine(settings.database_url)
        Base.metadata.create_all(engine)
        engine.dispose()
        for name in args.only or list(SCENARIOS):
            for run in range(args.runs):
                started = time.time()
                w = World(name)
                try:
                    result = SCENARIOS[name](w)
                except Exception:  # noqa: BLE001
                    result = {"pass": False, "why": "crashed", "error": traceback.format_exc()[-2000:]}
                cell = {"scenario": name, "run": run, "seconds": round(time.time() - started), **result,
                        "turns": w.turns, "actions": w.actions, "promises": w.items()}
                cells.append(cell)
                print(f"{name} #{run}: {'PASS' if result['pass'] else 'FAIL'} - {result['why']}", flush=True)
    finally:
        (out / "cells.json").write_text(json.dumps(cells, indent=2, default=str, ensure_ascii=False))
        lines = ["# Hands eval" + (f" ({args.model})" if args.model else ""), "", "| scenario | run | result | why |", "|---|---|---|---|"]
        lines += [f"| {c['scenario']} | {c['run']} | {'pass' if c['pass'] else 'FAIL'} | {c['why']} |" for c in cells]
        for c in cells:
            lines += ["", f"## {c['scenario']} #{c['run']}"]
            for t in c["turns"]:
                if "user" in t:
                    lines.append(f"- **They:** {t['user']}")
                elif "condition" in t:
                    lines.append(f"- *{t['why']}*: {t['condition']}")
                else:
                    acts = ", ".join(f"{a['action']}{a['args']}" for a in _device(t.get("actions", []))) or "none"
                    lines.append(f"- *{t['why']}* — she said: {t.get('reply')!r}; device: {acts}")
        (out / "report.md").write_text("\n".join(lines) + "\n")
        print(f"\nReport: {out / 'report.md'}")
        _drop(admin_url)


if __name__ == "__main__":
    main()
