"""Scheduler and digest callbacks (RFC-001 P10, RFC-002 P3).

The scheduled-task action router (reminder/check/workflow/digest),
workflow step execution with condition and on_failure semantics, the
structured-RBAC scheduled dispatch, the infrastructure digest, mention
resolution, and the monitor/failure alert callbacks. Narrow-deps since
RFC-002 P3: live roots (``config``, the guild list) come in as provider
callables; the LLM surface comes in as the gateway (which owns the
swappable provider clients); cross-component calls (loop dispatch, agent
collection) take the components directly — construction order in
``wiring.build_components`` guarantees they exist.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord

from ..llm.short_job import VisibleTokens
from ..odin_log import get_logger
from ..scheduler.scheduler import NonRetryableScheduleError
from ..tools import ToolResult
from ..tools.execution_outcome import order_evidence
from ..tools.nested_payload import validate_nested_payload
from ..tools.output_authorization import request_host_authorizer, tool_scope_allows
from ..tools.output_delivery import DeliveredOutput
from ..tools.runtime_delivery import complete_output_text
from ..tools.windows_host import runs_windows
from .background_task import _check_condition, _is_error_output
from .fences import truncated_copy
from .mcp_dispatch import ToolSources, bind_sources, loop_sources
from .mcp_dispatch import uncertain_outcome as mcp_uncertain_outcome
from .response_guards import scrub_response_secrets
from .tool_loop import _LoopMessageProxy

if TYPE_CHECKING:
    from ..audit.logger import AuditLogger
    from ..tools.executor import ToolExecutor
    from ..tools.hosts import HostRegistry
    from ..web.schedule_delivery import WebScheduleDelivery
    from .llm_gateway import LLMGateway
    from .native_tools.agents_tasks import AgentTaskTools
    from .scheduled_report import ScheduledReportPaginationService
    from .tool_loop import ToolLoopRunner

log = get_logger("discord")

# Tools whose failures this release reports for the first time (#764, #805, #808,
# #809). A failed one ends its scheduled run without a replay by the schedule's
# retries, as before, when these failures read as successes: a search engine's
# refusal does not clear within a retry delay, and a browser action, list change,
# skill change or knowledge import may already have taken effect. The schedule
# runs again at its next regular time.
FAILURES_NOT_REPLAYED = frozenset({
    "web_search", "browser_click", "browser_fill", "browser_evaluate", "manage_list",
    "create_skill", "edit_skill", "delete_skill", "enable_skill", "disable_skill",
    "export_skill", "skill_status", "bulk_ingest_knowledge",
})

# Disk and memory probe for the infrastructure digest, by the target's declared
# OS. Stock macOS df has no --exclude-type and macOS has no `free`. Its df -I
# drops the inode columns so the volume list fits the digest's section. The
# memory probe fails when any part fails: top's own exit status is checked
# before its output is filtered (a pipeline reports only grep's), and a
# missing PhysMem line or a failed sysctl fails it too.
_DIGEST_PROBES = {
    "linux": ("df -h --exclude-type=tmpfs --exclude-type=devtmpfs", "free -h"),
    "macos": (
        "df -h -I -l -T nodevfs,autofs",
        "t=$(top -l 1 -n 0) && printf '%s\\n' \"$t\" | grep '^PhysMem' && sysctl vm.swapusage",
    ),
    "windows": (
        "Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' -ErrorAction Stop | "
        "ForEach-Object { '{0} {1:N0} GB, {2:N0} GB free' -f "
        "$_.DeviceID, ($_.Size / 1GB), ($_.FreeSpace / 1GB) }",
        "$o = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop; "
        "'Memory {0:N1} GB, {1:N1} GB free' -f "
        "($o.TotalVisibleMemorySize / 1MB), ($o.FreePhysicalMemory / 1MB)",
    ),
}


def _digest_probes(host_os: object) -> tuple[str, str]:
    """(disk, memory) commands for a target; unknown or missing OS -> Linux."""
    if isinstance(host_os, str) and host_os in _DIGEST_PROBES:
        return _DIGEST_PROBES[host_os]
    return _DIGEST_PROBES["linux"]


@dataclass(frozen=True)
class ScheduledEventsDeps:
    """The true dependency surface of the scheduled-events handlers."""

    get_config: Callable  # live root — replaced by config hot-reload
    get_channel: Callable  # discord.Client.get_channel (bound method)
    get_guilds: Callable  # live — the guild list changes at runtime
    tool_executor: ToolExecutor
    audit: AuditLogger
    llm_gateway: LLMGateway  # owns the swappable provider clients
    tool_loop: ToolLoopRunner  # shared dispatch path
    agent_task_tools: AgentTaskTools  # agent result collection in workflows
    scheduled_reports: ScheduledReportPaginationService | None = None
    host_registry: HostRegistry | None = None
    web_chat: WebScheduleDelivery | None = None


class ScheduledEventHandlers:
    def __init__(self, deps: ScheduledEventsDeps) -> None:
        self._get_config = deps.get_config
        self._get_channel = deps.get_channel
        self._get_guilds = deps.get_guilds
        self._tool_executor = deps.tool_executor
        self._host_registry = deps.host_registry
        self._audit = deps.audit
        self._llm_gateway = deps.llm_gateway
        self._tool_loop = deps.tool_loop
        self._agent_task_tools = deps.agent_task_tools
        self._scheduled_reports = deps.scheduled_reports
        self._web_chat = deps.web_chat

    async def _on_scheduled_digest(self, schedule: dict, channel=None) -> None:
        """Run the daily infrastructure digest and post results."""
        channel_id = schedule.get("channel_id")
        if not channel_id:
            raise RuntimeError(f"Digest {schedule['id']} has no channel_id")

        if channel is None:
            channel = self._get_channel(int(channel_id))
        if not channel:
            raise RuntimeError(f"Digest channel {channel_id} not found")

        log.info("Running daily digest for channel %s", channel_id)
        try:
            raw, failed, total = await self._format_digest_raw(schedule, channel)
        except Exception as e:
            log.error("Digest data collection failed: %s", e)
            try:
                await channel.send(
                    scrub_response_secrets(
                        f"**Daily Infrastructure Digest**\n\nFailed to collect data: {e}"
                    )
                )
            except Exception as send_error:
                raise RuntimeError(
                    f"Digest data collection failed ({e}); failure notice delivery failed: "
                    f"{send_error}"
                ) from send_error
            raise RuntimeError(f"Digest data collection failed: {e}") from e

        if total and len(failed) == total:
            await channel.send(
                scrub_response_secrets(
                    "**Daily Infrastructure Digest**\n\n"
                    f"Collection failed for every check ({total} of {total}).\n\n{raw[:1500]}"
                )
            )
            raise RuntimeError(f"Digest collected no data: all {total} checks failed")

        # Summarize the digest — prefer Codex (free), fall back to raw truncation
        digest_messages = [
            {
                "role": "user",
                "content": f"Summarize this infrastructure status report concisely. Highlight any issues, warnings, or anomalies. If everything looks healthy, say so briefly.\n\n{raw}",  # noqa: E501
            }
        ]
        digest_system = "You are a concise infrastructure report summarizer. Output a short summary with key findings."  # noqa: E501
        try:
            if self._llm_gateway.active_client:
                summary = await self._llm_gateway.active_client.chat(
                    messages=digest_messages,
                    system=digest_system,
                    max_tokens=VisibleTokens(500),
                )
            else:
                log.warning("No Codex client for digest summary, using raw")
                summary = raw[:3000]
        except Exception as e:
            log.warning("Digest summary failed, using raw: %s", e)
            summary = raw[:3000]

        if failed:
            labels = ", ".join(failed[:10])
            if len(failed) > 10:
                labels += ", …"
            summary += f"\n\nCollection failed for {len(failed)} of {total} checks: {labels}"

        from .delivery import DISCORD_MAX_LEN

        notice = scrub_response_secrets(f"**Daily Infrastructure Digest**\n\n{summary}")
        for offset in range(0, len(notice), DISCORD_MAX_LEN):
            await channel.send(notice[offset:offset + DISCORD_MAX_LEN])

        # Audit log the digest
        try:
            await self._audit.log_execution(
                user_id="system",
                user_name="scheduler",
                channel_id=channel_id,
                tool_name="digest",
                tool_input={"schedule_id": schedule.get("id")},
                approved=True,
                result_summary=summary,
                execution_time_ms=0,
            )
        except Exception:
            # Discord delivery already succeeded. Raising here would make the
            # scheduler retry and deliver the same digest a second time.
            log.exception("Failed to audit delivered scheduled digest")

    async def _format_digest_raw(
        self, schedule: dict, channel: discord.abc.Messageable
    ) -> tuple[str, list[str], int]:
        """Collect raw infrastructure data for the digest."""
        tasks = []
        labels = []
        req_id = schedule.get("requester_id") or None
        req_name = schedule.get("requester") or schedule.get("created_by") or "scheduler"

        # Disk + memory checks on all hosts via run_command
        aliases = (
            self._host_registry.active_aliases()
            if self._host_registry is not None
            else self._get_config().tools.hosts
        )
        allowed = request_host_authorizer.get() if "_web_grant" in schedule else None
        for host_alias in aliases:
            if allowed and not allowed(host_alias):
                continue
            disk, memory = _digest_probes(self._declared_os(host_alias, aliases))
            tasks.append(
                self._execute_scheduled_tool(
                    "run_command",
                    {"host": host_alias, "command": disk},
                    channel,
                    req_id,
                    req_name,
                )
            )
            labels.append(f"Disk ({host_alias})")
            tasks.append(
                self._execute_scheduled_tool(
                    "run_command",
                    {"host": host_alias, "command": memory},
                    channel,
                    req_id,
                    req_name,
                )
            )
            labels.append(f"Memory ({host_alias})")

        if not labels:
            raise RuntimeError("No configured hosts available for digest checks")

        results = await asyncio.gather(*tasks, return_exceptions=True)

        sections = []
        failed = []
        for label, result in zip(labels, results):
            if isinstance(result, (Exception, asyncio.CancelledError)):
                failed.append(label)
                sections.append(f"### {label}\nCollection failed: {str(result)[:300]}")
            elif isinstance(result, ToolResult) and not result.ok:
                failed.append(label)
                sections.append(f"### {label}\nCollection failed: {str(result)[:300]}")
            else:
                output = result.output if isinstance(result, ToolResult) else str(result)
                sections.append(f"### {label}\n{output[:800]}")

        return "\n\n".join(sections), failed, len(labels)

    def _declared_os(self, alias: str, legacy_hosts) -> object:
        """The target's declared OS: the registry when there is one, otherwise
        the legacy hosts config. None when it cannot be read."""
        if self._host_registry is not None:
            get = getattr(self._host_registry, "get", None)
            target = get(alias) if callable(get) else None
        else:
            target = legacy_hosts.get(alias) if isinstance(legacy_hosts, dict) else None
        host_os = getattr(target, "os", None)
        return host_os if host_os != "windows" or runs_windows(target) else None

    def _resolve_mentions(self, text: str) -> str:
        """Replace @username with proper Discord <@ID> mentions."""

        def _replace(match: re.Match) -> str:
            name = match.group(1).lower()
            for guild in self._get_guilds():
                for member in guild.members:
                    if member.name.lower() == name or (member.nick and member.nick.lower() == name):
                        return f"<@{member.id}>"
            return match.group(0)  # leave unchanged if not found

        return re.sub(r"@(\w+)", _replace, text)

    async def _execute_scheduled_tool(
        self,
        tool_name: str,
        tool_input: dict,
        channel: discord.abc.Messageable,
        requester_id: str | None,
        requester_name: str = "scheduler",
    ) -> ToolResult:
        """Unified dispatch for scheduled task tool execution.

        Routes through the same client-level dispatch as live messages and
        autonomous loops, so scheduled tasks have full tool parity.
        """
        # Pre-check RBAC so we can return a structured failure — the dispatch
        # also checks, but returns a plain denial string we'd have to guess at.
        # Empty creators are the existing administrative system schedules.
        # Make their authority explicit here, never via a falsy RBAC bypass.
        # The management API that creates these schedules is admin-only.
        from ..permissions.manager import PermissionManager

        system_scope = PermissionManager.set_request_tier("admin") if not requester_id else None
        execution_id = requester_id or "scheduler"
        msg_proxy = _LoopMessageProxy(channel, execution_id, requester_name)
        from .scheduled_context import scheduled_dispatch

        scheduled_token = scheduled_dispatch.set(tool_name == "spawn_agent")
        try:
            denial = self._tool_executor.check_permission(tool_name, execution_id)
            if not tool_scope_allows(tool_name):
                denial = "Permission denied: restricted tool authority."
            if isinstance(denial, str) and denial:
                return ToolResult(
                    output=denial, ok=False, error="permission_denied", tool_name=tool_name
                )
            result = await self._tool_loop.dispatch_loop_tool_inner(
                tool_name,
                tool_input,
                msg_proxy,
                execution_id,
            )
            if isinstance(result, ToolResult) and result.audit_metadata:
                try:
                    await self._audit.log_event(
                        event_type="scheduled_tool",
                        action=tool_name,
                        actor=requester_id or "scheduler",
                        channel_id=str(getattr(channel, "id", "")),
                        metadata=dict(result.audit_metadata),
                    )
                except Exception:
                    log.warning("Failed to audit scheduled MCP tool %s", tool_name)
        except Exception as e:
            return ToolResult(
                output=f"Error executing {tool_name}: {e}",
                ok=False,
                error="execution_error",
                tool_name=tool_name,
            )
        finally:
            scheduled_dispatch.reset(scheduled_token)
            if system_scope is not None:
                PermissionManager.reset_request_tier(system_scope)

        if isinstance(result, ToolResult):
            from dataclasses import replace

            from ..audio.delivery import text_only

            delivered = result.output
            result = text_only(result)
            if result.image_blocks:
                # Typed media keeps its status and metadata; the text-only post
                # says its images were left out.
                from ..tools.media_result import omission_note

                note = omission_note(len(result.image_blocks))
                result = replace(result, output=f"{result.output}\n{note}")
            if isinstance(delivered, DeliveredOutput) and result.output is not delivered:
                # An omission note changes only the preview, not the retained body.
                annotated = DeliveredOutput(
                    result.output, evidence_digest=delivered.evidence_digest,
                )
                annotated.retained_text_id = delivered.retained_text_id
                annotated.truncated = delivered.truncated
                result = replace(result, output=annotated)
            return result
        from ..tools.media_result import media_safe_text

        # A scheduled post is text only: an image result reads as an omission
        # note, never as its base64 pixels.
        output = result if isinstance(result, DeliveredOutput) else media_safe_text(result)
        failed = _is_error_output(output)
        return ToolResult(
            output=output, ok=not failed,
            error="tool_reported_failure" if failed else None, tool_name=tool_name,
        )

    def _scheduled_output_text(
        self, result: str | ToolResult, channel: discord.abc.Messageable, requester_id: str | None,
    ) -> str | None:
        """Read in the same requester/channel scope as scheduled dispatch."""
        from ..permissions.manager import PermissionManager

        system_scope = PermissionManager.set_request_tier("admin") if not requester_id else None
        try:
            return complete_output_text(
                self._tool_executor, result, user_id=requester_id or "scheduler",
                channel_id=str(getattr(channel, "id", "")),
            )
        finally:
            if system_scope is not None:
                PermissionManager.reset_request_tier(system_scope)

    async def _run_scheduled_workflow(
        self,
        channel: discord.abc.Messageable,
        schedule: dict,
    ) -> bool:
        """Execute a multi-step workflow from a scheduled task.

        Returns True if all steps succeeded, False if any step failed.
        """
        steps = schedule.get("steps", [])
        sources = loop_sources.get() or self._schedule_sources(schedule)
        desc = schedule.get("description", "Workflow")
        results: list[str] = []
        condition_source: str | ToolResult = ""
        condition_error = ""
        workflow_ok = True
        not_replayed = ""
        nested_validated = bool(schedule.get("_nested_payload_validated"))
        catalog = self._tool_loop._tool_catalog.merged_definitions() if nested_validated else []
        # Scheduled work runs under the identity of whoever created the schedule, so
        # host-access scoping / tier limits apply (None = unrestricted system task).
        req_id = schedule.get("requester_id") or None

        def _summary(urgent: str = "") -> str:
            text = f"**Workflow: {desc}**\n" + "\n".join(results)
            if len(text) > 1900:
                # What must be read survives the cut: it goes first.
                for line in (condition_error, urgent):
                    if line and line not in text[:1900]:
                        text = f"{line}\n{text}"
                text = truncated_copy(text, 1900)
            return text

        for i, step in enumerate(steps):
            tool_name = step["tool_name"]
            tool_input = step.get("tool_input", {})
            if nested_validated:
                try:
                    validate_nested_payload(
                        "delegate_task",
                        {"steps": [{**step, "tool_input": tool_input}]},
                        catalog,
                        allow_placeholders=False,
                    )
                except ValueError as exc:
                    results.append(
                        f"**Step {i + 1}** (`{step.get('description', tool_name)}`): "
                        f"invalid payload: {exc}"
                    )
                    workflow_ok = False
                    break
                denial = self._tool_executor.check_permission(tool_name, req_id)
                if isinstance(denial, str) and denial:
                    results.append(f"**Step {i + 1}**: {denial}")
                    workflow_ok = False
                    break
                if tool_name == "invoke_skill":
                    target = tool_input.get("name")
                    if not isinstance(target, str) or not target:
                        results.append(f"**Step {i + 1}**: invoke_skill requires a skill name")
                        workflow_ok = False
                        break
                    denial = self._tool_executor.check_permission(target, req_id)
                    if isinstance(denial, str) and denial:
                        results.append(f"**Step {i + 1}**: {denial}")
                        workflow_ok = False
                        break
            condition = step.get("condition")
            step_desc = str(step.get("description") or tool_name)

            # Evaluate condition against previous step's output
            if condition:
                previous = self._scheduled_output_text(condition_source, channel, req_id)
                if previous is None:
                    condition_error = (
                        f"**Step {i + 1}**: FAILED to evaluate condition: "
                        "previous step's full output unavailable."
                    )
                    results.append(condition_error)
                    if step.get("on_failure", "abort") == "abort":
                        workflow_ok = False
                        results.append("Workflow aborted due to step failure.")
                        break
                    continue
                if not _check_condition(condition, previous):
                    reason = "met" if condition.startswith("!") else "not met"
                    results.append(
                        f"**Step {i + 1}** (`{step_desc}`): skipped (condition `{condition}` "
                        f"{reason})"
                    )
                    continue

            try:
                req_name = schedule.get("requester") or schedule.get("created_by") or "scheduler"
                run = order_evidence.get()
                if run and run.mark_retry and tool_name not in {"generate_audio", "audio_library"}:
                    # A prior refusal may have disarmed this retry. Restore its
                    # guard before another step can act, even with on_failure=continue.
                    run.other_step_started = True
                    if run.refused:
                        await run.mark_retry(run)
                with bind_sources(sources):
                    result = await self._execute_scheduled_tool(
                        tool_name, tool_input, channel, req_id, req_name,
                    )

                # Auto-collect agent results for spawn_agent steps in scheduled workflows.
                # Extract agent_id from spawn confirmation and wait for completion so the
                # workflow reports what the agent did, not just that it was spawned.
                render_markdown = False
                agent_condition_text = None
                if tool_name == "spawn_agent" and isinstance(result, ToolResult) and result.ok:
                    result_str = str(result)
                    id_match = re.search(r"\(ID:\s*`([^`]+)`\)", result_str)
                    if id_match:
                        agent_id = id_match.group(1)
                        # No explicit step timeout → the collector resolves the
                        # agent's snapshotted lifetime + 60s; an explicit value
                        # is honored as-is (the lifetime deadline guarantees
                        # the underlying wait terminates either way).
                        step_timeout = step.get("timeout")
                        agent_text, agent_data = await self._agent_task_tools._collect_agent_result(
                            agent_id,
                            timeout=float(step_timeout) if step_timeout is not None else None,
                        )
                        agent_ok = agent_data["status"] == "completed"
                        agent_condition_text = agent_data.get("condition_text")
                        result = ToolResult(output=agent_text, ok=agent_ok, tool_name="spawn_agent")
                        if agent_ok and agent_data["empty_result"]:
                            result = ToolResult(
                                output=agent_text + "\n\n⚠️ Agent completed but produced no output.",  # noqa: E501
                                ok=True,
                                tool_name="spawn_agent",
                            )
                        render_markdown = True

                condition_source = (
                    agent_condition_text if agent_condition_text is not None else result
                )

                if isinstance(result, ToolResult) and (
                    mcp_uncertain_outcome(result) or result.uncertain_outcome
                ):
                    kind = "MCP step" if mcp_uncertain_outcome(result) else "step"
                    try:
                        # Best effort, all of it: building or posting the report can
                        # never make this run replayable.
                        stopped = (
                            f"**Step {i + 1}** (`{step_desc[:200]}`): OUTCOME UNKNOWN. "
                            "Workflow stopped: this step may have taken effect, so it is not "
                            "replayed. Check its result before running the workflow again."
                        )
                        results.append(
                            f"**Step {i + 1}** (`{step_desc}`): OUTCOME UNKNOWN\n```\n"
                            f"{str(result)[:1600]}\n```"
                        )
                        results.append(stopped)
                        await channel.send(scrub_response_secrets(_summary(stopped)))
                    except Exception:
                        log.warning("Failed to post the unknown-outcome workflow report")
                    raise NonRetryableScheduleError(
                        f"Scheduled {kind} {tool_name} has an unknown outcome; "
                        "manual resolution is required"
                    )

                if isinstance(result, ToolResult) and not result.ok:
                    results.append(
                        f"**Step {i + 1}** (`{step_desc}`): FAILED\n```\n{str(result)[:1600]}\n```"
                    )
                    on_failure = step.get("on_failure", "abort")
                    if on_failure == "abort":
                        workflow_ok = False
                        if tool_name in FAILURES_NOT_REPLAYED:
                            not_replayed = tool_name
                        results.append("Workflow aborted due to step failure.")
                        break
                elif render_markdown:
                    results.append(f"**Step {i + 1}** (`{step_desc}`): OK\n\n{str(result)[:1600]}")
                else:
                    results.append(
                        f"**Step {i + 1}** (`{step_desc}`): OK\n```\n{str(result)[:1600]}\n```"
                    )
            except NonRetryableScheduleError:
                raise
            except Exception as e:
                results.append(f"**Step {i + 1}** (`{step_desc}`): FAILED — {e}")
                on_failure = step.get("on_failure", "abort")
                if on_failure == "abort":
                    workflow_ok = False
                    results.append("Workflow aborted due to step failure.")
                    break

        text = _summary()
        try:
            await channel.send(scrub_response_secrets(text))
        except Exception as e:
            if not_replayed:
                raise NonRetryableScheduleError(
                    f"Scheduled workflow step {not_replayed} failed and is not replayed; "
                    f"posting the results also failed: {e}"
                ) from e
            raise RuntimeError(f"Failed to post workflow results: {e}") from e

        if not_replayed:
            raise NonRetryableScheduleError(
                f"Scheduled workflow step {not_replayed} failed; it is not replayed "
                "automatically and runs again at the schedule's next time"
            )
        return workflow_ok

    def _destination(self, schedule: dict, *, failure_alert: bool = False):
        if schedule.get("web_chat") or "_web_grant" in schedule:
            if self._web_chat is None:
                raise RuntimeError("Web chat delivery unavailable")
            return self._web_chat.open(schedule, self._get_channel, failure_alert=failure_alert)
        channel_id = schedule.get("channel_id")
        return nullcontext(self._get_channel(int(channel_id)) if channel_id else None)

    async def _on_schedule_failure(self, schedule: dict, consecutive: int) -> None:
        """Alert callback fired when a schedule crosses the consecutive-failure
        threshold. Previously never wired, so the alerting path was dead."""
        channel_id = schedule.get("channel_id")
        last_error = schedule.get("last_error", "unknown error")
        text = (
            f"⚠️ **Scheduled task failing:** {schedule.get('description', schedule.get('id', '?'))}\n"  # noqa: E501
            f"{consecutive} consecutive failures. Last error:\n"
            f"```\n{str(last_error)[:1000]}\n```"
        )
        try:
            with self._destination(schedule, failure_alert=True) as channel:
                if channel:
                    await channel.send(scrub_response_secrets(text))
                    return
                log.warning(
                    "Schedule %s failed %d times but channel %s is unavailable for alert",
                    schedule.get("id"),
                    consecutive,
                    channel_id,
                )
        except Exception as e:
            log.warning("Failed to send schedule failure alert for %s: %s", schedule.get("id"), e)

    def _schedule_sources(self, schedule: dict) -> ToolSources:
        names: list[str] = []
        calls = [schedule, *(schedule.get("steps") or ())]
        for call in (c for c in calls if isinstance(c, dict)):
            name = call.get("tool_name") or ""
            names.append(name)
            payload = call.get("tool_input")
            if name == "delegate_task" and isinstance(payload, dict):
                names.extend(step.get("tool_name") or "" for step in payload.get("steps") or ()
                             if isinstance(step, dict))
        return ToolSources.capture(self._tool_loop, names, "this run started")

    async def _on_scheduled_task(self, schedule: dict) -> None:
        # Capture before even the first audit await, never when saving the schedule.
        with bind_sources(self._schedule_sources(schedule)):
            await self._on_scheduled_task_inner(schedule)

    async def _on_scheduled_task_inner(self, schedule: dict) -> None:
        try:
            await self._audit.log_event(
                event_type="schedule_execution",
                action=schedule.get("action", "unknown"),
                actor="scheduler",
                detail=f"Schedule {schedule.get('id', '?')}: {schedule.get('description', '')[:100]}",  # noqa: E501
                channel_id=schedule.get("channel_id", ""),
                metadata={"schedule_id": schedule.get("id"), "action": schedule.get("action")},
            )
        except Exception:
            pass
        channel_id = schedule.get("channel_id")
        if not channel_id:
            raise RuntimeError(f"Scheduled task {schedule['id']} has no channel_id")

        with self._destination(schedule) as channel:
            if not channel:
                raise RuntimeError(f"Scheduled task channel {channel_id} not found")
            await self._deliver_scheduled_task(schedule, channel)

    async def _deliver_scheduled_task(self, schedule: dict, channel) -> None:
        if schedule["action"] == "digest":
            await self._on_scheduled_digest(schedule, channel)
            return

        if schedule["action"] == "reminder":
            msg = schedule.get("message", schedule["description"])
            # Resolve @username mentions to proper Discord <@ID> mentions
            if not schedule.get("web_chat"):
                msg = self._resolve_mentions(msg)
            try:
                await channel.send(f"**Scheduled reminder:** {msg}")
            except Exception as e:
                raise RuntimeError(f"Failed to send scheduled reminder: {e}") from e

        elif schedule["action"] == "check":
            tool_name = schedule.get("tool_name")
            tool_input = schedule.get("tool_input", {})
            req_id = schedule.get("requester_id") or None
            req_name = schedule.get("requester") or schedule.get("created_by") or "scheduler"
            if schedule.get("_nested_payload_validated"):
                # The selected tool may have changed since the request was
                # admitted. Recheck the persisted canonical input at fire time.
                try:
                    validate_nested_payload(
                        "schedule_task",
                        {"action": "check", "tool_name": tool_name, "tool_input": tool_input},
                        self._tool_loop._tool_catalog.merged_definitions(),
                        allow_placeholders=False,
                    )
                except ValueError as exc:
                    raise ValueError(f"Invalid scheduled check payload: {exc}") from exc
            try:
                result = await self._execute_scheduled_tool(
                    tool_name,  # type: ignore[arg-type]  # creation-time validation guarantees tool_name
                    tool_input,
                    channel,
                    req_id,
                    req_name,
                )
                if isinstance(result, ToolResult) and (
                    mcp_uncertain_outcome(result) or result.uncertain_outcome
                ):
                    text = f"**Scheduled check outcome unknown:** {schedule['description']}\n```\n{str(result)[:1800]}\n```"  # noqa: E501
                    try:
                        await channel.send(scrub_response_secrets(text))
                    except Exception:
                        pass
                    raise NonRetryableScheduleError(
                        "Scheduled check has an unknown outcome; manual resolution is required"
                    )
                if isinstance(result, ToolResult) and not result.ok:
                    text = f"**Scheduled check failed:** {schedule['description']}\n```\n{str(result)[:1800]}\n```"  # noqa: E501
                    try:
                        await channel.send(scrub_response_secrets(text))
                    except Exception:
                        pass
                    raise RuntimeError(f"Scheduled check failed: {str(result)[:200]}")
                else:
                    report_format = schedule.get("report_format")
                    if report_format:
                        if self._scheduled_reports is None:
                            raise RuntimeError("Scheduled report service is unavailable")
                        try:
                            # The delivery envelope is not the producer's JSON.
                            # Leave validation and rendering to the pagination service.
                            raw = self._scheduled_output_text(result, channel, req_id)
                            if raw is None:
                                raise ValueError("Scheduled report full output unavailable.")
                            await self._scheduled_reports.post(channel, report_format, raw)
                        except Exception as e:
                            text = (
                                f"**Scheduled report failed:** {schedule['description']}\n"
                                f"Error: {e}"
                            )
                            try:
                                await channel.send(scrub_response_secrets(text))
                            except Exception:
                                pass
                            raise RuntimeError(
                                f"Failed to render scheduled report {report_format}: {e}"
                            ) from e
                    else:
                        text = (
                            f"**Scheduled: {schedule['description']}**\n```\n"
                            f"{str(result)[:1800]}\n```"
                        )
                        await channel.send(scrub_response_secrets(text))
            except RuntimeError:
                raise
            except Exception as e:
                log.error("Scheduled task error: %s", e, exc_info=True)
                try:
                    await channel.send(
                        scrub_response_secrets(
                            f"**Scheduled task failed:** {schedule['description']}\nError: {e}"
                        )
                    )
                except Exception:
                    pass
                raise

        elif schedule["action"] == "workflow":
            ok = await self._run_scheduled_workflow(channel, schedule)
            if not ok:
                raise RuntimeError(
                    f"Scheduled workflow failed: {schedule.get('description', '')[:200]}"
                )

        else:
            raise RuntimeError(
                f"Unknown scheduled action type: {schedule['action']} "
                f"(schedule {schedule.get('id')})"
            )
