"""Scheduled report delivery through real retention and pagination, without Discord."""

import json
from unittest.mock import AsyncMock

import pytest

from src.discord.scheduled_report import PAGINATED_EMBED_V1, ScheduledReportPaginationService
from tests.test_executor_output_retention import executor
from tests.test_scheduled_events import _handlers
from tests.test_scheduled_report import _Channel, _registry
from tests.test_workflow_retained_output import _runner


@pytest.mark.parametrize("unavailable", [False, True])
async def test_report_from_retained_output(tmp_path, unavailable):
    pages = [{"title": f"Page {i}", "description": str(i) * 3400} for i in range(4)]
    raw = json.dumps({"format": PAGINATED_EMBED_V1, "pages": pages})
    assert len(raw) > 12000
    ex = executor(tmp_path)
    ex._handle_run_command = AsyncMock(return_value=(raw, 0))
    if unavailable:
        ex._ensure_output_store().per_result_bytes = 100
    channel = _Channel()
    state_path = tmp_path / "reports.json"
    service = ScheduledReportPaginationService(
        registry=_registry(), data_path=state_path, get_channel=lambda _: channel,
    )
    h = _handlers(get_channel=lambda _: channel, tool_executor=ex, tool_loop=_runner(ex),
                  scheduled_reports=service)
    check = {"action": "check", "description": "fixture", "channel_id": str(channel.id),
             "tool_name": "run_command", "tool_input": {"command": "inert"},
             "report_format": PAGINATED_EMBED_V1, "requester_id": "4242"}
    if unavailable:
        with pytest.raises(RuntimeError, match="full output unavailable"):
            await h._on_scheduled_task(check)
        assert "full output unavailable" in channel.send.await_args.args[0]
        assert not state_path.exists()
    else:
        await h._on_scheduled_task(check)
        posted = channel.send.await_args.kwargs["embed"]
        assert posted.description == pages[0]["description"]
        stored = json.loads(state_path.read_text())[0]["projection"]["pages"]
        assert [p["description"] for p in stored] == [p["description"] for p in pages]
    ex._handle_run_command.assert_awaited_once()
    channel.send.assert_awaited_once()
