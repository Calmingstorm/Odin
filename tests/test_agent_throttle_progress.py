"""Agent throttle waits are visible, cancellable and bounded by the current step."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.agents import manager
from src.discord.native_tools import agents_tasks
from src.llm.progress import GenerationProgress
from tests.test_agent_context_overflow import _messages, _overflow_error
from tests.test_agent_transcript_contract import agent
from tests.test_native_agents_tasks import _cfg, _fake_gateway, _message, _tools


def test_throttle_countdown_does_not_count_as_generation_progress(monkeypatch):
    worker = agent()
    tick = 100.0
    monkeypatch.setattr(manager, "time", SimpleNamespace(time=lambda: 500, monotonic=lambda: tick))
    worker.set_phase("generating", 590)
    observe = worker.observe_generation_progress
    observe(GenerationProgress("retry", "codex"))
    initial = worker.activity()
    observe(GenerationProgress("throttle", "codex", wait_seconds=11.054))
    tick += 10.5
    assert worker.activity() == {
        **initial,
        "activity": "generating for 0s; attempt 1; throttled by Codex, waiting 1s to retry",
    }
    tick += 1
    assert worker.activity() == initial

    observe(GenerationProgress("substantive", "codex"))
    observe(GenerationProgress("discarded", "codex", discarded_text_chars=7))
    observe(GenerationProgress("throttle", "codex", wait_seconds=3))
    assert "waiting 3s to retry; discarded chars 7" in worker.activity()["activity"]
    observe(GenerationProgress("retry", "codex"))
    assert worker.activity()["activity"] == (
        "generating for 0s; attempt 2; wire 0s ago; substantive 0s ago; discarded chars 7/args 0"
    )
    observe(GenerationProgress("throttle", "codex", wait_seconds=8))
    worker.set_phase("generating", 590)
    assert "attempt 0; awaiting first wire event" in worker.activity()["activity"]


@pytest.mark.parametrize("stop", ["kill_agent", "stop_turn", "cancel_task"])
async def test_spawned_wait_visible_until_cancelled(monkeypatch, stop):
    tick = time.monotonic()
    monkeypatch.setattr(manager, "time", SimpleNamespace(
        time=time.time, monotonic=lambda: tick, monotonic_ns=time.monotonic_ns,
    ))
    recovery = AsyncMock(wraps=agents_tasks.generate_with_recovery)
    monkeypatch.setattr(agents_tasks, "generate_with_recovery", recovery)
    entered = asyncio.Event()
    sleeper = asyncio.get_running_loop().create_future()

    async def wait_for_retry(*, progress_observer, **kwargs):
        entered.set()
        progress_observer(GenerationProgress("retry", "codex"))
        progress_observer(GenerationProgress("throttle", "codex", wait_seconds=45))
        await sleeper

    client = SimpleNamespace(
        model="gpt-5.6-terra", reasoning_effort="high", provider_name="codex",
        chat_with_tools=wait_for_retry,
    )
    cfg = _cfg()
    cfg.agents.iteration_timeout_seconds = 73
    registry = manager.AgentManager()
    tools = _tools(
        get_config=lambda: cfg, llm_gateway=_fake_gateway(client), agent_manager=registry,
    )
    message = _message()
    message.id = 123
    receipt = await tools._handle_spawn_agent(message, {"label": "worker", "goal": "work"})
    assert "spawned" in receipt
    worker = next(iter(registry._agents.values()))
    task = worker._task
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert recovery.await_args.kwargs["wait_on_throttle"] is True
        assert recovery.await_args.kwargs["step_deadline"] == tick + 73
        tick += 5
        listed = tools._handle_list_agents(message)
        waited = await tools._handle_wait_for_agents(
            {"agent_ids": [worker.id], "timeout": 0}, user_id="7", channel_id="42",
        )
        for snapshot in (listed, waited):
            assert "throttled by Codex, waiting 40s to retry" in snapshot
            assert "awaiting first" not in snapshot
        assert worker.status == "running" and worker.iteration_count == 1
        assert worker.messages == [{"role": "user", "content": "work"}]
        if stop == "kill_agent":
            await tools._handle_kill_agent({"agent_id": worker.id})
        elif stop == "stop_turn":
            assert registry.kill_for_turn("123") == [worker.id]
        else:
            task.cancel()
        await asyncio.wait_for(asyncio.shield(task), timeout=2)
        assert sleeper.cancelled() and worker.status == "killed"
        assert "throttled" not in tools._handle_list_agents(message)
        assert recovery.await_count == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        registry._remove_agent(worker.id)


async def test_overflow_shares_step_deadline_and_edge_retry_renews_within_lifetime(monkeypatch):
    worker = agent()
    worker.messages = _messages(8, 10_000)
    worker.created_at = 1000
    worker.iteration_timeout = 60
    worker.max_lifetime = 85
    worker.transition(manager.AgentState.READY)
    worker.transition(manager.AgentState.EXECUTING)
    elapsed = 0
    monkeypatch.setattr(manager, "time", SimpleNamespace(
        time=lambda: 1000 + elapsed, monotonic=lambda: 100 + elapsed,
    ))
    worker.set_phase("generating", 1060)
    deadlines = []

    async def callback(*args, generation_state):
        nonlocal elapsed
        deadlines.append((generation_state["step_deadline"], worker.phase_deadline))
        if len(deadlines) == 1:
            elapsed = 12
            raise _overflow_error()
        if len(deadlines) == 2:
            elapsed = 60
            raise TimeoutError
        return {"text": "done"}

    result = await manager._call_llm_with_recovery(
        worker, callback, "sys", [], rescue_ladder=(50_000,),
        generation_state={"plan": {"is_codex": True}},
    )
    assert result is not None and result["text"] == "done"
    assert deadlines == [(160, 1060), (160, 1060), (185, 1085)]
