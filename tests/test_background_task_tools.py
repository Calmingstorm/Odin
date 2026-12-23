"""A background task runs the tools the chat has: skills and MCP tools too, not only built-ins."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from src.discord.wiring import start_mcp
from src.llm.strict_tool_adapter import compile_catalog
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


def _as_codex_sends(bot, steps):
    """The arguments as they leave a Codex request: checked against its tools, and marked so."""
    adapter = compile_catalog(bot.tool_catalog.merged_definitions())
    schema = next(t["parameters"] for t in adapter.wire_tools if t["name"] == "delegate_task")
    unset = dict.fromkeys(schema["properties"]["steps"]["items"]["properties"])
    return adapter.accept("delegate_task", {
        **dict.fromkeys(schema["properties"]),
        "description": "count",
        "steps": [{**unset, "tool_name": name, "tool_input": json.dumps(tool_input)}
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


async def test_a_background_task_runs_an_mcp_tool():
    server = str(Path(fakes.__file__).with_name("mcp_stdio_server.py"))
    bot = make_bot(fake_llm=FakeLLM(), config_overrides={"mcp": {"enabled": True, "servers": {
        "fake": {"transport": "stdio", "command": sys.executable, "args": [server, "legacy"]}}}})
    try:
        await start_mcp(bot)
        async with asyncio.timeout(10):
            while not bot.mcp_manager.has_tool("mcp_fake_echo"):
                await asyncio.sleep(0.02)
        task = await _chat_starts_task(
            bot, FakeChannel(id=777), ("mcp_fake_echo", {"text": "hi"}))
        await task._asyncio_task
    finally:
        await bot.mcp_manager.shutdown()
    assert [(r.status, r.output) for r in task.results] == [("ok", "echo: hi")]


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
