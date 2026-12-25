"""The chatbot agent: a LangGraph ReAct agent over OpenAI (via langchain-openai).

This builds the **orchestrator** — the agent the user actually talks to. It
holds no toolset tools of its own. Each MCP toolset is fronted by a specialist
sub-agent, and the orchestrator gets one tool per specialist (see
``app.ai.subagents``); those are assembled per turn in ``chat.py``, since they
close over MCP sessions scoped to a single request.

``BASE_TOOLS`` is for genuinely static tools — no per-user state, no session.
Add a ``@tool``-decorated function and the ReAct loop picks it up. Anything
needing credentials or a connection belongs in a toolset, not here.

The model client is cached, since the provider HTTP client is the expensive
part. The graph is only cached for the no-extra-tools case — compiling a small
ReAct graph is cheap, and caching graphs that close over a per-request MCP
session would hand later turns a dead connection.
"""
from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from typing import Any

import httpx
from langchain_openai import ChatOpenAI
from langchain_core.tools import BaseTool
from langchain_core.messages import ToolMessage
from langgraph.prebuilt import create_react_agent

from app.ai import openai_http
from app.core.config import get_settings

# Tools available to every user regardless of what they've connected.
BASE_TOOLS: list[Any] = []


# Her own loop: a call that sends nothing for this long is stuck, not thinking. Of some 900 calls the slowest first
# word took 23 s; one that hung on a walk (2026-12-25) held her up for 4 minutes, with OpenAI's default at 10.
STALL_SECONDS = 45.0


def supports_reasoning_controls(model: str) -> bool:
    """Model families that accept ``reasoning_effort`` (others reject it)."""
    return model.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4"))


@lru_cache
def get_chat_model(model: str | None = None, reasoning: str | None = None,
                   max_tokens: int | None = None, stall_seconds: float | None = None) -> ChatOpenAI:
    """The OpenAI chat model. Streaming is driven by calling ``.astream``.

    ``model`` overrides ``settings.chat_model`` — voice turns pass a faster
    model, since time-to-first-token is invisible when you're reading a reply
    and very visible when you're waiting to hear one. Cached per model id.

    ``reasoning``: an effort for a model that reasons while it uses tools (her desktop turns), on the Responses
    API; None: ``settings.chat_reasoning_effort`` on Chat Completions. Sampling parameters are intentionally left
    at provider defaults. ``max_tokens``: the output limit (reasoning included); None: ``settings.chat_max_tokens``.
    ``stall_seconds``: a call silent for this long is given up, and tried once more if nothing had come yet. Only for
    calls that stream: one that doesn't is silent until it's whole (reviewers, the planner: OpenAI's own limits).
    """
    settings = get_settings()
    model_id = model or settings.chat_model
    kwargs: dict[str, Any] = {
        "model": model_id,
        "max_tokens": max_tokens or settings.chat_max_tokens,
        # Token usage on streamed replies too (input, cached, output): app/ai/loop_timing.py reads it.
        "stream_usage": True,
    }
    # Reasoning-capable models (e.g. gpt-6-luna) would otherwise think for
    # seconds before the first word; conversation wants the quick reply.
    if reasoning and supports_reasoning_controls(model_id):
        # A model that thinks while it uses tools (her desktop turns): Chat Completions refuses function tools with
        # reasoning for these models, so this goes through the Responses API. Its reasoning comes back encrypted
        # and is passed back with the next call (nothing stored at OpenAI), so what she thought at one step is
        # still hers at the next.
        kwargs.update(use_responses_api=True, reasoning={"effort": reasoning},
                      include=["reasoning.encrypted_content"], store=False)
    elif settings.chat_reasoning_effort and supports_reasoning_controls(model_id):
        kwargs["reasoning_effort"] = settings.chat_reasoning_effort
    if settings.openai_api_key:
        kwargs["api_key"] = settings.openai_api_key
    # Connections kept between turns (and per event loop): app/ai/openai_http.py.
    kwargs["http_client"] = openai_http.sync_client()
    kwargs["http_async_client"] = openai_http.async_client()
    if stall_seconds:
        kwargs.update(timeout=httpx.Timeout(stall_seconds, connect=5.0), stream_chunk_timeout=stall_seconds,
                      max_retries=1)
    return ChatOpenAI(**kwargs)


PRIVATE_RUN = {"callbacks": [], "tags": ["nostream"]}


def invoke_private(runnable, messages):
    """Run a check model (a verdict, never her words) detached from the turn it is called in: no inherited
    callbacks, and tagged so LangGraph's message stream never carries its output to the user's transcript or
    speech. Its result reaches only the code that called it (and the diagnostic trace that code keeps)."""
    return runnable.invoke(messages, config=dict(PRIVATE_RUN))


def allowed_tools(chat_model: ChatOpenAI, names: Sequence[str], mode: str = "auto") -> dict:
    """OpenAI's ``tool_choice`` that lets the model call only ``names`` of the tools it's shown (either API);
    ``mode`` "required": it must call one of them."""
    if getattr(chat_model, "use_responses_api", False):
        return {"type": "allowed_tools", "mode": mode, "tools": [{"type": "function", "name": n} for n in names]}
    return {"type": "allowed_tools", "allowed_tools": {
        "mode": mode, "tools": [{"type": "function", "function": {"name": n}} for n in names]}}


def build_agent(extra_tools: Sequence[BaseTool] = (), model: str | None = None, pre_model_hook=None,
                reasoning: str | None = None, hands: frozenset[str] = frozenset(),
                hands_reasoning: str | None = None, hands_model: str | None = None,
                shown_only: frozenset[str] = frozenset()):
    """Compile a ReAct agent over the base tools plus any per-request ones.

    ``extra_tools`` is normally the set of sub-agent delegation tools built for
    this turn. ``pre_model_hook`` changes what each model call reads (her desktop
    tools use it to show her their screenshots).

    ``hands`` / ``hands_reasoning`` / ``hands_model``: once a tool named in ``hands`` has answered in this turn (her
    hands on the phone screen), every later model call runs on ``hands_model`` (None: the turn's own) and thinks at
    ``hands_reasoning`` first; before that, a turn that only talks stays on the turn's model. ``reasoning`` already
    set for the whole turn wins over ``hands_reasoning``, never over ``hands_model``.

    ``shown_only``: names among ``extra_tools`` she sees listed, in their place, but can't call (OpenAI's
    ``allowed_tools``): a wake lists what a reply turn has, so OpenAI's prompt cache, which reads the tools first,
    carries over between them. They never reach the tool runner.
    """
    shown = [*BASE_TOOLS, *extra_tools]
    tools = [t for t in shown if t.name not in shown_only]
    callable_ = [t.name for t in tools]

    def bound(chat_model: ChatOpenAI):
        if not shown_only:
            return chat_model.bind_tools(shown)
        return chat_model.bind_tools(shown, tool_choice=allowed_tools(chat_model, callable_))

    def loop_model(name: str | None, effort: str | None) -> ChatOpenAI:
        return get_chat_model(name, effort, stall_seconds=STALL_SECONDS)

    if not hands or not (hands_model or (hands_reasoning and not reasoning)):
        if not shown_only:
            return create_react_agent(loop_model(model, reasoning), tools=tools, pre_model_hook=pre_model_hook)
        only = bound(loop_model(model, reasoning))
        return create_react_agent(lambda state, runtime: only, tools=tools, pre_model_hook=pre_model_hook)
    quick = bound(loop_model(model, reasoning))
    thinking = bound(loop_model(hands_model or model, reasoning or hands_reasoning))

    def choose(state, runtime):
        used = any(isinstance(m, ToolMessage) and m.name in hands for m in state["messages"])
        return thinking if used else quick

    return create_react_agent(choose, tools=tools, pre_model_hook=pre_model_hook)


@lru_cache
def get_agent(model: str | None = None):
    """The agent for users with no specialists available. Cached per model."""
    return build_agent(model=model)
