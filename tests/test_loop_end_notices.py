"""What a loop says at its end (#925), and what a silent loop keeps to itself (#869)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.error_presentation import INCOMPLETE_RESPONSE_NOTE
from src.llm.errors import LLMTransportError
from src.tools.autonomous_loop import LoopIterationResult, LoopManager

FAILED = LoopIterationResult("The backup host did not answer.", is_error=True)


async def _run(results, *, mode="notify", runs=None):
    """Run a loop to its end without its waits; returns it and what it posted."""
    manager = LoopManager()
    manager._interruptible_wait = AsyncMock(return_value=False)
    channel = SimpleNamespace(id=1, send=AsyncMock())
    loop_id = manager.start_loop(
        "check the backup", channel, "1", "sam", AsyncMock(side_effect=list(results)),
        mode=mode, stop_condition="done", max_iterations=runs or len(results))
    loop = manager._loops[loop_id]
    await loop._task
    posts = [call.args[0].replace(loop_id, "ID") for call in channel.send.await_args_list]
    return loop, posts


async def test_a_loop_whose_runs_all_worked_ends_as_before():
    loop, posts = await _run(["one", "two", "three"])
    assert loop.status == "completed"
    assert posts == ["one", "two", "three", "Loop `ID` completed after 3 iterations."]


@pytest.mark.parametrize("runs,notice", [
    (1, "Loop `ID` ended: its only iteration failed. Error: The backup host did not answer."),
    (3, "Loop `ID` ended after 3 iterations and all of them failed. "
        "Error: The backup host did not answer."),
    (4, "Loop `ID` ended after 4 iterations and all of them failed. "
        "Error: The backup host did not answer."),
])
async def test_a_short_loop_whose_runs_all_failed_is_not_completed(runs, notice):
    loop, posts = await _run([FAILED] * runs)
    assert loop.status == "error"
    assert posts == [notice]


async def test_five_failures_in_a_row_still_stop_a_loop_early():
    loop, posts = await _run([FAILED] * 8)
    assert (loop.status, loop.iteration_count) == ("error", 5)
    assert posts == ["Loop `ID` stopped after 5 consecutive errors. "
                     "Last error: The backup host did not answer."]


async def test_a_loop_that_failed_only_at_its_end_says_so():
    loop, posts = await _run(["fine", FAILED])
    assert loop.status == "completed"  # some of its runs did work
    assert posts == ["fine", "Loop `ID` ended after 2 iterations and the last one failed. "
                             "Error: The backup host did not answer."]


@pytest.mark.parametrize("runs,start", [
    (2, "Loop `ID` ended after 2 iterations and all of them failed. Error: 1 word"),
    (5, "Loop `ID` stopped after 5 consecutive errors. Last error: 1 word"),
])
async def test_a_long_answer_that_was_cut_off_still_fits_in_the_notice(runs, start):
    answer = " ".join(f"{n} words" for n in range(1, 900))
    cut_off = LoopIterationResult(f"{answer}\n\n{INCOMPLETE_RESPONSE_NOTE}", is_error=True)
    loop, [post] = await _run([cut_off] * runs)
    assert loop.status == "error" and len(post) <= 2000  # Discord refuses a longer one
    assert post.startswith(start) and post.endswith(INCOMPLETE_RESPONSE_NOTE)


async def test_a_failure_that_a_later_run_made_good_is_not_an_ending():
    loop, posts = await _run([FAILED, FAILED, "fine"])
    assert loop.status == "completed"
    assert posts == ["fine", "Loop `ID` completed after 3 iterations."]


async def test_the_reason_is_the_readable_text_never_the_providers_page():
    page = "<html><body>502 Bad Gateway from 10.0.0.7</body></html>"
    loop, posts = await _run([LLMTransportError(page)])
    assert loop.status == "error"
    assert len(posts) == 1 and posts[0].startswith("Loop `ID` ended: its only iteration failed.")
    assert "<html>" not in posts[0] and "10.0.0.7" not in posts[0]


@pytest.mark.parametrize("mode,said", [
    ("silent", []),
    ("notify", ["same", "same", "same",
                "Loop `ID`: 3 identical outputs detected — increasing interval from "
                "60s to 120s.", "same"]),
])
async def test_a_silent_loop_slows_down_without_a_notice_and_still_says_it_ended(mode, said):
    loop, posts = await _run(["same"] * 4, mode=mode)
    assert loop.interval_seconds == 120  # it does slow down
    assert posts == [*said, "Loop `ID` completed after 4 iterations."]


async def test_a_silent_loop_still_reports_what_it_marks_and_how_it_failed():
    loop, posts = await _run(["all quiet", "[ALERT] disk full", FAILED], mode="silent")
    assert loop.status == "completed"
    assert posts == ["[ALERT] disk full",
                     "Loop `ID` ended after 3 iterations and the last one failed. "
                     "Error: The backup host did not answer."]
