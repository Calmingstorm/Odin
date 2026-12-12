"""#816: a loop whose final report is longer than one Discord message still
stops when the model ends it with LOOP_STOP. The display cut happens before
the loop manager looks for the stop request, so the cut must keep it."""

from __future__ import annotations

from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.discord.tool_loop import ToolLoopRunner
from src.tools.autonomous_loop import LOOP_STOP_SENTINEL, LoopManager


async def _run_loop(report_chars: int) -> tuple[int, int]:
    runner = object.__new__(ToolLoopRunner)
    runner._turn_recorder = N(_maybe_loop_reflect=lambda **kw: None)
    manager = LoopManager()
    channel = N(id=1, send=AsyncMock())
    manager._interruptible_wait = AsyncMock(return_value=False)

    async def iteration(*args):
        return await runner._finalize_loop(N(
            final_text="a" * report_chars + "\n" + LOOP_STOP_SENTINEL,
            completed_naturally=True, _trajectory=None, _loop_details=[],
            _loop_id="test", prompt="check", user_id="1",
        ))

    loop_id = manager.start_loop("check", channel, "1", "test", iteration,
                                 stop_condition="done", max_iterations=3)
    info = manager._loops[loop_id]
    await info._task
    return info.iteration_count, manager._interruptible_wait.await_count


@pytest.mark.asyncio
@pytest.mark.parametrize("report_chars", [1_800, 2_100, 6_000])
async def test_loop_stops_after_one_iteration_whatever_the_report_length(report_chars):
    iterations, waits = await _run_loop(report_chars)
    assert (iterations, waits) == (1, 0)


@pytest.mark.asyncio
async def test_a_long_report_is_still_cut_for_display_and_the_marker_is_not_posted():
    runner = object.__new__(ToolLoopRunner)
    runner._turn_recorder = N(_maybe_loop_reflect=lambda **kw: None)
    st = N(final_text="b" * 6_000 + "\n" + LOOP_STOP_SENTINEL, completed_naturally=True,
           _trajectory=None, _loop_details=[], _loop_id="t", prompt="p", user_id="1")
    text = await runner._finalize_loop(st)
    assert "... (truncated)" in text
    assert text.count("b") < 2_000
    assert text.rstrip().endswith(LOOP_STOP_SENTINEL)


@pytest.mark.asyncio
async def test_a_cut_at_the_marker_never_posts_a_fragment_of_it():
    from src.discord.tool_loop import DISCORD_MAX_LEN

    runner = object.__new__(ToolLoopRunner)
    runner._turn_recorder = N(_maybe_loop_reflect=lambda **kw: None)
    manager = LoopManager()
    channel = N(id=1, send=AsyncMock())
    manager._interruptible_wait = AsyncMock(return_value=False)
    text = "a" * (DISCORD_MAX_LEN - 55) + "\n" + LOOP_STOP_SENTINEL + "\n" + "b" * 100

    async def iteration(*args):
        return await runner._finalize_loop(N(
            final_text=text, completed_naturally=True, _trajectory=None, _loop_details=[],
            _loop_id="test", prompt="check", user_id="1",
        ))

    loop_id = manager.start_loop("check", channel, "1", "test", iteration,
                                 stop_condition="done", max_iterations=3)
    info = manager._loops[loop_id]
    await info._task
    posts = [c.args[0] for c in channel.send.await_args_list]
    assert info.iteration_count == 1
    assert posts and not any("LOOP" in p for p in posts)
