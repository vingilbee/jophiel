"""Her tool calls kept short (app/ai/tool_record.py) and shown on the reply they belong to in her history."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from app.ai import tool_record as R
from app.db.models import MindEvaluation
from app.services import chat as chat_service
from db_support import create_conversation, create_user, database, db_env  # noqa: F401


def test_an_entry_keeps_main_arguments_and_the_answers_first_line():
    e = R.entry("get_route", {"destination": "4315 Northlands Blvd", "mode": "walk", "origin_saved_place": False},
                "Walk 5 min, 368 m\nTurn left on Main St")
    assert e == {"tool": "get_route", "args": "destination=4315 Northlands Blvd, mode=walk",
                 "result": "Walk 5 min, 368 m"}


def test_what_she_types_and_message_words_are_never_kept():
    assert R.args_of("phone_type", {"n": 3, "text": "my password"}) is None
    assert R.args_of("reply_notification", {"notification": "n1", "text": "see you at 5"}) == "notification=n1"
    assert R.entry("read_phone_conversation", {"notification": "n1"}, "Anna: the code is 1234")["result"] == ""


def test_arguments_cut_off_mid_stream_are_not_guessed():
    assert R.args_of("get_route", '{"destination": "43') is None
    assert R.args_of("get_route", '{"destination": "Home"}') == "destination=Home"


def test_repeats_fold_and_a_long_turn_stays_short():
    taps = [{"tool": "phone_tap", "result": f"Tapped {i}"} for i in range(8)]
    line = R.line([{"tool": "read_phone_screen", "result": "Spotify, screen s1"}, *taps])
    assert line == "read_phone_screen (Spotify, screen s1); phone_tap ×8, last: Tapped 7"
    many = [{"tool": f"tool_{i}", "args": "x=" + "y" * 50, "result": "z" * 100} for i in range(20)]
    long = R.line(many)
    assert len(long) < R.LINE_CHARS + 40 and long.endswith("more calls")


def test_her_history_shows_her_tools_on_the_reply_they_belong_to(db_env):  # noqa: F811
    with db_env.db() as db:
        user = create_user(db)
        conversation = create_conversation(db, user)
        asked = chat_service.add_message(db, conversation=conversation, role="user", content="how far is it",
                                         turn_id=uuid.uuid4())
        turn = uuid.uuid4()
        reply = chat_service.add_message(db, conversation=conversation, role="assistant", content="5 min, 370 m",
                                         turn_id=turn)
        db.add(MindEvaluation(user_id=user.id, conversation_id=conversation.id, turn_id=turn, reason="user_message",
                              outcome="said", delivery="delivered", tools=["get_route"],
                              assistant_message_id=reply.id, started_at=datetime.now(timezone.utc),
                              finished_at=datetime.now(timezone.utc),
                              actions=[R.entry("get_route", {"destination": "4315 Northlands Blvd", "mode": "walk"},
                                               "Walk 5 min, 368 m")]))
        db.commit()
        history = chat_service.get_history(db, conversation=conversation, records=True, zone="UTC",
                                           current_message_id=asked.id)
        reply = [t for t in history if t["role"] == "assistant"][0]
        assert reply["content"] == "5 min, 370 m"  # never in her words
        assert ("your tools: get_route (destination=4315 Northlands Blvd, mode=walk; Walk 5 min, 368 m)."
                in reply["marker"])
        user_turn = [t for t in history if t["role"] == "user"][0]
        assert "your tools" not in user_turn["marker"]


def test_streamed_arguments_are_found_whatever_ids_the_pieces_carry():
    """Seen with real models 2026-12-21: the Responses API's pieces carry a different id each, so nothing was kept."""
    from langchain_core.messages import AIMessageChunk

    from app.ai.chat import _ToolArgs

    calls, step = _ToolArgs(), ("agent:x", 2)
    calls.add(AIMessageChunk(content="", id="lc_run--a", tool_call_chunks=[
        {"name": "phone_action", "args": "", "id": "call_1", "index": 0}]), step)
    calls.add(AIMessageChunk(content="", id="lc_run--b", tool_call_chunks=[
        {"name": None, "args": '{"action": "media_control", "command": "next"}', "id": None, "index": 0}]), step)
    raw = calls.of("call_1")
    assert raw == {"action": "media_control", "command": "next"}
    kept = R.kept([{"tool": "phone_action", "args": R.args_of("phone_action", raw), "result": "Done"}])
    assert kept == [{"tool": "phone_action", "result": "Done", "args": "action=media_control, command=next"}]
