"""Scheduling-domain native tool handlers (RFC-001 Phase 5b).

Verbatim moves from OdinBot. The class exposes its dependencies under the
same attribute names the methods historically used on the bot, so bodies
are unchanged; the bot keeps one-line delegates for the dispatch table's
late-bound host resolution and the test patch seam.
"""

from __future__ import annotations

import re
from datetime import datetime

from ...odin_log import get_logger
from ...scheduler.scheduler import ScheduleConnectionUnavailableError
from ...tools.execution_outcome import ToolFailure
from ...tools.nested_payload import ValidatedNestedPayload, validate_nested_payload

log = get_logger("discord")


def _local_time(next_run, tz_name) -> str:
    """The stored UTC next run on the schedule's own clock, or "" when there is none."""
    if not tz_name or not isinstance(next_run, str):
        return ""
    from zoneinfo import ZoneInfo

    try:
        when = datetime.fromisoformat(next_run)
        if when.tzinfo is None:
            return ""
        local = when.astimezone(ZoneInfo(tz_name))
    except (ValueError, KeyError, OverflowError):
        return ""
    # Seconds only when the schedule uses them (a six-field cron), so distinct
    # runs stay distinct without cluttering the usual whole-minute times.
    return local.strftime("%Y-%m-%d %H:%M:%S %Z" if local.second else "%Y-%m-%d %H:%M %Z")


def _trigger_text(schedule: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in schedule["trigger"].items())


def _when_it_runs(schedule: dict, *, running: bool = False) -> str:
    """How a create or update reply ends: what was set, on the schedule's own clock (#887)."""
    if schedule.get("paused"):
        return "It is paused and does not run until it is resumed."
    if schedule.get("one_time") and (running or schedule.get("run_started_at")):
        # The scheduler keeps the due slot (including retry_at) until the run settles.
        return "Its one-time run is in progress."

    def shown(when) -> str:
        local = _local_time(when, schedule.get("timezone")) if schedule.get("cron") else ""
        return f"{when} ({local})" if local else str(when)

    next_run = schedule.get("next_run")
    retry_at = re.sub(r"\.\d+", "", str(schedule.get("retry_at") or ""))  # whole seconds
    if running and retry_at:
        # retry_at remains set until the callback settles. It is not a new appointment.
        if schedule.get("trigger"):
            return f"A run is in progress. Trigger: {_trigger_text(schedule)}"
        return f"A run is in progress. Cron in {schedule.get('timezone') or 'UTC'}."
    # A failed run is tried again before the schedule's next regular run. A
    # one-time schedule has only that retry; its own time has passed.
    retry = f"Next run: {shown(retry_at)}, a retry of its failed run." if retry_at else ""
    if schedule.get("trigger"):
        return f"{retry} Trigger: {_trigger_text(schedule)}".strip()
    if not next_run or (retry and schedule.get("one_time")):
        ended = schedule.get("one_time") or schedule.get("cron")
        return retry or ("It has no next run." if ended else "")
    zone = f", cron in {schedule.get('timezone') or 'UTC'}" if schedule.get("cron") else ""
    if not retry:
        return f"Next run: {shown(next_run)}{zone}"
    # A slot can already be overdue by the time the retry runs. Compare the
    # stored instants, not the rounded times we show in the confirmation.
    try:
        later = datetime.fromisoformat(next_run) > datetime.fromisoformat(schedule["retry_at"])
    except (TypeError, ValueError):
        later = False
    if later:
        return f"{retry} Regular slot: {shown(next_run)}{zone}"
    return f"{retry} Regular runs wait for the retry{zone}."


class SchedulingTools:
    def __init__(self, *, scheduler, tool_catalog=None) -> None:
        self.scheduler = scheduler
        self.tool_catalog = tool_catalog

    # -- creation-time validation ---------------------------------------------

    def _validate_schedule_payload(self, inp: dict) -> str | None:
        """Validate schedule_task input at creation time, not fire time.

        Catches the class of LLM mistake where a 'check' action is queued
        with no tool_input, or a 'workflow' step is missing tool_input —
        those errors used to surface only at fire time as a crashing
        coroutine, hours or days later. Returning a specific message
        at creation makes the LLM retry with a complete payload.
        """
        action = inp.get("action", "reminder")
        if action == "reminder":
            if not inp.get("message"):
                return "action=reminder requires a non-empty 'message'."
        elif action == "check":
            tool_name = inp.get("tool_name")
            if not tool_name:
                if inp.get("command"):
                    inp["tool_name"] = "run_command"
                    tool_name = "run_command"
                else:
                    return "action=check requires 'tool_name'."
            tool_input = inp.get("tool_input")
            if tool_input is None or (isinstance(tool_input, dict) and not tool_input):
                shortcut_cmd = inp.get("command")
                if shortcut_cmd and tool_name == "run_command":
                    tool_input = {"command": shortcut_cmd}
                    if inp.get("host"):
                        tool_input["host"] = inp["host"]
                    inp["tool_input"] = tool_input
                else:
                    tool_input = self._extract_tool_input_from_steps(inp)
                    if tool_input:
                        inp["tool_input"] = tool_input
                    else:
                        return (
                            f"action=check with tool_name='{tool_name}' requires 'tool_input' "
                            f"populated with the parameters that tool expects, OR use the "
                            f"'command' shortcut field directly "
                            f"(e.g. schedule_task(action='check', command='uname -r'))."
                        )
        elif action == "workflow":
            steps = inp.get("steps")
            if not steps or not isinstance(steps, list):
                return "action=workflow requires a non-empty 'steps' array."
            for i, step in enumerate(steps, 1):
                if not isinstance(step, dict):
                    return f"workflow step {i} must be an object."
                if not step.get("tool_name"):
                    return f"workflow step {i} is missing 'tool_name'."
                step_input = step.get("tool_input")
                if step.get("tool_name") in ("run_command", "run_script"):
                    if not isinstance(step_input, dict) or not step_input:
                        return (
                            f"workflow step {i} ({step['tool_name']}) requires a non-empty "
                            f"'tool_input' dict — for run_command include 'command', "
                            f"for run_script include 'script'."
                        )
        return None

    @staticmethod
    def _extract_tool_input_from_steps(inp: dict) -> dict | None:
        """Graceful fallback: gpt-5.4 consistently puts command params in
        steps[].tool_input but omits top-level tool_input for action=check.
        If steps has exactly one entry with a populated tool_input, use it."""
        steps = inp.get("steps")
        if not steps or not isinstance(steps, list):
            return None
        populated = [
            s
            for s in steps
            if isinstance(s, dict) and isinstance(s.get("tool_input"), dict) and s["tool_input"]
        ]
        if len(populated) == 1:
            return populated[0]["tool_input"]
        return None

    # -- handlers ----------------------------------------------------------------

    async def _handle_schedule_task(self, message, inp: dict) -> str:
        """Create a scheduled task."""
        web = getattr(message.channel, "reads_stored_session", False) is True
        if web and message.channel.ephemeral:
            return ToolFailure("Nothing can arrive later in /api/execute. Use a persistent chat.")
        # Codex inputs arrive already decoded and checked by RequestToolAdapter.
        # Other providers keep the historical schedule input behavior.
        nested_validated = isinstance(inp, ValidatedNestedPayload)
        validation_error = self._validate_schedule_payload(inp)
        if validation_error:
            return ToolFailure(f"Failed to create schedule: {validation_error}")
        try:
            schedule = await self.scheduler.add(
                description=inp.get("description", "Unnamed task"),
                action=inp.get("action", "reminder"),
                channel_id=str(message.channel.id),
                cron=inp.get("cron"),
                run_at=inp.get("run_at"),
                message=inp.get("message"),
                tool_name=inp.get("tool_name"),
                tool_input=inp.get("tool_input"),
                steps=inp.get("steps"),
                trigger=inp.get("trigger"),
                cron_timezone=inp.get("cron_timezone"),
                requester_id=str(message.author.id),
                report_format=inp.get("report_format"),
                **({"web_chat": True} if web else {}),
                **({"nested_payload_validated": True} if nested_validated else {}),
            )
            if schedule.get("trigger"):
                stype = "webhook-triggered"
            else:
                stype = "recurring" if schedule.get("cron") else "one-time"
            return (
                f"Scheduled {stype} task (ID: {schedule['id']}): "
                f"{schedule['description']}. {_when_it_runs(schedule) or 'Next run: unknown'}"
            )
        except ScheduleConnectionUnavailableError as e:
            return ToolFailure(f"Scheduling unavailable: {e}")
        except ValueError as e:
            return ToolFailure(f"Failed to create schedule: {e}")
        except Exception as e:
            return ToolFailure(f"Error creating schedule: {e}")

    def _handle_list_schedules(self) -> str:
        """List all scheduled tasks."""
        schedules = self.scheduler.list_all()
        if not schedules:
            return "No scheduled tasks."
        lines = []
        for s in schedules:
            if s.get("trigger"):
                stype = f"trigger: {_trigger_text(s)}"
            elif s.get("cron"):
                # A cron expression runs on its schedule's own wall clock; show it.
                stype = f"cron `{s['cron']}` in {s.get('timezone') or 'UTC'}"
            else:
                stype = "one-time"
            next_run = s.get("next_run", "on trigger" if s.get("trigger") else "N/A")
            if s.get("retry_at") and not s.get("paused") and not self.scheduler.is_running(s["id"]):
                next_run = _when_it_runs(s).removeprefix("Next run: ")
            elif s.get("cron") and not s.get("trigger"):
                local = _local_time(next_run, s.get("timezone"))
                if local:
                    next_run = f"{next_run} ({local})"
            last_run = s.get("last_run", "never")
            paused_tag = " **[PAUSED]**" if s.get("paused") else ""
            inert_reason = f" | inert: {s['inert_reason']}" if s.get("inert_reason") else ""
            lines.append(
                f"- **{s['id']}**: {s['description']} ({stype}){paused_tag} "
                f"| next: {next_run} | last: {last_run}{inert_reason}"
            )
        return f"**Scheduled tasks ({len(schedules)}):**\n" + "\n".join(lines)

    async def _handle_update_schedule(self, inp: dict) -> str:
        """Update an existing schedule."""
        nested_validated = isinstance(inp, ValidatedNestedPayload)
        if (
            nested_validated
            and isinstance(inp.get("tool_input"), dict)
            and not inp.get("tool_name")
        ):
            current = next(
                (s for s in self.scheduler.list_all() if s.get("id") == inp.get("schedule_id")),
                None,
            )
            target_name = (current or {}).get("tool_name")
            if target_name:
                try:
                    validate_nested_payload(
                        "schedule_task",
                        {
                            "action": "check",
                            "tool_name": target_name,
                            "tool_input": inp["tool_input"],
                        },
                        self._nested_catalog(),
                    )
                except ValueError as e:
                    return ToolFailure(f"Error: {e}")
        schedule_id = inp.get("schedule_id", "")
        if not schedule_id:
            return ToolFailure("Error: 'schedule_id' is required.")
        kwargs = {}
        for key in (
            "description",
            "cron",
            "run_at",
            "message",
            "tool_name",
            "tool_input",
            "steps",
            "channel_id",
            "cron_timezone",
            "report_format",
        ):
            if key in inp:
                kwargs[key] = inp[key]
        trigger = inp.get("trigger")
        if trigger is not None:
            kwargs["trigger"] = trigger
        if "paused" in inp:
            val = inp["paused"]
            if not isinstance(val, bool):
                return ToolFailure("Error: 'paused' must be a boolean (true/false).")
            kwargs["paused"] = val
        if not kwargs:
            return ToolFailure("Error: no fields to update.")
        # Updating a legacy schedule's description/format must not retroactively
        # mark its old, never-validated workflow steps as adapter-validated.
        if nested_validated and ("steps" in kwargs or "tool_input" in kwargs):
            kwargs["nested_payload_validated"] = True
        try:
            result = await self.scheduler.update(schedule_id, **kwargs)
        except ScheduleConnectionUnavailableError as e:
            return ToolFailure(f"Scheduling unavailable: {e}")
        except ValueError as e:
            return ToolFailure(f"Error: {e}")
        if result is None:
            return ToolFailure(f"Schedule {schedule_id} not found.")
        if result.get("inert_reason"):
            return f"Schedule {schedule_id} remains paused and inert: {result['inert_reason']}"
        # Replacing timing sets a new slot even if an old callback is still running.
        running = not kwargs.keys() & {"cron", "run_at", "trigger"} and (
            self.scheduler.is_running(schedule_id) is True
        )
        return f"Updated schedule {schedule_id}. {_when_it_runs(result, running=running)}".rstrip()

    def _nested_catalog(self):
        """Canonical tool definitions for selected target validation."""
        catalog = getattr(self, "tool_catalog", None)
        if catalog is not None:
            return catalog.merged_definitions()
        # ToolExecutor is available via the scheduler handler owner in production;
        # static definitions still validate direct unit/legacy entry points.
        from ...tools.registry import get_tool_definitions

        return get_tool_definitions()

    async def _handle_delete_schedule(self, inp: dict) -> str:
        """Delete a scheduled task."""
        schedule_id = inp.get("schedule_id", "")
        if await self.scheduler.delete(schedule_id):
            return f"Deleted schedule {schedule_id}."
        return ToolFailure(f"Schedule {schedule_id} not found.")

    def _handle_parse_time(self, inp: dict) -> str:
        """Parse a natural language time expression to ISO datetime."""
        expression = inp.get("expression", "")
        if not expression:
            return ToolFailure(
                "Error: 'expression' is required (e.g. 'in 2 hours', 'tomorrow at 9am')"
            )
        from ...tools.time_parser import parse_time

        try:
            result = parse_time(expression)
            return f"Parsed '{expression}' → {result}"
        except ValueError as e:
            return ToolFailure(f"Error: {e}")
