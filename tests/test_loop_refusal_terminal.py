"""#800 for loops: a refused goal ends the loop after its first refusal (no
resubmission, no completion announcement), and a transport error without a
retry time no longer crashes the error handler."""

from __future__ import annotations

from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.error_presentation import LLM_REFUSED_TEXT
from src.llm.errors import LLMRequestError, LLMTransportError
from src.tools.autonomous_loop import LoopIterationResult, LoopManager


async def _run(callback, max_iterations):
    manager = LoopManager()
    channel = N(id=1, send=AsyncMock())
    manager._interruptible_wait = AsyncMock(return_value=False)
    loop_id = manager.start_loop("goal", channel, "1", "test", callback,
                                 stop_condition="done", max_iterations=max_iterations)
    info = manager._loops[loop_id]
    await info._task
    posts = [c.args[0] for c in channel.send.await_args_list]
    return info, posts, callback


@pytest.mark.asyncio
@pytest.mark.parametrize("max_iterations", [1, 5])
async def test_a_refused_iteration_result_ends_the_loop(max_iterations):
    callback = AsyncMock(return_value=LoopIterationResult(
        LLM_REFUSED_TEXT, is_error=True, failure_class="refused"))
    info, posts, cb = await _run(callback, max_iterations)
    assert cb.await_count == 1
    assert info.status == "error"
    assert any(p.endswith(LLM_REFUSED_TEXT) and "stopped" in p for p in posts)
    assert not any("completed after" in p for p in posts)


@pytest.mark.asyncio
async def test_a_refusal_raised_by_the_callback_ends_the_loop():
    callback = AsyncMock(side_effect=LLMRequestError("no", code="cyber_policy"))
    info, posts, cb = await _run(callback, 5)
    assert cb.await_count == 1
    assert info.status == "error"
    assert any(LLM_REFUSED_TEXT in p for p in posts)


@pytest.mark.asyncio
async def test_a_transport_error_without_retry_time_is_handled_not_crashed():
    callback = AsyncMock(side_effect=[LLMTransportError("network"), "all good"])
    info, posts, cb = await _run(callback, 2)
    assert cb.await_count == 2
    assert any("ERROR" in h for h in info._iteration_history)
    assert info.status == "completed"
