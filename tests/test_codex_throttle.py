"""End-to-end refusal routing with real client/pool and scripted HTTP responses."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.agents.execution_context import agent_dispatch
from src.llm import errors
from src.llm.auxiliary import AuxiliaryLLMClient
from src.llm.context_compressor import SurfaceBoundary
from src.llm.model_breaker import ModelCapacityBreaker
from src.llm.recovery import RecoveryPolicy, generate_with_recovery
from tests.test_agent_transcript_contract import agent
from tests.test_chat_loop_recovery import _Gateway, _runner
from tests.test_codex_reliability import (
    TEXT_OK_SSE,
    FakeResp,
    FakeSession,
    _client,
    _mem_pool,
    _sse,
)
from tests.test_llm_gateway import _gw


def _wire(client, *script):
    accounts = []
    session = FakeSession(list(script) + [FakeResp(200, sse_lines=TEXT_OK_SSE)])
    post = session.post

    def send(*args, **kwargs):
        accounts.append(kwargs["headers"].get("ChatGPT-Account-Id"))
        return post(*args, **kwargs)

    session.post = send
    client._get_session = AsyncMock(return_value=session)
    return accounts


def _limited(delay):
    return FakeResp(429, headers={"Retry-After": str(delay)})


@pytest.mark.parametrize("tries", [0, 1])
async def test_chat_cycles_once_per_ready_login_then_uses_earliest_hint(monkeypatch, tries):
    pool = _mem_pool(3)
    await pool.set_active(0)
    client = _client(pool, tries)
    accounts = _wire(client, _limited(60), _limited(11), _limited(300))
    waits = []

    async def check(seconds):
        assert not pool._pool_lock.locked() and client._open_requests == 0
        waits.append(seconds)

    monkeypatch.setattr("src.llm.codex_throttle.sleep", check)
    assert await client.chat([], "") == "hello"
    assert accounts == ["acct-0", "acct-1", "acct-2", "acct-1"]
    assert len(waits) == 1 and 11 <= waits[0] <= 14
    assert pool._manual_active_index == pool._current_index == 0


@pytest.mark.parametrize("step_short", [False, True])
async def test_agent_respects_long_stream_hint_total_wait_and_step(monkeypatch, step_short, caplog):
    pool = _mem_pool(2)
    await pool.set_active(0)
    client = _client(pool, 0)
    refusal = FakeResp(200, sse_lines=_sse([{
        "type": "response.failed", "response": {"error": {
            "type": "server_error", "code": "slow_down", "headers": {"Retry-After": "145"},
        }},
    }]))
    accounts = _wire(client, refusal, *([] if step_short else [_limited(100)]))
    waits = AsyncMock()
    monkeypatch.setattr("src.llm.codex_throttle.sleep", waits)
    events = []
    answer = await generate_with_recovery(
        lambda: client.chat_with_tools([], "", [], progress_observer=events.append),
        policy=RecoveryPolicy(deadline_seconds=200), wait_on_throttle=True,
        step_deadline=time.monotonic() + (60 if step_short else 900),
    )
    assert answer.text == "hello"
    assert accounts == (["acct-0", "acct-1"] if step_short else ["acct-0", "acct-0", "acct-1"])
    hints = [ev.wait_seconds for ev in events if ev.kind == "throttle"]
    if step_short:
        assert not hints and not waits.called
    else:
        assert len(hints) == 1 and 145 < hints[0] <= 148
        waits.assert_awaited_once_with(hints[0])
    assert sum("Codex throttle" in r.message for r in caplog.records) == len(accounts) - 1
    assert "stream terminal failure" not in caplog.text
    assert pool._current_index == pool._manual_active_index == 0


async def test_loop_cancellation_and_caller_timeout_interrupt_real_throttle(monkeypatch):
    client = _client(_mem_pool(2))
    accounts = _wire(client, _limited(10))
    gateway = _Gateway(None)
    gateway.client = gateway.codex_client = client
    cancel = asyncio.Event()
    state = SimpleNamespace(
        messages=[{"role": "user", "content": "goal"}], system_prompt="sys", tools=[],
        _boundary=SurfaceBoundary(request_start=0), _char_latch=None,
        context_recoveries=[], _iteration_index=0,
    )

    async def block(delay):
        cancel.set()
        await asyncio.Future()

    monkeypatch.setattr("src.llm.codex_throttle.sleep", block)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(_runner(gateway)._call_loop_llm(state, cancel_event=cancel), 2)
    assert accounts == ["acct-0"] and client._open_requests == 0
    single = _client()
    accounts = _wire(single, _limited(10))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(single.chat([], ""), 0.05)
    assert accounts == [None] and single._open_requests == 0


async def test_terminal_throttle_skips_guard_and_duplicate_auxiliary_budget():
    pool = _mem_pool(1)
    primary, cheap = _client(pool), _client(pool)
    guard = Mock()
    guard.check.return_value = None
    aux = AuxiliaryLLMClient(cheap, primary)
    gateway = _gw(codex=primary, aux=aux, guard=guard)
    gateway._recovery_policy_source = lambda: RecoveryPolicy(deadline_seconds=10)
    gateway.wire_callbacks()
    main_calls = _wire(primary, _limited(20))
    aux_calls = _wire(cheap, _limited(20))
    with pytest.raises(errors.CodexThrottleError):
        await gateway.call_with_tools(messages=[], system="", tools=[])
    with pytest.raises(errors.CodexThrottleError):
        await aux.chat([], "", task="compaction")
    assert main_calls == aux_calls == ["acct-0"]
    assert gateway.inflight_requests == 0
    guard.record_failure.assert_not_called()
    guard.mark_degraded_transient.assert_not_called()
    assert not primary.breaker._failure_count and not cheap.breaker._failure_count


@pytest.mark.parametrize("provider", ["compat", "ollama"])
async def test_aux_uses_independent_primary_without_waiting(monkeypatch, provider):
    cheap = _client(_mem_pool(2))
    primary = SimpleNamespace(chat=AsyncMock(return_value="summary"), model=provider)
    aux = AuxiliaryLLMClient(cheap, primary, primary_model=provider)
    calls = _wire(cheap, _limited(20), _limited(5))
    waits = AsyncMock()
    monkeypatch.setattr("src.llm.codex_throttle.sleep", waits)
    assert await aux.chat([], "sys", task="compaction") == "summary"
    assert calls == ["acct-0", "acct-1"]
    waits.assert_not_awaited()
    primary.chat.assert_awaited_once_with([], "sys", max_tokens=None, model=provider)


async def test_reload_during_wait_and_during_borrow(monkeypatch):
    from src.llm.codex_throttle import ThrottleRoute

    pool = _mem_pool(1)
    route = ThrottleRoute(60, wait_first=True)
    _, _, index = await pool.acquire()

    async def remove(seconds):
        pool._accounts.clear()

    monkeypatch.setattr("src.llm.codex_throttle.sleep", remove)
    with pytest.raises(errors.CodexThrottleError):
        await route.reroute(pool, index, 5, 1)
    with pytest.raises(errors.CodexThrottleError):
        await route.after_rotation(pool, get_pool=lambda: None)
    pool = _mem_pool(2)
    route = ThrottleRoute(60)
    live = [pool]

    async def swap(*args):
        live[0] = _client().auth
        return "stale", "removed", 1

    monkeypatch.setattr(pool, "acquire_ready_for_request", swap)
    assert await route.reroute(pool, 0, 5, 1, get_pool=lambda: live[0]) == ("tok", None, 0)


async def test_throttle_then_invalidated_routes_around_both_accounts():
    pool = _mem_pool(3)
    client = _client(pool, 2)
    accounts = _wire(client, _limited(60), FakeResp(401, body=b"invalidated"))
    assert await client.chat([], "") == "hello"
    assert accounts == ["acct-0", "acct-1", "acct-2"]
    assert pool._current_index == 0 and not pool.current.is_rate_limited()


async def test_same_pool_fallback_inherits_exclusions():
    pool = _mem_pool(2)
    primary, cheap = _client(pool), _client(pool)
    cheap_calls = _wire(cheap, _limited(30), FakeResp(503))
    main_calls = _wire(primary)
    aux = AuxiliaryLLMClient(cheap, primary)
    assert await aux.chat([], "", task="compaction") == "hello"
    assert cheap_calls == ["acct-0", "acct-1"] and main_calls == ["acct-1"]


@pytest.mark.parametrize("reopened", [False, True])
async def test_throttle_releases_half_open_probes_during_wait(monkeypatch, reopened):
    client = _client(_mem_pool(1))
    client.breaker.failure_threshold = 1
    client.breaker.recovery_timeout = 0
    client.breaker.record_failure()
    model = ModelCapacityBreaker("test", generation_threshold=1)
    model.record_generation_failure()
    model._opened_at = 0
    accounts = _wire(client, _limited(1))

    async def wait(seconds):
        assert model.snapshot()["probe_eligible"]
        assert client.breaker._probe_owner is None
        if reopened:
            model.attempt_failed_capacity(model.acquire_attempt())

    monkeypatch.setattr("src.llm.codex_throttle.sleep", wait)
    request = generate_with_recovery(
        lambda: client.chat([], ""), policy=RecoveryPolicy(), breaker=model,
    )
    if reopened:
        with pytest.raises(errors.CodexThrottleError):
            await request
        assert len(accounts) == 1
    else:
        assert await request == "hello"
        assert model.state == client.breaker.state == "closed"


async def test_agent_and_loop_image_scope_only_during_dispatch(monkeypatch):
    from src.llm import codex_throttle as throttle

    runner = _runner(_Gateway(None))
    runner._outer_tool_timeout = lambda *_: 60
    runner._audit_loop_tool_outcome = AsyncMock()
    worker = agent()
    worker.set_phase("executing_tool", time.time() + 20)
    observed = []

    async def wait(_seconds):
        observed.append(worker.activity()["activity"])

    async def dispatch(*args):
        route = throttle.current_route.get()
        assert route.wait_first
        await route.reroute(_mem_pool(2), 0, 5, 1)
        return "done"

    monkeypatch.setattr(throttle, "sleep", wait)
    runner.dispatch_loop_tool_inner = dispatch
    args = ("generate_image", {}, None, "u")
    with agent_dispatch(worker, {}):
        assert await runner.dispatch_loop_tool(*args) == "done"
    assert "throttled by Codex" in observed[0]
    assert await runner.dispatch_loop_tool(*args, audit_owned_by_caller=True) == "done"
    assert len(observed) == 2 and throttle.current_route.get() is None


@pytest.mark.parametrize("stop", ["before", "during", "none"])
async def test_chat_image_stop_only_at_clear_refusal(monkeypatch, stop):
    from src.llm import codex_throttle as throttle

    runner = _runner(_Gateway(None))
    cancel = asyncio.Event()
    block = SimpleNamespace(name="generate_image", input={})
    monkeypatch.setattr(throttle, "uniform", lambda *_: 0.02)

    async def generate(*args):
        route = throttle.current_route.get()
        if stop == "before":
            cancel.set()
        if stop == "during":
            asyncio.get_running_loop().call_soon(cancel.set)
        try:
            await route.reroute(_mem_pool(1), 0, 0, 1)
        except errors.CodexThrottleError:
            return {"stopped": True}
        return {"stopped": False}

    runner._run_one_tool = generate
    result = await runner._run_one_tool_with_timeout(SimpleNamespace(_cancel=cancel), block, 5)
    assert result == {"stopped": stop != "none"}
