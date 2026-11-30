"""Her strategy, the service side (2026-11-28; the contract is app/ai/strategy.py).

- **Her plan** (``make_plan``, from ``plan_ahead``): one model call with no tools at ``planner_reasoning_effort``
  (medium), the newest picture of the screen and the place's strategy notes. A time budget is a hard timeout
  (``app/ai/strategy.PLAN_MARGIN_SECONDS`` of it left for her hands); without one, ``planner_max_seconds``. The plan
  is kept for the sitting in Redis (``plan:<user>:<surface>``, gone an hour after it last changed and with her
  screens' wipe), and on the practice trail so the stretch's reviews read it with its marks. Every plan, made or
  not, is traced to ``var/plans.jsonl`` (how long it took, against what budget; never the picture).
- **Her strategy review** (``queue`` from the place review, ``run_once`` on the ``strategy`` worker thread): the same
  stretch, its pictures (the planner's too) and the place reviewer's verdict on her hands wait in Redis
  (``strategy:job:<id>``, ``STRATEGY_JOB_SECONDS``; pictures are never stored in the database); one vision model call
  judges the strategy by play, ``app/ai/strategy.check`` keeps what the stretch can carry, the notes change in one
  transaction, and the review is kept (``strategy_reviews``) and traced to ``var/strategy_reviews.jsonl``. The same
  call keeps her notes on things in the place (kind ``thing``, ``app/ai/strategy.check_things``), which her planner
  reads beside the strategies.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone

import redis
from sqlalchemy import select

from app.ai import practice as P
from app.ai import strategy as S
from app.core.config import get_settings
from app.db.models import ChatMessage, PracticeNote, StrategyReview
from app.db.session import SessionLocal
from app.services import practice

log = logging.getLogger(__name__)

PLAN_SECONDS = 60 * 60  # a plan is forgotten this long after it last changed
STRATEGY_JOB_SECONDS = 60 * 60
PICTURES_REVIEWED = 12
PAST_READ = 60
PLAN_TRACE = "var/plans.jsonl"
REVIEW_TRACE = "var/strategy_reviews.jsonl"
_DUE = "strategy:due"


def _client() -> redis.Redis | None:
    return practice._client()


def _plan_key(user_id: uuid.UUID | str, surface: str) -> str:
    return f"plan:{user_id}:{surface}"


def _job_key(job: str) -> str:
    return f"strategy:job:{job}"


def _trace(path: str, record: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        log.warning("strategy: the trace %s couldn't be written", path)


def recent_times(user_id: uuid.UUID | str, *, count: int = 6, path: str = PLAN_TRACE) -> str | None:
    """How long her planner took lately, from its own trace (a fact for plan_ahead's description): planned in how
    long, or no plan within the time she gave. None: nothing traced yet."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()[-400:]
    except OSError:
        return None
    seen = []
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("user_id") != str(user_id) or record.get("took") is None:
            continue
        took = float(record["took"])
        seen.append(f"{took:.0f} s" if record.get("outcome") == "planned" else f"no plan within {took:.0f} s")
        if len(seen) >= count:
            break
    return ", ".join(reversed(seen)) or None


# --------------------------------------------------------------------------- #
# Her plan
# --------------------------------------------------------------------------- #


def current(user_id: uuid.UUID | str, *, surface: str = "phone",
            client: redis.Redis | None = None) -> S.LivePlan | None:
    """Her plan for the sitting, or None (none, left, or unreadable)."""
    client = client or _client()
    if client is None:
        return None
    try:
        raw = client.get(_plan_key(user_id, surface))
    except redis.RedisError:
        return None
    if not raw:
        return None
    try:
        plan = S.LivePlan.from_dict(json.loads(raw))
    except (ValueError, TypeError):
        return None
    return None if plan.ended else plan


def _put(user_id: uuid.UUID | str, plan: S.LivePlan, *, surface: str, client: redis.Redis | None) -> int:
    """Keep the plan for the sitting and on the trail. Returns her steps so far in the stretch."""
    client = client or _client()
    if client is None:
        return 0
    try:
        if plan.ended:
            client.delete(_plan_key(user_id, surface))
        else:
            client.set(_plan_key(user_id, surface), json.dumps(plan.to_dict(), ensure_ascii=False), ex=PLAN_SECONDS)
    except redis.RedisError:
        log.warning("strategy: her plan couldn't be kept")
    return practice.keep_plan(user_id, plan.to_dict(), surface=surface, client=client)


def wipe(user_id: uuid.UUID | str, *, client: redis.Redis | None = None) -> None:
    """Forget her plans (Phone control switched off: her screens go, and what she planned from them)."""
    client = client or _client()
    if client is None:
        return
    try:
        client.delete(*[_plan_key(user_id, s) for s in practice.SURFACES])
    except redis.RedisError:
        log.warning("strategy: her plans couldn't be wiped")


def asked_text(message_id: uuid.UUID | None) -> str | None:
    """The user's words a turn answers (what the planner puts first)."""
    if message_id is None:
        return None
    try:
        with SessionLocal() as db:
            row = db.get(ChatMessage, message_id)
            return (row.content or None) if row is not None and row.role == "user" else None
    except Exception:  # noqa: BLE001 - the planner goes without it
        log.exception("strategy: reading the user's message")
        return None


async def _plan_call(data: S.PlanInput, picture_b64: str) -> S.Plan:
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.ai.agent import PRIVATE_RUN, get_chat_model
    settings = get_settings()
    model = get_chat_model(settings.planner_model, settings.planner_reasoning_effort, settings.planner_max_tokens)
    content = [{"type": "text", "text": S.render_plan_input(data)},
               {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + picture_b64, "detail": "high"}}]
    return await model.with_structured_output(S.Plan).ainvoke(
        [SystemMessage(S.planner_prompt(data.place, data.budget)), HumanMessage(content=content)],
        config=dict(PRIVATE_RUN))


async def make_plan(user_id: uuid.UUID, *, place: str, goal: str, budget: float | None, picture_b64: str,
                    size: tuple[int, int] | None, screen_text: str | None, asked: uuid.UUID | None,
                    surface: str = "phone", call=None, client: redis.Redis | None = None,
                    ) -> tuple[S.LivePlan | None, str]:
    """Plan before her hands act. Returns (the plan, or None; what happened, for her)."""
    started = time.time()
    settings = get_settings()
    limit = (max(S.MIN_BUDGET_SECONDS, budget - S.PLAN_MARGIN_SECONDS) if budget
             else float(settings.planner_max_seconds))
    notes, things, asked_words = await asyncio.gather(
        asyncio.to_thread(practice.strategies_for, user_id, place, surface=surface),
        asyncio.to_thread(practice.things_for, user_id, place, surface=surface),
        asyncio.to_thread(asked_text, asked))
    where = f"{size[0]}x{size[1]}, the newest screen of {place}" if size else f"the newest screen of {place}"
    data = S.PlanInput(place=place, goal=goal, asked=asked_words, strategies=notes, screen=screen_text,
                       picture=where, budget=budget, things=things)
    trace = {"at": datetime.now(timezone.utc).isoformat(), "user_id": str(user_id), "place": place,
             "budget": budget, "limit": round(limit, 1), "strategies": len(notes), "things": len(things)}
    try:
        raw = await asyncio.wait_for((call or _plan_call)(data, picture_b64), timeout=limit)
    except asyncio.TimeoutError:
        took = time.time() - started
        _trace(PLAN_TRACE, {**trace, "outcome": "timed out", "took": round(took, 1)})
        return None, (f"No plan: the planner took longer than {limit:.0f} s"
                      + (f" (you gave it {budget:.0f} s)" if budget else "") + ". Nothing changed on the phone.")
    except Exception as exc:  # noqa: BLE001 - she goes on without a plan
        took = time.time() - started
        log.exception("strategy: planning failed")
        _trace(PLAN_TRACE, {**trace, "outcome": f"failed: {type(exc).__name__}", "took": round(took, 1)})
        return None, f"No plan: the planner failed after {took:.0f} s. Nothing changed on the phone."
    plan = S.check_plan(raw, notes, things)
    took = time.time() - started
    if plan.nothing_yet:
        _trace(PLAN_TRACE, {**trace, "outcome": "nothing yet", "took": round(took, 1)})
        return None, (f"No plan: the planner sees nothing to plan on yet ({plan.nothing_yet}), after {took:.0f} s. "
                      "Nothing changed on the phone.")
    if not plan.steps:
        _trace(PLAN_TRACE, {**trace, "outcome": "no steps", "took": round(took, 1)})
        return None, f"No plan: the planner gave no steps after {took:.0f} s."
    pic = await asyncio.to_thread(practice.picture, user_id, picture_b64, surface=surface,
                                  caption=f"the screen your planner looked at for the plan '{goal[:80]}'")
    live = S.LivePlan(id=uuid.uuid4().hex[:8], place=place, goal=" ".join(goal.split())[:600], at=time.time(),
                      sees=plan.sees, steps=[s.model_dump() for s in plan.steps], if_then=plan.if_then,
                      look_for=plan.look_for, strategies=plan.strategies, budget=budget, took=round(took, 1),
                      picture=pic, asked=(asked_words or None) and asked_words[:600])
    await asyncio.to_thread(_put, user_id, live, surface=surface, client=client)
    _trace(PLAN_TRACE, {**trace, "outcome": "planned", "took": round(took, 1), "plan": live.id,
                        "steps": len(live.steps), "used": live.strategies})
    return live, S.plan_text(live, {n.id: n.text for n in [*notes, *things]})


def mark(user_id: uuid.UUID, step: int, status: str, why: str = "", *, surface: str = "phone",
         client: redis.Redis | None = None) -> tuple[S.LivePlan | None, str]:
    plan = current(user_id, surface=surface, client=client)
    if plan is None:
        return None, "Not done: you have no plan now (plan_ahead makes one)."
    if not 1 <= int(step) <= len(plan.steps):
        return plan, f"Not done: the plan has steps 1 to {len(plan.steps)}."
    if status not in ("done", "skipped"):
        return plan, "Not done: a step is marked done or skipped."
    plan.marks.append({"step": int(step), "status": status, "why": " ".join((why or "").split())[:200],
                       "at": time.time(), "after": practice.steps_so_far(user_id, surface=surface, client=client)})
    _put(user_id, plan, surface=surface, client=client)
    nxt = plan.next_step()
    return plan, (f"Marked step {step} {status}. " + (f"Next: step {nxt}: {plan.steps[nxt - 1].get('what')}"
                                                      if nxt else "Every step is marked."))


def end(user_id: uuid.UUID, why: str = "", *, surface: str = "phone", client: redis.Redis | None = None) -> str:
    plan = current(user_id, surface=surface, client=client)
    if plan is None:
        return "You have no plan now."
    plan.ended = {"why": " ".join((why or "").split())[:200], "at": time.time(),
                  "after": practice.steps_so_far(user_id, surface=surface, client=client)}
    _put(user_id, plan, surface=surface, client=client)
    return f"Left your plan in {plan.place}."


# --------------------------------------------------------------------------- #
# Her strategy review
# --------------------------------------------------------------------------- #


def _choose(images: list[str], captions: list[str], must: list[int]) -> tuple[list[int], dict[int, int]]:
    """Which of the place review's pictures the strategy review sees: the ones it must (the planner's, the last
    look), then spread over the rest. Returns (picked old indices in order, old -> new)."""
    rest = [i for i in range(len(images)) if i not in must]
    room = max(0, PICTURES_REVIEWED - len(must))
    picked = sorted(set(must) | set(practice._spread(rest, room)))
    return picked, {old: new for new, old in enumerate(picked)}


def queue(user_id: uuid.UUID, surface: str, *, taken: dict, steps: list[P.Step], places: list[str],
          plans: list[dict], hands: str, images: list[str], captions: list[str], index: dict[int, int],
          client: redis.Redis | None = None, now: float | None = None) -> str:
    """Hand a reviewed stretch to her strategy review (from the place review, after its verdict). Returns what
    happened, for the place review's trace. Never raises."""
    client = client or _client()
    if client is None:
        return "not queued: no Redis"
    try:
        images, captions = list(images), list(captions)
        pics = taken.get("pics") or {}
        must: list[int] = []
        plans = [dict(p) for p in plans]
        for plan in plans:  # the picture each planner looked at, drawn as it saw it (no marks)
            trail = plan.get("picture")
            if trail is None:
                continue
            if int(trail) in index:
                plan["picture"] = index[int(trail)]
            elif int(trail) in pics:
                images.append(practice._draw(pics[int(trail)]["jpeg"], []))
                captions.append(pics[int(trail)].get("caption") or "the screen your planner looked at")
                plan["picture"] = len(images) - 1
            else:
                plan["picture"] = None
            if plan["picture"] is not None:
                must.append(plan["picture"])
        # Her looks: what happened between her taps (a battle under way, its end), the part a strategy is judged by.
        for look in practice.chosen_looks(practice.looks_of(taken.get("meta") or {}), pics):
            if look in index:
                must.append(index[look])
        picked, remap = _choose(images, captions, sorted(set(must)))
        for plan in plans:
            plan["picture"] = remap.get(plan["picture"]) if plan.get("picture") is not None else None
        job = {"user_id": str(user_id), "surface": surface, "places": sorted(set(places) | {p["place"] for p in plans}),
               "convs": taken.get("convs") or [], "asked": taken.get("asked") or [],
               "steps": [{**s.__dict__, "picture": remap.get(s.picture) if s.picture is not None else None}
                         for s in steps],
               "plans": plans, "hands": hands, "images": [images[i] for i in picked],
               "captions": [captions[i] for i in picked]}
        token = uuid.uuid4().hex[:12]
        client.set(_job_key(token), json.dumps(job, ensure_ascii=False), ex=STRATEGY_JOB_SECONDS)
        client.zadd(_DUE, {token: time.time() if now is None else now})
        return f"queued {token} ({len(picked)} pictures, {len(plans)} plans)"
    except Exception as exc:  # noqa: BLE001 - the place review is unaffected
        log.exception("strategy: queueing a review failed")
        return f"not queued: {type(exc).__name__}"


def _past(db, user_id, surface: str, places: list[str]) -> list[S.Past]:
    wanted = {p.lower() for p in places}
    rows = db.scalars(select(StrategyReview).where(
        StrategyReview.user_id == user_id, StrategyReview.surface == surface).order_by(
        StrategyReview.created_at.desc()).limit(PAST_READ))
    out = []
    for r in rows:
        if wanted & {str(p).lower() for p in (r.places or [])}:
            out.append(S.Past(at=r.created_at.strftime("%Y-%m-%d %H:%M"), places=list(r.places or []),
                              summary=r.summary, plan_judgment=r.plan_judgment, user_notes=r.user_notes))
        if len(out) >= S.PAST_SHOWN:
            break
    return out


def _judge(text: str, images: list[str]) -> S.StrategyReview:
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.ai.agent import get_chat_model, invoke_private
    settings = get_settings()
    content: list[dict] = [{"type": "text", "text": text}]
    for i, image in enumerate(images):
        content.append({"type": "text", "text": f"Picture {i}:"})
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image,
                                                           "detail": "high"}})
    model = get_chat_model(settings.strategy_review_model, settings.strategy_review_reasoning_effort,
                           settings.strategy_review_max_tokens)
    return invoke_private(model.with_structured_output(S.StrategyReview),
                          [SystemMessage(S.reviewer_prompt()), HumanMessage(content=content)])


def review(job: dict, *, judge=_judge) -> dict:
    """Review one stretch of play and change her strategy notes. Returns the trace record."""
    user_id = uuid.UUID(job["user_id"])
    surface = job["surface"]
    places = list(job.get("places") or [])
    plans = [S.LivePlan.from_dict(p) for p in job.get("plans") or []]
    used = {s for p in plans for s in p.strategies}
    steps = [P.Step(**s) for s in job.get("steps") or []]
    trace: dict = {"at": datetime.now(timezone.utc).isoformat(), "user_id": str(user_id), "surface": surface,
                   "places": places, "plans": [p.id for p in plans], "steps": len(steps),
                   "pictures": len(job.get("images") or [])}
    with SessionLocal() as db:
        asked, replies = practice._talk(db, job.get("convs") or [], job.get("asked") or [])
        rows = practice._rows(db, user_id, surface, places, kind="strategy")
        thing_rows = practice._rows(db, user_id, surface, places, kind="thing")
        play = S.Play(surface=surface, places=places, asked=asked, replies=replies, steps=steps,
                      pictures=list(job.get("captions") or []), plans=plans, hands=job.get("hands") or "",
                      notes=[practice._view(r, had=str(r.id) in used) for r in rows],
                      past=_past(db, user_id, surface, places),
                      things=[practice._view(r, had=str(r.id) in used) for r in thing_rows])
        result = judge(S.render_play(play), list(job.get("images") or []))
        kept, dropped = S.check(result, play)
        kept_things, dropped_things = S.check_things(result, play)
        dropped += [f"thing {d}" for d in dropped_things]
        by_id = {str(r.id): r for r in [*rows, *thing_rows]}
        changed = []
        for kind, c in [*(("strategy", c) for c in kept), *(("thing", c) for c in kept_things)]:
            if c.action == "create":
                db.add(PracticeNote(user_id=user_id, surface=surface, place=c.place, tool=None, kind=kind,
                                    status=c.status, source="practice", text=c.text, evidence=c.evidence,
                                    basis=c.basis))
            elif c.action == "rewrite":
                row = by_id[c.note]
                practice._remember(row)  # the user's words stay in its history, marked as theirs
                row.text, row.status, row.evidence, row.basis = c.text, c.status, c.evidence, c.basis
                row.source = "practice"  # her words now: what play showed of theirs
                row.revision += 1
            else:
                db.delete(by_id.pop(c.note))
            changed.append({"kind": kind, "action": c.action, "note": c.note, "place": c.place, "status": c.status,
                            "text": c.text, "evidence": c.evidence, "basis": c.basis,
                            **({"theirs": True} if c.theirs else {})})
        db.add(StrategyReview(user_id=user_id, surface=surface, places=places, planned=bool(plans),
                              summary=result.summary, plan_judgment=result.plan_judgment or None,
                              user_notes=result.user_notes or None, looking_back=result.looking_back or None,
                              plans=[p.to_dict() for p in plans], changes=changed))
        db.commit()
    trace.update(outcome="reviewed", summary=result.summary, plan_judgment=result.plan_judgment,
                 user_notes=result.user_notes, looking_back=result.looking_back, changes=changed, dropped=dropped)
    return trace


def run_once(*, client: redis.Redis | None = None, judge=_judge) -> bool:
    """Review one waiting stretch of play. True when one was taken."""
    client = client or _client()
    if client is None:
        return False
    try:
        due = client.zrangebyscore(_DUE, 0, time.time(), start=0, num=1)
    except redis.RedisError:
        return False
    if not due:
        return False
    token = due[0].decode() if isinstance(due[0], bytes) else str(due[0])
    if not client.zrem(_DUE, token):  # another worker took it
        return True
    try:
        raw = client.get(_job_key(token))
        client.delete(_job_key(token))
    except redis.RedisError:
        return True
    if not raw:
        _trace(REVIEW_TRACE, {"at": datetime.now(timezone.utc).isoformat(), "job": token,
                              "outcome": "gone: expired or wiped"})
        return True
    job = json.loads(raw)
    try:
        record = review(job, judge=judge)
    except Exception as exc:  # noqa: BLE001 - this stretch's strategy is lost; what she does is unaffected
        log.exception("strategy: reviewing a stretch failed")
        record = {"at": datetime.now(timezone.utc).isoformat(), "user_id": job.get("user_id"),
                  "outcome": practice._failure(exc)}
    record["job"] = token
    _trace(REVIEW_TRACE, record)
    log.info("strategy: %s", {k: record.get(k) for k in ("user_id", "job", "outcome")})
    return True


def wipe_jobs(user_id: uuid.UUID | str, *, client: redis.Redis | None = None) -> None:
    """Forget waiting strategy reviews of this user (Phone control off: their pictures go too)."""
    client = client or _client()
    if client is None:
        return
    try:
        for token in client.zrange(_DUE, 0, -1):
            token = token.decode() if isinstance(token, bytes) else str(token)
            raw = client.get(_job_key(token))
            if raw and json.loads(raw).get("user_id") == str(user_id):
                client.delete(_job_key(token))
                client.zrem(_DUE, token)
    except (redis.RedisError, ValueError):
        log.warning("strategy: waiting reviews couldn't be wiped")
