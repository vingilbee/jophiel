"""Her strategy (app/ai/strategy.py, services/strategy.py): the plan she asks for before her hands act, how it stays
with the sitting, and the strategy reviewer that keeps her strategy notes. The planner and reviewer are faked."""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import pytest

from app.ai import practice as P
from app.ai import strategy as S
from app.ai.tools import phone_control as control_tools
from app.services import phone_actions, phone_control, practice, strategy
from test_phone_phase9 import screen, tools_by_name
from test_practice import FakeRedis as _TrailRedis, _jpeg, judged
from db_support import database, db_env  # noqa: F401


class FakeRedis(_TrailRedis):
    def get(self, k):
        return self.data.get(k)

    def set(self, k, v, ex=None, get=False):
        self.data[k] = self._b(v)

    def llen(self, k):
        return len(self.data.get(k, []))

    def incr(self, k):
        self.data[k] = self._b(int(self.data.get(k, b"0")) + 1)

    def zrange(self, k, a, b):
        return [m for m, _ in sorted(self.data.get(k, {}).items(), key=lambda x: x[1])]


def _note(id, text="Dragons from the side with no air defence.", source="practice", **over) -> P.Note:
    return P.Note(id=id, place="Clash of Clans", tool=None, status=over.pop("status", "known"), text=text,
                  source=source, **over)


def _plan(**over) -> S.LivePlan:
    values = dict(id="p1", place="Clash of Clans", goal="three-star this base", at=1.0, sees="TH in the middle",
                  steps=[{"what": "Dragon Duke", "where": "top corner", "when": "right away"},
                         {"what": "Healers behind the Queen", "where": "", "when": "after step 1"}],
                  strategies=["u1"])
    values.update(over)
    return S.LivePlan(**values)


def _play(**over) -> S.Play:
    values = dict(surface="phone", places=["Clash of Clans"], asked=[], replies=[], steps=[
        P.Step(at=1.0, turn="t", tool="phone_tap_point", did="tapped point (10, 20)", place="Clash of Clans")],
        pictures=[], plans=[_plan()], hands="hands fine",
        notes=[_note("n1"), _note("u1", "Duke at a top corner.", source="user", had=True),
               _note("u2", "Lightning the air defences.", source="user"), _note("pin", pinned=True)])
    values.update(over)
    return S.Play(**values)


# --------------------------------------------------------------------------- #
# What the strategy reviewer may change
# --------------------------------------------------------------------------- #


def test_check_holds_the_strategy_reviewer_like_the_place_reviewer():
    review = S.StrategyReview(summary="s", changes=[
        S.StrategyChange(action="create", place="clash of clans", status="known", text="Save the Warden.",
                         evidence="step 4"),
        S.StrategyChange(action="create", place="Clash of Clans", text="No evidence.", evidence=" "),
        S.StrategyChange(action="create", place="Spotify", text="elsewhere", evidence="x"),
        S.StrategyChange(action="rewrite", note="pin", place="Clash of Clans", text="x", evidence="x"),
        S.StrategyChange(action="remove", note="u1", place="Clash of Clans", evidence="it failed"),
        S.StrategyChange(action="rewrite", note="u2", place="Clash of Clans", text="x", evidence="x"),
        S.StrategyChange(action="rewrite", note="u1", place="Clash of Clans", status="known",
                         text="Duke at a top corner, but only where no air sweeper faces it.", evidence="plan step 1"),
        S.StrategyChange(action="rewrite", note="ghost", place="Clash of Clans", text="x", evidence="x"),
    ])
    kept, dropped = S.check(review, _play())
    assert [(c.action, c.note, c.status, c.theirs) for c in kept] == [
        ("create", None, "to_try", False),  # one stretch is one time
        ("rewrite", "u1", "known", True)]  # theirs, played in this stretch's plan
    assert any("no evidence" in d for d in dropped) and any("isn't in this stretch" in d for d in dropped)
    assert any("pinned" in d for d in dropped) and any("never remove it" in d for d in dropped)
    assert any("no plan of this stretch played it" in d for d in dropped) and any("ghost" in d for d in dropped)


def test_a_place_holds_at_most_ten_of_her_strategies_and_old_versions_dont_come_back():
    mine = [_note(f"n{i}", f"strategy {i}") for i in range(S.STRATEGIES_PER_PLACE)]
    mine[0] = _note("n0", "strategy 0", history=[{"text": "Old idea."}])
    review = S.StrategyReview(summary="s", changes=[
        S.StrategyChange(action="create", place="Clash of Clans", text="one more", evidence="x"),
        S.StrategyChange(action="rewrite", note="n0", place="Clash of Clans", text="old  idea.", evidence="x"),
        S.StrategyChange(action="rewrite", note="n1", place="Clash of Clans", status="known", text="strategy 1",
                         evidence="x"),
    ])
    kept, dropped = S.check(review, _play(notes=mine, plans=[]))
    assert kept == [] and len(dropped) == 3
    assert any("merge instead" in d for d in dropped) and any("had that version" in d for d in dropped)
    merged = S.StrategyReview(summary="s", changes=[
        S.StrategyChange(action="remove", note="n2", place="Clash of Clans", evidence="merged into n3"),
        S.StrategyChange(action="create", place="Clash of Clans", text="one more", evidence="x")])
    assert [c.action for c in S.check(merged, _play(notes=mine, plans=[]))[0]] == ["remove", "create"]


def test_the_reviewer_reads_the_plan_its_marks_and_the_hands_verdict():
    plan = _plan(marks=[{"step": 1, "status": "done", "why": "", "after": 4},
                        {"step": 2, "status": "skipped", "why": "healers were gone", "after": 9}], picture=0)
    text = S.render_play(_play(plans=[plan], pictures=["the screen your planner looked at"]))
    assert "Plan p1 in Clash of Clans" in text and "the planner looked at picture 0" in text
    assert "marked step 2 skipped after your step 9: healers were gone" in text
    assert "Your review of how your hands did: hands fine" in text
    assert "used in a plan this stretch" in text and "never rewrite or remove it" in text
    assert "You made no plan" in S.render_play(_play(plans=[]))
    assert "score" in S.reviewer_prompt() and "Tell the plan from the hands" in S.reviewer_prompt()


# --------------------------------------------------------------------------- #
# The plan
# --------------------------------------------------------------------------- #


def test_a_plan_keeps_only_the_notes_it_was_shown_and_bounded_steps():
    raw = S.Plan(sees="x", strategies=["u1", "made-up", "u1"],
                 steps=[S.PlanStep(what=f"step {i}") for i in range(S.PLAN_STEPS + 3)] + [S.PlanStep(what=" ")])
    plan = S.check_plan(raw, [_note("u1")])
    assert plan.strategies == ["u1"] and len(plan.steps) == S.PLAN_STEPS


def test_her_plan_reads_whole_once_then_as_where_she_is():
    plan = _plan(took=12.4, budget=25)
    whole = S.plan_text(plan, {"u1": "Duke at a top corner."})
    assert "planned in 12 s; you gave it 25 s" in whole and "1. Dragon Duke — where: top corner" in whole
    assert "u1 (Duke at a top corner.)" in whole and "none done yet; step 1 of 2 next." in whole
    plan.marks.append({"step": 1, "status": "done"})
    assert S.plan_reminder(plan).startswith("Your plan in Clash of Clans: done: step 1; step 2 of 2 next: Healers")
    plan.marks.append({"step": 2, "status": "skipped"})
    assert "every step is marked" in S.plan_reminder(plan)
    assert "seconds before your hands must act" in S.planner_prompt("X", 25)
    assert "no deadline" in S.planner_prompt("X", None)


@pytest.fixture
def redis_client(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(practice, "_client", lambda: client)
    monkeypatch.setattr(strategy, "_trace", lambda path, record: None)
    return client


def test_a_plan_in_time_is_kept_for_the_sitting_and_on_the_trail(redis_client, monkeypatch):
    monkeypatch.setattr(practice, "strategies_for", lambda u, p, **k: [_note("u1")])
    monkeypatch.setattr(practice, "things_for", lambda u, p, **k: [])
    monkeypatch.setattr(strategy, "asked_text", lambda m: "attack!")
    seen = {}

    async def call(data, picture):
        seen.update(data=data, picture=picture)
        return S.Plan(sees="TH middle", strategies=["u1"], steps=[S.PlanStep(what="Duke", where="top corner")])

    user = uuid.uuid4()
    plan, said = asyncio.run(strategy.make_plan(user, place="Clash of Clans", goal="attack", budget=25.0,
                                                picture_b64=_jpeg(), size=(400, 200), screen_text="Phone screen s1",
                                                asked=uuid.uuid4(), call=call))
    assert plan is not None and plan.strategies == ["u1"] and plan.picture == 0
    assert seen["data"].asked == "attack!" and seen["data"].budget == 25.0 and seen["data"].strategies[0].id == "u1"
    assert "Your plan in Clash of Clans" in said
    assert strategy.current(user).id == plan.id
    trail = json.loads(redis_client.data[f"practice:plans:{user}:phone"][plan.id.encode()])
    assert trail["goal"] == "attack"
    _, marked = strategy.mark(user, 1, "done", "duke down")
    assert "Every step is marked" in marked and strategy.current(user).marks[0]["why"] == "duke down"
    assert "Left your plan" in strategy.end(user, "attack over") and strategy.current(user) is None
    assert json.loads(redis_client.data[f"practice:plans:{user}:phone"][plan.id.encode()])["ended"]["why"] == \
        "attack over"


def test_a_plan_that_runs_past_its_time_is_no_plan(redis_client, monkeypatch):
    monkeypatch.setattr(practice, "strategies_for", lambda u, p, **k: [])
    monkeypatch.setattr(practice, "things_for", lambda u, p, **k: [])
    monkeypatch.setattr(strategy, "asked_text", lambda m: None)
    monkeypatch.setattr(S, "MIN_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(S, "PLAN_MARGIN_SECONDS", 0.0)

    async def slow(data, picture):
        await asyncio.sleep(1)

    user = uuid.uuid4()
    plan, said = asyncio.run(strategy.make_plan(user, place="Clash of Clans", goal="attack", budget=0.05,
                                                picture_b64=_jpeg(), size=None, screen_text=None, asked=None,
                                                call=slow))
    assert plan is None and said.startswith("No plan: the planner took longer than") and strategy.current(user) is None


def test_her_plan_comes_with_its_places_screens(redis_client, monkeypatch):
    picture = _jpeg()

    def act(user_id, conversation_id, action, args, **kwargs):
        shown = {**screen("s1", app="Clash of Clans"), "image": {"jpeg_base64": picture, "width": 400, "height": 200}}
        return phone_actions.Outcome("done", uuid.uuid4(), "Done", screen=shown)

    monkeypatch.setattr(phone_actions, "act", act)
    for name in ("begin_turn", "remember", "note_step", "note_screen", "touch"):
        monkeypatch.setattr(phone_control, name, lambda *a, **k: None)
    monkeypatch.setattr(phone_control, "superseded", lambda *a, **k: False)
    monkeypatch.setattr(practice, "record", lambda *a, **k: None)
    monkeypatch.setattr(practice, "for_place", lambda *a, **k: [])
    monkeypatch.setattr(practice, "strategies_for", lambda *a, **k: [_note("u1")])
    monkeypatch.setattr(practice, "things_for", lambda *a, **k: [])
    monkeypatch.setattr(practice, "watch_for", lambda *a, **k: [])
    from app.services import place_memory
    monkeypatch.setattr(place_memory, "offer", lambda *a, **k: None)
    monkeypatch.setattr(place_memory, "read", lambda *a, **k: None)
    seen = {}

    async def make_plan(user_id, **k):
        seen.update(k)
        plan = _plan(strategies=[])
        strategy._put(user_id, plan, surface="phone", client=None)
        return plan, S.plan_text(plan)

    monkeypatch.setattr(strategy, "make_plan", make_plan)
    user = uuid.uuid4()
    tools, control = control_tools.build_phone_control_tools(user, uuid.uuid4(), turn_id=uuid.uuid4())
    tools = tools_by_name(tools)
    assert "read_phone_screen first" in asyncio.run(tools["plan_ahead"].ainvoke({"goal": "attack"}))
    first = asyncio.run(tools["read_phone_screen"].ainvoke({"args": {}, "id": "1", "name": "read_phone_screen",
                                                            "type": "tool_call"})).content
    assert "You have 1 strategy note for Clash of Clans" in first
    said = asyncio.run(tools["plan_ahead"].ainvoke({"goal": "attack"}))
    assert seen["budget"] is None and seen["screen_text"] and "Your plan in Clash of Clans" in said
    again = asyncio.run(tools["read_phone_screen"].ainvoke({"args": {}, "id": "2", "name": "read_phone_screen",
                                                            "type": "tool_call"})).content
    assert "step 1 of 2 next: Dragon Duke" in again and "You have 1 strategy note" not in again
    asyncio.run(tools["plan_step"].ainvoke({"step": 1, "status": "done"}))
    later = asyncio.run(tools["read_phone_screen"].ainvoke({"args": {}, "id": "3", "name": "read_phone_screen",
                                                            "type": "tool_call"})).content
    assert "step 2 of 2 next" in later
    # A new turn reads the same plan, in full with the place's first screen.
    tools2, _ = control_tools.build_phone_control_tools(user, uuid.uuid4(), turn_id=uuid.uuid4())
    next_turn = asyncio.run(tools_by_name(tools2)["read_phone_screen"].ainvoke(
        {"args": {}, "id": "4", "name": "read_phone_screen", "type": "tool_call"})).content
    assert "It saw: TH in the middle" in next_turn and "[done]" in next_turn


def test_turning_control_off_forgets_her_plans_and_waiting_reviews(redis_client):
    user = uuid.uuid4()
    strategy._put(user, _plan(), surface="phone", client=None)
    redis_client.set("strategy:job:j1", json.dumps({"user_id": str(user)}))
    redis_client.zadd("strategy:due", {"j1": 1.0})
    phone_control.wipe(user, client=redis_client)
    assert strategy.current(user) is None and "strategy:job:j1" not in redis_client.data


# --------------------------------------------------------------------------- #
# From the place review to the strategy review
# --------------------------------------------------------------------------- #


def _taken(now, conv_id, asked_id, plans=()):
    return {"meta": {"since": str(now - 30), "last": str(now), "last_look": "1"}, "convs": [str(conv_id)],
            "asked": [str(asked_id)],
            "pics": {0: {"jpeg": _jpeg(), "caption": "the screen your planner looked at"},
                     1: {"jpeg": _jpeg(), "caption": "the screen when this turn of yours ended"},
                     2: {"jpeg": _jpeg(), "caption": "where step 1 aimed", "marks": [{"tap": [5, 5]}]}},
            "steps": [P.Step(at=now - 20, turn="t", tool="phone_tap_point", did="tapped point (5, 5)",
                             place="Clash of Clans", result="Phone screen s2", picture=2).__dict__],
            "plans": [p.to_dict() for p in plans]}


def _people(db_env):
    from app.db.models import ChatMessage, Conversation, User
    with db_env.db() as db:
        user = User(email=f"{uuid.uuid4().hex}@x.test", hashed_password="x", name="T")
        db.add(user)
        db.flush()
        conv = Conversation(user_id=user.id)
        db.add(conv)
        db.flush()
        asked = ChatMessage(conversation_id=conv.id, role="user", content="attack this base")
        db.add(asked)
        db.commit()
        return user.id, conv.id, asked.id


def test_play_goes_on_to_the_strategy_review_with_the_planners_picture(db_env, redis_client):
    user_id, conv_id, asked_id = _people(db_env)
    now = time.time()
    taken = _taken(now, conv_id, asked_id, plans=[_plan(picture=0, strategies=[])])
    seen = {}

    def judge(text, images):
        seen["text"] = text
        return P.Review(summary="hands ok", play=True, looking_back="better than before",
                        tallies=[P.Tally(what="place a troop", tried=4, worked=3)])

    record = practice.review(user_id, "phone", taken, judge=judged(judge))
    assert "Your plans in this stretch" in seen["text"] and "Plan p1" in seen["text"]
    assert record["strategy"].startswith("queued")
    token = next(iter(redis_client.data["strategy:due"])).decode()
    job = json.loads(redis_client.data[f"strategy:job:{token}"])
    assert job["plans"][0]["picture"] is not None and len(job["images"]) == 3
    assert job["captions"][job["plans"][0]["picture"]] == "the screen your planner looked at"
    assert "hands ok" in job["hands"] and "3 of 4" in job["hands"] and job["places"] == ["Clash of Clans"]
    # Not play and no plan: no strategy review.
    quiet = practice.review(user_id, "phone", _taken(now, conv_id, asked_id),
                            judge=judged(lambda text, images: P.Review(summary="opened settings")))
    assert "strategy" not in quiet


def test_the_strategy_review_rewrites_the_users_played_strategy_and_keeps_their_words(db_env, redis_client):
    from app.db.models import PracticeNote, StrategyReview
    user_id, conv_id, asked_id = _people(db_env)
    with db_env.db() as db:
        theirs = practice.keep_user_note(db, user_id, place="Clash of Clans", text="Duke at a top corner.",
                                         kind="strategy")
        tool = practice.keep_user_note(db, user_id, place="Clash of Clans", text="Tap the card first.")
        db.commit()
        theirs_id, tool_id = str(theirs.id), str(tool.id)
    assert [n.id for n in practice.strategies_for(user_id, "clash of clans")] == [theirs_id]
    assert [n.id for n in practice.for_place(user_id, "Clash of Clans")] == [tool_id]  # her hands' notes only
    job = {"user_id": str(user_id), "surface": "phone", "places": ["Clash of Clans"], "convs": [str(conv_id)],
           "asked": [str(asked_id)], "steps": _taken(1.0, conv_id, asked_id)["steps"],
           "plans": [_plan(strategies=[theirs_id]).to_dict()], "hands": "hands ok", "images": [], "captions": []}
    seen = {}

    def judge(text, images):
        seen["text"] = text
        return S.StrategyReview(summary="Duke opened the corner", plan_judgment="fit", user_notes="held partly",
                                changes=[
            S.StrategyChange(action="rewrite", note=theirs_id, place="Clash of Clans", status="known",
                             text="Duke at a top corner, away from the air sweeper.", evidence="plan step 1"),
            S.StrategyChange(action="rewrite", note=tool_id, place="Clash of Clans", text="x", evidence="x"),
            S.StrategyChange(action="create", place="Clash of Clans", text="Healers after the Queen.",
                             status="known", evidence="step 1")])

    record = strategy.review(job, judge=judge)
    assert '"attack this base"' in seen["text"] and "Tap the card first" not in seen["text"]
    assert len(record["changes"]) == 2 and any("no note" in d for d in record["dropped"])
    with db_env.db() as db:
        row = db.get(PracticeNote, uuid.UUID(theirs_id))
        assert row.text == "Duke at a top corner, away from the air sweeper." and row.source == "practice"
        assert row.history[0]["text"] == "Duke at a top corner." and row.history[0]["source"] == "user"
        new = [n for n in practice.strategies_for(user_id, "Clash of Clans") if n.id != theirs_id]
        assert new[0].status == "to_try"
        kept = db.query(StrategyReview).one()
        assert kept.planned and kept.plan_judgment == "fit" and kept.changes[0]["theirs"]
    with db_env.db() as db:
        past = strategy._past(db, user_id, "phone", ["Clash of Clans"])
    assert "Duke opened the corner" in S.render_play(S.Play(
        surface="phone", places=["Clash of Clans"], asked=[], replies=[], steps=[], pictures=[], plans=[],
        hands="", notes=[], past=past))


def test_a_waiting_strategy_review_runs_once(db_env, redis_client, monkeypatch):
    redis_client.set("strategy:job:j1", json.dumps({"user_id": str(uuid.uuid4())}))
    redis_client.zadd("strategy:due", {"j1": 1.0})
    ran = []
    monkeypatch.setattr(strategy, "review", lambda job, judge=None: ran.append(job) or {"outcome": "reviewed"})
    assert strategy.run_once(client=redis_client) and len(ran) == 1
    assert not strategy.run_once(client=redis_client)


# --------------------------------------------------------------------------- #
# Things in a place (buildings, traps, heroes, her troops and spells)
# --------------------------------------------------------------------------- #


def _thing(id, text="Monolith: dark obelisk near the Town Hall; melted my Electro Dragons one by one.", **over):
    return _note(id, text, status=over.pop("status", "to_try"), **over)


def test_check_things_keeps_hers_and_never_touches_the_users_or_pinned():
    play = _play(things=[_thing("t1"), _thing("ut", "Inferno Tower: theirs.", source="user", had=True),
                         _thing("tp", pinned=True)])
    review = S.StrategyReview(summary="s", things=[
        S.ThingChange(action="create", place="Clash of Clans", status="known", text="Air Sweeper: blows flyers back.",
                      evidence="picture 2"),
        S.ThingChange(action="rewrite", note="t1", place="Clash of Clans", status="known",
                      text="Monolith: freeze on it stopped it for a while.", evidence="step 4, info screen"),
        S.ThingChange(action="rewrite", note="ut", place="Clash of Clans", text="x", evidence="x"),
        S.ThingChange(action="remove", note="tp", place="Clash of Clans", evidence="x"),
        S.ThingChange(action="create", place="Clash of Clans", text="x" * (S.THING_CHARS + 1), evidence="x"),
    ])
    kept, dropped = S.check_things(review, play)
    assert [(c.action, c.note, c.status) for c in kept] == [("create", None, "to_try"), ("rewrite", "t1", "known")]
    assert any("never changes their notes on things" in d for d in dropped)
    assert any("pinned" in d for d in dropped) and any("over" in d for d in dropped)
    # A strategy review leaves things alone, and the other way round.
    assert S.check(review, play)[0] == []
    full = _play(things=[_thing(f"t{i}") for i in range(S.THINGS_PER_PLACE)])
    assert "merge instead" in S.check_things(S.StrategyReview(summary="s", things=[
        S.ThingChange(action="create", place="Clash of Clans", text="one more", evidence="x")]), full)[1][0]


def test_the_reviewer_reads_things_and_screens_and_learns_only_from_the_stretch():
    steps = [P.Step(at=1.0, turn="t", tool="phone_tap_on", did="tapped the obelisk", place="Clash of Clans",
                    screen="Monolith. Deals damage based on the target's hitpoints."),
             P.Step(at=2.0, turn="t", tool="read_phone_screen", did="read", place="Clash of Clans",
                    screen="Monolith. Deals damage based on the target's hitpoints.")]
    text = S.render_play(_play(steps=steps, things=[_thing("t1")]))
    assert text.count("Deals damage based on the target's hitpoints") == 1  # shown when it changed
    assert "Your notes on things in these places" in text and "t1 [Clash of Clans] (to try)" in text
    assert "From what you know of the game (basis general)" in S.reviewer_prompt()
    plan_input = S.render_plan_input(S.PlanInput(place="Clash of Clans", goal="attack", asked=None, strategies=[],
                                                 screen=None, picture=None, budget=None, things=[_thing("t1")]))
    assert "What you know of things in this place" in plan_input and "- t1 (to try) Monolith" in plan_input
    plan = S.check_plan(S.Plan(sees="x", strategies=["t1", "made-up"], steps=[S.PlanStep(what="go")]), [],
                        [_thing("t1")])
    assert plan.strategies == ["t1"]


def test_the_strategy_review_keeps_her_things_beside_her_strategies(db_env, redis_client):
    from app.db.models import StrategyReview
    user_id, conv_id, asked_id = _people(db_env)
    with db_env.db() as db:
        theirs = practice.keep_user_note(db, user_id, place="Clash of Clans", text="Inferno Tower: freeze it.",
                                         kind="thing")
        db.commit()
        theirs_id = str(theirs.id)
    job = {"user_id": str(user_id), "surface": "phone", "places": ["Clash of Clans"], "convs": [str(conv_id)],
           "asked": [str(asked_id)], "steps": _taken(1.0, conv_id, asked_id)["steps"], "plans": [],
           "hands": "hands ok", "images": [], "captions": []}
    seen = {}

    def judge(text, images):
        seen["text"] = text
        return S.StrategyReview(summary="dragons into the core", things=[
            S.ThingChange(action="create", place="Clash of Clans", status="known",
                          text="Monolith: dark obelisk by the Town Hall; my Electro Dragons near it died fast.",
                          evidence="picture 1"),
            S.ThingChange(action="rewrite", note=theirs_id, place="Clash of Clans", text="x", evidence="x")])

    record = strategy.review(job, judge=judge)
    assert "Inferno Tower: freeze it." in seen["text"]
    assert [c["kind"] for c in record["changes"]] == ["thing"]
    assert any(d.startswith("thing rewrite") for d in record["dropped"])
    things = practice.things_for(user_id, "Clash of Clans")
    assert {n.text for n in things} == {"Inferno Tower: freeze it.",
                                        "Monolith: dark obelisk by the Town Hall; my Electro Dragons near it died fast."}
    assert next(n for n in things if n.source == "practice").status == "to_try"
    assert practice.strategies_for(user_id, "Clash of Clans") == []
    with db_env.db() as db:
        assert db.query(StrategyReview).one().changes[0]["kind"] == "thing"


def test_her_mind_reads_her_play_notes_in_conversation(db_env):
    from app.ai.tools.memory.recall import build_recall_tools
    from app.services.recall_references import TurnRecall
    user_id, _, _ = _people(db_env)
    with db_env.db() as db:
        practice.keep_user_note(db, user_id, place="Clash of Clans", text="Duke alone at a top corner.",
                                kind="strategy")
        practice.keep_user_note(db, user_id, place="Clash of Clans", text="Monolith: freeze it.", kind="thing")
        practice.keep_user_note(db, user_id, place="Clash of Clans", text="Tap the card first.")
        db.commit()
    from datetime import datetime, timezone
    from app.ai.recall.contracts import RecallResult
    turn = TurnRecall(user_id, None, "UTC", datetime.now(timezone.utc), None, RecallResult("not_searched"), "", None)
    turn.tool_budget = 10
    tools = {t.name: t for t in build_recall_tools(turn)}
    places = asyncio.run(tools["read_play_notes"].ainvoke({}))
    assert "Clash of Clans" in places and "1 strategy" in places and "1 thing" in places
    notes = asyncio.run(tools["read_play_notes"].ainvoke({"place": "clash of clans"}))
    assert "Duke alone at a top corner." in notes and "Monolith: freeze it." in notes
    assert "Tap the card first." not in notes and "the user's" in notes
    assert "Tap the card first." in asyncio.run(tools["read_play_notes"].ainvoke({"place": "Clash of Clans",
                                                                                   "hands": True}))
    assert "no notes on 'Chess'" in asyncio.run(tools["read_play_notes"].ainvoke({"place": "Chess"}))


def test_what_she_knows_of_the_game_stays_to_try_and_never_overwrites_play():
    play = _play(things=[_thing("seen1", status="known"), _thing("gen1", "Air Sweeper: blows flyers back.",
                                                                 basis="general")])
    review = S.StrategyReview(summary="s", things=[
        S.ThingChange(action="create", place="Clash of Clans", status="known", basis="general",
                      text="Eagle Artillery: big splash, wakes up late.", evidence="picture 1 shows it"),
        S.ThingChange(action="rewrite", note="seen1", place="Clash of Clans", basis="general", text="x" * 20,
                      evidence="I know this one"),
        S.ThingChange(action="rewrite", note="gen1", place="Clash of Clans", status="known", basis="general",
                      text="Air Sweeper: pushes flyers back hard.", evidence="I know"),
        S.ThingChange(action="rewrite", note="gen1", place="Clash of Clans", status="known",
                      text="Air Sweeper: pushed my dragons back twice.", evidence="step 6"),
    ])
    kept, dropped = S.check_things(review, play)
    assert [(c.action, c.note, c.status, c.basis) for c in kept] == [
        ("create", None, "to_try", "general"), ("rewrite", "gen1", "to_try", "general")]
    assert any("is from play" in d for d in dropped) and any("already changed" in d for d in dropped)
    assert "not yet seen in play" in S.strategy_line(play.things[1])
    # Play bearing a general note out rewrites it as seen, and then it can be known.
    alone = S.StrategyReview(summary="s", things=[review.things[3]])
    assert [(c.status, c.basis) for c in S.check_things(alone, play)[0]] == [("known", "seen")]


def test_her_plan_reminder_says_what_is_done_skipped_and_next():
    plan = _plan(steps=[{"what": "Duke alone"}, {"what": "King and Queen to the sides"},
                        {"what": "Dragons together", "where": "bottom centre"}],
                 marks=[{"step": 1, "status": "done"},
                        {"step": 2, "status": "skipped", "why": "the King tap hit the Warden"}])
    line = S.plan_reminder(plan)
    assert "done: steps 1" not in line and "done: step 1;" in line
    assert "step 2 skipped (King and Queen to the sides: the King tap hit the Warden)" in line
    assert "step 3 of 3 next: Dragons together — where: bottom centre" in line
    assert "follow or leave" not in S.plan_text(plan)


def test_nothing_to_plan_on_yet_is_no_plan_and_says_what_it_saw(redis_client, monkeypatch):
    monkeypatch.setattr(practice, "strategies_for", lambda u, p, **k: [])
    monkeypatch.setattr(practice, "things_for", lambda u, p, **k: [])
    monkeypatch.setattr(strategy, "asked_text", lambda m: None)

    async def loading(data, picture):
        return S.Plan(sees="Pale clouds", nothing_yet="a loading screen with clouds, no base yet",
                      steps=[S.PlanStep(what="wait")])

    user = uuid.uuid4()
    plan, said = asyncio.run(strategy.make_plan(user, place="Clash of Clans", goal="attack", budget=None,
                                                picture_b64=_jpeg(), size=None, screen_text=None, asked=None,
                                                call=loading))
    assert plan is None and strategy.current(user) is None
    assert said.startswith("No plan: the planner sees nothing to plan on yet (a loading screen with clouds")
    assert "nothing_yet" in S.Plan.model_fields and list(S.Plan.model_fields).index("nothing_yet") < \
        list(S.Plan.model_fields).index("steps")
