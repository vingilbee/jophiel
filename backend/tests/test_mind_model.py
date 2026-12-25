"""Her mind's model (option 3, 2026-12-21): terra on typed messages and wakes, voice and nudges keep theirs, but voice
while she guides a trip (2026-12-24)."""
import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app.ai import chat as ai_chat
from app.ai.context import AgentRuntimeContext
from app.core.config import get_settings


@pytest.fixture
def built(monkeypatch):
    settings = get_settings().model_copy(update={"redis_url": "redis://unused", "mind_model": "terra-x",
                                                 "voice_chat_model": "luna-voice", "chat_model": "luna-x"})
    monkeypatch.setattr(ai_chat, "get_settings", lambda: settings)
    monkeypatch.setattr(ai_chat, "build_server_config", lambda connections: {})
    seen = {}

    def agent(tools, **kwargs):
        seen.update(model=kwargs.get("model"), reasoning=kwargs.get("reasoning"))
        return set()

    monkeypatch.setattr(ai_chat, "build_agent", agent)
    monkeypatch.setattr(ai_chat, "get_agent", lambda model=None: seen.update(model=model) or set())
    return seen


def _run(context):
    async def go():
        async with ai_chat._orchestrator_for(context):
            pass
    asyncio.run(go())


def _context(**kw):
    from app.services.mind_turn import Evaluation

    user, conversation = uuid.uuid4(), uuid.uuid4()
    mind = Evaluation(user_id=user, conversation_id=conversation, request_id=uuid.uuid4(),
                      reason=kw.pop("reason", "user_message"))
    return AgentRuntimeContext(user, conversation_id=conversation, turn_id=uuid.uuid4(), mind=mind, **kw)


def test_typed_messages_and_wakes_run_on_her_mind_model(built):
    _run(_context())
    assert built["model"] == "terra-x"
    _run(_context(wake="due", reason="due"))
    assert built["model"] == "terra-x"


def test_voice_nudges_and_overrides_keep_theirs(built):
    _run(_context(voice=True))
    assert built["model"] == "luna-voice"
    _run(_context(model_override="cheap"))
    assert built["model"] == "cheap"
    _run(AgentRuntimeContext(uuid.uuid4(), conversation_id=uuid.uuid4(), turn_id=uuid.uuid4()))
    assert built["model"] is None  # not her mind (a specialist's or tool's own run): chat_model


def test_specialists_on_a_voice_turn_keep_the_everyday_model(built, monkeypatch):
    given = []

    async def load(config, specs, model, queue=None):
        given.append(model)
        return []

    monkeypatch.setattr(ai_chat, "build_server_config", lambda connections: {"any": {}})
    monkeypatch.setattr(ai_chat, "subagents_for", lambda servers: [SimpleNamespace(requires=())])
    monkeypatch.setattr(ai_chat, "_load_subagent_tools", load)
    for context in (_context(voice=True), _context(), _context(voice=True, model_override="cheap")):
        _run(context)
    assert given == ["luna-x", None, "cheap"]


def test_voice_runs_on_her_mind_model_while_she_guides_a_trip(built, monkeypatch):
    context = _context(voice=True)
    context.mind.trip_step = 0  # guiding, Maps' first step still to come
    built["reasoning"] = None
    _run(context)
    assert built["model"] == "terra-x" and built["reasoning"] is None  # quick all the same: no thinking first
    override = _context(voice=True, model_override="cheap")
    override.mind.trip_step = 3
    _run(override)
    assert built["model"] == "cheap"
    without = ai_chat.get_settings().model_copy(update={"mind_model": None})
    monkeypatch.setattr(ai_chat, "get_settings", lambda: without)
    _run(context)
    assert built["model"] == "luna-voice"
