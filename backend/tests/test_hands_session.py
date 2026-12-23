"""The owner's session of 2026-12-21 (Whistler route, then Spotify), replayed on a fake phone with her model's choices
scripted (PLAN_RELIABLE_HANDS.md step 5). What's checked is the plumbing around her choices: what each wake lets her
do, what her own actions count as, and what she's shown. ``scripts/hands_eval.py`` runs the same with real models.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import redis

from app.ai.tools import phone as tools
from app.services import mind_phone, phone_look, phone_state, presence, promise_conditions
from fake_phone import FakeSpotify, Song, install

ALBUM = [Song("Breathe", "Telepopmusik", 200), Song("Lost", "Frank Ocean", 230), Song("Ivy", "Frank Ocean", 250)]
BYE = Song("bye", "Ariana Grande", 165)


@pytest.fixture
def phone(monkeypatch):
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("Set TEST_REDIS_URL to exercise real Redis")
    with redis.from_url(url) as client:
        monkeypatch.setattr(presence, "_client", lambda: client)
        monkeypatch.setattr(promise_conditions, "_client", lambda: client)
        user = uuid.uuid4()
        fake = FakeSpotify(user, list(ALBUM), index=1)
        fake.sent = install(monkeypatch, fake)
        yield fake
        for key in client.scan_iter(f"*{user}*"):
            client.delete(key)


def _media_key(fake, *, on_wake: bool, owner: bool = True):
    built = tools.build_phone_tools(fake.user_id, uuid.uuid4(), own_turn=on_wake and not owner, on_wake=on_wake)
    [action] = [t for t in built if t.name == "phone_action"]
    return lambda command: asyncio.run(action.ainvoke({"action": "media_control", "command": command}))


def test_press_previous_twice_quickly_on_a_come_back_goes_back_a_track(phone, monkeypatch):
    """14:14:04 / 14:14:27: two presses 23 s apart restarted the song twice. Two calls in one turn go back."""
    monkeypatch.setattr(tools, "PLAYING_WAIT_SECONDS", 0.5)
    phone.play_for(60)  # well into "Lost"
    press = _media_key(phone, on_wake=True)
    first = press("previous")
    assert 'Now: "Lost"' in first and "at 0:00" in first  # she reads that it restarted, not guessed
    second = press("previous")
    assert 'Now: "Breathe"' in second and phone.now.title == "Breathe"
    assert phone.pressed == ["previous", "previous"]


def test_her_own_next_never_wakes_her_to_press_next_again(phone):
    """14:49:37-14:49:55: her own Next changed the media, which woke her again: four Nexts in 13 s."""
    press = _media_key(phone, on_wake=True)
    press("next")
    state = phone_state.read(phone.user_id)
    assert mind_phone.own(phone.user_id, state, ["media"])  # the change is hers: it meets no condition
    phone.play_for(phone.now.seconds + 1)  # the song she skipped to ends by itself, much later
    assert not mind_phone.own(phone.user_id, phone_state.read(phone.user_id), ["media"])


def test_after_this_one_play_bye_nothing_pressed_until_it_ends(phone):
    """"After this one, play X": queued; the song ending plays it; nothing pressed in between."""
    phone.queue.append(BYE)
    phone.report()
    phone.play_for(30)
    assert phone.pressed == [] and phone.now.title == "Lost"
    phone.play_for(phone.now.seconds)
    assert phone.now.title == "bye" and phone.pressed == []
    assert not mind_phone.own(phone.user_id, phone_state.read(phone.user_id), ["media"])  # a real condition met


def test_a_media_key_says_whats_queued_next_when_the_phone_shares_it(phone, monkeypatch):
    monkeypatch.setattr(tools, "PLAYING_WAIT_SECONDS", 0.5)
    phone.queue.append(BYE)
    phone.report()
    answer = _media_key(phone, on_wake=True)("pause")
    assert "next in its queue: bye — Ariana Grande" in answer and "(paused" in answer


def test_nothing_is_pressed_from_a_wake_while_the_jophiel_app_is_in_front(phone):
    """14:14:53: on a look, taps were refused but key presses went through while the owner was typing."""
    phone.app_open = True
    answer = _media_key(phone, on_wake=True)("next")
    assert answer == tools.IN_FRONT and phone.pressed == []
    # On their own message, she still can.
    assert _media_key(phone, on_wake=False)("next").startswith("Done") and phone.pressed == ["next"]


def test_a_come_back_about_their_request_has_the_reply_turns_actions(phone):
    owner = tools.build_phone_tools(phone.user_id, uuid.uuid4(), own_turn=False, on_wake=True)
    quiet = tools.build_phone_tools(phone.user_id, uuid.uuid4(), own_turn=True)
    actions = {t.name: t for t in owner}["phone_action"].args_schema.model_json_schema()
    assert "open_app" in str(actions) and "play_music" in str(actions)
    assert "open_app" not in str({t.name: t for t in quiet}["phone_action"].args_schema.model_json_schema())
    assert phone_look.hands({"kind": "wake", "input": {"asked_by": "user"}})
