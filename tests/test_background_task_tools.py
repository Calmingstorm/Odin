"""A background task runs the tools the chat has: skills and MCP tools too, not only built-ins."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.discord.background_task import BackgroundTask, run_background_task
from src.discord.wiring import start_mcp
from src.llm.strict_tool_adapter import compile_catalog
from src.tools.output_authorization import request_scope_authorizer
from tests import fakes
from tests.fakes import (
    FakeChannel,
    FakeLLM,
    FakeMessage,
    make_bot,
    text_response,
    tool_call_response,
)

COUNT_SKILL = '''
SKILL_DEFINITION = {"name": "count_to", "description": "Count to a number.", "input_schema": {
    "type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}}
async def execute(inp, context):
    await context.post_message(f"counted to {inp['count']}")
    return "done"
'''


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
async def mcp_bot(_isolated_cwd):
    server = str(Path(fakes.__file__).with_name("mcp_stdio_server.py"))
    bot = make_bot(fake_llm=FakeLLM(), config_overrides={"mcp": {"enabled": True, "servers": {
        "fake": {"transport": "stdio", "command": sys.executable, "args": [server, "legacy"]}}}})
    try:
        await start_mcp(bot)
        async with asyncio.timeout(10):
            while not bot.mcp_manager.has_tool("mcp_fake_echo"):
                await asyncio.sleep(0.02)
        yield bot
    finally:
        await bot.mcp_manager.shutdown()


@contextmanager
def _api_token_allows(tools):
    """A chat request with a limited API token. ``tools`` may change while its task runs."""
    token = request_scope_authorizer.set(lambda: tools)
    try:
        yield
    finally:
        request_scope_authorizer.reset(token)


def _as_codex_sends(bot, steps):
    """The arguments as they leave a Codex request: checked against its tools, and marked so.
    Codex sends every field, null for one it leaves out."""
    adapter = compile_catalog(bot.tool_catalog.merged_definitions())
    schema = next(t["parameters"] for t in adapter.wire_tools if t["name"] == "delegate_task")
    unset = dict.fromkeys(schema["properties"]["steps"]["items"]["properties"])
    return adapter.accept("delegate_task", {
        **dict.fromkeys(schema["properties"]),
        "description": "count",
        "steps": [{**unset, "tool_name": name,
                   "tool_input": None if tool_input is None else json.dumps(tool_input)}
                  for name, tool_input in steps],
    })


async def _chat_starts_task(bot, channel, *steps):
    bot.llm_gateway.codex_client.responses = [
        tool_call_response(("delegate_task", _as_codex_sends(bot, steps))),
        text_response("It runs in the background."),
    ]
    message = FakeMessage("count in the background", channel=channel)
    await bot.pipeline.run(message, message.content)
    [task] = bot.channel_state.background_tasks.values()
    return task


@pytest.mark.parametrize("step", [
    ("count_to", {"count": 3}),
    ("invoke_skill", {"name": "count_to", "input": {"count": 3}}),
], ids=["by name", "invoke_skill"])
async def test_a_background_task_runs_a_skill(step):
    bot = make_bot(fake_llm=FakeLLM())
    bot.skill_manager.create_skill("count_to", COUNT_SKILL)
    channel = FakeChannel(id=777)
    task = await _chat_starts_task(bot, channel, step)
    await task._asyncio_task
    assert [(r.status, r.output) for r in task.results] == [("ok", "done")]
    assert task.status == "completed"
    assert "counted to 3" in channel.sent_texts


async def test_a_background_task_runs_an_mcp_tool(mcp_bot):
    task = await _chat_starts_task(
        mcp_bot, FakeChannel(id=777), ("mcp_fake_echo", {"text": "hi"}), ("mcp_fake_echo", None))
    await task._asyncio_task
    assert [(r.status, r.output) for r in task.results] == [("ok", "echo: hi"), ("ok", "echo: ")]


async def test_an_mcp_tool_taken_from_the_api_token_is_not_run_again(mcp_bot):
    allowed, called, execute = {"delegate_task", "mcp_fake_echo"}, [], mcp_bot.mcp_manager.execute

    async def taken_during_the_first_call(name, arguments):
        called.append(arguments["text"])
        allowed.discard(name)
        return await execute(name, arguments)

    mcp_bot.mcp_manager.execute = taken_during_the_first_call
    with _api_token_allows(allowed):
        task = await _chat_starts_task(
            mcp_bot, FakeChannel(id=777),
            ("mcp_fake_echo", {"text": "one"}), ("mcp_fake_echo", {"text": "two"}))
        await task._asyncio_task
    assert [r.status for r in task.results] == ["ok", "error"]
    assert "Permission denied" in task.results[1].output
    assert called == ["one"]


@pytest.mark.parametrize("step", [
    {"tool_name": "mcp_fake_echo", "tool_input": {"text": "hi"}},
    {"tool_name": "list_knowledge"},
    {"tool_name": "search_knowledge", "tool_input": {"query": "q"}},
    {"tool_name": "ingest_document", "tool_input": {"source": "s", "content": "c"}},
    {"tool_name": "bulk_ingest_knowledge",
     "tool_input": {"items": [{"type": "file", "path": "notes.md"}]}},
], ids=lambda step: step["tool_name"])
async def test_a_tool_the_api_token_does_not_allow_is_not_run(step):
    # The task runs these itself: the executor's own check never sees them.
    bot = make_bot(fake_llm=FakeLLM())
    knowledge, mcp = MagicMock(), MagicMock(execute=AsyncMock())
    task = BackgroundTask(task_id="t", description="d", steps=[step], channel=FakeChannel(id=777),
                          requester="limited", requester_id="limited")
    with _api_token_allows({"delegate_task"}):
        await run_background_task(task, bot.tool_executor, bot.skill_manager,
                                  knowledge_store=knowledge, embedder=MagicMock(), mcp_manager=mcp)
    [result] = task.results
    assert (task.status, result.status) == ("failed", "error")
    assert "Permission denied" in result.output
    assert knowledge.mock_calls == mcp.mock_calls == []


def test_a_step_without_input_names_a_tool_of_the_request():
    bot = make_bot(fake_llm=FakeLLM())
    with pytest.raises(ValueError, match="step 1 tool_input selects unknown tool 'count_to'"):
        _as_codex_sends(bot, [("count_to", None)])
    # What else a step lacks, delegate_task says in its own words: "missing 'command' in ...".
    assert _as_codex_sends(bot, [("run_command", None)])["steps"] == [{"tool_name": "run_command"}]


async def test_a_skill_deleted_while_the_task_runs_is_not_run_again():
    bot = make_bot(fake_llm=FakeLLM())
    bot.skill_manager.create_skill("count_to", COUNT_SKILL)

    class Channel(FakeChannel):
        async def send(self, content=None, **kwargs):
            if content == "counted to 1":
                bot.skill_manager.delete_skill("count_to")
                bot.tool_catalog.invalidate()  # as the WebUI and the delete_skill tool do
            return await super().send(content, **kwargs)

    channel = Channel(id=777)
    task = await _chat_starts_task(
        bot, channel, ("count_to", {"count": 1}), ("count_to", {"count": 2}))
    await task._asyncio_task
    assert [r.status for r in task.results] == ["ok", "error"]
    assert "unknown tool 'count_to'" in task.results[1].output
    assert "counted to 2" not in channel.sent_texts


async def test_the_final_input_is_checked_against_the_skills_own_schema():
    bot = make_bot(fake_llm=FakeLLM())
    bot.skill_manager.create_skill("count_to", COUNT_SKILL)
    channel = FakeChannel(id=777)
    # What {prev_output} becomes is known only when the step runs.
    task = await _chat_starts_task(
        bot, channel, ("count_to", {"count": 1}), ("count_to", {"count": "{prev_output}"}))
    await task._asyncio_task
    assert [r.status for r in task.results] == ["ok", "error"]
    assert "invalid input for selected tool at count" in task.results[1].output
    assert [text for text in channel.sent_texts if text.startswith("counted")] == ["counted to 1"]
