"""What was under her finger when she tapped the phone's picture (2026-11-29): a fact beside what she meant.

Her ``phone_tap_on`` says what she wants tapped ("the level 80 King portrait") and a pointing model finds where; her
``phone_tap_point`` / ``phone_tap_points`` give pixels. Neither said what was actually at the point, so a tap that
landed on the card next to the one she meant (the Warden for the King) or on rocky shore instead of grass looked the
same to her as one that landed right. Here a small square of the picture she tapped on (the one before the tap) is
cut around each point, with the point marked, and the screen caption model says in a few words what is there. It
runs while the phone taps, so she waits no longer, and its answer is one line in the tool's answer:

    Under your finger: 1) the level 60 Warden portrait; 2) clear green grass.

No comparison and no advice: code never judges whether it was what she meant; she reads her words beside it. Never
raises: a failure is no line. The crops go to the caption model's provider like her screen captions; nothing is kept.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import time
from pathlib import Path

from PIL import Image, ImageDraw, UnidentifiedImageError

from app.core.config import get_settings

log = logging.getLogger(__name__)

CROP_SHARE = 0.11  # of the picture's shorter side: about a card or a troop's footprint around the point
MIN_CROP = 96
DESCRIBED = 8  # points described per tap action (a batch of drops beyond that: the first ones)
TIMEOUT_SECONDS = 8.0
WORDS = 12
TRACE = Path("var/phone_under.jsonl")  # each call's timing and outcome, never the picture or what was said

PROMPT = """\
Each image is a small square cut from a phone screenshot (an app or a game), around the point where a finger \
tapped, marked with a magenta cross at the centre. For each, say in a few words what is exactly under the cross: \
the button, card, portrait, icon or ground it's on, with any number or label printed on it ("the level 60 \
portrait of a bearded hero in a blue cape", "clear green grass", "rocky shore at the water's edge", "the red \
area's edge"). Only what you see; no guess about what it's called in the app, no advice.
Answer one line per image, in order, as "1: ...", "2: ...", each under {words} words."""


def crops(jpeg_b64: str, points: list[tuple[int, int]], size: tuple[int, int] | None) -> list[str]:
    """Squares of the picture around each point (in the picture's pixels), centre marked, as JPEG base64."""
    try:
        image = Image.open(io.BytesIO(base64.b64decode(jpeg_b64))).convert("RGB")
    except (ValueError, UnidentifiedImageError, OSError):
        return []
    width, height = image.size
    sx, sy = (width / size[0], height / size[1]) if size else (1.0, 1.0)
    half = max(MIN_CROP, int(min(width, height) * CROP_SHARE)) // 2
    out = []
    for x, y in points[:DESCRIBED]:
        cx, cy = int(x * sx), int(y * sy)
        box = (max(0, cx - half), max(0, cy - half), min(width, cx + half), min(height, cy + half))
        if box[2] <= box[0] or box[3] <= box[1]:
            continue
        piece = image.crop(box).resize((256, 256))
        mx, my = (cx - box[0]) * 256 // max(1, box[2] - box[0]), (cy - box[1]) * 256 // max(1, box[3] - box[1])
        draw = ImageDraw.Draw(piece)
        draw.line((mx - 14, my, mx + 14, my), fill=(255, 0, 255), width=3)
        draw.line((mx, my - 14, mx, my + 14), fill=(255, 0, 255), width=3)
        buffer = io.BytesIO()
        piece.save(buffer, format="JPEG", quality=85)
        out.append(base64.b64encode(buffer.getvalue()).decode())
    return out


def parse(text: str, count: int) -> list[str]:
    """The model's "n: ..." lines, in order; a missing one is "?"."""
    found: dict[int, str] = {}
    for line in (text or "").splitlines():
        m = re.match(r"\s*(\d+)\s*[:.)-]\s*(.+)", line)
        if m:
            found[int(m.group(1))] = " ".join(m.group(2).split()[:WORDS + 4])
    return [found.get(i, "?") for i in range(1, count + 1)]


async def _ask(pieces: list[str]) -> str:
    from langchain_core.messages import HumanMessage

    from app.ai.agent import PRIVATE_RUN, get_chat_model
    from app.ai.messages import extract_text
    model = get_chat_model(get_settings().screen_caption_model).bind(max_tokens=40 * len(pieces) + 40)
    content: list[dict] = [{"type": "text", "text": PROMPT.format(words=WORDS)}]
    for i, piece in enumerate(pieces, 1):
        content.append({"type": "text", "text": f"Image {i}:"})
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + piece, "detail": "low"}})
    reply = await model.ainvoke([HumanMessage(content=content)], config=dict(PRIVATE_RUN))
    return extract_text(reply.content)


async def under(jpeg_b64: str | None, points: list[tuple[int, int]], size: tuple[int, int] | None,
                *, ask=None) -> str | None:
    """The line for her tool's answer, or None (no picture, or the model failed or took too long)."""
    if not jpeg_b64 or not points:
        return None
    started = time.monotonic()
    try:
        pieces = await asyncio.to_thread(crops, jpeg_b64, points, size)
        if not pieces:
            _trace(started, len(points), "no crop")
            return None
        said = parse(await asyncio.wait_for((ask or _ask)(pieces), timeout=TIMEOUT_SECONDS), len(pieces))
    except Exception as exc:  # noqa: BLE001 - she goes without the line this time
        log.warning("phone_under: describing the tapped points failed", exc_info=True)
        _trace(started, len(points), f"failed: {type(exc).__name__}")
        return None
    _trace(started, len(points), "said" if any(s != "?" for s in said) else "unreadable")
    line = "; ".join(f"{i}) {s}" for i, s in enumerate(said, 1)) if len(said) > 1 else said[0]
    more = f" (the first {DESCRIBED} of {len(points)})" if len(points) > DESCRIBED else ""
    return f"Under your finger{more}: {line}."


def _trace(started: float, points: int, outcome: str) -> None:
    try:
        TRACE.parent.mkdir(parents=True, exist_ok=True)
        with TRACE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.time(), "points": points, "outcome": outcome,
                                "ms": round((time.monotonic() - started) * 1000)}) + "\n")
    except OSError:
        pass
