"""What was under her finger (app/ai/tools/phone_under.py): cut around each tapped point, said by a model (faked)."""
from __future__ import annotations

import asyncio
import base64
import io

from PIL import Image

from app.ai.tools import phone_under
from app.ai.tools.phone_control import _below_first


import pytest


@pytest.fixture(autouse=True)
def _no_trace(monkeypatch, tmp_path):
    monkeypatch.setattr(phone_under, "TRACE", tmp_path / "under.jsonl")


def _picture(w=1600, h=720) -> str:
    image = Image.new("RGB", (w, h), (40, 160, 60))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG")
    return base64.b64encode(buffer.getvalue()).decode()


def test_each_point_is_cut_out_and_said_in_order():
    seen = []

    async def ask(pieces):
        seen.append(len(pieces))
        return "1: the level 60 Warden portrait\n2: clear green grass"

    line = asyncio.run(phone_under.under(_picture(), [(909, 633), (5, 5)], (1600, 720), ask=ask))
    assert seen == [2]
    assert line == "Under your finger: 1) the level 60 Warden portrait; 2) clear green grass."
    one = asyncio.run(phone_under.under(_picture(), [(909, 633)], (1600, 720),
                                        ask=lambda p: _async("1: the Attack button")))
    assert one == "Under your finger: the Attack button."


def test_a_long_batch_says_the_first_ones_and_a_failure_is_no_line():
    many = [(100 + i * 50, 300) for i in range(12)]
    line = asyncio.run(phone_under.under(_picture(), many, (1600, 720),
                                         ask=lambda p: _async("\n".join(f"{i}: grass" for i in range(1, 9)))))
    assert line.startswith(f"Under your finger (the first {phone_under.DESCRIBED} of 12):")

    async def broken(pieces):
        raise RuntimeError("down")

    assert asyncio.run(phone_under.under(_picture(), [(1, 1)], (1600, 720), ask=broken)) is None
    assert asyncio.run(phone_under.under(None, [(1, 1)], (1600, 720))) is None
    assert phone_under.parse("1: a\n3: c", 3) == ["a", "?", "c"]


def test_the_line_never_becomes_the_first_line_a_record_keeps():
    text = "Phone screen s5: Clash of Clans in front.\n1. ..."
    assert _below_first(text, "Under your finger: grass.").split("\n")[:2] == [
        "Phone screen s5: Clash of Clans in front.", "Under your finger: grass."]
    assert _below_first(text, None) == text


async def _async(value):
    return value
