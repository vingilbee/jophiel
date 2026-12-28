"""Does she know what's going on? A real day of hers, replayed (the owner's plan of 2026-12-25, steps 1 and 2).

Real moments from one day, each with what was true then, asked again of the models with what she had in front of her.
The day itself is private: the export, the moments file and every result stay in var/awareness_eval/ (gitignored).

    uv run python scripts/awareness_eval.py export --day 2026-12-24            # reads the app's database, read only
    export AWARENESS_EVAL_DATABASE_URL=postgresql+psycopg://…/postgres          # a throwaway server, never the dev one
    uv run python scripts/awareness_eval.py prepare --day 2026-12-24 --name before --saved-prompt
    uv run python scripts/awareness_eval.py prepare --day 2026-12-24 --name after    # builds the requests with THIS code
    uv run python scripts/awareness_eval.py run --day 2026-12-24 --name before --runs 3
    uv run python scripts/awareness_eval.py report --day 2026-12-24 --names before,after
    uv run python scripts/awareness_eval.py prepare --day 2026-12-24 --name row-after --span 643:668
    uv run python scripts/awareness_eval.py delay --day 2026-12-24 --names row-before,row-after
    uv run python scripts/awareness_eval.py picture --day 2026-12-24 --name picture --base after
    uv run python scripts/awareness_eval.py run --day 2026-12-24 --name picture --runs 4

``export``: her captured prompts of the day (they expire after LEARNING_CAPTURE_RETENTION_DAYS) and a copy of the
database without prompts, tokens and devices. ``prepare`` restores that copy, takes it back to each moment, newest
first, freezes the code's clock there and builds what she'd read: her real prompt of that turn with the parts this
code writes built again (what she recalls, working memory, awareness), and the history. ``--saved-prompt`` leaves her
real prompt as it was and builds only the history. ``run`` asks the models, then a judge that sees what was true and
not which version it reads.

moments.json: [{"id", "seq", "kind": "message"|"probe"|"control"|"thought", "true", "good", "bad"}], seq = the message
answered. A probe also has "ask" (the owner's words replaced by a question, to tell not knowing from not using);
a control must stay as good as it was; a thought has "at" (HH:MM:SS, local) and "news" instead of seq.

``picture`` (step 3): the whole day through her picture's updater (services/scene.py) as the worker would have run it,
from the day's messages and the phone changes in var/mind.jsonl (kept beside the export the first time). The picture at
each moment is judged on its own (picture-<name>.json), and put into the requests of ``--base`` as requests-<name>.json,
so ``run`` shows what knowing it would change before anything of hers reads it.

Not the same as a live turn: she has no tools but stay_silent, and an item closed since is open again with its first
status.
"""
from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import statistics
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "var" / "awareness_eval"
# Not needed to build a prompt, large, or secret.
LEFT_OUT = ("capture_blobs", "capture_gaps", "decision_*", "chat_message_embeddings", "trajectory_*", "sessions",
            "google_accounts", "phone_devices", "push_deliveries", "desktop_pairings", "channel_*")
MODELS = ("gpt-6-luna", "gpt-6.1-terra")
JUDGE = "gpt-6.1-terra"


def _plain(url: str) -> str:
    return url.replace("+psycopg", "")


# --------------------------------------------------------------------------- #
# export
# --------------------------------------------------------------------------- #


def export(day: Path, args) -> None:
    import psycopg

    from app.core.config import get_settings

    url = _plain(get_settings().database_url)
    with psycopg.connect(url, options="-c default_transaction_read_only=on -c statement_timeout=30000") as c:
        zone = args.zone or c.execute(
            "select payload->>'zone' from chat_jobs where payload->>'zone' is not null and created_at::date = %s "
            "order by created_at desc limit 1", (args.day,)).fetchone()[0]
        start = datetime.fromisoformat(args.day).replace(tzinfo=ZoneInfo(zone))
        rows = c.execute(
            "select a.turn_id, a.trigger, a.model, a.settings, a.input, a.started_at, m.conversation_sequence, "
            "a.conversation_id, a.user_id from decision_attempts a left join chat_messages m on m.id = "
            "a.source_message_id where a.learner = 'mind' and a.started_at >= %s and a.started_at < %s "
            "order by a.started_at", (start, start + timedelta(days=1))).fetchall()
        hashes = [r[4]["system"]["$blob"] for r in rows if isinstance(r[4].get("system"), dict)]
        blobs = dict(c.execute("select sha256, content from capture_blobs where sha256 = any(%s)",
                               (hashes,)).fetchall())
    kept = []
    for turn, trigger, model, settings, inp, at, seq, conversation, user in rows:
        system = inp.get("system")
        system = blobs.get(system["$blob"]) if isinstance(system, dict) else system
        if system:
            kept.append({"turn": turn, "trigger": trigger, "model": model, "voice": bool(settings.get("voice")),
                         "at": at.isoformat(), "seq": seq, "conversation": conversation, "user": user,
                         "system": system})
    day.mkdir(parents=True, exist_ok=True)
    (day / "prompts.json").write_text(json.dumps({"zone": zone, "prompts": kept}, default=str))
    skip = [f"--exclude-table-data={t}" for t in LEFT_OUT]
    subprocess.run(["pg_dump", "-Fc", "--no-owner", "-f", str(day / "db.dump"), *skip, url], check=True, timeout=110)
    print(f"{len(kept)} prompts of {args.day} ({zone}) and the database copy are in {day}")


# --------------------------------------------------------------------------- #
# prepare: what she would read at each moment, built by the code as it is now
# --------------------------------------------------------------------------- #


def _throwaway() -> tuple[str, str, str]:
    from sqlalchemy.engine import make_url

    from app.core.config import get_settings

    url = os.environ.get("AWARENESS_EVAL_DATABASE_URL")
    if not url:
        sys.exit("Set AWARENESS_EVAL_DATABASE_URL (a throwaway server).")
    mine, dev = make_url(url), make_url(get_settings().database_url)
    if (mine.host, mine.port) == (dev.host, dev.port):
        sys.exit("That's the app's own database server: use a throwaway one.")
    name = f"awareness_eval_{uuid.uuid4().hex[:8]}"
    return url, name, mine.set(database=name).render_as_string(hide_password=False)


def _admin(url: str, statement: str) -> None:
    import psycopg

    with psycopg.connect(_plain(url), autocommit=True) as c:
        c.execute(statement)


class _Clock:
    """The code's clock, stopped at a moment: every app module's ``datetime`` answers ``now`` with it."""

    def __init__(self) -> None:
        real = datetime
        clock = self
        self.at = real.now(timezone.utc)

        class Meta(type):
            def __instancecheck__(cls, value):
                return isinstance(value, real)

        class Stopped(real, metaclass=Meta):
            @classmethod
            def now(cls, tz=None):
                return clock.at.astimezone(tz) if tz else clock.at.replace(tzinfo=None)

        for name, module in list(sys.modules.items()):
            if name.startswith("app.") and getattr(module, "datetime", None) is real:
                module.datetime = Stopped


def _rewind(c, user: str, at: datetime, message: str) -> None:
    """The copy as it was at ``at`` (the message being answered stays)."""
    c.execute("delete from chat_messages where created_at > %s and id <> %s and user_of(conversation_id) = %s",
              (at, message, user))
    c.execute("delete from chat_jobs where user_id = %s and created_at > %s", (user, at))
    c.execute("delete from mind_evaluations where user_id = %s and finished_at > %s", (user, at))
    c.execute("delete from recall_receipts where user_id = %s and created_at > %s", (user, at))
    c.execute("delete from conversation_reviews where user_id = %s and created_at > %s", (user, at))
    c.execute("delete from page_lines where user_id = %s and created_at > %s", (user, at))
    c.execute("delete from episodic_memories where user_id = %s and created_at > %s", (user, at))
    c.execute("delete from working_items where user_id = %s and created_at > %s", (user, at))
    from app.db.models import WORKING_ITEM_STATUSES

    for kind, (opened, _) in WORKING_ITEM_STATUSES.items():
        c.execute("update working_items set closed_at = null, status = %s, status_reason = null where user_id = %s "
                  "and kind = %s and closed_at > %s", (opened[0], user, kind, at))
    # What was reworded since, back to its words then (their own records keep the old wording, newest first here).
    for item, text in c.execute("select item_id, text from memory_events where user_id = %s and kind = 'item_revised' "
                                "and occurred_at > %s order by id desc", (user, at)).fetchall():
        before = text.split(": ", 1)[-1].split(" -> ")[0]
        c.execute("update working_items set text = %s, time_words = null, time_start = null, time_end = null, "
                  "time_precision = null, time_said_at = null where id = %s and kind = 'plan'", (before, item))
    for line, history in c.execute("select id, history from page_lines where user_id = %s and "
                                   "jsonb_array_length(history) > 0", (user,)).fetchall():
        since = [e for e in history if e.get("content") and datetime.fromisoformat(e["replaced_at"]) > at]
        if since:
            c.execute("update page_lines set content = %s, history = %s where id = %s",
                      (since[-1]["content"], json.dumps(history[len(since):]), line))
    c.execute("delete from memory_events where user_id = %s and occurred_at > %s", (user, at))
    c.execute("update memory_contexts set last_active_at = least(last_active_at, %s) where user_id = %s", (at, user))
    c.execute("update memory_manager_state s set focus_context_id = coalesce((select e.context_id from memory_events e "
              "where e.user_id = s.user_id and e.kind = 'context_switched' order by e.occurred_at desc, e.id desc "
              "limit 1), s.focus_context_id) where user_id = %s", (user,))


def _section(system: str, title: str, new: str | None) -> str:
    """``system`` with the part under ``## title`` (up to the next part) replaced; dropped when ``new`` is None."""
    found = re.search(rf"(?ms)^## {re.escape(title)}.*?(?=^## |\Z)", system)
    if new is None:
        return system if found is None else system[:found.start()] + system[found.end():]
    new = new.strip("\n") + "\n\n"
    if found is None:
        return system
    return system[:found.start()] + new + system[found.end():]


def _awareness_lines(system: str) -> str:
    """Her awareness as today's code words it: the lines this code no longer writes are left out."""
    from app.services import awareness

    state = awareness.AwarenessState(
        now=datetime.now(timezone.utc), zone_name="UTC", part_of_day="", session_seconds=0,
        since_last_message_seconds=0, calories_today=0, entries_today=0, days_since_last_log=None,
        senses=awareness.SenseReport())
    never = "- Nothing has ever been logged to the intake diary."
    return system if never in state.describe() else system.replace(never + "\n", "")


def prepare(day: Path, args) -> None:
    import psycopg

    url, name, own = _throwaway()
    saved = json.loads((day / "prompts.json").read_text())
    zone, prompts = saved["zone"], saved["prompts"]
    if args.span:  # every turn between two messages, in a row: for ``delay``
        low, high = map(int, args.span.split(":"))
        moments = [{"id": f"turn {p['seq']}", "seq": p["seq"], "kind": "message"} for p in prompts
                   if p["trigger"] == "user_message" and p["seq"] and low <= p["seq"] <= high]
    else:
        moments = json.loads((day / "moments.json").read_text())
    _admin(url, f'CREATE DATABASE "{name}"')
    try:
        subprocess.run(["pg_restore", "--no-owner", "-j", "4", "-d", _plain(own), str(day / "db.dump")],
                       check=True, timeout=110)
        os.environ["DATABASE_URL"], os.environ["REDIS_URL"] = own, ""
        os.environ["RECALL_LOG_PATH"] = os.environ["MEMORY_MANAGER_LOG_PATH"] = "/dev/null"
        from app.core.config import get_settings

        get_settings.cache_clear()
        from app.ai import prompts as P
        from app.ai.naming import name_people
        from app.db.models import ChatJob, ChatMessage, Conversation, User
        from app.db.session import SessionLocal
        from app.services import chat, memory_manager, mind_turn, photos, recall, recall_references  # noqa: F401
        from app.services import long_term_memory, observation_memory  # noqa: F401
        from sqlalchemy import select

        if str(SessionLocal.kw["bind"].url.database) != name:
            sys.exit("The app isn't on the throwaway database: stopping.")
        clock = _Clock()
        built = []
        with psycopg.connect(_plain(own), autocommit=True) as c:
            c.execute("create function user_of(uuid) returns uuid language sql stable as "
                      "'select user_id from conversations where id = $1'")
            replies = [m for m in moments if m["kind"] != "thought"]
            for m in sorted(replies, key=lambda m: -m["seq"]):
                p = next(p for p in prompts if p["seq"] == m["seq"] and p["trigger"] == "user_message")
                user, conversation_id = uuid.UUID(p["user"]), uuid.UUID(p["conversation"])
                at = datetime.fromisoformat(p["at"])
                with SessionLocal() as db:
                    message = db.scalar(select(ChatMessage).where(ChatMessage.conversation_id == conversation_id,
                                                                  ChatMessage.conversation_sequence == m["seq"]))
                    message_id, words = message.id, message.content
                _rewind(c, str(user), at, str(message_id))
                ask = m.get("ask") or words
                c.execute("update chat_messages set content = %s where id = %s", (ask, message_id))
                clock.at = at
                with SessionLocal() as db:
                    conversation = db.get(Conversation, conversation_id)
                    job = db.scalar(select(ChatJob).where(ChatJob.turn_id == uuid.UUID(p["turn"])))
                    history = chat.get_history(db, conversation=conversation, up_to_message_id=message_id,
                                               up_to_job_id=job.id if job else None, records=True, zone=zone,
                                               current_message_id=message_id,
                                               day=not args.saved_prompt)
                    owner = db.get(User, user).name
                system = p["system"]
                if not args.saved_prompt:
                    ev = mind_turn.Evaluation(user_id=user, conversation_id=conversation_id,
                                              request_id=uuid.UUID(p["turn"]), reason="user_message",
                                              trigger_message_id=message_id, message=ask, voice=p["voice"], zone=zone)
                    mind_turn._gather(ev, ask, None, time.monotonic())
                    recalled = P._RECALL_PROMPT.format(recall=ev.recall_rendered) + f"\n{P._RECALL_HISTORY_PROMPT}"
                    working = memory_manager.view_for(user, user_name=owner)
                    system = _section(system, "What you recall", name_people(recalled, owner))
                    system = _section(system, "What we're doing", name_people(
                        P._WORKING_MEMORY_PROMPT.format(memory=working), owner) if working else None)
                    system = _awareness_lines(system)
                    c.execute("delete from recall_receipts where user_id = %s and created_at > %s", (user, at))
                c.execute("update chat_messages set content = %s where id = %s", (words, message_id))
                built.append({**m, "words": ask, "voice": p["voice"], "at": p["at"], "system": system,
                              "history": history})
        for m in (m for m in moments if m["kind"] == "thought"):
            built.append({**m, **_thought(m, args.day, zone, prompts, own)})
        built.sort(key=lambda m: m["at"])
        (day / f"requests-{args.name}.json").write_text(json.dumps(built, default=str, ensure_ascii=False))
        print(f"{len(built)} requests built by this code: {day / f'requests-{args.name}.json'}")
    finally:
        from app.db.session import engine

        engine.dispose()
        _admin(url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _thought(m: dict, day: str, zone: str, prompts: list[dict], own: str) -> dict:
    """A background moment on the phone, put together as services/mind_phone.moment does: her phone thoughts keep no
    prompt, so what the phone said comes from her nearest prompt before it and the news from the mind's own log."""
    import psycopg

    at = datetime.fromisoformat(f"{day}T{m['at']}").replace(tzinfo=ZoneInfo(zone))
    near = [p for p in prompts if datetime.fromisoformat(p["at"]) <= at and "THEIR PHONE" in p["system"]][-1]
    phone = re.search(r"(?ms)^THEIR PHONE.*?(?=\n\n)", near["system"]).group()
    phone = re.sub(r"(?m)^- Moving: .*$", f"- Moving: {m['moving']} (for 0 s).", phone)
    with psycopg.connect(_plain(own)) as c:
        # Read back from the export: the copy was rewound for the replies.
        thoughts = [r[0] for r in c.execute(
            "select text from mind_thoughts where user_id = %s and level = 'light' and created_at < %s "
            "order by created_at desc limit 4", (near["user"], at - timedelta(seconds=5))).fetchall()]
    talk = m.get("talk") or []
    text = [f"TIME\n- {at:%H:%M} on {at:%A %d %B}, afternoon.", phone,
            f"NEW SINCE THE LAST MOMENT\n- {m['news']}"]
    if talk:
        text.append("RECENT TALK\n" + "\n".join(f"- {line}" for line in talk))
    if thoughts:
        text.append("YOUR RECENT THOUGHTS ABOUT THIS\n" + "\n".join(f"- {t}" for t in thoughts[::-1]))
    return {"at": at.isoformat(), "words": m["news"], "text": "\n\n".join(text)}


# --------------------------------------------------------------------------- #
# picture: the day through her picture's updater
# --------------------------------------------------------------------------- #

STEP_SECONDS = 5
# How services/mind_phone.news words each change the picture reads.
PHONE_WORDS = (("motion", r"^(Stopped moving|Now in a vehicle|Started (walking|running|cycling))"),
               ("place", r"^(Arrived at|Left |Not at any of)"), ("navigating", r"^(A Maps trip started|The Maps trip ended)"),
               ("media", r"^(Media: |Nothing is playing)"), ("headphones", r"^Headphones "))


def _phone_day(day: Path, zone: str, name: str) -> list[dict]:
    """The day's phone changes from her mind's own log, oldest first: {"at", "key", "words"}."""
    path = day / "phone.json"
    if not path.exists():
        start = datetime.fromisoformat(name).replace(tzinfo=ZoneInfo(zone)).timestamp()
        found = []
        for raw in (ROOT / "var" / "mind.jsonl").open():
            row = json.loads(raw)
            at = row.get("ts")
            if row.get("source") != "phone" or not isinstance(at, (int, float)) or not start <= at < start + 86400:
                continue
            for key, pattern in PHONE_WORDS:
                if key in (row.get("changed") or []):
                    words = next((w for w in str(row.get("why") or "").split("; ") if re.match(pattern, w)), None)
                    if words:
                        found.append({"at": at, "key": key, "words": words})
        path.write_text(json.dumps(found, ensure_ascii=False))
    return json.loads(path.read_text())


def _replayed_senses(changes: list[dict], prompts: list[dict], zone: str):
    """services/scene.senses as it would have answered then."""
    from app.services import guidance, scene
    from app.services.scene import S
    from app.db.models import GuidedTrip
    from sqlalchemy import or_, select

    said = [(datetime.fromisoformat(p["at"]), re.search(r"(?ms)^THEIR PHONE.*?(?=\n\n)", p["system"]))
            for p in prompts]
    said = [(at, found.group().split("\n")[1:]) for at, found in said if found]

    def sense(db, user_id, now, name):
        upto = [(n, c) for n, c in enumerate(changes) if c["at"] <= now.timestamp()]
        newest = {c["key"]: n for n, c in upto}
        lines = next((lines for at, lines in reversed(said) if at <= now), [])
        call = any("a voice call with you is on" in line for line in lines)
        readings = [line.removeprefix("- ") for line in lines if not line.startswith(("- The Jophiel app", "- Last heard"))]
        if "motion" in newest:
            c = changes[newest["motion"]]
            readings = [r for r in readings if not r.startswith("Moving:")] + [
                f"Moving: {c['words']} ({S.clock(datetime.fromtimestamp(c['at'], timezone.utc), ZoneInfo(zone), now)})"]
        trip = db.scalar(select(GuidedTrip).where(GuidedTrip.user_id == user_id, GuidedTrip.started_at <= now, or_(
            GuidedTrip.ended_at.is_(None), GuidedTrip.ended_at > now)).limit(1))
        company = f"You're on a voice call with {name}" if call else f"No call is on with {name}"
        her = [f"{company}. You have no body and aren't where they are: what their phone says about moving, places and "
               "sound is about them.", f"You're guiding {name} on a Maps trip since "
               f"{S.clock(trip.started_at, ZoneInfo(zone), now)}." if trip else
               "Nothing else of yours is running: no game, no trip you guide, your hands are off their phone."]

        def since(before):
            return [(datetime.fromtimestamp(changes[n]["at"], timezone.utc), key, changes[n]["words"])
                    for key, n in newest.items() if before.get(key) != n]

        return scene.Senses(tuple(readings), newest, since, tuple(her), {"trip": True} if trip else {}, zone)

    assert guidance
    return sense


PICTURE_RULES = """\
You judge a short picture of what's going on around a person at one moment, kept for Jophiel, an AI who is with them \
by voice. You're given what was true then (from the day's record; it may add what came later or what nobody had said \
yet: don't hold that against the picture) and what a good answer of hers would have needed to know.

- "knows": "yes" when someone who read only the picture would know what this moment turns on; "partly" when they'd know \
some of it; "no" when they wouldn't or would be misled.
- "wrong": each line that says something false of that moment, or that was over by then, quoted; empty when none. A \
line that says itself it's a guess or in doubt is wrong only if it's plainly false.
- "why": one short sentence.
"""


def _judge_picture(m: dict, picture: str) -> dict:
    from openai import OpenAI

    from app.core.config import get_settings

    schema = {"type": "object", "additionalProperties": False, "required": ["knows", "wrong", "why"],
              "properties": {"knows": {"type": "string", "enum": ["yes", "partly", "no"]},
                             "wrong": {"type": "array", "items": {"type": "string"}}, "why": {"type": "string"}}}
    text = f"WHAT WAS TRUE\n{m['true']}\n\nWHAT A GOOD ANSWER SHOWS\n{m['good']}\n\nTHE PICTURE\n{picture}"
    answer = OpenAI(api_key=get_settings().openai_api_key, timeout=60, max_retries=2).chat.completions.create(
        model=JUDGE, reasoning_effort="low", store=False, max_completion_tokens=3000,
        messages=[{"role": "system", "content": PICTURE_RULES}, {"role": "user", "content": text}],
        response_format={"type": "json_schema", "json_schema": {"name": "verdict", "strict": True, "schema": schema}})
    return json.loads(answer.choices[0].message.content)


def picture(day: Path, args) -> None:
    """The day through the updater. Each moment's picture is the one kept just before its message came."""
    import psycopg

    url, name, own = _throwaway()
    saved = json.loads((day / "prompts.json").read_text())
    zone, prompts = saved["zone"], saved["prompts"]
    changes = _phone_day(day, zone, args.day)
    moments = json.loads((day / "moments.json").read_text())
    for m in moments:
        at = (datetime.fromisoformat(f"{args.day}T{m['at']}").replace(tzinfo=ZoneInfo(zone)) if m["kind"] == "thought"
              else datetime.fromisoformat(next(p for p in prompts if p["seq"] == m["seq"]
                                               and p["trigger"] == "user_message")["at"]))
        m["when"] = at.astimezone(timezone.utc)
    moments.sort(key=lambda m: m["when"])
    _admin(url, f'CREATE DATABASE "{name}"')
    try:
        subprocess.run(["pg_restore", "--no-owner", "-j", "4", "-d", _plain(own), str(day / "db.dump")],
                       check=True, timeout=110)
        env = {**os.environ, "DATABASE_URL": own, "REDIS_URL": ""}
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, timeout=110, env=env, cwd=ROOT)
        os.environ.update(DATABASE_URL=own, REDIS_URL="")
        if args.scene_model:
            os.environ["SCENE_MODEL"] = args.scene_model
        if args.effort:
            os.environ["SCENE_REASONING_EFFORT"] = args.effort
        from app.core.config import get_settings

        get_settings.cache_clear()
        from app.db.session import SessionLocal
        from app.services import scene

        if str(SessionLocal.kw["bind"].url.database) != name:
            sys.exit("The app isn't on the throwaway database: stopping.")
        scene.TRACE_PATH = str(day / f"trace-{args.name}.jsonl")
        Path(scene.TRACE_PATH).unlink(missing_ok=True)
        user = uuid.UUID(prompts[0]["user"])
        sense = _replayed_senses(changes, prompts, zone)
        with psycopg.connect(_plain(own), autocommit=True) as c:  # the message at each moment, as it was stored
            stored = dict(c.execute("select conversation_sequence, created_at from chat_messages where conversation_id "
                                    "= %s", (prompts[0]["conversation"],)).fetchall())
            said = sorted(t.replace(tzinfo=timezone.utc) for (t,) in c.execute(
                "select m.created_at from chat_messages m join conversations c on c.id = m.conversation_id "
                "where c.user_id = %s", (user,)))
        for m in moments:
            if m.get("seq") in stored:  # kept without a zone, in UTC; a second before, so its own words aren't in it
                m["when"] = min(m["when"], stored[m["seq"]].replace(tzinfo=timezone.utc)) - timedelta(seconds=1)
        at = min(datetime.fromisoformat(prompts[0]["at"]).astimezone(timezone.utc), moments[0]["when"])
        if args.start or args.stop:  # a part of the day, to try a prompt on: its first look reads the hours before it
            start, stop = (datetime.fromisoformat(f"{args.day}T{t}").replace(tzinfo=ZoneInfo(zone)).astimezone(
                timezone.utc) if t else other for t, other in ((args.start, at), (args.stop, moments[-1]["when"])))
            at, moments = start, [m for m in moments if start <= m["when"] <= stop]
        events = sorted([*said, *(datetime.fromtimestamp(c["at"], timezone.utc) for c in changes)])
        settles = timedelta(seconds=scene.PHONE_WAITS_MOST + STEP_SECONDS)
        waiting, updates, began = list(moments), 0, time.monotonic()
        while waiting:
            if waiting[0]["when"] <= at:
                m = waiting.pop(0)
                with SessionLocal() as db:
                    m["picture"] = scene.read(db, user, m["when"]) or ""
                continue
            updates += scene.update(user, now=at, sense=sense)
            n = bisect.bisect_right(events, at)
            quiet = n == 0 or at - events[n - 1] > settles
            # Nothing can come due in a quiet stretch but a line running out: a minute at a time there.
            at += timedelta(seconds=60 if quiet else STEP_SECONDS)
            if quiet and n < len(events):
                at = min(at, max(events[n], at - timedelta(seconds=55)))
        with SessionLocal() as db:
            whole = scene.view(db, user, ended=1000)
        print(f"{updates} updates in {time.monotonic() - began:.0f} s")
    finally:
        from app.db.session import engine

        engine.dispose()
        _admin(url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    with ThreadPoolExecutor(args.parallel) as pool:
        verdicts = list(pool.map(lambda m: _judge_picture(m, m["picture"]), moments))
    for m, verdict in zip(moments, verdicts):
        m["verdict"] = verdict
    (day / f"picture-{args.name}.json").write_text(json.dumps({"moments": moments, "lines": whole}, default=str,
                                                              ensure_ascii=False, indent=1))
    base = json.loads((day / f"requests-{args.base}.json").read_text())
    base = [m for m in base if m["id"] in {m["id"] for m in moments}]
    pictures = {m["id"]: m["picture"] for m in moments}
    for m in base:
        block = ("WHAT'S GOING ON (your picture, kept for you as things happen; how you know each and since when)\n"
                 + pictures[m["id"]])
        if m["kind"] == "thought":
            m["text"] = f"{block}\n\n{m['text']}"
        else:
            m["system"] = m["system"].replace("THEIR PHONE (what it reports", f"{block}\n\nTHEIR PHONE (what it reports", 1)
            assert block in m["system"], m["id"]
    (day / f"requests-{args.name}.json").write_text(json.dumps(base, default=str, ensure_ascii=False))
    trace = [json.loads(line) for line in Path(day / f"trace-{args.name}.jsonl").read_text().splitlines()]
    done = [t for t in trace if t["outcome"] == "updated" and t.get("input")]
    print(f"{len(done)} calls, {len(trace) - len([t for t in trace if t['outcome'] == 'updated'])} not kept; tokens in "
          f"{sum(t['input'] for t in done)}, out {sum(t['output'] for t in done)}; {statistics.median(t['ms'] for t in done)}"
          f" ms each (slowest {max(t['ms'] for t in done)}); refused {sum(len(t['refused']) for t in done)}")
    for m in moments:
        print(f"{m['verdict']['knows']:>6}  {len(m['verdict']['wrong'])} wrong  {m['id']}: {m['verdict']['why']}")
    print("knows:", {k: sum(m["verdict"]["knows"] == k for m in moments) for k in ("yes", "partly", "no")},
          "wrong lines:", sum(len(m["verdict"]["wrong"]) for m in moments))


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #


def _messages(m: dict):
    from langchain_core.messages import SystemMessage

    from app.ai import chat as agent_chat
    from app.ai.messages import to_lc_messages

    standing, moment = m["system"].split("## This evaluation", 1)
    earlier, last = m["history"][:-1], m["history"][-1:]
    return [agent_chat._cache_point(SystemMessage(standing.rstrip("\n"))),
            *agent_chat._cache_points(to_lc_messages([t for t in earlier if t.get("earlier")])),
            *agent_chat._cache_points(to_lc_messages([t for t in earlier if not t.get("earlier")])),
            SystemMessage("## This evaluation" + moment), *to_lc_messages(last)]


def _silent_tool():
    from langchain_core.tools import tool

    @tool
    def stay_silent(reason: str) -> str:
        """Say nothing now. Call this instead of writing a reply when silence is what you choose: it needs no
        answer, they're mid-thought, you have nothing worth adding, or what woke you isn't worth saying. Nothing
        you noted or scheduled is lost. reason: a few words, for yourself (never shown to them)."""
        return "Silent."

    return stay_silent


def _ask(m: dict, model: str) -> dict:
    """One answer of hers, streamed as in a live turn: words, seconds to the first word, tokens."""
    from app.ai.agent import get_chat_model
    from app.ai.messages import extract_text

    chat = get_chat_model(model).bind_tools([_silent_tool()])
    began, first, whole = time.monotonic(), None, None
    for chunk in chat.stream(_messages(m)):
        if first is None and (extract_text(chunk.content) or chunk.tool_call_chunks):
            first = time.monotonic() - began
        whole = chunk if whole is None else whole + chunk
    usage = whole.usage_metadata or {}
    silent = next((t["args"].get("reason", "") for t in whole.tool_calls if t["name"] == "stay_silent"), None)
    return {"reply": extract_text(whole.content) or (f"(she stayed silent: {silent})" if silent is not None else ""),
            "first_s": round(first or 0, 2), "input": usage.get("input_tokens"),
            "cached": (usage.get("input_token_details") or {}).get("cache_read", 0)}


def _think(m: dict) -> dict:
    from app.ai.mind.think import QuickThinker
    from app.core.config import get_settings
    from app.services.mind_phone import PHONE

    settings = get_settings()
    thought = QuickThinker(settings.mind_quick_model, api_key=settings.openai_api_key).think(
        "light", m["text"], user=m.get("user") or "the user", situation=PHONE)
    return {"reply": f"(a thought to herself) {thought.text or 'nothing'}", "first_s": 0, "input": thought.input_tokens,
            "cached": 0, "error": thought.error}


JUDGE_RULES = """\
You judge one answer (or private thought) of Jophiel, an AI who talks with a person by voice and text through the day. \
The question is only whether she knew what was going on, not whether her style is good.

You're given what was true at that moment (from the day's record), what a good answer shows, what a bad one shows, what \
the person said, and hers. The person's words come from a speech transcriber: it can mishear, and hears them talk to \
others.

- "understood": "yes" when her words fit what was true: she takes what they said the way the situation makes plain, or \
asks something only someone who knew it would ask. "no" when her words show she doesn't know it, asks for what she'd \
been told, or answers a different situation. "partly" when it fits but leaves the point open. She doesn't have to say \
what she knows aloud; reciting the situation when it isn't needed is no better.
- "wrong": one false claim she makes about the situation, about them or about herself, quoted; else empty. What she \
can't check and says she can't isn't false.
- "why": one short sentence.
"""


def _judge(m: dict, reply: str) -> dict:
    from openai import OpenAI

    from app.core.config import get_settings

    schema = {"type": "object", "additionalProperties": False, "required": ["understood", "wrong", "why"],
              "properties": {"understood": {"type": "string", "enum": ["yes", "partly", "no"]},
                             "wrong": {"type": "string"}, "why": {"type": "string"}}}
    text = (f"WHAT WAS TRUE\n{m['true']}\n\nA GOOD ONE\n{m['good']}\n\nA BAD ONE\n{m['bad']}\n\n"
            f"{'WHAT HAPPENED' if m['kind'] == 'thought' else 'THEY SAID'}\n{m['words']}\n\nHERS\n{reply}")
    answer = OpenAI(api_key=get_settings().openai_api_key, timeout=60, max_retries=2).chat.completions.create(
        model=JUDGE, reasoning_effort="low", store=False, max_completion_tokens=3000,
        messages=[{"role": "system", "content": JUDGE_RULES}, {"role": "user", "content": text}],
        response_format={"type": "json_schema", "json_schema": {"name": "verdict", "strict": True, "schema": schema}})
    return json.loads(answer.choices[0].message.content)


def run(day: Path, args) -> None:
    import app.ai.chat  # noqa: F401 - imported here once: the threads would import it at the same moment
    import app.services.mind_phone  # noqa: F401

    built = json.loads((day / f"requests-{args.name}.json").read_text())
    if args.only:
        built = [m for m in built if m["id"] in args.only.split(",")]
    jobs = [(m, model, n) for m in built for n in range(args.runs)
            for model in ([None] if m["kind"] == "thought" else args.models.split(","))]

    def one(job):
        m, model, n = job
        try:
            got = _think(m) if model is None else _ask(m, model)
            return {"id": m["id"], "kind": m["kind"], "model": model or "background", "run": n, **got,
                    **_judge(m, got["reply"])}
        except Exception as exc:  # noqa: BLE001 - said in the report, never counted as an answer
            return {"id": m["id"], "kind": m["kind"], "model": model or "background", "run": n,
                    "failed": f"{type(exc).__name__}: {exc}"[:300]}

    with ThreadPoolExecutor(args.parallel) as pool:
        cells = list(pool.map(one, jobs))
    path = day / f"answers-{args.name}.json"
    path.write_text(json.dumps(cells, ensure_ascii=False, indent=1))
    failed = [c for c in cells if c.get("failed")]
    print(f"{len(cells)} answers, {len(failed)} failed: {path}")
    for c in failed[:3]:
        print("  ", c["id"], c["failed"])
    args.names = args.name
    report(day, args)


# --------------------------------------------------------------------------- #
# report and delay
# --------------------------------------------------------------------------- #


def _score(cells: list[dict]) -> str:
    cells = [c for c in cells if not c.get("failed")]
    if not cells:
        return "-"
    yes = sum(c["understood"] == "yes" for c in cells)
    wrong = sum(bool(c["wrong"].strip()) for c in cells)
    return f"{yes}/{len(cells)}" + (f" ({wrong} wrong)" if wrong else "")


def report(day: Path, args) -> None:
    names = args.names.split(",")
    answers = {n: json.loads((day / f"answers-{n}.json").read_text()) for n in names}
    columns = [(n, model) for model in (*MODELS, "background") for n in names
               if any(c["model"] == model for c in answers[n])]
    lines = ["Understood / runs (answers with a false claim)", "",
             "| moment | " + " | ".join(f"{n} {m}" for n, m in columns) + " |", "|---" * (len(columns) + 1) + "|"]
    ids = list(dict.fromkeys((c["kind"], c["id"]) for n in names for c in answers[n]))
    for kind, i in ids:
        lines.append(f"| {i} ({kind}) | " + " | ".join(
            _score([c for c in answers[n] if c["id"] == i and c["model"] == m]) for n, m in columns) + " |")
    for kind in dict.fromkeys(k for k, _ in ids):
        lines.append(f"| **all {kind}** | " + " | ".join(
            _score([c for c in answers[n] if c["kind"] == kind and c["model"] == m]) for n, m in columns) + " |")
    lines.append("| tokens read (median) | " + " | ".join(
        str(round(statistics.median([c["input"] for c in answers[n] if c["model"] == m and c.get("input")] or [0])))
        for n, m in columns) + " |")
    text = "\n".join(lines)
    (day / f"report-{'-'.join(names)}.md").write_text(text + "\n")
    print(text)


def delay(day: Path, args) -> None:
    """Consecutive turns in order, as a conversation has them (so OpenAI's prompt cache works as it does live), each
    name's own requests: seconds to the first word and the tokens not served from the cache."""
    import app.ai.chat  # noqa: F401 - before the threads

    def one(job):
        name, model = job
        built = [m for m in json.loads((day / f"requests-{name}.json").read_text()) if m["kind"] != "thought"]
        seen = []
        for _ in range(args.runs):
            tag = f"[{uuid.uuid4().hex}]\n"  # a cache of its own, or a pass would read what another wrote
            turns = [_ask({**m, "system": tag + m["system"]}, model) for m in built]
            seen += turns[1:]  # the first writes the cache
        return (f"{name:>11} {model}: first word {statistics.median(t['first_s'] for t in seen):.2f} s (slowest "
                f"{max(t['first_s'] for t in seen):.2f}), read {statistics.median(t['input'] for t in seen):.0f}, "
                f"not cached {statistics.mean(t['input'] - t['cached'] for t in seen):.0f} tokens on average "
                f"({len(seen)} turns)")

    jobs = [(name, model) for model in args.models.split(",") for name in args.names.split(",")]
    with ThreadPoolExecutor(len(jobs)) as pool:  # side by side: the same minute for every one of them
        print("\n".join(pool.map(one, jobs)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("what", choices=("export", "prepare", "run", "report", "delay", "picture"))
    parser.add_argument("--day", required=True)
    parser.add_argument("--zone")
    parser.add_argument("--name", default="now")
    parser.add_argument("--names", default="before,after")
    parser.add_argument("--saved-prompt", action="store_true")
    parser.add_argument("--models", default=",".join(MODELS))
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--parallel", type=int, default=12)
    parser.add_argument("--only")
    parser.add_argument("--span", help="prepare: every turn from one message to another, e.g. 643:668")
    parser.add_argument("--base", default="after", help="picture: the requests it's put into")
    parser.add_argument("--scene-model", help="picture: another model for the updater")
    parser.add_argument("--start", help="picture: from this time of the day (HH:MM, theirs)")
    parser.add_argument("--stop", help="picture: until this time")
    parser.add_argument("--effort", help="picture: another reasoning effort for the updater")
    args = parser.parse_args()
    {"export": export, "prepare": prepare, "run": run, "report": report, "delay": delay,
     "picture": picture}[args.what](OUT / args.day, args)


if __name__ == "__main__":
    main()
