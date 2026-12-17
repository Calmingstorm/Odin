"""Final review of PR #850: a schedule's retries never replay a run stopped by a failure
this release started reporting (a refused search, a browser action that may have acted,
a list, skill or import change). The scheduler still replays every other failure; that a
NonRetryableScheduleError sets no retry is pinned in tests/test_scheduler.py. Scheduled
checks admit only command tools (ALLOWED_CHECK_TOOLS), so none of these reach a check."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src.discord.scheduled_events import FAILURES_NOT_REPLAYED
from src.scheduler.scheduler import NonRetryableScheduleError
from src.tools.registry import TOOL_MAP
from src.tools.result_validator import ToolResult
from tests.characterization.test_scheduled_events import schedule
from tests.fakes import FakeChannel, FakeLLM, make_bot


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def bot_and_channel():
    bot = make_bot(fake_llm=FakeLLM([]))
    channel = FakeChannel(id=777)
    bot.get_channel = lambda cid: channel if int(cid) == 777 else None
    return bot, channel

REFUSED = "Error: the search engine refused this search with a bot check."


def test_every_listed_tool_exists():
    assert FAILURES_NOT_REPLAYED <= set(TOOL_MAP)


def _workflow(first_tool, first_input):
    return schedule(
        action="workflow", max_retries=1,
        steps=[
            {"tool_name": first_tool, "tool_input": first_input},
            {"tool_name": "run_command", "tool_input": {"host": "h", "command": "b"}},
        ],
    )


async def test_a_refused_search_step_is_reported_and_not_replayed(bot_and_channel):
    bot, channel = bot_and_channel
    bot.tool_executor.execute = AsyncMock(
        return_value=ToolResult(output=REFUSED, ok=False, tool_name="web_search"),
    )
    with pytest.raises(NonRetryableScheduleError, match="web_search failed"):
        await bot.scheduled_events._on_scheduled_task(_workflow("web_search", {"query": "q"}))
    assert bot.tool_executor.execute.await_count == 1
    assert "FAILED" in channel.sent_texts[0] and "Workflow aborted" in channel.sent_texts[0]


async def test_a_submit_with_an_unknown_outcome_is_not_replayed(bot_and_channel):
    bot, channel = bot_and_channel
    bot.tool_executor.execute = AsyncMock(return_value=ToolResult(
        output="Filled `#go` and submitted it, but the page could not be read afterwards",
        ok=False, tool_name="browser_fill", uncertain_outcome=True,
    ))
    with pytest.raises(NonRetryableScheduleError, match="step browser_fill has an unknown"):
        await bot.scheduled_events._on_scheduled_task(_workflow(
            "browser_fill", {"url": "https://example.com/", "selector": "#q", "value": "x",
                             "submit": True}))
    assert bot.tool_executor.execute.await_count == 1
    # A one-time schedule never reaches the failure alert: the run itself must say so.
    assert len(channel.sent_texts) == 1
    assert "OUTCOME UNKNOWN" in channel.sent_texts[0]
    assert "not replayed" in channel.sent_texts[0]


async def test_an_unknown_outcome_survives_a_long_report(bot_and_channel):
    # Second re-review of PR #850: two long successful steps must not push the warning
    # past the report's cut.
    bot, channel = bot_and_channel
    bot.tool_executor.execute = AsyncMock(side_effect=[
        ToolResult(output="a" * 1000, tool_name="run_command"),
        ToolResult(output="b" * 1000, tool_name="run_command"),
        ToolResult(output="Filled `#q` and submitted it, but the page could not be read",
                   ok=False, tool_name="browser_fill", uncertain_outcome=True),
    ])
    sched = schedule(action="workflow", max_retries=1, steps=[
        {"tool_name": "run_command", "tool_input": {"host": "h", "command": "a"}},
        {"tool_name": "run_command", "tool_input": {"host": "h", "command": "b"}},
        {"tool_name": "browser_fill", "tool_input": {
            "url": "https://example.com/", "selector": "#q", "value": "x", "submit": True}},
    ])
    with pytest.raises(NonRetryableScheduleError, match="step browser_fill has an unknown"):
        await bot.scheduled_events._on_scheduled_task(sched)
    [report] = channel.sent_texts
    assert len(report) <= 2000 and report.endswith("... (truncated)")
    assert "OUTCOME UNKNOWN" in report and "not replayed" in report


@pytest.mark.parametrize("on_failure", ["abort", "continue"])
async def test_a_null_description_cannot_make_an_unknown_outcome_replayable(
    bot_and_channel, on_failure,
):
    # Third re-review of PR #850: an optional field must not decide a second submission.
    bot, channel = bot_and_channel
    bot.tool_executor.execute = AsyncMock(side_effect=[
        ToolResult(output="Filled `#q` and submitted it, but the page could not be read",
                   ok=False, tool_name="browser_fill", uncertain_outcome=True),
        ToolResult(output="never runs", tool_name="run_command"),
    ])
    sched = _workflow("browser_fill", {
        "url": "https://example.com/form", "selector": "#q", "value": "x", "submit": True})
    sched["steps"][0].update(description=None, on_failure=on_failure)
    with pytest.raises(NonRetryableScheduleError, match="step browser_fill has an unknown"):
        await bot.scheduled_events._on_scheduled_task(sched)
    assert bot.tool_executor.execute.await_count == 1
    [report] = channel.sent_texts
    assert "(`browser_fill`): OUTCOME UNKNOWN" in report


async def test_an_unknown_outcome_stays_unreplayable_when_its_report_cannot_post(
    bot_and_channel,
):
    bot, channel = bot_and_channel
    bot.tool_executor.execute = AsyncMock(return_value=ToolResult(
        output="Clicked `#go`, but the page could not be read afterwards",
        ok=False, tool_name="browser_click", uncertain_outcome=True,
    ))
    channel.send = AsyncMock(side_effect=RuntimeError("discord unavailable"))
    with pytest.raises(NonRetryableScheduleError, match="step browser_click has an unknown"):
        await bot.scheduled_events._on_scheduled_task(_workflow(
            "browser_click", {"url": "https://example.com/", "selector": "#go"}))
    channel.send.assert_awaited_once()


async def test_a_command_step_failure_is_still_replayed(bot_and_channel):
    bot, channel = bot_and_channel
    bot.tool_executor.execute = AsyncMock(
        return_value=ToolResult(output="boom", ok=False, tool_name="run_command"),
    )
    with pytest.raises(RuntimeError, match="Scheduled workflow failed") as caught:
        await bot.scheduled_events._on_scheduled_task(
            _workflow("run_command", {"host": "h", "command": "a"}))
    assert not isinstance(caught.value, NonRetryableScheduleError)


async def test_a_continued_failure_does_not_stop_a_later_replay(bot_and_channel):
    bot, channel = bot_and_channel
    bot.tool_executor.execute = AsyncMock(side_effect=[
        ToolResult(output=REFUSED, ok=False, tool_name="web_search"),
        ToolResult(output="boom", ok=False, tool_name="run_command"),
    ])
    sched = _workflow("web_search", {"query": "q"})
    sched["steps"][0]["on_failure"] = "continue"
    with pytest.raises(RuntimeError, match="Scheduled workflow failed") as caught:
        await bot.scheduled_events._on_scheduled_task(sched)
    assert not isinstance(caught.value, NonRetryableScheduleError)


async def test_a_failure_not_replayed_stays_so_when_its_report_cannot_be_posted(
    bot_and_channel,
):
    bot, channel = bot_and_channel
    bot.tool_executor.execute = AsyncMock(
        return_value=ToolResult(output=REFUSED, ok=False, tool_name="web_search"),
    )
    channel.send = AsyncMock(side_effect=RuntimeError("discord unavailable"))
    with pytest.raises(NonRetryableScheduleError, match="posting the results also failed"):
        await bot.scheduled_events._on_scheduled_task(_workflow("web_search", {"query": "q"}))
