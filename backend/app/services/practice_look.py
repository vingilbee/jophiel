"""How a stretch of her hands is looked over (contract: ``app/ai/practice_look.py``; called by ``practice.review``): each
action looked at alone (before and after), contact sheets of every picture, a loop of model calls with tools to look
closer, verdicts per action, then the review. ``scripts/practice_review_eval.py`` runs it on a saved stretch.
"""

from __future__ import annotations

import base64
import io
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from app.ai import practice as P
from app.ai import practice_look as L

log = logging.getLogger(__name__)

SHEET = (2, 3)  # columns, rows
CELL_WIDTH = 800
CUT_MIN = (640, 400)  # the least a before / after cut shows, in the picture's pixels
CUT_MARGIN = 160
CHANGED_EFFORT = "low"
CHANGED_AT_ONCE = 6


def _open(b64: str):
    from PIL import Image
    return Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")


def _b64(image) -> str:
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=85)
    return base64.b64encode(out.getvalue()).decode()


def _label(image, text: str):
    from PIL import ImageDraw
    draw = ImageDraw.Draw(image)
    box = draw.textbbox((6, 4), text, font_size=30)
    draw.rectangle([0, 0, box[2] + 8, box[3] + 8], fill=(0, 0, 0))
    draw.text((6, 4), text, fill=(255, 255, 255), font_size=30)
    return image


def sheets(pictures: list[str]) -> list[tuple[str, str]]:
    """Every picture small, in order: (caption, jpeg) per sheet. ``pictures`` carry her marks."""
    from PIL import Image
    cols, rows = SHEET
    out = []
    for first in range(0, len(pictures), cols * rows):
        cells = []
        for i, b64 in enumerate(pictures[first:first + cols * rows], first):
            image = _open(b64)
            image.thumbnail((CELL_WIDTH, CELL_WIDTH))
            cells.append(_label(image, str(i)))
        height = max(c.height for c in cells)
        sheet = Image.new("RGB", (cols * CELL_WIDTH + 10, ((len(cells) + cols - 1) // cols) * (height + 10)))
        for j, cell in enumerate(cells):
            sheet.paste(cell, ((j % cols) * (CELL_WIDTH + 10), (j // cols) * (height + 10)))
        out.append((f"Pictures {first} to {first + len(cells) - 1}, small:", _b64(sheet)))
    return out


def _side_by_side(images: list, labels: list[str]) -> str:
    from PIL import Image
    height = max(i.height for i in images)
    sheet = Image.new("RGB", (sum(i.width for i in images) + 10 * (len(images) - 1), height))
    x = 0
    for image, label in zip(images, labels):
        sheet.paste(_label(image, label), (x, 0))
        x += image.width + 10
    return _b64(sheet)


def _area(points: list[tuple[float, float]], size: tuple[int, int]) -> tuple[int, int, int, int]:
    """The part of a picture around these points: a margin, never smaller than CUT_MIN, inside the picture."""
    spans = []
    for axis in (0, 1):
        values = [p[axis] for p in points]
        low, high = min(values) - CUT_MARGIN, max(values) + CUT_MARGIN
        grow = max(0, CUT_MIN[axis] - (high - low)) / 2
        low, high = low - grow, high + grow
        if low < 0:
            low, high = 0, high - low
        if high > size[axis]:
            low, high = max(0, low - (high - size[axis])), size[axis]
        spans.append((int(low), int(high)))
    return spans[0][0], spans[1][0], spans[0][1], spans[1][1]


def compare(pictures: list[str], a: int, b: int, area: tuple[int, int, int, int] | None = None) -> str:
    one, two = _open(pictures[a]), _open(pictures[b])
    if area:
        one, two = one.crop(area), two.crop(area)
    return _side_by_side([one, two], [f"{a}", f"{b}"])


def _points(marks: list[dict]) -> list[tuple[float, float]]:
    return [(m[k][i], m[k][i + 1]) for m in marks for k in ("tap", "swipe") if k in m
            for i in range(0, len(m[k]), 2)]


def before_after(pictures: list[str], k: int, marks: list[dict]) -> list[str]:
    """The screen an action was aimed on and the next one kept: whole, and the part around the fingers enlarged.
    ``pictures`` carry no marks: the next one's are the next action's."""
    before, after = _open(pictures[k]), _open(pictures[k + 1])
    small = [before.copy(), after.copy()]
    for image in small:
        image.thumbnail((CELL_WIDTH, CELL_WIDTH))
    out = [_side_by_side(small, ["before", "after"])]
    points = _points(marks)
    if points and before.size == after.size:
        area = _area(points, before.size)
        cuts = [i.crop(area).resize(((area[2] - area[0]) * 2, (area[3] - area[1]) * 2)) for i in (before, after)]
        out.append(_side_by_side(cuts, ["before", "after"]))
    return out


def what_changed(steps: list[P.Step], pictures: list[str], marks: list[list[dict]], *, model=None,
                 tokens: dict[str, int] | None = None) -> dict[int, str]:
    """For each action with a screen before and after it, what a look at only those two says changed."""
    from langchain_core.messages import HumanMessage

    from app.ai.agent import get_chat_model, invoke_private
    from app.core.config import get_settings
    if model is None:
        model = get_chat_model(get_settings().practice_look_model, CHANGED_EFFORT, 4000)

    def one(item: tuple[int, P.Step]):
        n, step = item
        content = [{"type": "text", "text": L.CHANGED.format(did=L.plain(step.did))},
                   *[_image(i) for i in before_after(pictures, step.picture, marks[step.picture])]]
        try:
            return n, invoke_private(model, [HumanMessage(content=content)])
        except Exception as exc:  # noqa: BLE001 - the reviewer looks at that one itself
            log.warning("practice_look: step %s couldn't be looked at: %s", n, type(exc).__name__)
            return n, None

    todo = [(n, s) for n, s in L.actions(steps).items() if s.picture is not None and s.picture + 1 < len(pictures)]
    out = {}
    with ThreadPoolExecutor(CHANGED_AT_ONCE) as pool:
        for n, answer in pool.map(one, todo):
            if answer is None:
                continue
            if tokens is not None:
                _count(tokens, answer)
            if words := " ".join(str(answer.text).split()):
                out[n] = words[:L.CHANGED_CHARS]
    return out


@dataclass
class Looked:
    review: L.Review
    verdicts: dict[int, L.Verdict]
    notes: list[str] = field(default_factory=list)  # what code changed, and why
    looks: list[str] = field(default_factory=list)  # what it asked to see
    changed: dict[int, str] = field(default_factory=dict)  # step -> what the look at it alone saw
    calls: int = 0
    tokens: dict[str, int] = field(default_factory=dict)  # the reviewer's
    looker_tokens: dict[str, int] = field(default_factory=dict)  # the looks at each action alone


def _image(b64: str) -> dict:
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64, "detail": "high"}}


def _tools() -> list:
    """The tools as the model reads them; ``_look`` carries them out."""
    from langchain_core.tools import tool
    from openai.lib._pydantic import to_strict_json_schema

    @tool
    def open_picture(picture: int) -> str:
        """One picture at full size, with your marks."""
        return ""

    @tool
    def zoom_picture(picture: int, x: int, y: int, size: int = 400) -> str:
        """A square of one picture around x,y, enlarged, without your marks. size: its side in the picture's pixels (100 to 800)."""
        return ""

    @tool
    def compare_pictures(first: int, second: int, x: int | None = None, y: int | None = None, size: int = 600) -> str:
        """Two pictures side by side: whole, or the same square of both around x,y (size: its side in pixels)."""
        return ""

    @tool
    def judge_actions(verdicts: list[L.Verdict]) -> str:
        """Your verdict on every action of the stretch, once you've looked."""
        return ""

    write = {"type": "function", "function": {
        "name": "write_review", "description": "Your review of the stretch, once you've judged every action.",
        "parameters": to_strict_json_schema(L.Review), "strict": True}}
    return [open_picture, zoom_picture, compare_pictures, judge_actions, write]


LOOKING_TOOLS = ("open_picture", "zoom_picture", "compare_pictures", "judge_actions")


def _square(size: tuple[int, int], x: int, y: int, side: int) -> tuple[int, int, int, int]:
    side = max(100, min(int(side), 800))
    w, h = min(side, size[0]), min(side, size[1])
    left = max(0, min(int(x) - w // 2, size[0] - w))
    top = max(0, min(int(y) - h // 2, size[1] - h))
    return left, top, left + w, top + h


def _look(name: str, args: dict, pictures: list[str], plain: list[str]) -> tuple[str, str | None]:
    """(what it is, the picture) for one tool call; no picture when it can't be shown. Closer looks are at the
    ``plain`` pictures: a mark can cover what matters."""
    try:
        wanted = [int(args[k]) for k in ("picture", "first", "second") if k in args]
        if not wanted or any(not 0 <= n < len(pictures) for n in wanted):
            return f"No such picture: they go from 0 to {len(pictures) - 1}.", None
        if name == "open_picture":
            return f"Picture {wanted[0]}.", pictures[wanted[0]]
        if name == "zoom_picture":
            image = _open(plain[wanted[0]])
            area = _square(image.size, args["x"], args["y"], args.get("size") or 400)
            cut = image.crop(area)
            scale = 1000 / max(cut.size)
            cut = cut.resize((int(cut.width * scale), int(cut.height * scale)))
            return f"Picture {wanted[0]}, x {area[0]}-{area[2]}, y {area[1]}-{area[3]}, enlarged.", _b64(cut)
        area = None
        if args.get("x") is not None and args.get("y") is not None:
            area = _square(_open(pictures[wanted[0]]).size, args["x"], args["y"], args.get("size") or 600)
        where = f", x {area[0]}-{area[2]}, y {area[1]}-{area[3]} of each" if area else ""
        return f"Pictures {wanted[0]} and {wanted[1]}{where}.", compare(plain, *wanted, area)
    except (KeyError, TypeError, ValueError) as exc:
        return f"Not shown: {exc}.", None


def _count(into: dict[str, int], message) -> None:
    usage = getattr(message, "usage_metadata", None) or {}
    for key in ("input_tokens", "output_tokens"):
        into[key] = into.get(key, 0) + int(usage.get(key) or 0)
    into["cached"] = into.get("cached", 0) + int((usage.get("input_token_details") or {}).get("cache_read") or 0)


def investigate(stretch: P.Stretch, pictures: list[str], plain: list[str], marks: list[list[dict]], *, model=None,
                looker=None) -> Looked:
    """Look over a stretch and review it. ``pictures``: every kept picture, marks drawn on; ``plain``: the same
    without; steps point into them."""
    from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
    from pydantic import ValidationError

    from app.ai.agent import allowed_tools, get_chat_model, invoke_private
    from app.core.config import get_settings
    if model is None:
        settings = get_settings()
        model = get_chat_model(settings.practice_review_model, settings.practice_review_reasoning_effort,
                               settings.practice_review_max_tokens)
    todo = L.actions(stretch.steps)
    tokens: dict[str, int] = {}
    looker_tokens: dict[str, int] = {}
    changed = what_changed(stretch.steps, plain, marks, model=looker, tokens=looker_tokens)
    content: list[dict] = [{"type": "text", "text": P.render_stretch(stretch)}]
    for caption, image in sheets(pictures):
        content += [{"type": "text", "text": caption}, _image(image)]
    content.append({"type": "text", "text": "What changed (step: what was seen between the picture it was aimed on and "
                                            "the next):\n" + "\n".join(f"{n}: {t}" for n, t in changed.items())})
    content.append({"type": "text", "text": f"The actions to judge are steps {', '.join(map(str, todo))}. You can "
                                            f"look closer up to {L.LOOKS_MAX} times."})
    messages: list = [SystemMessage(L.system_prompt()), HumanMessage(content=content)]
    # Every call is shown the same tools and only told which it may call (OpenAI's allowed_tools): the prompt cache
    # reads the tools first, so a call with other tools (or a structured output instead) reads the whole stretch and
    # every picture it opened again at full price (measured 2026-12-21: the review's last call was a third of it).
    tools = _tools()
    free = model.bind_tools(tools, tool_choice=allowed_tools(model, LOOKING_TOOLS))
    forced = model.bind_tools(tools, tool_choice=allowed_tools(model, ["judge_actions"], mode="required"))
    writer = model.bind_tools(tools, tool_choice=allowed_tools(model, ["write_review"], mode="required"))
    looks: list[str] = []
    given: dict[int, L.Verdict] = {}
    calls, asked_again = 0, False
    while todo and calls < L.ROUNDS_MAX + 2:
        last = calls >= L.ROUNDS_MAX - 1 or len(looks) >= L.LOOKS_MAX
        answer = invoke_private(forced if last else free, messages)
        calls += 1
        _count(tokens, answer)
        messages.append(answer)
        shown: list[dict] = []
        done = False
        for call in answer.tool_calls:
            if call["name"] == "judge_actions":
                bad = 0
                for raw in call["args"].get("verdicts") or []:
                    try:
                        v = L.Verdict.model_validate(raw)
                        given[v.step] = v
                    except ValidationError:
                        bad += 1
                missing = [n for n in todo if n not in given]
                done = not missing or asked_again
                asked_again = True
                said = "Kept." if done else f"Still without a verdict: steps {', '.join(map(str, missing))}."
                if bad:
                    said += f" {bad} couldn't be read."
            elif len(looks) >= L.LOOKS_MAX:
                said = "Not shown: no looks left. Judge from what you've seen."
            else:
                said, image = _look(call["name"], call["args"], pictures, plain)
                if image:
                    looks.append(said)
                    shown += [{"type": "text", "text": said}, _image(image)]
            messages.append(ToolMessage(content=said, tool_call_id=call["id"]))
        if shown:
            messages.append(HumanMessage(content=shown))
        elif not answer.tool_calls:
            messages.append(HumanMessage("Call judge_actions with your verdicts."))
        if done:
            break
    verdicts, notes = L.check_verdicts(list(given.values()), stretch.steps, len(pictures))
    messages.append(HumanMessage(L.WRITE + "\n" + L.verdicts_text(verdicts)))
    written = invoke_private(writer, messages)
    _count(tokens, written)
    call = next((c for c in written.tool_calls if c["name"] == "write_review"), None)
    if call is None:
        raise ValueError(f"the review wasn't written: {written.response_metadata or written.content!r}"[:2000])
    try:
        review = L.Review.model_validate(call["args"])
    except ValidationError as exc:
        raise ValueError(f"the review couldn't be read: {exc}") from exc
    review.tallies = L.tallies(verdicts)
    notes += L.check_changes(review, verdicts)
    return Looked(review, verdicts, notes, looks, changed, calls + 1, tokens, looker_tokens)
