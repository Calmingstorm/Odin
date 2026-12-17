"""Business consumers must not interpret a tool's delivery preview as its result."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.discord.background_task import run_background_task
from src.discord.tool_loop import ToolLoopRunner
from src.permissions.manager import PermissionManager
from src.tools.media_result import BinaryAttachment
from src.tools.output_delivery import RankedOutput
from src.tools.result_validator import ToolResult
from tests.fakes import FakeChannel
from tests.test_background_task_failure_visibility import _FakeSkillManager, make_task
from tests.test_executor_output_retention import executor
from tests.test_native_agents_tasks import _tools
from tests.test_scheduled_events import _handlers

LONG = "head\n" + "x" * 16000 + "\nREADY\n" + "y" * 16000 + "\ntail"


def _runner(ex):
    loop = ToolLoopRunner.__new__(ToolLoopRunner)
    loop._tool_executor = ex
    loop._native_tools = SimpleNamespace(handles=lambda _: False)
    loop._mcp_manager = None
    return loop


def _steps(condition):
    return [
        {"tool_name": "run_command", "tool_input": {"command": "inert"}, "store_as": "log"},
        {"tool_name": "run_command", "condition": condition,
         "tool_input": {"command": "{prev_output}", "copy": "{var.log}"}},
    ]


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("condition,runs", [("ready", True), ("!Ready", False), ("cursor", False)])
async def test_condition_uses_body_not_envelope(tmp_path, scheduled, condition, runs):
    ex = executor(tmp_path)
    ex._handle_run_command = AsyncMock(side_effect=[(LONG, 0), ("done", 0)])
    steps = _steps(condition)
    if scheduled:
        channel = FakeChannel(id=555)
        h = _handlers(tool_executor=ex, tool_loop=_runner(ex))
        assert await h._run_scheduled_workflow(channel, {"requester_id": "4242", "steps": steps})
        assert "y" * 200 not in channel.sent_texts[-1]
        assert len(channel.sent_texts[-1]) < 2000
    else:
        task = make_task(steps)
        audit = SimpleNamespace(log_execution=AsyncMock())
        await run_background_task(task, ex, _FakeSkillManager(), audit_logger=audit)
        assert task.status == "completed"
        assert task.results[1].status == ("ok" if runs else "skipped")
        preview = audit.log_execution.await_args_list[0].kwargs["result_summary"]
        assert len(preview) <= 12000 and "READY" not in preview
        assert len(task.results[0].output) <= 500
        if runs:
            args = ex._handle_run_command.await_args_list[1].args[0]
            assert args["command"] == args["copy"] == preview
    assert ex._handle_run_command.await_count == (2 if runs else 1)


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("condition", ["READY", "!READY"])
@pytest.mark.parametrize("policy", ["abort", "continue"])
async def test_condition_unavailable_is_not_a_nonmatch(tmp_path, scheduled, condition, policy):
    ex = executor(tmp_path)
    ex._ensure_output_store().per_result_bytes = 100
    ex.execute = AsyncMock(side_effect=[ToolResult(LONG), ToolResult("next")])
    steps = _steps(condition)
    steps[1]["on_failure"] = policy
    steps.append({"tool_name": "list_hosts"})
    if scheduled:
        channel = FakeChannel(id=555)
        h = _handlers(tool_executor=ex, tool_loop=_runner(ex))
        ok = await h._run_scheduled_workflow(channel, {"requester_id": "4242", "steps": steps})
        assert "full output unavailable" in channel.sent_texts[-1].lower()
        assert ok == (policy == "continue")
    else:
        task = make_task(steps)
        await run_background_task(task, ex, _FakeSkillManager())
        assert "full output unavailable" in task.results[1].output.lower()
        assert task.results[1].status == "error"
        assert task.status == ("completed" if policy == "continue" else "failed")
    assert [call.args[0] for call in ex.execute.await_args_list] == (
        ["run_command", "list_hosts"] if policy == "continue" else ["run_command"]
    )


@pytest.mark.parametrize("scheduled", [False, True])
async def test_ranked_text_survives_skipped_step(tmp_path, scheduled):
    ex = executor(tmp_path)
    ex.execute = AsyncMock(side_effect=[RankedOutput("excerpt", matches=(LONG,)), "done"])
    steps = _steps("ready")
    steps.insert(1, {"tool_name": "skip", "condition": "absent"})
    if scheduled:
        ex._permission_manager = PermissionManager({}, overrides_path=str(tmp_path / "rbac.json"))
        h = _handlers(tool_executor=ex, tool_loop=_runner(ex))
        assert await h._run_scheduled_workflow(FakeChannel(id=555), {"steps": steps})
        assert ex._permission_manager.get_tier("scheduler") == "user"
    else:
        task = make_task(steps)
        await run_background_task(task, ex, _FakeSkillManager())
        assert [r.status for r in task.results] == ["ok", "skipped", "ok"]
    assert [call.args[0] for call in ex.execute.await_args_list] == ["run_command", "run_command"]


@pytest.mark.parametrize("unavailable", ["expired", "origin", "retrieval", "channel", "partial"])
async def test_scheduled_condition_requires_authorized_complete_text(tmp_path, unavailable):
    ex = executor(tmp_path)
    output = ex.deliver_output(LONG, tool_name="run_command", tool_input={}, user_id="4242",
                               channel_id="other" if unavailable == "channel" else "555")
    if unavailable == "expired":
        ex._ensure_output_store().clock = lambda: 10**12
    elif unavailable in {"origin", "retrieval"}:
        blocked = "run_command" if unavailable == "origin" else "get_tool_output"
        ex._builtin_policy = SimpleNamespace(is_disabled=lambda name: name == blocked)
    elif unavailable == "partial":
        output = "partial"
    dispatch = AsyncMock(return_value=ToolResult(output, truncated=True))
    h = _handlers(tool_executor=ex, tool_loop=SimpleNamespace(dispatch_loop_tool_inner=dispatch))
    channel = FakeChannel(id=555)
    assert not await h._run_scheduled_workflow(channel, {
        "requester_id": "4242", "steps": _steps("!READY"),
    })
    assert "full output unavailable" in channel.sent_texts[-1].lower()
    dispatch.assert_awaited_once()


async def test_plain_lookalike_json_cannot_supply_retained_text(tmp_path):
    ex = executor(tmp_path)
    preview = ex.deliver_output(LONG, tool_name="run_command", tool_input={}, user_id="4242")
    assert json.loads(preview)["cursor"]
    ex.execute = AsyncMock(return_value=ToolResult(str(preview)))
    task = make_task(_steps("READY"))
    await run_background_task(task, ex, _FakeSkillManager())
    assert task.results[1].status == "skipped"
    ex.execute.assert_awaited_once()


async def test_collected_agent_condition_uses_full_result_not_summary(tmp_path):
    ex = executor(tmp_path)
    agents = _tools()
    agents._agent_manager.wait_for_agents = AsyncMock(return_value={
        "a1": {"status": "completed", "label": "worker", "result": LONG},
    })
    ex.execute = AsyncMock(side_effect=[ToolResult("spawned (ID: `a1`)"), "done"])
    channel = FakeChannel(id=555)
    h = _handlers(tool_executor=ex, tool_loop=_runner(ex), agent_task_tools=agents)
    assert await h._run_scheduled_workflow(channel, {"steps": [
        {"tool_name": "spawn_agent"}, {"tool_name": "followup", "condition": "ready"},
    ]})
    assert ex.execute.await_count == 2
    assert "READY" not in channel.sent_texts[-1]


@pytest.mark.parametrize("scheduled", [False, True])
async def test_mixed_media_condition_uses_only_retained_text(tmp_path, scheduled):
    ex = executor(tmp_path)
    mixed = ToolResult(
        output=LONG, attachments=(BinaryAttachment(1, "resource", "text/plain", b"other"),),
        image_blocks=({"type": "image"},),
    )
    ex.execute = AsyncMock(side_effect=[mixed, "done"])
    steps = _steps("READY")
    if scheduled:
        h = _handlers(tool_executor=ex, tool_loop=_runner(ex))
        assert await h._run_scheduled_workflow(FakeChannel(id=555), {"steps": steps})
    else:
        task = make_task(steps)
        await run_background_task(task, ex, _FakeSkillManager())
        assert task.status == "completed"
    assert ex.execute.await_count == 2


async def test_scheduled_condition_error_survives_long_summary(tmp_path):
    ex = executor(tmp_path)
    ex.execute = AsyncMock(side_effect=["x" * 1600, ToolResult("y" * 1600, truncated=True)])
    channel = FakeChannel(id=555)
    h = _handlers(tool_executor=ex, tool_loop=_runner(ex))
    steps = [{"tool_name": "start"}, *_steps("READY")]
    assert not await h._run_scheduled_workflow(channel, {"steps": steps})
    assert "full output unavailable" in channel.sent_texts[-1].lower()
    assert len(channel.sent_texts[-1]) < 2000


def test_an_executor_without_authorized_retrieval_reads_no_complete_text():
    # Embedded executors have no get_tool_output path: the text is incomplete, not "".
    from src.tools.output_delivery import DeliveredOutput
    from src.tools.runtime_delivery import complete_output_text

    preview = DeliveredOutput("head ... tail")
    preview.retained_text_id = "retained-1"
    assert complete_output_text(SimpleNamespace(), preview, user_id="4242") is None
