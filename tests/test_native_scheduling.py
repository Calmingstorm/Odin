"""Coverage for src/discord/native_tools/scheduling.py (RFC-006 P5).

Exercises the creation-time payload validation (reminder / check / workflow) and
the schedule CRUD handlers on SchedulingTools with a faked scheduler. parse_time
is patched for determinism.
"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.discord.native_tools.scheduling import SchedulingTools
from src.tools.nested_payload import ValidatedNestedPayload


def _tools(scheduler=None):
    return SchedulingTools(scheduler=scheduler or MagicMock())


def _message():
    return SimpleNamespace(channel=SimpleNamespace(id=42), author=SimpleNamespace(id=7))


class TestValidatePayload:
    def test_reminder_requires_message(self):
        t = _tools()
        assert t._validate_schedule_payload({"action": "reminder"}) is not None
        assert t._validate_schedule_payload({"action": "reminder", "message": "hi"}) is None

    def test_check_tool_name_and_command_shortcut(self):
        t = _tools()
        assert "requires 'tool_name'" in t._validate_schedule_payload({"action": "check"})
        # command shortcut backfills tool_name + tool_input
        inp: dict[str, Any] = {"action": "check", "command": "uname -r"}
        assert t._validate_schedule_payload(inp) is None
        assert inp["tool_name"] == "run_command"
        assert inp["tool_input"]["command"] == "uname -r"

    def test_check_shortcut_carries_an_explicit_host(self):
        inp: dict[str, Any] = {
            "action": "check", "tool_name": "run_command",
            "command": "df -h", "host": "configured-host",
        }
        assert _tools()._validate_schedule_payload(inp) is None
        assert inp["tool_input"] == {"command": "df -h", "host": "configured-host"}

    def test_check_missing_tool_input(self):
        t = _tools()
        assert "requires 'tool_input'" in t._validate_schedule_payload(
            {"action": "check", "tool_name": "some_tool"}
        )

    def test_check_tool_input_from_single_step(self):
        t = _tools()
        inp = {
            "action": "check",
            "tool_name": "run_command",
            "steps": [{"tool_input": {"command": "ls"}}],
        }
        assert t._validate_schedule_payload(inp) is None
        assert inp["tool_input"] == {"command": "ls"}

    def test_workflow_validation(self):
        t = _tools()
        assert "non-empty 'steps'" in t._validate_schedule_payload({"action": "workflow"})
        assert "must be an object" in t._validate_schedule_payload(
            {"action": "workflow", "steps": ["notadict"]}
        )
        assert "missing 'tool_name'" in t._validate_schedule_payload(
            {"action": "workflow", "steps": [{}]}
        )
        assert "non-empty" in t._validate_schedule_payload(
            {"action": "workflow", "steps": [{"tool_name": "run_command", "tool_input": {}}]}
        )
        assert (
            t._validate_schedule_payload(
                {
                    "action": "workflow",
                    "steps": [{"tool_name": "run_command", "tool_input": {"command": "ls"}}],
                }
            )
            is None
        )

    def test_extract_from_steps_edge_cases(self):
        t = _tools()
        assert t._extract_tool_input_from_steps({"steps": None}) is None
        assert (
            t._extract_tool_input_from_steps(  # two populated → ambiguous → None
                {"steps": [{"tool_input": {"a": 1}}, {"tool_input": {"b": 2}}]}
            )
            is None
        )


class TestScheduleTask:
    async def test_adapter_validated_schedule_marks_only_codex_payloads(self):
        sched = MagicMock()
        sched.add = AsyncMock(return_value={"id": "S1", "description": "d"})
        payload = {"action": "reminder", "message": "m"}
        await _tools(sched)._handle_schedule_task(_message(), payload)
        assert "nested_payload_validated" not in sched.add.await_args.kwargs
        await _tools(sched)._handle_schedule_task(_message(), ValidatedNestedPayload(payload))
        assert sched.add.await_args.kwargs["nested_payload_validated"] is True

    async def test_validation_error(self):
        out = await _tools()._handle_schedule_task(_message(), {"action": "reminder"})
        assert "Failed to create schedule" in out

    async def test_success_variants(self):
        sched = MagicMock()
        sched.add = AsyncMock(
            return_value={"id": "S1", "description": "d", "trigger": {"webhook": "x"}}
        )
        out = await _tools(sched)._handle_schedule_task(
            _message(), {"action": "reminder", "message": "m", "trigger": {"webhook": "x"}}
        )
        assert "webhook-triggered" in out and "S1" in out

        sched.add = AsyncMock(
            return_value={"id": "S2", "description": "d", "cron": "* * * * *", "next_run": "soon"}
        )
        out = await _tools(sched)._handle_schedule_task(
            _message(), {"action": "reminder", "message": "m"}
        )
        assert "recurring" in out and "Next run: soon" in out

        sched.add = AsyncMock(return_value={"id": "S3", "description": "d"})
        out = await _tools(sched)._handle_schedule_task(
            _message(), {"action": "reminder", "message": "m"}
        )
        assert "one-time" in out

    async def test_value_error_and_generic(self):
        sched = MagicMock()
        sched.add = AsyncMock(side_effect=ValueError("bad cron"))
        out = await _tools(sched)._handle_schedule_task(
            _message(), {"action": "reminder", "message": "m"}
        )
        assert "Failed to create schedule: bad cron" in out
        sched.add = AsyncMock(side_effect=RuntimeError("boom"))
        out = await _tools(sched)._handle_schedule_task(
            _message(), {"action": "reminder", "message": "m"}
        )
        assert "Error creating schedule" in out


class TestListSchedules:
    def test_empty(self):
        sched = MagicMock()
        sched.list_all.return_value = []
        assert "No scheduled tasks" in _tools(sched)._handle_list_schedules()

    def test_formats_all_types(self):
        sched = MagicMock()
        sched.list_all.return_value = [
            {"id": "A", "description": "trig", "trigger": {"webhook": "x"}},
            {"id": "B", "description": "cronjob", "cron": "* * * * *", "paused": True},
            {
                "id": "C",
                "description": "once",
                "paused": True,
                "inert_reason": "expired one-time schedule; set run_at",
            },
        ]
        out = _tools(sched)._handle_list_schedules()
        assert "3" in out and "trigger:" in out and "cron `* * * * *`" in out
        assert "[PAUSED]" in out and "one-time" in out
        assert "inert: expired one-time schedule; set run_at" in out


class TestUpdateSchedule:
    async def test_strict_update_without_catalog_validates_persisted_tool(self):
        """Legacy/direct handler construction still checks the selected tool schema."""
        sched = MagicMock()
        sched.list_all.return_value = [{"id": "S1", "tool_name": "run_command"}]
        sched.update = AsyncMock(return_value={"id": "S1"})
        result = await _tools(sched)._handle_update_schedule(
            ValidatedNestedPayload({"schedule_id": "S1", "tool_input": {}})
        )
        assert "invalid input for selected tool" in result
        sched.update.assert_not_awaited()

    async def test_strict_update_revalidates_replaced_input_against_persisted_tool(self):
        sched = MagicMock()
        sched.list_all.return_value = [{"id": "S1", "tool_name": "run_command"}]
        sched.update = AsyncMock(return_value={"id": "S1"})
        catalog = SimpleNamespace(
            merged_definitions=lambda: [
                {
                    "name": "run_command",
                    "input_schema": {
                        "type": "object",
                        "required": ["command"],
                        "properties": {"command": {"type": "string"}},
                    },
                }
            ]
        )
        tools = SchedulingTools(scheduler=sched, tool_catalog=catalog)
        result = await tools._handle_update_schedule(
            ValidatedNestedPayload({"schedule_id": "S1", "tool_input": {}})
        )
        assert "invalid input" in result
        sched.update.assert_not_awaited()

    async def test_strict_update_without_existing_selected_tool_remains_safe(self):
        sched = MagicMock()
        sched.list_all.return_value = []
        sched.update = AsyncMock(return_value=None)
        result = await _tools(sched)._handle_update_schedule(
            ValidatedNestedPayload(
                {
                    "schedule_id": "missing",
                    "tool_input": {"opaque": True},
                }
            )
        )
        assert "not found" in result
        assert sched.update.await_args.kwargs["nested_payload_validated"] is True

    async def test_legacy_schedule_update_not_retroactively_validated(self):
        sched = MagicMock()
        sched.update = AsyncMock(return_value={"id": "S1"})
        t = _tools(sched)
        await t._handle_update_schedule(
            ValidatedNestedPayload(
                {
                    "schedule_id": "S1",
                    "description": "new label",
                }
            )
        )
        sched.update.assert_awaited_once_with("S1", description="new label")
        sched.update.reset_mock()
        await t._handle_update_schedule(
            ValidatedNestedPayload(
                {
                    "schedule_id": "S1",
                    "steps": [{"tool_name": "web_search", "tool_input": {}}],
                }
            )
        )
        assert sched.update.await_args.kwargs["nested_payload_validated"] is True

    async def test_requires_id_and_fields(self):
        assert "'schedule_id' is required" in await _tools()._handle_update_schedule({})
        assert "no fields to update" in await _tools()._handle_update_schedule(
            {"schedule_id": "S1"}
        )

    async def test_paused_must_be_bool(self):
        assert "must be a boolean" in await _tools()._handle_update_schedule(
            {"schedule_id": "S1", "paused": "yes"}
        )

    async def test_value_error_not_found_and_success(self):
        sched = MagicMock()
        sched.update = AsyncMock(side_effect=ValueError("bad"))
        assert "Error: bad" in await _tools(sched)._handle_update_schedule(
            {"schedule_id": "S1", "description": "d"}
        )
        sched.update = AsyncMock(return_value=None)
        assert "not found" in await _tools(sched)._handle_update_schedule(
            {"schedule_id": "S1", "paused": True}
        )
        sched.update = AsyncMock(return_value={"id": "S1"})
        assert "Updated schedule S1" in await _tools(sched)._handle_update_schedule(
            {"schedule_id": "S1", "cron": "* * * * *", "trigger": {"webhook": "x"}}
        )
        sched.update = AsyncMock(
            return_value={
                "id": "S1",
                "paused": True,
                "inert_reason": "expired while paused",
            }
        )
        out = await _tools(sched)._handle_update_schedule(
            {
                "schedule_id": "S1",
                "paused": False,
            }
        )
        assert "remains paused and inert" in out
        assert "expired while paused" in out


class TestRepliesSayWhenItRuns:
    """#887: a new or changed schedule is confirmed on its own clock."""

    @pytest.fixture
    def real(self, tmp_path):
        from src.scheduler.scheduler import Scheduler

        return _tools(Scheduler(str(tmp_path / "schedules.json")))

    async def _add(self, tools, **timing):
        reply = await tools._handle_schedule_task(
            _message(), {"description": "standup", "action": "reminder", "message": "m", **timing})
        return reply, tools.scheduler.list_all()[0]

    async def test_recurring(self, real):
        reply, stored = await self._add(
            real, cron="0 9 * * *", cron_timezone="America/New_York")
        assert re.fullmatch(
            rf"Scheduled recurring task \(ID: {stored['id']}\): standup\. "
            rf"Next run: {re.escape(stored['next_run'])} "
            r"\(\d{4}-\d\d-\d\d 09:00 E[SD]T\), cron in America/New_York", reply)
        # The schedule keeps its timezone when only the cron changes, and says so.
        reply = await real._handle_update_schedule(
            {"schedule_id": stored["id"], "cron": "0 15 * * *"})
        assert re.fullmatch(
            rf"Updated schedule {stored['id']}\. Next run: \S+ "
            r"\(\d{4}-\d\d-\d\d 15:00 E[SD]T\), cron in America/New_York", reply)
        listed = real._handle_list_schedules()
        assert reply.split("Next run: ")[1].split(", cron")[0] in listed

    async def test_recurring_without_a_timezone_is_utc(self, real):
        reply, stored = await self._add(real, cron="0 9 * * *")
        assert reply.endswith(f"Next run: {stored['next_run']}, cron in UTC")

    async def test_one_time_trigger_and_paused(self, real):
        reply, stored = await self._add(real, run_at="2099-01-01T09:00:00-05:00")
        assert reply.startswith("Scheduled one-time task")
        assert reply.endswith(f"standup. Next run: {stored['next_run']}")
        update = {"schedule_id": stored["id"]}
        assert (await real._handle_update_schedule({**update, "description": "d"})) == (
            f"Updated schedule {stored['id']}. Next run: {stored['next_run']}")
        assert (await real._handle_update_schedule({**update, "paused": True})) == (
            f"Updated schedule {stored['id']}. It is paused and does not run until it is resumed.")
        trigger = {"source": "github", "event": "push"}
        assert (await real._handle_update_schedule(
            {**update, "paused": False, "trigger": trigger})) == (
            f"Updated schedule {stored['id']}. Trigger: source=github, event=push")

    async def test_a_spent_one_time_schedule_has_no_next_run(self, real):
        _reply, stored = await self._add(real, run_at="2099-01-01T09:00:00-05:00")
        async with real.scheduler._lock:
            real.scheduler._schedules[0].pop("next_run")
        assert (await real._handle_update_schedule(
            {"schedule_id": stored["id"], "description": "d"})) == (
            f"Updated schedule {stored['id']}. It has no next run.")

    @pytest.mark.parametrize("retry", [False, True], ids=["initial-run", "retry"])
    @pytest.mark.parametrize("action", ["check", "reminder"])
    async def test_running_once_is_not_next(self, real, monkeypatch, retry, action):
        scheduler = real.scheduler
        run_at = "2000-01-01T00:00:00+00:00"
        retry_at = "2000-01-01T00:01:00+00:00"
        entered = asyncio.Event()
        release = asyncio.Event()

        async def callback(schedule):
            if retry and not schedule.get("retry_at"):
                raise RuntimeError("first attempt failed")
            entered.set()
            await release.wait()

        scheduler._callback = callback
        payload = ({"tool_name": "run_command", "tool_input": {"command": "true"}}
                   if action == "check" else {"message": "m"})
        stored = await scheduler.add("one-time task", action, "42", run_at=run_at,
                                     max_retries=int(retry), **payload)
        if retry:
            monkeypatch.setattr(scheduler, "_compute_retry_at", lambda _: retry_at)
            await scheduler._tick()

        tick = asyncio.create_task(scheduler._tick())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            current, = scheduler.list_all()
            if action == "check":
                assert current["run_started_at"]
            assert current["next_run"] == run_at
            assert current.get("retry_at") == (retry_at if retry else None)
            reply = await real._handle_update_schedule(
                {"schedule_id": stored["id"], "description": "renamed while running"}
            )
            assert scheduler.list_all()[0]["description"] == "renamed while running"
        finally:
            release.set()
            await tick

        assert scheduler.list_all() == []
        assert reply == f"Updated schedule {stored['id']}. Its one-time run is in progress."

    @pytest.mark.parametrize("timing, suffix", [
        ({"cron": "*/5 * * * *", "cron_timezone": "America/New_York"}, "Cron in America/New_York."),
        ({"trigger": {"source": "github", "event": "push"}}, "Trigger: source=github, event=push"),
    ])
    async def test_an_active_retry_is_not_announced_as_the_next_run(self, real, timing, suffix):
        _reply, stored = await self._add(real, **timing)
        entered, release = asyncio.Event(), asyncio.Event()

        async def callback(_schedule):
            entered.set()
            await release.wait()

        real.scheduler._callback = callback
        real.scheduler._schedules[0]["retry_at"] = "2000-01-01T00:01:00+00:00"
        tick = asyncio.create_task(real.scheduler._tick())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            reply = await real._handle_update_schedule(
                {"schedule_id": stored["id"], "description": "renamed while retrying"})
            assert reply.endswith(f"A run is in progress. {suffix}")
            assert "Next run" not in reply
        finally:
            release.set()
            await tick

    @pytest.mark.parametrize("timing, reply", [
        ({"cron": "0 9 * * *", "cron_timezone": "America/New_York"},
         r"Next run: 2099-01-01T12:00:00\+00:00 \(2099-01-01 07:00 EST\), a retry of its failed "
         r"run\. Regular slot: 2099-01-01T14:00:00\+00:00 \(2099-01-01 09:00 EST\), "
         r"cron in America/New_York"),
        ({"run_at": "2098-12-31T09:00:00-05:00"},
         r"Next run: 2099-01-01T12:00:00\+00:00, a retry of its failed run\."),
        ({"trigger": {"source": "github", "event": "push"}},
         r"Next run: 2099-01-01T12:00:00\+00:00, a retry of its failed run\. "
         r"Trigger: source=github, event=push"),
    ], ids=["cron", "one-time", "trigger"])
    async def test_a_waiting_retry_comes_first(self, real, timing, reply):
        _reply, stored = await self._add(real, **timing)
        async with real.scheduler._lock:
            real.scheduler._schedules[0]["retry_at"] = "2099-01-01T12:00:00.123456+00:00"
            if "cron" in timing:
                real.scheduler._schedules[0]["next_run"] = "2099-01-01T14:00:00+00:00"
        update = {"schedule_id": stored["id"], "description": "d"}
        said = await real._handle_update_schedule(update)
        assert re.fullmatch(rf"Updated schedule {stored['id']}\. {reply}", said), said
        said = await real._handle_update_schedule({**update, "paused": True})
        assert said.endswith("It is paused and does not run until it is resumed.")

    @pytest.mark.parametrize("slot", ["14:05:00", "14:10:10", "14:10:10.000001", "invalid"])
    async def test_regular_slot_at_or_before_retry_is_held(self, real, slot):
        _reply, stored = await self._add(
            real, cron="*/5 * * * *", cron_timezone="America/New_York")
        async with real.scheduler._lock:
            real.scheduler._schedules[0].update(
                retry_at="2026-12-22T14:10:10.000001+00:00",
                next_run=f"2026-12-22T{slot}+00:00",
            )
        said = await real._handle_update_schedule({"schedule_id": stored["id"], "description": "d"})
        assert said == (
            f"Updated schedule {stored['id']}. Next run: 2026-12-22T14:10:10+00:00 "
            "(2026-12-22 09:10:10 EST), a retry of its failed run. "
            "Regular runs wait for the retry, cron in America/New_York."
        )


class TestDeleteAndParse:
    async def test_delete(self):
        sched = MagicMock()
        sched.delete = AsyncMock(return_value=True)
        assert "Deleted schedule S1" in await _tools(sched)._handle_delete_schedule(
            {"schedule_id": "S1"}
        )
        sched.delete = AsyncMock(return_value=False)
        assert "not found" in await _tools(sched)._handle_delete_schedule({"schedule_id": "S1"})

    def test_parse_time(self):
        t = _tools()
        assert "'expression' is required" in t._handle_parse_time({})
        with patch("src.tools.time_parser.parse_time", return_value="2026-07-07T14:00"):
            assert "→ 2026-07-07T14:00" in t._handle_parse_time({"expression": "in 2 hours"})
        with patch("src.tools.time_parser.parse_time", side_effect=ValueError("nope")):
            assert "Error: nope" in t._handle_parse_time({"expression": "gibberish"})


class TestReportFormatNativeParity:
    async def test_create_passes_generic_format(self):
        scheduler = MagicMock()
        scheduler.add = AsyncMock(
            return_value={
                "id": "S1",
                "description": "structured",
                "cron": "0 * * * *",
                "next_run": "soon",
                "report_format": "paginated_embed_v1",
            }
        )
        result = await _tools(scheduler)._handle_schedule_task(
            _message(),
            {
                "description": "structured",
                "action": "check",
                "cron": "0 * * * *",
                "tool_name": "run_command",
                "tool_input": {"command": "status"},
                "report_format": "paginated_embed_v1",
            },
        )
        assert "Scheduled recurring" in result
        assert scheduler.add.await_args.kwargs["report_format"] == "paginated_embed_v1"

    async def test_update_passes_and_can_clear_format(self):
        scheduler = MagicMock()
        scheduler.update = AsyncMock(return_value={"id": "S1"})
        result = await _tools(scheduler)._handle_update_schedule(
            {"schedule_id": "S1", "report_format": ""}
        )
        assert result == "Updated schedule S1."
        scheduler.update.assert_awaited_once_with("S1", report_format="")


class TestUnknownReportFormatNativeRejection:
    @staticmethod
    def _scheduler(tmp_path):
        from src.scheduler.scheduler import Scheduler

        scheduler = Scheduler(str(tmp_path / "schedules.json"))
        scheduler.set_known_report_formats_provider(lambda: ("paginated_embed_v1",))
        return scheduler

    async def test_native_add_rejects_unknown_format(self, tmp_path):
        scheduler = self._scheduler(tmp_path)
        result = await _tools(scheduler)._handle_schedule_task(
            _message(),
            {
                "description": "structured",
                "action": "check",
                "cron": "0 * * * *",
                "tool_name": "run_command",
                "tool_input": {"command": "status"},
                "report_format": "paginated_embed_v2",
            },
        )
        assert "Unsupported scheduled report format: paginated_embed_v2" in result
        assert scheduler.list_all() == []

    async def test_native_update_rejects_unknown_format(self, tmp_path):
        scheduler = self._scheduler(tmp_path)
        created = await scheduler.add(
            description="plain",
            action="check",
            channel_id="42",
            cron="0 * * * *",
            tool_name="run_command",
            tool_input={"command": "status"},
        )
        result = await _tools(scheduler)._handle_update_schedule(
            {
                "schedule_id": created["id"],
                "report_format": "paginated_embed_v2",
            }
        )
        assert "Unsupported scheduled report format: paginated_embed_v2" in result
        assert "report_format" not in scheduler.list_all()[0]
