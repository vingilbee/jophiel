"""What changed after a swipe (app/ai/tools/phone_changed.py): said by a model (faked) from the two pictures alone."""

import asyncio
import base64
import io

import pytest
from PIL import Image

from app.ai.tools import phone_changed


@pytest.fixture(autouse=True)
def _trace(monkeypatch, tmp_path):
    monkeypatch.setattr(phone_changed, "TRACE", tmp_path / "changed.jsonl")


def _picture(color="green", size=(1600, 720)) -> str:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="JPEG")
    return base64.b64encode(out.getvalue()).decode()


MARKS = [{"swipe": [1080, 160, 750, 45]}]


def test_it_says_what_changed_from_the_two_screens_and_the_part_around_the_fingers():
    seen = {}

    async def ask(did, images):
        seen.update(did=did, images=len(images))
        return "A strip of crops\n is gone."

    line = asyncio.run(phone_changed.changed(_picture(), _picture("brown"), "swiped", MARKS, ask=ask))
    assert line == phone_changed.LINE.format(said="A strip of crops is gone.")
    assert seen == {"did": "swiped", "images": 2}


def test_no_line_when_it_fails_is_slow_or_a_picture_is_missing(monkeypatch):
    async def broken(did, images):
        raise RuntimeError("no")

    async def slow(did, images):
        await asyncio.sleep(5)

    monkeypatch.setattr(phone_changed, "TIMEOUT_SECONDS", 0.05)
    assert asyncio.run(phone_changed.changed(_picture(), _picture(), "swiped", MARKS, ask=broken)) is None
    assert asyncio.run(phone_changed.changed(_picture(), _picture(), "swiped", MARKS, ask=slow)) is None
    assert asyncio.run(phone_changed.changed(None, _picture(), "swiped", MARKS, ask=broken)) is None


def test_a_turned_phone_still_gets_the_whole_screens():
    async def ask(did, images):
        return str(len(images))

    line = asyncio.run(phone_changed.changed(_picture(), _picture(size=(720, 1600)), "swiped", MARKS, ask=ask))
    assert line.endswith("1")
