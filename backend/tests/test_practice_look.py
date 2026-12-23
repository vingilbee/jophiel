"""The practice reviewer that investigates: what code holds it to (app/ai/practice_look.py, services/practice_look.py)."""

import base64
import io

from langchain_core.messages import AIMessage
from PIL import Image

from app.ai import practice as P
from app.ai import practice_look as L
from app.services import practice_look


def _picture(color="green", size=(1600, 720)) -> str:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="JPEG")
    return base64.b64encode(out.getvalue()).decode()


def _step(tool="phone_swipe", picture=0) -> P.Step:
    return P.Step(at=0, turn="t", tool=tool, did="swiped", place="Farm", picture=picture)


def _verdict(step, outcome="worked", pictures=(1,), kind="harvest") -> L.Verdict:
    return L.Verdict(step=step, kind=kind, meant="m", changed="c", outcome=outcome, pictures=list(pictures))


def test_a_verdict_stands_only_on_a_picture_after_the_action():
    steps = [_step(picture=0), _step(picture=1), _step(picture=2), _step("read_phone_screen", None)]
    got, notes = L.check_verdicts([_verdict(1), _verdict(2, "failed", [0, 1, 99]), _verdict(4)], steps, 4)
    assert {n: v.outcome for n, v in got.items()} == {1: "worked", 2: "cant_tell", 3: "cant_tell"}
    assert len(notes) == 2


def test_counts_come_from_verdicts_and_leave_out_what_cant_be_told():
    verdicts = {1: _verdict(1), 2: _verdict(2, "failed", kind="Harvest"), 3: _verdict(3, "cant_tell")}
    assert [(t.what, t.tried, t.worked) for t in L.tallies(verdicts)] == [("harvest", 2, 1)]


def test_a_note_without_a_judged_step_is_only_to_try():
    review = L.Review(summary="s", changes=[
        L.Change(action="create", place="Farm", status="known", text="a", steps=[1]),
        L.Change(action="create", place="Farm", status="known", text="b", steps=[2]),
        L.Change(action="create", place="Farm", status="known", text="c")])
    L.check_changes(review, {1: _verdict(1), 2: _verdict(2, "cant_tell")})
    assert [c.status for c in review.changes] == ["known", "to_try", "to_try"]


def test_every_picture_is_on_a_sheet_and_a_cut_stays_inside_the_picture():
    assert [c for c, _ in practice_look.sheets([_picture()] * 8)] == ["Pictures 0 to 5, small:", "Pictures 6 to 7, small:"]
    for point in ((0, 0), (1599, 719), (800, 360)):
        x1, y1, x2, y2 = practice_look._area([point], (1600, 720))
        assert 0 <= x1 < x2 <= 1600 and 0 <= y1 < y2 <= 720 and x2 - x1 >= 640 and y2 - y1 >= 400
    assert practice_look._look("open_picture", {"picture": 9}, [_picture()], [_picture()])[1] is None


class _Model:
    """Looks once, leaves a step out, is asked for it, judges, then writes."""

    def __init__(self):
        self.answers = [
            [("compare_pictures", {"first": 0, "second": 1, "x": 5, "y": 5})],
            [("judge_actions", {"verdicts": [_verdict(1).model_dump()]})],
            [("judge_actions", {"verdicts": [_verdict(2, "failed", [2]).model_dump()]})],
            [("write_review", L.Review(summary="s", tallies=[P.Tally(what="x", tried=9, worked=9)]).model_dump())]]
        self.seen = []
        self.bound = []

    def bind_tools(self, tools, **kwargs):
        self.bound.append(([getattr(t, "name", None) or t["function"]["name"] for t in tools], kwargs["tool_choice"]))
        return self

    def invoke(self, messages, config=None):
        self.seen = list(messages)
        calls = self.answers.pop(0)
        return AIMessage("", tool_calls=[{"name": n, "args": a, "id": f"{n}{len(self.answers)}"} for n, a in calls])


class _Looker:
    def invoke(self, messages, config=None):
        return AIMessage("Some rows are bare now.")


def test_it_looks_is_asked_for_what_it_left_out_and_its_counts_are_codes():
    pictures = [_picture()] * 3
    stretch = P.Stretch(surface="phone", asked=[], replies=[], steps=[_step(picture=0), _step(picture=1)])
    marks = [[{"swipe": [10, 10, 500, 300]}], [{"swipe": [10, 10, 500, 300]}], []]
    model = _Model()
    got = practice_look.investigate(stretch, pictures, pictures, marks, model=model, looker=_Looker())
    assert got.changed == {1: "Some rows are bare now.", 2: "Some rows are bare now."}
    assert len(got.looks) == 1 and got.calls == 4
    assert [(t.tried, t.worked) for t in got.review.tallies] == [(2, 1)]
    assert "1 of 2" in str(model.seen[-1].content)
    # One tool list for every call, the review written through it too: the prompt cache reads the tools first.
    assert len({tuple(names) for names, _ in model.bound}) == 1
    assert {c["allowed_tools"]["mode"] for _, c in model.bound} == {"auto", "required"}
