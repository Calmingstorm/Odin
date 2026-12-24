"""#930: an API token's list of tools holds for MCP tools, also in an agent that outlives the turn.

A real token store, a real MCP server and the real chat turn and agent; only the model is scripted.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.discord.wiring import start_mcp
from src.tools.output_authorization import web_output_scope
from tests import fakes
from tests.fakes import (
    FakeChannel,
    FakeLLM,
    FakeMessage,
    make_bot,
    text_response,
    tool_call_response,
)

TOOL = "mcp_fake_echo"
REFUSED = "Permission denied: restricted tool authority."


class _Model(FakeLLM):
    """One script for the chat turn and one for the agent it starts."""

    def __init__(self) -> None:
        super().__init__()
        self.agent: list = []
        self.agent_saw: list = []

    async def chat_with_tools(self, messages, system="", tools=None, **kwargs):
        if "AGENT CONTEXT" not in (system or ""):
            return await super().chat_with_tools(messages, system, tools, **kwargs)
        self.agent_saw.append(json.dumps(messages, default=str))
        item = self.agent.pop(0)
        item = await item() if callable(item) else item
        item.provenance_provider, item.provenance_model = "fake", self.model
        return item


@pytest.fixture
async def bot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = str(Path(fakes.__file__).with_name("mcp_stdio_server.py"))
    bot = make_bot(fake_llm=_Model(), config_overrides={
        "agents": {"model": None},
        "mcp": {"enabled": True, "servers": {"fake": {
            "transport": "stdio", "command": sys.executable, "args": [server, "legacy"]}}}})
    bot.agent_manager._completion_classifier = None
    bot.ran = []
    execute = bot.mcp_manager.execute

    async def recorded(name, arguments):
        bot.ran.append(arguments["text"])
        return await execute(name, arguments)

    bot.mcp_manager.execute = recorded
    try:
        await start_mcp(bot)
        async with asyncio.timeout(10):
            while not bot.mcp_manager.has_tool(TOOL):
                await asyncio.sleep(0.02)
        yield bot
    finally:
        await bot.mcp_manager.shutdown()


async def _token(bot, tools) -> SimpleNamespace:
    """An API request made with a new token that may use only *tools* (None: all of them)."""
    identity = await bot.api_token_manager.create_token("script", allowed_tools=tools)
    return SimpleNamespace(headers={"Authorization": f"Bearer {identity.token}"}, query={},
                           app={}, path="/api/chat")


def _echo(text):
    return tool_call_response((TOOL, {"text": text}))


async def _chat(bot, *script) -> list[str]:
    """Run one chat turn; returns the tool results its model saw."""
    model = bot.llm_gateway.codex_client
    model.responses = [*script, text_response("done")]
    message = FakeMessage("go", channel=FakeChannel(id=777))
    await bot.pipeline.run(message, message.content)
    return [json.dumps(call["messages"], default=str) for call in model.calls]


async def test_a_chat_turn_runs_an_mcp_tool_without_a_token_and_with_an_open_or_listing_one(bot):
    await _chat(bot, _echo("discord"))
    for name, tools in (("open", None), ("listing", [TOOL])):
        with web_output_scope(bot, await _token(bot, tools)):
            await _chat(bot, _echo(name))
        await bot.api_token_manager.delete_token("script")
    assert bot.ran == ["discord", "open", "listing"]


async def test_a_token_that_does_not_list_the_tool_cannot_run_it(bot):
    with web_output_scope(bot, await _token(bot, ["read_file"])):
        *_, last = await _chat(bot, _echo("hi"))
    assert bot.ran == [] and REFUSED in last


async def test_a_tool_taken_from_the_token_stops_during_the_same_turn(bot):
    async def shorten():
        await bot.api_token_manager.update_token("script", allowed_tools=["read_file"])

    execute = bot.mcp_manager.execute

    async def then_shorten(name, arguments):
        result = await execute(name, arguments)
        await shorten()
        return result

    bot.mcp_manager.execute = then_shorten
    with web_output_scope(bot, await _token(bot, [TOOL])):
        *_, last = await _chat(bot, _echo("one"), _echo("two"))
    assert bot.ran == ["one"] and "echo: one" in last and REFUSED in last


async def _agent(bot, *script):
    """A chat turn that starts an agent, which runs *script*; returns what its model saw last."""
    model = bot.llm_gateway.codex_client
    model.agent = [*script, text_response("agent done")]
    await _chat(bot, tool_call_response(("spawn_agent", {"label": "scout", "goal": "look"})))
    [agent] = bot.agent_manager._agents.values()
    await asyncio.wait_for(asyncio.shield(agent._task), 10)
    assert agent.result == "agent done"
    return model.agent_saw[-1]


async def test_an_agent_is_held_to_the_list_of_the_token_that_started_it(bot):
    with web_output_scope(bot, await _token(bot, ["spawn_agent", "wait_for_agents"])):
        saw = await _agent(bot, _echo("hi"))
    assert bot.ran == [] and REFUSED in saw


async def test_an_agent_keeps_the_mcp_tools_its_token_lists(bot):
    with web_output_scope(bot, await _token(bot, ["spawn_agent", TOOL])):
        saw = await _agent(bot, _echo("hi"))
    assert bot.ran == ["hi"] and "echo: hi" in saw


async def test_an_agent_loses_them_when_its_token_is_deleted(bot):
    async def after_the_token_is_gone():
        assert await bot.api_token_manager.delete_token("script")
        return _echo("two")

    with web_output_scope(bot, await _token(bot, None)):
        saw = await _agent(bot, _echo("one"), after_the_token_is_gone)
    assert bot.ran == ["one"] and "echo: one" in saw and REFUSED in saw
