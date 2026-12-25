"""A model call that goes silent is given up (app/ai/agent.py ``STALL_SECONDS``): seen on a walk 2026-12-25, one held
her up for 4 minutes with OpenAI's default at 10. A real socket, no provider."""
import asyncio
import time

import pytest

from app.ai import agent

HEAD = (b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
CHUNK = (b'data: {"id":"1","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,'
         b'"delta":{"role":"assistant","content":"Hi"},"finish_reason":null}]}\n\n')


@pytest.mark.parametrize("answers, tries", [(b"", 2), (HEAD + b"%x\r\n%s\r\n" % (len(CHUNK), CHUNK), 1)],
                         ids=["never answers: tried once more", "stops part way: not said twice"])
def test_a_silent_call_ends(monkeypatch, answers, tries):
    asked = []

    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        asked.append(1)
        writer.write(answers)
        await writer.drain()
        await asyncio.sleep(30)

    async def call():
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1")
        monkeypatch.setenv("OPENAI_API_BASE", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1")
        monkeypatch.setattr(agent, "get_settings", lambda: real.model_copy(update={"openai_api_key": "test"}))
        got = []
        try:
            async for chunk in agent.get_chat_model("m-test", stall_seconds=0.3).astream("hello"):
                got.append(chunk.content)
        finally:
            server.close()
        return got

    real = agent.get_settings()
    agent.get_chat_model.cache_clear()
    began = time.monotonic()
    try:
        with pytest.raises(Exception, match="(?i)time"):
            asyncio.run(call())
    finally:
        agent.get_chat_model.cache_clear()
    assert time.monotonic() - began < 5 and len(asked) == tries


def test_only_her_own_loop_has_the_limit(monkeypatch):
    seen = []
    real = agent.get_chat_model
    monkeypatch.setattr(agent, "get_chat_model", lambda *a, **kw: seen.append(kw) or real("gpt-6-luna"))
    agent.build_agent(model="gpt-6-luna")
    assert seen == [{"stall_seconds": agent.STALL_SECONDS}]
