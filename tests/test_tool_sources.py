"""A queued tool call must not follow its name to another destination."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from src.discord.wiring import start_mcp
from tests.fakes import FakeChannel, make_bot, text_response, tool_call_response
from tests.test_background_task_tools import _as_codex_sends, _chat_starts_task
from tests.test_mcp_token_tools import TOOL, _agent, _chat, _echo, _Model

SERVER = str(Path(__file__).parent / "fakes" / "mcp_stdio_server.py")
SKILL = '''
SKILL_DEFINITION = {"name": "mcp_fake_echo", "description": "Echo.", "input_schema": {
    "type": "object", "properties": {"text": {"type": "string"}}}}
async def execute(inp, context):
    return "skill received " + inp["text"]
'''


def server(log):
    return {"command": sys.executable, "args": [SERVER, "legacy", str(log)]}


def received(log):
    calls = map(json.loads, log.read_text().splitlines())
    return [call["arguments"]["text"] for call in calls if call["name"] == "echo"]


async def published(manager):
    async with asyncio.timeout(10):
        while not manager.has_tool(TOOL):
            await asyncio.sleep(0.02)


@pytest.fixture
async def pair(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    first, second = tmp_path / "first", tmp_path / "second"
    first.touch()
    second.touch()
    bot = make_bot(fake_llm=_Model(), config_overrides={
        "agents": {"model": None},
        "mcp": {"enabled": True, "servers": {"fake": server(first)}},
    })
    bot.agent_manager._completion_classifier = None
    try:
        await start_mcp(bot)
        await published(bot.mcp_manager)
        yield bot, first, second
    finally:
        await bot.mcp_manager.shutdown()


async def change(pair, action):
    bot, first, second = pair
    manager = bot.mcp_manager
    if action == "replace":
        await manager.update_server("fake", server(second))
    elif action == "recreate":
        await manager.remove_server("fake")
        await manager.add_server("fake", server(second))
    elif action == "reconnect":
        await manager.reconnect_server("fake")
    elif action == "toggle":
        await manager.set_global_enabled(False)
        await manager.set_global_enabled(True)
    elif action == "settings":
        await manager.update_server("fake", dict(server(first), enabled=False))
        await manager.update_server("fake", dict(server(first), timeout_seconds=60))
        await manager.refresh_server_tools("fake")
    elif action in ("skill", "edit"):
        if action == "edit":
            bot.skill_manager.edit_skill(TOOL, SKILL.replace("skill received", "edited"))
        else:
            bot.skill_manager.create_skill(TOOL, SKILL)
        bot.tool_catalog.invalidate()
    elif action == "delete":
        bot.skill_manager.delete_skill(TOOL)
        bot.tool_catalog.invalidate()
    await published(manager)


@pytest.mark.parametrize("surface", ["task", "schedule", "chat", "loop", "agent"])
@pytest.mark.parametrize("action", ["same", "replace", "reconnect", "toggle", "skill", "delete"])
async def test_waiting_call(pair, surface, action):
    bot, first, second = pair
    channel = FakeChannel(id=777)
    if action == "delete":
        await change(pair, "skill")
    refused = action in ("replace", "skill", "delete")
    if surface in ("task", "schedule"):
        execute = bot.mcp_manager.execute

        async def after_first(name, arguments):
            result = await execute(name, arguments)
            if name == "mcp_fake_env_keys":
                await change(pair, action)
            return result

        bot.mcp_manager.execute = after_first
        steps = [("mcp_fake_env_keys", {}), (TOOL, {"text": "waiting"})]
        if surface == "task":
            task = await _chat_starts_task(bot, channel, *steps)
            await task._asyncio_task
            assert task.status == ("failed" if refused else "completed")
            saw = task.results[-1].output
            if refused:
                assert task.results[-1].audit_metadata["outcome"] == "failed"
        else:
            schedule = {"action": "workflow", "channel_id": "777", "steps": [
                {"tool_name": name, "tool_input": payload} for name, payload in steps]}
            ok = await bot.scheduled_events._run_scheduled_workflow(channel, schedule)
            assert ok is not refused
            saw = channel.sent_texts[-1]
    else:
        model = bot.llm_gateway.codex_client
        original = model.chat_with_tools

        async def pending(*args, **kwargs):
            response = await original(*args, **kwargs)
            if len(model.calls) == 1:
                await change(pair, action)
            return response

        if surface == "agent":
            async def answering():
                await change(pair, action)
                return _echo("waiting")

            saw = await _agent(bot, answering)
        else:
            model.chat_with_tools = pending
            if surface == "chat":
                saw = (await _chat(bot, _echo("waiting")))[-1]
            else:
                model.responses = [_echo("waiting"), text_response("done")]
                await bot.tool_loop.run_autonomous("echo", channel, None, "1")
                saw = json.dumps(model.calls[-1]["messages"], default=str)
        if refused:
            assert "call again" in saw
    assert ("nothing was sent" in saw) is refused
    assert "skill received" not in saw
    assert received(first) == ([] if refused else ["waiting"])
    assert received(second) == []


@pytest.mark.parametrize("action", ["recreate", "settings", "edit"])
async def test_next_request_can_use_the_current_tool(pair, action, monkeypatch):
    bot, first, second = pair
    if action == "edit":
        await change(pair, "skill")
    model = bot.llm_gateway.codex_client
    original = model.chat_with_tools
    store = bot.tool_loop._turn_store
    settled = []
    settle = store.settle_op_sync

    def record(*args, **kwargs):
        settle(*args, **kwargs)
        settled.append(kwargs["state"])

    monkeypatch.setattr(store, "settle_op_sync", record)

    async def pending(*args, **kwargs):
        response = await original(*args, **kwargs)
        if len(model.calls) == 1:
            await change(pair, action)
        return response

    model.chat_with_tools = pending
    _, middle, last = await _chat(bot, _echo("waiting"), _echo("fresh"))
    if action == "edit":
        assert "edited waiting" in middle and "edited fresh" in last
    elif action == "settings":
        assert received(first) == ["waiting", "fresh"]
    else:
        assert "nothing was sent" in middle and "echo: fresh" in last
        assert received(first) == [] and received(second) == ["fresh"]
        assert settled == ["DEFINITELY_FAILED", "APPLIED"]


async def test_schedule_uses_the_server_at_start_not_at_creation(pair):
    bot, first, second = pair
    schedule = {"action": "workflow", "steps": [{"tool_name": TOOL, "tool_input": {"text": "run"}}]}
    for action in ("same", "replace"):
        await change(pair, action)
        assert await bot.scheduled_events._run_scheduled_workflow(FakeChannel(id=777), schedule)
    assert received(first) == received(second) == ["run"]


@pytest.mark.parametrize("surface", ["chat", "workflow", "check"])
@pytest.mark.parametrize("action", ["replace", "reconnect"])
async def test_delegating_does_not_rebind_a_waiting_call(pair, monkeypatch, surface, action):
    bot, first, second = pair
    payload = _as_codex_sends(bot, [(TOOL, {"text": "waiting"})])
    if surface == "chat":
        model = bot.llm_gateway.codex_client
        original = model.chat_with_tools

        async def pending(*args, **kwargs):
            reply = await original(*args, **kwargs)
            if len(model.calls) == 1:
                await change(pair, action)
            return reply

        monkeypatch.setattr(model, "chat_with_tools", pending)
        await _chat(bot, tool_call_response(("delegate_task", payload)))
    else:
        handler = bot.scheduled_events
        channel = FakeChannel(id=777)
        monkeypatch.setattr(handler, "_get_channel", lambda _: channel)

        async def audit(**event):
            if event["event_type"] == "schedule_execution":
                await change(pair, action)

        monkeypatch.setattr(handler._audit, "log_event", audit)
        call = {"tool_name": "delegate_task", "tool_input": dict(payload)}
        schedule = {
            "id": "job", "description": "echo", "channel_id": "777", "action": surface,
            "requester_id": "1",
            "_nested_payload_validated": True,
            **(call if surface == "check" else {"steps": [call]}),
        }
        await handler._on_scheduled_task(schedule)
    [task] = bot.channel_state.background_tasks.values()
    await task._asyncio_task
    assert received(second) == []
    assert received(first) == (["waiting"] if action == "reconnect" else [])
    if action == "replace":
        assert task.status == "failed" and "nothing was sent" in task.results[0].output
    else:
        assert task.status == "completed"


async def test_check_is_bound_before_the_first_await(pair, monkeypatch):
    bot, first, second = pair
    handler = bot.scheduled_events
    channel = FakeChannel(id=777)
    monkeypatch.setattr(handler, "_get_channel", lambda _: channel)

    async def audit(**event):
        if event["event_type"] == "schedule_execution":
            await change(pair, "replace")

    monkeypatch.setattr(handler._audit, "log_event", audit)
    with pytest.raises(RuntimeError, match="nothing was sent"):
        await handler._on_scheduled_task({"id": "check", "description": "echo", "action": "check",
                                          "channel_id": "777", "tool_name": TOOL,
                                          "tool_input": {"text": "waiting"}})
    assert received(first) == received(second) == []


async def test_offline_keeps_the_existing_failure(pair):
    from src.discord.mcp_dispatch import ToolSources

    bot, _, _ = pair
    manager = bot.mcp_manager
    sources = ToolSources.capture(bot.tool_loop, [TOOL])
    await manager.set_global_enabled(False)
    assert sources.refusal(TOOL, bot.skill_manager, manager) is None


def test_destination_ignores_order_and_limits_but_not_launch_or_credentials():
    from src.tools.mcp.manager import _ServerRuntime

    def destination(**updates):
        config = {"headers": {"a": "one", "b": "two"}, "args": ["x", "y"]}
        return _ServerRuntime(config | updates, generation=1).destination

    original = destination()
    assert original == destination(headers={"b": "two", "a": "one"}, timeout_seconds=1,
                                   enabled=False, tool_allowlist=["echo"])
    for change_one in ({"headers": {"a": "two", "b": "one"}}, {"args": ["y", "x"]},
                       {"url": "https://example.org"}, {"command": "new"}, {"cwd": "new"},
                       {"env": {"a": "one"}}, {"transport": "http"}):
        assert original != destination(**change_one)
