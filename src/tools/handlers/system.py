"""System handler domain — run_command, run_script, run_command_multi,
manage_process (RFC-004 P4, wave 1).

Bodies moved VERBATIM from executor.py with two declared mechanical
adjustments (statement-identical otherwise, reviewable by AST diff):

- lazy relative imports re-anchored one level (``.x`` → ``..x``)
- manage_process's inline lazy-init of ``self._process_registry`` becomes
  ``registry = self._process_registry()`` — the registry itself still
  lazy-inits ON THE EXECUTOR (deps accessor), because the web API and
  graceful shutdown read ``tool_executor._process_registry`` directly.
"""

from __future__ import annotations

import asyncio
import base64
import os
import shlex

from ..branch_freshness import is_test_command, is_test_failure
from ..execution_outcome import ToolFailure
from ..input_defaults import default_if_empty
from ..process_manager import MAX_POLL_WAIT_SECONDS
from ..result_validator import trim_output
from ..tool_text import _ERROR_RESULT_PREFIXES, _truncate_lines
from ..windows_host import runs_windows
from ..windows_host.calls import script_call
from .deps import HandlerBase, HandlerDeps

# The names Node runs as a script. It loads script.json as data instead.
_NODE_SCRIPTS = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")


class SystemTools(HandlerBase):
    async def _handle_run_command(self, inp: dict) -> str | tuple[str, int]:
        command = inp.get("command")
        host = inp.get("host")
        if not command:
            return "Error: 'command' is required for run_command."
        if not host:
            host = self._resolve_default_host(self._current_user_id)
            if not host:
                return "Error: 'host' is required for run_command."

        allowed, denial, governor_note = self._govern_command(command, host)
        if not allowed:
            return denial

        # Stream output if enabled for this tool
        on_output = None
        finish_cb = None
        if self.output_streamer and self.output_streamer.is_enabled("run_command"):
            _, on_output, finish_cb = self.output_streamer.create_callback(
                "run_command",
                channel_id=host,
            )

        resolved = self._resolve_host(host)
        if not resolved:
            if finish_cb:
                try:
                    await finish_cb()
                except Exception:
                    pass
            return f"Unknown or disallowed host: {host}"
        address, ssh_user, _os = resolved
        code, output = await self._exec_command(
            address,
            command,
            ssh_user,
            on_output=on_output,
            # run_command is THE tool the 2026-07-27 wipe came through.
            use_workspace=True,
            use_command_shell=True,
            # A remote foreground command ends when its channel closes.
            end_with_channel=True,
        )
        if finish_cb:
            try:
                await finish_cb()
            except Exception:
                pass
        from ..command_shell import format_command_result

        formatted = format_command_result(code, output)
        output = formatted
        output = _truncate_lines(output)
        if self._branch_freshness_enabled and is_test_command(command) and is_test_failure(output):
            output = await self._annotate_with_freshness(output, host, "run_command", command)
        text = f"{governor_note}{output}" if governor_note else output
        if isinstance(formatted, ToolFailure):
            text = ToolFailure(text, uncertain_outcome=formatted.uncertain_outcome)
        return text, code

    async def _handle_run_script(self, inp: dict) -> str | tuple[str, int]:
        """Write a script to a temp file, execute it, and clean up."""
        host = inp.get("host")
        script = inp.get("script")
        if not host:
            host = self._resolve_default_host(self._current_user_id)
            if not host:
                return "Error: 'host' is required for run_script."
        if not script:
            return "Error: 'script' is required for run_script."
        if runs_windows(self._resolve_host(host)):
            return await self._run_script_on_windows(inp, host, script)
        interpreter = inp.get("interpreter", "bash")

        allowed, denial, governor_note = self._govern_command(script, host)
        if not allowed:
            return denial

        # Map interpreter to file extension
        ext_map = {
            "bash": ".sh",
            "sh": ".sh",
            "python3": ".py",
            "python": ".py",
            "node": ".js",
            "ruby": ".rb",
            "perl": ".pl",
        }
        ext = ext_map.get(interpreter, ".sh")
        filename = inp.get("filename") or f"odin_script{ext}"

        # Sanitize interpreter to prevent injection
        allowed_interpreters = {"bash", "sh", "python3", "python", "node", "ruby", "perl"}
        if interpreter not in allowed_interpreters:
            return ToolFailure(
                f"Unsupported interpreter: {interpreter}. "
                f"Use one of: {', '.join(sorted(allowed_interpreters))}"
            )

        resolved = self._resolve_host(host)
        if not resolved:
            return f"Unknown or disallowed host: {host}"
        address, ssh_user, _os = resolved

        # Base64-encode script to avoid all quoting/heredoc issues
        encoded = base64.b64encode(script.encode()).decode()

        # The file keeps a real extension: Node runs `import` and top-level
        # await only by it. mktemp on macOS fills in the random part only at
        # the end of a name, so the extension is added once the file is ours.
        stem, extension = os.path.splitext(os.path.basename(filename))
        if interpreter == "node" and extension not in _NODE_SCRIPTS:
            extension += ext
        named = f'"$TMPF"{shlex.quote(extension or ext)}'
        # Write to temp file, execute, capture output, clean up. The traps go
        # in right after the file exists, so a stopped script (TERM, HUP or
        # INT to its group) still removes it; only a KILL can leave it.
        cmd = (
            f"TMPF=$(mktemp /tmp/{shlex.quote(stem)}.XXXXXXXX) && "
            """trap 'rm -f "$TMPF"' EXIT && """
            "trap 'exit 129' HUP && trap 'exit 130' INT && trap 'exit 143' TERM && "
            f'mv -f "$TMPF" {named} && TMPF={named} && '
            f"echo '{encoded}' | base64 -d > \"$TMPF\" && "
            f'chmod +x "$TMPF" && '
            f'{interpreter} "$TMPF" 2>&1; EXIT=$?; '
            f'rm -f "$TMPF"; exit $EXIT'
        )
        return await self._execute_script(host, address, ssh_user, script, cmd, governor_note)

    async def _run_script_on_windows(
        self, inp: dict, host: str, script: str
    ) -> str | tuple[str, int]:
        """``run_script`` on a Windows PC: PowerShell unless another interpreter is named."""
        interpreter = default_if_empty(inp.get("interpreter"), "powershell")
        kind = "command" if interpreter == "powershell" else "script"
        allowed, denial, governor_note = self._govern_command(script, host, kind=kind)
        if not allowed:
            return denial
        try:
            call = script_call(interpreter, script, default_if_empty(inp.get("filename"), ""))
        except ValueError as error:
            return ToolFailure(str(error))
        address, ssh_user, _os = self._resolve_host(host)
        return await self._execute_script(host, address, ssh_user, script, call, governor_note)

    async def _execute_script(
        self, host: str, address: str, ssh_user: str, script: str, cmd: str, governor_note: str
    ) -> str | tuple[str, int]:
        # Stream output if enabled for this tool
        on_output = None
        finish_cb = None
        if self.output_streamer and self.output_streamer.is_enabled("run_script"):
            _, on_output, finish_cb = self.output_streamer.create_callback(
                "run_script",
                channel_id=host,
            )

        code, output = await self._exec_command(
            address,
            cmd,
            ssh_user,
            on_output=on_output,
            # run_script executes arbitrary user script text, same hazard.
            use_workspace=True,
            end_with_channel=True,
        )
        if finish_cb:
            try:
                await finish_cb()
            except Exception:
                pass
        if code != 0:
            result = f"Script failed (exit {code}):\n{_truncate_lines(output)}"
            if (
                self._branch_freshness_enabled
                and is_test_command(script)
                and is_test_failure(result)
            ):
                # The whole script: its leading cd can end past any display
                # cut, and the recorded event bounds its own copy.
                result = await self._annotate_with_freshness(
                    result, host, "run_script", script
                )
            text = f"{governor_note}{result}" if governor_note else result
            return text, code
        output = _truncate_lines(output)
        text = f"{governor_note}{output}" if governor_note else output
        return text, 0

    # --- Multi-host tools ---

    async def _handle_run_command_multi(self, inp: dict) -> str | tuple[str, int]:
        hosts = inp["hosts"]
        command = inp["command"]

        if hosts == ["all"] or hosts == "all":
            if self._host_access and self._current_user_id:
                hosts = self._host_access.get_allowed_hosts(self._current_user_id)
            else:
                hosts = list(self._deps.host_registry().active_aliases())

        # Per-host access + governor check before launching parallel tasks
        blocked_hosts = []
        allowed_hosts = []
        for h in hosts:
            if self._host_access and self._current_user_id:
                if not self._host_access.is_host_allowed(self._current_user_id, h):
                    blocked_hosts.append((h, f"Host access denied: {h}"))
                    continue
            allowed, denial, _ = self._govern_command(command, h)
            if not allowed:
                blocked_hosts.append((h, denial))
            else:
                allowed_hosts.append(h)

        async def _run_one(alias: str) -> tuple[str, bool, bool]:
            raw = await self._run_on_host(
                alias, command, use_workspace=True, use_command_shell=True, raw_output=True,
                end_with_channel=True,
            )
            if isinstance(raw, tuple):
                from ..command_shell import format_command_result

                output, code = raw[0], raw[1]
                text = format_command_result(code, output)
                host_err = code != 0 or isinstance(text, ToolFailure)
            else:
                text = raw
                # e.g. "Unknown or disallowed host: ..." / "Command failed ..."
                host_err = isinstance(raw, ToolFailure) or (
                    isinstance(raw, str) and raw.startswith(_ERROR_RESULT_PREFIXES)
                )
            uncertain = bool(getattr(text, "uncertain_outcome", False))
            text = _truncate_lines(text)
            return f"### {alias}\n```\n{trim_output(text)}\n```", host_err, uncertain

        tasks = [_run_one(h) for h in allowed_hosts]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        parts = []
        any_run_error = False
        any_uncertain = False
        for h, r in zip(allowed_hosts, results):
            if isinstance(r, Exception):
                parts.append(f"### {h}\n```\nError: {r}\n```")
                any_run_error = True
            else:
                markdown, host_err, uncertain = r  # type: ignore[misc]  # gather() excs are filtered above; cancellation propagates before this
                parts.append(markdown)
                any_run_error = any_run_error or host_err
                any_uncertain = any_uncertain or uncertain
        for h, denial in blocked_hosts:
            parts.append(f"### {h}\n```\n{denial}\n```")
        aggregate = "\n\n".join(parts)
        # Return a non-zero exit code when any host was preflight-denied
        # (host-access or governor), any host errored, or nothing ran. The
        # aggregate wraps per-host denials in markdown sections, so a
        # string-prefix check in execute() would miss them and report a refused
        # action as ok=True.
        exit_code = 1 if (blocked_hosts or any_run_error or not allowed_hosts) else 0
        if any_run_error:
            aggregate = ToolFailure(aggregate, uncertain_outcome=any_uncertain)
        return aggregate, exit_code

    # --- Process management ---

    async def _handle_manage_process(self, inp: dict) -> str | tuple[str, int]:
        from ..output_authorization import (
            host_binding,
            request_delivery_channel,
            request_host_authorizer,
            request_scope_id,
            tool_scope_allows,
        )
        from ..output_delivery import delivery_scope

        action = inp.get("action", "list")
        cursor = default_if_empty(inp.get("cursor"))
        registry = self._process_registry()
        channel = request_delivery_channel.get() or str(delivery_scope.get()[1])
        scope = request_scope_id.get()

        def authorized(info) -> bool:
            alias = info.host_alias or info.host
            target = self._host_registry.get(alias, targetable_only=True)
            host_authorizer = request_host_authorizer.get()
            return (
                info.owner_id == self._current_user_id
                and info.origin_channel == channel
                and info.scope_id == scope
                and tool_scope_allows("manage_process")
                and (host_authorizer is None or host_authorizer(alias))
                and bool(self._resolve_host(alias))
                and ((target is not None and host_binding(target) == info.host_binding)
                     if info.host_binding else (
                    # Compatibility for direct internal legacy calls only. No
                    # channel/token-bound production request may use old evidence.
                    not isinstance(self._deps, HandlerDeps)
                    and not channel and not scope and (not info.host_identity or (
                    target is not None and target.runtime_key == info.host_identity
                    ))
                ))
            )

        if action in {"poll", "write", "kill"} and inp.get("pid") is not None:
            info = registry.output_info(
                int(inp["pid"]), cursor if action == "poll" else None,
            )
            if info is not None and not authorized(info):
                return "Error: process access denied.", 1

        if action == "start":
            command = inp.get("command")
            host = inp.get("host")
            if not command:
                return "command is required for start action.", 1
            if not host:
                return "host is required for start action.", 1
            allowed, denial, _ = self._govern_command(command, host)
            if not allowed:
                return denial, 1
            # Validate host against configured hosts
            resolved = self._resolve_host(host)
            if not resolved:
                return f"Unknown or disallowed host: {host}", 1
            target = self._host_registry.get(host, targetable_only=True)
            host_identity = target.runtime_key if target is not None else ""
            live_hosts = request_host_authorizer.get()
            if (target is None or not tool_scope_allows("manage_process")
                    or (live_hosts is not None and not live_hosts(host))):
                return "Error: process access denied.", 1
            # Imported here: src.agents imports the tool stack at package import.
            from ...agents.execution_context import current_job_origin

            provenance = dict(origin_channel=channel, scope_id=scope,
                              host_binding=host_binding(target),
                              origin=current_job_origin())
            # Periodic cleanup
            registry.cleanup()
            from ..ssh import is_local_address

            # One generation-bound lease per start, taken AFTER the governance
            # and scope gates (a denied start must not consume a reference) and
            # held by the job itself for its whole lifetime (H2). That lease is
            # what makes the alias's reference count non-zero while the job
            # runs, so a force-revoke can see and fence exactly this
            # generation. Local starts used to skip it entirely, which is why a
            # revoked host left local jobs executing.
            lease = self._acquire_host(host)
            if lease is None:
                return f"Unknown or disallowed host: {host}", 1
            if lease.revoked:
                lease.release()
                return "Error: process access denied.", 1
            if is_local_address(resolved[0]):
                result = await registry.start(
                    resolved[0], command, owner_id=self._current_user_id, host_alias=host,
                    host_identity=host_identity,
                    host_lease=lease,
                    **provenance,
                )
            else:
                result = await registry.start_remote(
                    lease, command, owner_id=self._current_user_id, host_alias=host,
                    host_identity=host_identity,
                    **provenance,
                )
            if result.startswith(
                ("Cannot start", "Failed to start", "Error:")
            ):
                # The registry owns the lease from the call on, local and
                # remote alike: every refusal releases it, and a registered
                # execution keeps it until its cleanup is proven.
                return result, 1
            # Start awaits dispatch, so recheck the current grants on return.
            import re

            started = re.search(r"\(PID (-?\d+)\)", result)
            pid = int(started[1]) if started else None
            info = registry.output_info(pid) if pid is not None else None
            if info is not None and not authorized(info):
                # The grants changed while dispatch was in flight. The caller
                # is being denied access to a process it just created, so
                # denial and survival cannot both stand (H3): settle the exact
                # generation. If termination cannot be PROVEN, say so instead
                # of implying the job is contained.
                released = await registry.terminate_generation(info.generation)
                if not released:
                    return (
                        "Error: process access denied after start; PID "
                        f"{info.pid} termination could not be verified "
                        "(outcome_unknown=true).",
                        1,
                    )
                return (
                    f"Error: process access denied after start; PID {info.pid} "
                    "was terminated.",
                    1,
                )
            return result, 0

        elif action == "poll":
            pid = inp.get("pid")
            if pid is None:
                return "pid is required for poll action.", 1
            wait_raw = inp.get("wait_seconds", 0)
            # Reject invalid values rather than clamping — a silently-moved
            # wait surprises the caller (same rule as reasoning-effort
            # validation). bool is an int subtype and is nonsense here.
            if (
                isinstance(wait_raw, bool)
                or not isinstance(wait_raw, (int, float))
                or wait_raw != wait_raw  # NaN
                or wait_raw in (float("inf"), float("-inf"))
                or wait_raw < 0
                or wait_raw > MAX_POLL_WAIT_SECONDS
            ):
                return (
                    f"wait_seconds must be a number between 0 and "
                    f"{MAX_POLL_WAIT_SECONDS}, got {wait_raw!r}.",
                    1,
                )
            from ..output_delivery import get_delivery_budget

            info = registry.output_info(int(pid), cursor)
            output_lease = None

            def acquire_output_lease():
                # Called under the registry's remote lock, after any preceding
                # reader has retired execution. This invocation owns the lease;
                # never store it on shared ProcessInfo evidence.
                nonlocal output_lease
                if info is None or not authorized(info):
                    return None
                output_lease = self._acquire_host(info.host_alias or info.host)
                if (output_lease is None or not authorized(info)
                        or (info.host_binding
                            and host_binding(output_lease.target) != info.host_binding)):
                    return None
                return output_lease

            try:
                result = await registry.poll(
                    int(pid), wait_seconds=float(wait_raw), cursor=cursor,
                    offset=inp.get("offset"), limit=inp.get("limit", 4000),
                    max_chars=get_delivery_budget(self.config),
                    authorized=authorized, acquire_output_lease=acquire_output_lease,
                )
            finally:
                if output_lease is not None:
                    output_lease.release()
            info = registry.output_info(int(pid), cursor)
            if info is not None and not authorized(info):
                return "Error: process access denied.", 1
            if result.startswith(("No process with PID", "Error:")):
                return result, 1
            return result, 0

        elif action == "write":
            pid = inp.get("pid")
            text = inp.get("input_text", "")
            if pid is None:
                return "pid is required for write action.", 1
            if not text:
                return "input_text is required for write action.", 1
            # Writing to a managed process's stdin can drive an interactive
            # shell — govern the input as a command so a `rm -rf /`-class line
            # is caught, matching run_command. The host comes from the
            # AUTHORIZED process record, not from the request: a caller cannot
            # pick which host's policy its keystrokes are judged against, and
            # per-host strict overrides apply to interactive input exactly as
            # they do to start/kill (L1). The record is read twice on purpose —
            # once here for policy, once inside registry.write under the
            # process's own locks — so a rebind between the two is still caught.
            record = registry.output_info(int(pid))
            alias = (record.host_alias or record.host) if record else None
            typed = {"kind": "input"} if alias and runs_windows(self._resolve_host(alias)) else {}
            allowed, denial, _ = self._govern_command(text, alias, **typed)
            if not allowed:
                return denial, 1
            result = await registry.write(int(pid), text, authorized=authorized)
            if info is not None and not authorized(info):
                return "Error: process access denied.", 1
            if result.startswith(("No process with PID", "Process ", "Failed to write", "Error:")):
                # The only successful ProcessRegistry.write result starts
                # "Wrote"; all Process-prefixed returns describe terminal/no-stdin states.
                return result, 1
            return result, 0

        elif action == "kill":
            pid = inp.get("pid")
            if pid is None:
                return "pid is required for kill action.", 1
            result = await registry.kill(int(pid), authorized=authorized)
            if info is not None and not authorized(info):
                return "Error: process access denied.", 1
            if (
                result.startswith(("No process with PID", "Failed to kill", "Error:"))
                or " already " in result
            ):
                return result, 1
            return result, 0

        elif action == "list":
            return registry.list_all(authorized=authorized), 0

        return f"Unknown action: {action}", 1
