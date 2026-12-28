"""Chat entrypoints: stream or await a chatbot response for a given user.

These are the functions route handlers call. They take a plain message history
(role/content dicts — easy to validate with Pydantic) plus the runtime context,
and handle conversion to LangChain messages and prompt assembly internally.

Shape of a turn
---------------
The agent the caller ends up talking to is an **orchestrator** holding one tool
per available specialist, not the toolset tools themselves. Assembling it is
this module's job because it depends on the *call*, not on the agent
definition: which MCP servers this user has, and sessions that must open before
the run and close after it.

    context ──► connections ──► MCP server config ──► tools, per server
                                                          │
                                    sub-agent tools ◄─────┘
                                            │
                                       orchestrator

Users with nothing available skip all of it and get the cached, tool-less agent.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.sessions import create_session
from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool
from mcp.types import Tool as MCPTool

from app.ai.agent import build_agent, get_agent
from app.ai.context import AgentRuntimeContext
from app.ai.mcp_registry import build_server_config
from app.ai.messages import ChatTurn, extract_text, to_lc_messages
from app.ai.loop_timing import LoopTimer
from app.ai.phone_usage import UsageMeter
from app.ai.prompts import build_prompt_parts
from app.ai.subagents import SUBAGENT_TAG, build_subagent_tool, subagents_for
from app.ai.subagents.registry import SubAgentSpec
from app.ai.tools.macrovision import macrovision_mcp_url, mint_scope_token
from app.ai.tools.attachments import build_attachment_tools
from app.ai.tools.web import build_web_tools
from app.ai.tools.photos import build_photo_tools
from app.ai.tools.desktop import build_desktop_tools
from app.ai.tools.guidance import build_guidance_tools
from app.ai.tools.desktop_control import build_desktop_control_tools, screenshot_hook
from app.ai.tools.desktop_control.tools import RECURSION_LIMIT as DESKTOP_RECURSION_LIMIT
from app.ai.tools.security import build_security_tools
from app.ai.tools.memory import build_memory_tools
from app.ai.tools.memory.recall import build_recall_tools
from app.ai.tools.mind import build_mind_tools
from app.ai.tools.phone import build_exchange_tools, build_people_tools, build_phone_tools, build_reply_tools
from app.ai.tools.phone_control import SCREEN_TOOLS as PHONE_SCREEN_TOOLS
from app.ai.tools.phone_control import build_phone_control_tools
from app.ai.tools.screen import build_look_at_screen
from app.ai import tool_record
from app.ai.delivery import Notes, words_only
from app.core.config import get_settings
from app.services.phone_control import record_line as phone_control_record_line

logger = logging.getLogger(__name__)


def _resolve_connections(context: AgentRuntimeContext) -> dict[str, dict]:
    """Map this turn's live integrations to the secrets each MCP server needs.

    One `if` per toolset — but it only produces data, so nothing here opens a
    session or can leave one dangling.
    """
    settings = get_settings()
    connections: dict[str, dict] = {}
    if settings.drive_tools_enabled and context.drive_access_token:
        connections["drive"] = {
            "access_token": context.drive_access_token,
            "user_id": str(context.user_id),
            "openai_api_key": getattr(settings, "openai_api_key", None) or "",
            "image_model": getattr(settings, "slide_image_model", "gpt-image-2"),
            "public_image_base": getattr(settings, "slide_image_public_base_url", None) or "",
            "image_signing_key": getattr(settings, "google_token_encryption_key", None) or "",
            "asset_store_dir": getattr(settings, "asset_store_dir", "var/assets"),
            "image_store_dir": getattr(settings, "image_store_dir", "var/images"),
        }

    if settings.gmail_tools_enabled and context.gmail_connected:
        connections["gmail"] = {"access_token": context.gmail_access_token}

    if context.macrovision_enabled:
        # Mounted in this same process, so this is a loopback call; the scope
        # token is what tells the server whose images it may touch.
        connections["macrovision"] = {
            "url": macrovision_mcp_url(),
            "scope_token": mint_scope_token(context.user_id),
        }

    if context.blender_enabled:
        connections["blender"] = {
            "user_id": str(context.user_id),
            "host": settings.blender_bridge_host,
            "port": str(settings.blender_bridge_port),
        }

    # future integrations follow the same pattern:
    # if settings.salesforce_tools_enabled and context.salesforce_connected:
    #     connections["salesforce"] = {"access_token": ..., "instance_url": ...}

    return connections


# What each MCP server offers, listed once per process. A server's tool list is fixed in its code, but listing it
# means starting it (a stdio server is a new process: ~0.7-0.9 s each) — on every turn, before her first word, even
# when she never delegates. The tools are rebuilt per turn over this turn's connection (fresh tokens), and each
# call opens its own session over it, exactly as before.
_MCP_TOOL_DEFINITIONS: dict[str, list[MCPTool]] = {}


async def _server_tools(name: str, connection: dict) -> list[BaseTool]:
    definitions = _MCP_TOOL_DEFINITIONS.get(name)
    if definitions is None:
        async with create_session(connection) as session:
            await session.initialize()
            definitions, cursor = [], None
            for _ in range(100):  # pages
                page = await session.list_tools(cursor=cursor)
                definitions.extend(page.tools or [])
                cursor = page.nextCursor
                if not cursor:
                    break
        _MCP_TOOL_DEFINITIONS[name] = definitions
    return [convert_mcp_tool_to_langchain_tool(None, definition, connection=connection, server_name=name)
            for definition in definitions]


async def prime_tool_definitions() -> None:
    """List every enabled specialist server's tools once, before the first turn needs them (the chat worker's
    warm-up). Placeholder credentials: listing reads no account. A server that won't list now is listed on the
    first turn that has it, as before."""
    import uuid

    settings = get_settings()
    connections: dict[str, dict] = {}
    if settings.macrovision_tools_enabled:
        connections["macrovision"] = {"url": macrovision_mcp_url(), "scope_token": mint_scope_token(uuid.uuid4())}
    if settings.gmail_tools_enabled:
        connections["gmail"] = {"access_token": "listing-only"}
    if settings.drive_tools_enabled:
        connections["drive"] = {key: "" for key in ("openai_api_key", "image_model", "public_image_base",
                                                    "image_signing_key")} | {
            "access_token": "listing-only", "user_id": "listing-only",
            "asset_store_dir": getattr(settings, "asset_store_dir", "var/assets"),
            "image_store_dir": getattr(settings, "image_store_dir", "var/images")}
    config = build_server_config(connections)
    results = await asyncio.gather(*(_server_tools(name, config[name]) for name in config), return_exceptions=True)
    for name, result in zip(config, results):
        if isinstance(result, BaseException):
            logger.info("Specialist %r not listed at start (%s); its first turn lists it.", name, result)


async def _load_subagent_tools(
    server_config: dict[str, dict],
    specs: Sequence[SubAgentSpec],
    model: str | None,
    queue: asyncio.queue | None = None
) -> list[BaseTool]:
    """Load each server's tools and wrap the specs that own them.

    Tools are loaded **per server** rather than in one pool: a sub-agent must
    get its own toolset and nobody else's, which is the whole point of the
    split. A server that won't start drops just its sub-agent — the rest of the
    turn proceeds, matching how Gmail already degrades.
    """
    tools_by_server: dict[str, list[BaseTool]] = {}
    loaded = await asyncio.gather(*(_server_tools(name, server_config[name]) for name in server_config),
                                  return_exceptions=True)
    for name, result in zip(server_config, loaded):
        if isinstance(result, BaseException):
            logger.error("Could not load MCP tools for %r; skipping it.", name, exc_info=result)
        else:
            tools_by_server[name] = result

    subagent_tools: list[BaseTool] = []
    for spec in specs:
        tools = [tool for server in spec.servers for tool in tools_by_server.get(server, [])]
        if not tools:
            logger.warning("No tools loaded for the %s sub-agent; skipping it.", spec.name)
            continue
        subagent_tools.append(build_subagent_tool(spec, tools, model=model, queue=queue))
    return subagent_tools


CACHE_POINT = {"mode": "explicit"}


def _cache_point(message: BaseMessage) -> BaseMessage:
    """Mark the end of ``message`` as a place OpenAI's prompt cache may write to and read from.

    OpenAI reuses a cached prefix only where a request ends at a cache breakpoint: its latest user message, the end of
    the opening system block, or one marked like this (measured 2026-12-21 on terra: two typed turns sharing ~10k
    tokens of tools and standing prompt cached 0, because the earlier turn wrote only at its own last message, right
    after a moment the next turn no longer has). The standing prompt and the history's newest points are marked
    (``_cache_points``), so the next turn finds a write where its own prefix still matches: only the moment and the
    newest exchange are sent fresh.
    An assistant turn's text isn't marked (her replies come back as output items, which take no breakpoint).
    """
    if isinstance(message, AIMessage):
        return message
    content = message.content
    if isinstance(content, str):
        if not content:
            return message
        blocks: list = [{"type": "text", "text": content, "prompt_cache_breakpoint": CACHE_POINT}]
    else:
        blocks = list(content)
        at = next((i for i in range(len(blocks) - 1, -1, -1)
                   if isinstance(blocks[i], dict) and blocks[i].get("type") == "text"), None)
        if at is None:
            return message
        blocks[at] = {**blocks[at], "prompt_cache_breakpoint": CACHE_POINT}
    return message.model_copy(update={"content": blocks})


def _cache_points(earlier: list[BaseMessage]) -> list[BaseMessage]:
    """The history with its last user message marked (``_cache_point``). The next turn's request still holds that
    message with everything before it unchanged, and OpenAI looks up earlier user messages' ends by itself, so it
    reads back through here: only the newest exchange, the moment and what this evaluation answers are sent fresh.
    (A request writes at most four: this, the standing prompt, the day's older messages and the implicit one at the
    message it answers.)
    """
    marked = list(earlier)
    at = next((i for i in range(len(marked) - 1, -1, -1) if isinstance(marked[i], HumanMessage)), None)
    if at is not None:
        marked[at] = _cache_point(marked[at])
    return marked


def _build_inputs(
    messages: Sequence[ChatTurn],
    context: AgentRuntimeContext,
    specs: Sequence[SubAgentSpec],
) -> dict[str, Any]:
    standing, moment = build_prompt_parts(context, list(specs))
    if context.mind is not None:
        context.mind.prompt = f"{standing}\n{moment}"  # the evaluation's record keeps exactly what she read
    # Standing prompt, the conversation so far, then this evaluation's moment right before what it answers: the
    # request opens with the same text from one turn to the next, so OpenAI's prompt cache serves the standing
    # prompt and the history (services/chat.get_history keeps the window's start in place for several turns).
    earlier, last = list(messages[:-1]), list(messages[-1:])
    # The day's older messages (services/chat._earlier_today) only ever grow at their end, while the newest ones are
    # reworded when the window moves: a cache point of their own, so a move sends only the newest again.
    day = [m for m in earlier if m.get("earlier")]
    lc_messages: list[BaseMessage] = [
        _cache_point(SystemMessage(standing)),
        *_cache_points(to_lc_messages(day)),
        *_cache_points(to_lc_messages(earlier[len(day):])),
        SystemMessage(moment),
        *to_lc_messages(last),
    ]
    if context.game_picture is not None and lc_messages and isinstance(lc_messages[-1], HumanMessage):
        # Her game as the user saw it when they spoke, on the in-flight message
        # only (never persisted): she sees it without a tool round trip.
        last = lc_messages[-1]
        said = [{"type": "text", "text": last.content}] if isinstance(last.content, str) else list(last.content)
        lc_messages[-1] = HumanMessage(content=[
            *said,
            {"type": "text", "text": context.game_picture_note or "[Your game when the user spoke.]"},
            {"type": "image_url", "image_url": {
                "url": "data:image/jpeg;base64," + base64.b64encode(context.game_picture).decode(),
                "detail": "low"}},
        ])
    return {"messages": lc_messages}


@asynccontextmanager
async def _orchestrator_for(context: AgentRuntimeContext, queue: asyncio.Queue | None = None):
    """Yield ``(agent, specs)`` for this user's turn (``_assemble``); when the turn ends, however it ends, her use of
    the phone screen this turn is finished (control off, its one chat line: app/ai/tools/phone_control.py)."""
    try:
        async with _assemble(context, queue) as built:
            yield built
        if context.phone_control is not None:
            # Her run ended by itself (not stopped, not failed): only such a turn looks at the phone again.
            context.phone_control.answered = True
    finally:
        if context.phone_control is not None:
            context.phone_control.finish()


def voice_model(context: AgentRuntimeContext) -> str | None:
    """The model a voice turn talks with: ``voice_chat_model``, but her mind's own while she guides their trip (the owner's
    choice, 2026-12-24: asked "which way?" with the same facts, luna was wrong 4 times in 16, terra never in 25). It
    doesn't think first there either: they're waiting to hear."""
    settings = get_settings()
    guiding = context.mind is not None and context.mind.trip_step is not None
    return (settings.mind_model if guiding else None) or settings.voice_chat_model


@asynccontextmanager
async def _assemble(context: AgentRuntimeContext, queue: asyncio.Queue | None = None):
    """Yield ``(agent, specs)`` for this user's turn.

    The specs come back too so the prompt can describe exactly the specialists
    that were actually wired up — if a server's tools couldn't be listed, the
    model is told about it by omission rather than being offered a tool that
    isn't there. (A server's list is read once per process, ``_server_tools``:
    one that breaks later fails its calls, said back to her as a tool error.)

    Each MCP tool call opens and closes its own session over this turn's
    connection, so there's nothing to leak past this block.

    ``queue``, if given, lets subagent tools push their own live token chunks
    back to the caller's stream as they're generated — see build_subagent_tool.
    """
    settings = get_settings()
    # Voice turns run on a model of their own (settings.voice_chat_model). An explicit
    # override wins over both (nudges pin themselves to a cheap model).
    model = context.model_override or (
        settings.voice_chat_model if context.voice else None
    )

    if context.guidance is not None:
        # Writing a trip's lines, beside whatever else she's doing (workers/guidance.py): these tools alone, the same
        # every step, so OpenAI's prompt cache serves them and her standing prompt from one step to the next.
        from app.ai.naming import name_people
        model = context.model_override or settings.mind_model
        context.mind.model = model or settings.chat_model
        lines = build_guidance_tools(context.user_id, context.conversation_id, zone=context.zone,
                                     step=context.mind.trip_step or 0, route=context.mind.trip_route)
        for one in lines:
            one.description = name_people(one.description, context.user_name)
        yield build_agent(lines, model=model, reasoning=settings.wake_mind_reasoning_effort), []
        return

    # The eye is the one tool the orchestrator holds itself rather than
    # delegating — see app/ai/tools/screen. Built per turn because it closes
    # over the newest frame, and only when sharing is on.
    direct_tools: list[BaseTool] = []
    if context.vision_enabled:
        direct_tools.append(
            build_look_at_screen(context.user_id, context.screen_image_id)
        )
    # The game tools: same exception as the eye (few, cheap, latency-sensitive),
    # and only for a user with a game VM.
    if context.game is not None:
        direct_tools.extend(build_desktop_tools(context.user_id, context.game_event, spoke_at=context.spoke_at,
                                                planner=context.game_planner,
                                                since=context.game_moment, message_id=context.source_message_id,
                                                idle=context.game_idle,
                                                own_thought=getattr(context.mind, "reason", None)
                                                in ("thought", "proposal")))
    # Her own desktop's hands (general desktop control): same exception, and she looks after every few
    # actions, so an extra model hop per action would make it crawl. Replies only: a background turn
    # never starts using the desktop on its own.
    hook = None
    reasoning = None
    # Tools she sees listed but can't call this evaluation (allowed_tools: app/ai/agent.build_agent).
    shown_only: set[str] = set()
    hands: frozenset[str] = frozenset()  # her phone-screen tools: thinking from their first answer on
    hands_model = None if context.model_override else settings.phone_control_model
    # Specialists keep the everyday model (their calls run without reasoning), not her voice's dearer one.
    base_model = context.model_override or (settings.chat_model if context.voice else None)
    if context.voice and not context.model_override:
        model = voice_model(context)
    # In a game (a session on, or a game event woke her): her mind there thinks before it answers. An explicit
    # override wins; her desktop's own model below wins over this.
    if (context.game is not None and not context.game_idle) or context.game_event is not None:
        if not context.model_override and settings.game_mind_model:
            model = settings.game_mind_model
            reasoning = settings.game_mind_reasoning_effort
    # A wake (not a reply to the user's message): nobody is waiting, so she thinks before she decides and speaks.
    if context.wake is not None and reasoning is None and not context.model_override:
        reasoning = settings.wake_mind_reasoning_effort
    # A typed message of theirs: she thinks a little before she decides what they meant and what to do (2026-11-28,
    # the user's choice). Voice stays quick: waiting to hear the first word is felt.
    if (context.wake is None and context.game_event is None and context.nudge is None and not context.voice
            and reasoning is None and not context.model_override):
        reasoning = settings.message_mind_reasoning_effort
    # Her mind on a typed message or a wake runs on mind_model; voice, games, nudges and overrides keep theirs.
    if (context.mind is not None and model is None and not context.voice and context.game_event is None
            and context.nudge is None and not context.model_override and settings.mind_model):
        model = settings.mind_model
    if context.desktop is not None and context.desktop_usable and context.game_event is None and context.nudge is None:
        direct_tools.extend(build_desktop_control_tools(context.user_id, turn_id=context.turn_id,
                                                        conversation_id=context.conversation_id,
                                                        message_id=context.source_message_id,
                                                        commands=context.desktop_commands))
        hook = screenshot_hook
        # Working on her desktop is many steps, each chosen from what the last showed: worth a reasoning model that
        # thinks before each (a reply turn without the desktop stays on the quick one). An explicit override wins.
        reasoning = settings.desktop_control_reasoning_effort
        if not context.model_override and settings.desktop_control_model:
            model = settings.desktop_control_model
    # Her phone (app/ai/tools/phone.py): every action on a reply to the user and on her come-backs about the owner's
    # own request (services/phone_look.hands); the quiet ones on her other own turns (a wake); none at all on a turn
    # someone else's words caused (a notification, or what such a wake started or scheduled), however it was
    # carried; never on game events (other players' chat) or nudges. On any wake, nothing while the Jophiel app is
    # in front.
    phone_reply = context.source_message_id is not None and context.wake is None
    owner_wake = context.wake is not None and context.phone_hands and not context.third_party
    if (settings.redis_url and context.conversation_id is not None and not context.third_party
            and context.game_event is None and context.nudge is None and (phone_reply or context.wake is not None)):
        direct_tools.extend(build_phone_tools(context.user_id, context.conversation_id,
                                              own_turn=not phone_reply and not owner_wake, on_wake=not phone_reply,
                                              message_id=context.source_message_id if phone_reply else None))
        # Who she knows on the phone (read only): the user's own reply turns, never a wake. On a wake it's listed
        # where a reply has it but can't be called (``shown_only``), so the wake's tools open the same way and
        # OpenAI's prompt cache carries over from the reply before it (it reads the tools first).
        people_tools = build_people_tools(context.user_id, context.source_message_id if phone_reply else None)
        direct_tools.extend(people_tools)
        if not phone_reply:
            shown_only.update(t.name for t in people_tools)
        # Guiding their Maps trip (services/guidance.py): the owner's reply turns and her come-backs about their own
        # request; listed on her other wakes, as read_person is.
        trip_tools = build_guidance_tools(context.user_id, context.conversation_id, zone=context.zone,
                                          step=getattr(context.mind, "trip_step", None),
                                          route=getattr(context.mind, "trip_route", None))
        direct_tools.extend(trip_tools)
        if not phone_reply and not owner_wake:
            shown_only.update(t.name for t in trip_tools)
        # Phase 9: her hands on their phone's screen (frontend-phone/PLAN_PHASE_9.md): the user's reply turns (typed
        # or spoken), and her come-backs about the owner's own request (services/phone_look.hands; never a wake
        # someone else's words caused: excluded above). Building them takes the phone's control for this turn: an
        # older turn still acting there is answered taken_over. Its screenshots reach her through the picture hook.
        asked = context.source_message_id if phone_reply else context.phone_look
        if (phone_reply or owner_wake) and context.phone is not None and context.turn_id is not None:
            control_tools, context.phone_control = build_phone_control_tools(
                context.user_id, context.conversation_id, turn_id=context.turn_id, asked=asked, zone=context.zone,
                on_wake=not phone_reply)
            direct_tools.extend(control_tools)
            if context.mind is not None and asked is not None:  # come_back_to(on="phone") can be a look (phone_look)
                context.mind.phone_asked = asked
            hook = hook or screenshot_hook
            hands = frozenset(t.name for t in control_tools)
    # Reading a conversation on the phone and remembering a request for space: only on her mind's turns someone
    # else's words there caused. Nothing in them sends or acts.
    if (settings.redis_url and context.mind is not None and context.wake is not None and context.third_party
            and context.game_event is None and context.nudge is None):
        direct_tools.extend(build_exchange_tools(context.user_id, getattr(context.mind, "phone_scope", None)))
        scope = getattr(context.mind, "phone_scope", None)
        if scope is not None:
            # Someone there asking her to forget what they told her (PLAN_PEOPLE_P2.md 2c): let go, theirs only.
            from app.ai.tools.memory.let_go import build_let_go_tools

            direct_tools.extend(build_let_go_tools(context.user_id, phone_scope=scope))
        # Her own reply to someone there (affinity B3): only to an exchange this wake is bound to, the messages that
        # woke her or a follow-up she scheduled come due; every send checked (services/phone_replies.py).
        targets = getattr(context.mind, "reply_targets", None) or []
        follow_up = getattr(context.mind, "phone_follow_up", None)
        if context.conversation_id is not None and (targets or follow_up):
            direct_tools.extend(build_reply_tools(
                context.user_id, context.conversation_id, targets=None if follow_up else targets,
                follow_up=follow_up, wake_id=getattr(context.mind, "wake_work_id", None), evaluation=context.mind))
    # Her desktop's security records: read only, so on follow-ups too (she checks before presenting a finding as
    # current); never on game-event turns.
    if context.security is not None and context.game_event is None:
        direct_tools.extend(build_security_tools(context.user_id, zone=context.zone))
    # Her reading of the user's files: one tool, its result back in her own loop (never on game-event turns).
    if context.files and context.game_event is None:
        direct_tools.extend(build_attachment_tools(context.user_id, conversation_id=context.conversation_id,
                                                   message_id=context.source_message_id))
    # Opening a photo they sent earlier (recent ones are on their messages): never on game-event turns or nudges.
    if context.photos and context.game_event is None and context.nudge is None:
        direct_tools.extend(build_photo_tools(context.user_id, zone=context.zone))
        hook = hook or screenshot_hook
    # Reading up online (the owner's decision, 2026-12-21: everywhere, voice and wakes with someone on the phone
    # included): a separate reader sees the pages, she gets claims and links (app/ai/tools/web). Not on nudges.
    if context.nudge is None:
        direct_tools.extend(build_web_tools(context.user_id, conversation_id=context.conversation_id,
                                            message_id=context.source_message_id, zone=context.zone))
    # Her working memory's tools: same exception (few, cheap, and the next turn must see the change).
    if context.memory_tools:
        # Her memory is open on a wake with someone on the phone too (PLAN_PEOPLE_P3.md): what she keeps there is
        # with them (services/person_promises.py), and a link she makes there is that conversation's record.
        direct_tools.extend(build_memory_tools(context.user_id, message_id=context.source_message_id,
                                               background=context.game_event is not None,
                                               wake=context.wake is not None, evaluation=context.mind,
                                               phone_scope=getattr(context.mind, "phone_scope", None)))
        # "Forget that" (PLAN_PEOPLE_P2.md 2c): letting go, only on a reply to the user's own message. On her own
        # wakes it's listed there but can't be called (``shown_only``, as read_person above); a wake with someone on
        # the phone has its own let_go.
        from app.ai.tools.memory.let_go import build_let_go_tools

        if (context.source_message_id is not None and context.wake is None and context.game_event is None
                and context.nudge is None and not context.third_party):
            direct_tools.extend(build_let_go_tools(context.user_id, message_id=context.source_message_id))
        elif (context.wake is not None and not context.third_party and context.game_event is None
              and context.nudge is None and not any(t.name == "let_go" for t in direct_tools)):
            listed = build_let_go_tools(context.user_id)
            direct_tools.extend(listed)
            shown_only.update(t.name for t in listed)
    # Her read tools over what she remembers: their results come straight back into this same loop.
    if context.recall_turn is not None:
        direct_tools.extend(build_recall_tools(context.recall_turn))
    # Her mind's own tools (silence, background thinking, coming back later, a proposal's decision): on every
    # evaluation of her mind. A game's own think_it_over (with the game in view) takes that name while she plays.
    if context.mind is not None:
        taken = {tool.name for tool in direct_tools}
        direct_tools.extend(tool for tool in build_mind_tools(context.mind) if tool.name not in taken)
        context.mind.model = model or settings.chat_model

    # Her tools name people as her prompt does: "the user" is the owner, by name (app/ai/naming.py). Built per turn.
    from app.ai.naming import name_people
    for direct in direct_tools:
        direct.description = name_people(direct.description, context.user_name)

    connections = _resolve_connections(context)
    server_config = build_server_config(connections)
    specs = [
        spec
        for spec in subagents_for(set(server_config))
        if all(flag in context.capabilities() for flag in spec.requires)
    ]

    if not server_config or not specs:
        # No specialists, but possibly still the eye. `get_agent` is the cached
        # tool-less agent and can only serve the genuinely tool-less case.
        yield (build_agent(direct_tools, model=model, pre_model_hook=hook, reasoning=reasoning,
                           hands=hands, hands_reasoning=settings.phone_control_reasoning_effort,
                           hands_model=hands_model, shown_only=frozenset(shown_only)) if direct_tools or reasoning else get_agent(model)), []
        return

    subagent_tools = await _load_subagent_tools(server_config, specs, base_model, queue=queue)
    if not subagent_tools:
        yield (build_agent(direct_tools, model=model, pre_model_hook=hook, reasoning=reasoning,
                           hands=hands, hands_reasoning=settings.phone_control_reasoning_effort,
                           hands_model=hands_model, shown_only=frozenset(shown_only)) if direct_tools or reasoning else get_agent(model)), []
        return

    # Keep specs in step with the tools that actually built, so the prompt
    # never advertises a specialist whose server didn't come up.
    live = {tool.name for tool in subagent_tools}
    specs = [spec for spec in specs if spec.tool_name in live]
    yield build_agent([*direct_tools, *subagent_tools], model=model, pre_model_hook=hook, reasoning=reasoning,
                           hands=hands, hands_reasoning=settings.phone_control_reasoning_effort,
                           hands_model=hands_model, shown_only=frozenset(shown_only)), specs

def _run_config(context: AgentRuntimeContext) -> dict | None:
    """A desktop or phone-control turn alternates looking and acting many times: more graph steps than a chat turn
    (both budgets are 80 actions)."""
    if context.desktop is not None or context.phone_control is not None:
        return {"recursion_limit": DESKTOP_RECURSION_LIMIT}
    return None


REPLY_NODE = "agent"  # create_react_agent's model node: the only model whose words are her reply


def _her_words(metadata: dict | None) -> bool:
    """Whether a streamed chunk is her own reply: from the agent's model node at the top of the graph, never from
    a model one of her tools invoked (the phone checks' verdicts, a verifier) nor a nested graph."""
    metadata = metadata or {}
    if metadata.get("langgraph_node") != REPLY_NODE:
        return False
    return "|" not in str(metadata.get("langgraph_checkpoint_ns") or "")


class _ToolArgs:
    """Her tool calls' arguments as they stream in, by call id (their main ones go on the evaluation's record:
    app/ai/tool_record.py). Each model message's chunks are merged the way LangChain merges them, so the pieces of
    a call line up however the API numbers them (the Responses API streams them differently from Chat Completions)."""

    def __init__(self) -> None:
        self._messages: dict[str, AIMessage] = {}

    def add(self, chunk: AIMessage, step=None) -> None:
        """``step``: the model call it belongs to (its graph step): a chunk's own id isn't on every piece."""
        key = str(step) if step is not None else (chunk.id or "_")
        kept = self._messages.get(key)
        merge = isinstance(chunk, AIMessageChunk) and isinstance(kept, AIMessageChunk)
        self._messages[key] = kept + chunk if merge else chunk

    def of(self, call_id: str | None) -> dict | str | None:
        if not call_id:
            return None
        for message in self._messages.values():
            for call in message.tool_calls or ():
                if call.get("id") == call_id:
                    return call.get("args") or None
            for bad in getattr(message, "invalid_tool_calls", None) or ():
                if bad.get("id") == call_id:
                    return (bad.get("args") or "")[:500] or None
        return None


async def stream_chat(
    *,
    messages: Sequence[ChatTurn],
    context: AgentRuntimeContext,
    on_stage: Callable[[str], None] | None = None,
) -> AsyncIterator[dict]:
    """Stream the orchestrator's reply as token/subagent events. Notes she wrote for her voice come as ``delivery``
    events between the tokens (``app/ai/delivery.py``), never in them; only what speaks the reply needs them.

    ``on_stage(stage, **dims)``, if given, is the caller's timing hook: called with ``"tools_ready"`` once the
    specialists' MCP sessions are up and the model request is about to go out, then with each model call and tool
    of her loop (``app/ai/loop_timing.py``). It must not raise; errors are swallowed.
    """
    queue: asyncio.Queue[tuple[str | None, str] | dict | None] = asyncio.Queue()
    logger.debug("stream_chat: queue created id=%s", id(queue))
    async def _drain_orchestrator():
        try:
            async with _orchestrator_for(context, queue=queue) as (agent, specs):
                if on_stage is not None:
                    with contextlib.suppress(Exception):
                        on_stage("tools_ready")
                inputs = _build_inputs(messages, context, specs)
                config = _run_config(context)
                if on_stage is not None:
                    config = {**(config or {}), "callbacks": [LoopTimer(on_stage)]}
                control = context.phone_control
                if control is not None:  # what her phone play costs (app/ai/phone_usage.py)
                    config = {**(config or {}), "callbacks": [*(config or {}).get("callbacks", []),
                                                              UsageMeter(control.turn, lambda: control.steps > 0)]}
                calls = _ToolArgs()
                async for chunk, metadata in agent.astream(inputs, config, stream_mode="messages"):
                    if SUBAGENT_TAG in (metadata.get("tags") or ()):
                        continue  # belongs to a subagent; it already pushed itself
                    if isinstance(chunk, ToolMessage) and context.mind is not None:
                        # What each of her tools returned, in order: the evaluation's record of what she did.
                        result = extract_text(chunk.content)
                        if chunk.name in PHONE_SCREEN_TOOLS:
                            # A phone screen is never stored: the record keeps which screen and app, not what's on it.
                            result = phone_control_record_line(result)
                        action = {"tool": chunk.name, "status": getattr(chunk, "status", None), "result": result[:300],
                                  "args": tool_record.args_of(chunk.name, calls.of(chunk.tool_call_id))}
                        context.mind.actions.append(action)
                        continue
                    if isinstance(chunk, AIMessage) and (getattr(chunk, "tool_call_chunks", None) or chunk.tool_calls):
                        calls.add(chunk, (metadata.get("langgraph_checkpoint_ns"), metadata.get("langgraph_step")))
                        continue
                    if not isinstance(chunk, AIMessageChunk):
                        continue
                    if not _her_words(metadata):
                        continue  # a model a tool ran (a check's verdict): diagnostic, never her reply
                    text = extract_text(chunk.content)
                    if text:
                        await queue.put((None, text))
        finally:
            await queue.put(None)  # sentinel

    task = asyncio.create_task(_drain_orchestrator())
    finished = False
    notes = Notes()
    try:
        while True:
            item = await queue.get()
            if item is None:
                finished = True
                for event in notes.end():
                    yield event
                break
            if isinstance(item, tuple):
                _, text = item
                for event in notes.feed(text):
                    yield event
            else:
                kind = item["kind"]
                if kind == "subagent_start":
                    yield {"type": "subagent_start", "agent": item["agent"]}
                elif kind == "subagent_token":
                    yield {"type": "subagent_token", "agent": item["agent"], "content": item["content"]}
                elif kind == "subagent_end":
                    yield {"type": "subagent_end", "agent": item["agent"]}
    finally:
        # Closed before the run ended (the turn was stopped): stop the run itself, so no further model call or
        # tool goes out for a reply nobody will hear. Seen live 2026-11-24: a turn stopped by the user's next
        # words ran 8 more seconds, still set a game goal and resumed the game, and held up the next turn.
        if not finished and not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            if not task.cancelled():
                raise  

async def complete_chat(
    *, messages: Sequence[ChatTurn], context: AgentRuntimeContext
) -> str:
    """Await the full assistant reply as a single string (non-streaming)."""
    async with _orchestrator_for(context) as (agent, specs):
        result = await agent.ainvoke(_build_inputs(messages, context, specs), _run_config(context))
    return words_only(extract_text(result["messages"][-1].content))
