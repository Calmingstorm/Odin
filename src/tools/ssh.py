from __future__ import annotations

import asyncio
import codecs
import contextlib
import errno
import os
import re
import secrets
import shlex
import signal
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from ..llm.backoff import compute_backoff
from ..odin_log import get_logger
from .command_shell import CommandUnavailable
from .execution_outcome import mark_dispatch_uncertain
from .remote_foreground import remote_foreground_command
from .result_capture import capture_active
from .ssh_options import KEEPALIVE_OPTIONS, known_hosts_option
from .workspace import workspace_env

if TYPE_CHECKING:
    from .local_supervisor import SupervisedShell
    from .ssh_pool import SSHConnectionPool

# Optional async callback that receives each line of output as it arrives.
OutputCallback = Callable[[str], Awaitable[None]]

log = get_logger("ssh")

MAX_OUTPUT_CHARS = 16000


class SSHCommandTooLong(CommandUnavailable):
    """The local OS refused the command line before any dispatch attempt."""


# Addresses considered "local" — commands run via subprocess, not SSH.
_LOCAL_ADDRESSES = frozenset({"127.0.0.1", "localhost", "::1"})

# SSH exit codes that indicate a connection-level failure (not a command failure).
# 255 is the canonical SSH connection error code.
_SSH_TRANSIENT_EXIT_CODES = frozenset({255})

# Substrings in SSH stderr that indicate transient connection problems worth retrying.
_SSH_TRANSIENT_PATTERNS = (
    "Connection refused",
    "Connection reset",
    "Connection timed out",
    "No route to host",
    "Network is unreachable",
    "ssh_exchange_identification",
    "kex_exchange_identification",
)


def is_local_address(address: str) -> bool:
    """Return True if *address* points to the local machine."""
    return address in _LOCAL_ADDRESSES


def _truncate_output(output: str) -> str:
    """Truncate output exceeding MAX_OUTPUT_CHARS, keeping head and tail."""
    if capture_active():
        # The delivery boundary retains the complete output before previewing it.
        return output
    if len(output) <= MAX_OUTPUT_CHARS:
        return output
    half = MAX_OUTPUT_CHARS // 2
    return output[:half] + "\n\n... (output truncated) ...\n\n" + output[-half:]


# Lines OpenSSH prints when a direct connection never reached the remote host,
# so nothing ran: the TCP connect or the name lookup failed.
_CONNECT_FAILURE_LINES = (
    re.compile(
        r"ssh: connect to host \S+ port \d+: "
        r"(?:Connection timed out|Connection refused|No route to host|Network is unreachable)"
    ),
    re.compile(r"ssh: Could not resolve hostname \S+: .+"),
)


def is_connect_stage_failure(exit_code: int, output: str) -> bool:
    """True only when a single direct SSH attempt never reached the host.

    Only meaningful for a non-multiplexed, single-attempt invocation. Every
    output line must be a known connect or name-resolution failure; anything
    else stays unknown, because an attempt that got further may have
    dispatched its command.
    """
    if exit_code != 255:
        return False
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return bool(lines) and all(
        any(pattern.fullmatch(line) for pattern in _CONNECT_FAILURE_LINES) for line in lines
    )


# OpenSSH's last words when the server stopped answering its keep-alives
# (KEEPALIVE_OPTIONS): the connection was lost after the command was sent.
# It ends the merged output, with OpenSSH's CRLF, and follows straight on from
# command output that had no final newline.
_KEEPALIVE_TIMEOUT_LINE = re.compile(r"Timeout, server \S+ not responding\.\s*\Z")


def _lost_connection_note(host: str) -> str:
    # A pooled session prints nothing when its master loses the connection
    # (the master's own stderr is not kept): say what happened.
    return f"ssh: the connection to {host} was lost during the command; its outcome is unknown."


def _is_ssh_transient_failure(exit_code: int, output: str) -> bool:
    """Return True if the SSH result looks like a transient connection failure."""
    if exit_code in _SSH_TRANSIENT_EXIT_CODES:
        return any(p in output for p in _SSH_TRANSIENT_PATTERNS)
    return False


def _is_signallable_group(pgid: int | None) -> bool:
    """Whether *pgid* is safe to hand to ``os.killpg``.

    ``os.killpg(pgid, sig)`` is ``kill(-pgid, sig)`` at the syscall level, so a
    pgid of 1 becomes ``kill(-1)`` — SIGTERM/SIGKILL to *every process the user
    can signal*. Run bare in a desktop session that reaps the login manager and
    Cinnamon; run as the ``odin`` service user it reaps the live bot. ``pgid``
    of 0 means ``kill(0)`` — the caller's OWN group (the test runner / service).
    Our own process group is likewise off limits. A managed child is always a
    session leader with a large, foreign pgid, so this rejects ONLY the
    catastrophic targets and never a legitimate group kill.
    """
    if not isinstance(pgid, int) or pgid <= 1:
        return False
    try:
        if pgid == os.getpgrp():
            return False
    except OSError:
        return False
    return True


async def terminate_process_tree(
    proc: asyncio.subprocess.Process | SupervisedShell,
    grace: float = 3.0,
    owned_pgid: int | None = None,
) -> None:
    """Terminate a spawned child — and its whole process group when it leads
    one — escalating to SIGKILL after *grace* seconds per pass, then reap it.

    ``owned_pgid`` is the by-construction group id (``proc.pid``) and must be
    passed ONLY by callers that spawned the child with
    ``start_new_session=True``. It keeps the group signallable after the
    leader has already exited and been reaped — a shell can finish naturally
    (``returncode`` set) while a descendant lives on holding stdout, and at
    that point ``getpgid`` can no longer discover the group. Without it,
    group ownership is discovered — and verified — via
    ``os.getpgid(pid) == pid`` while the leader is alive; a child still in
    the service's own group is never group-signalled, or the signal would
    hit the whole service. Each pass probes the group independently of the
    leader (``killpg(pgid, 0)``), so a compliant leader exiting never ends
    cleanup while TERM-immune descendants survive. Process-lookup races and
    reap timeouts are swallowed; cancellation of the cleanup itself still
    propagates.
    """
    from .local_supervisor import SupervisedShell

    if isinstance(proc, SupervisedShell):
        await proc.terminate_tree(grace=grace)
        return
    pgid = owned_pgid
    if pgid is None and proc.returncode is None:
        try:
            discovered = os.getpgid(proc.pid)
        except (ProcessLookupError, PermissionError):
            discovered = None
        if discovered is not None and discovered == proc.pid:
            pgid = discovered
    # Group-signalling requires a pgid that is (a) led by the child we spawned
    # (``pgid == proc.pid``) and (b) a safe, foreign target. A pgid that is
    # broadcast/own-group — however it arose (a bad owned_pgid, a recycled pid) —
    # is dropped here and cleanup falls back to signalling the child alone.
    owns_group = pgid is not None and pgid == proc.pid and _is_signallable_group(pgid)

    if proc.returncode is not None and not owns_group:
        return  # child-only cleanup and the child is already reaped

    def _signal_tree(sig: int) -> None:
        try:
            if owns_group and pgid is not None:
                os.killpg(pgid, sig)
            elif proc.returncode is None:
                proc.send_signal(sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _group_alive() -> bool:
        if not owns_group or pgid is None:
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    async def _phase_wait(timeout: float) -> bool:
        """True once the leader is reaped AND its owned group is empty."""
        deadline = asyncio.get_running_loop().time() + timeout
        if proc.returncode is None:
            remaining = deadline - asyncio.get_running_loop().time()
            try:
                await asyncio.wait_for(proc.wait(), timeout=max(remaining, 0.05))
            except TimeoutError:
                return False
        while _group_alive():
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    _signal_tree(signal.SIGTERM)
    if await _phase_wait(grace):
        return
    # Leader, descendants, or both ignored TERM — SIGKILL the remainder even
    # though the leader may already be gone.
    _signal_tree(signal.SIGKILL)
    if not await _phase_wait(grace):
        log.warning("PID %d process tree did not exit after SIGKILL", proc.pid)


async def _cleanup_settled(proc: asyncio.subprocess.Process) -> None:
    """Terminate and reap the ssh client *proc*, carried to the reap through
    cancellation. The client owns no process group of its own.

    It runs inline in the caller's task, so nothing can be cancelled before
    it starts. A cancellation during the TERM grace (a cascade kill, the
    shutdown drain, which cancels every task once) stops waiting: it KILLs
    at once, still awaits the reap, and is then raised again.
    """
    try:
        await terminate_process_tree(proc)
        return
    except asyncio.CancelledError:
        pass
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    while proc.returncode is None:
        try:
            await proc.wait()
        except asyncio.CancelledError:
            continue
    raise asyncio.CancelledError


async def _read_lines_with_callback(
    proc: asyncio.subprocess.Process | SupervisedShell,
    timeout: int,
    on_output: OutputCallback,
    owned_pgid: int | None = None,
    *,
    single_deadline: bool = False,
    settled_cleanup: bool = False,
) -> tuple[int, str]:
    """Read bounded chunks, framing lines without StreamReader's 64 KiB limit.

    Very long lines are emitted as bounded fragments. Capture remains byte-
    ordered and the incremental decoder preserves split UTF-8 characters.

    ``single_deadline``: one *timeout* covers the output drain and the exit
    wait together (a remote foreground command, whose coordinator holds the
    output until the command settles), instead of a separate exit wait.
    ``settled_cleanup``: the child's cleanup finishes even when the task is
    cancelled again during it (the ssh client, which owns no process group;
    with an *owned_pgid* the group cleanup is used instead).
    """
    lines: list[str] = []
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    deadline = asyncio.get_running_loop().time() + timeout

    async def cleanup() -> None:
        if settled_cleanup and owned_pgid is None and isinstance(proc, asyncio.subprocess.Process):
            await _cleanup_settled(proc)
        else:
            await terminate_process_tree(proc, owned_pgid=owned_pgid)

    async def emit(text: str) -> None:
        lines.append(text)
        # A failing consumer must not abandon a running child outside the
        # command deadline. The common exception arm owns cleanup.
        await on_output(text)

    try:
        async with asyncio.timeout_at(deadline):
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.read(16384)
                if not raw:
                    break
                pending += decoder.decode(raw)
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    await emit(line + "\n")
                if len(pending) >= 16384:
                    await emit(pending)
                    pending = ""
            pending += decoder.decode(b"", final=True)
            if pending:
                await emit(pending)
        # Wait for process exit with a bounded timeout to avoid indefinite hang
        try:
            if single_deadline:
                async with asyncio.timeout_at(deadline):
                    await proc.wait()
            else:
                await asyncio.wait_for(proc.wait(), timeout=min(timeout, 10))
        except TimeoutError:
            mark_dispatch_uncertain()
            await cleanup()
            return _stream_timeout_result(proc, "".join(lines), timeout)
    except TimeoutError:
        mark_dispatch_uncertain()
        await cleanup()
        return _stream_timeout_result(proc, "".join(lines) + pending, timeout)
    except asyncio.CancelledError:
        # Task cancellation (loop drain at shutdown/restart) must not leak
        # the child or its descendants past this process's lifetime.
        await cleanup()
        raise
    except Exception:
        mark_dispatch_uncertain()
        await cleanup()
        raise
    output = "".join(lines)
    return proc.returncode or 0, _truncate_output(output)


def _stream_timeout_result(proc, output: str, timeout: int) -> tuple[int, str]:
    text = _truncate_output(output + f"\nCommand timed out after {timeout} seconds")
    if hasattr(proc, "effective_shell"):
        from .command_shell import CommandOutput

        return 1, CommandOutput(
            text, shell=proc.effective_shell, reason="timeout", returncode=proc.returncode,
        )
    return 1, CommandUnavailable(text)


async def run_local_command(
    command: str,
    timeout: int = 30,
    on_output: OutputCallback | None = None,
    cwd: str | None = None,
    command_shell: str = "sh",
) -> tuple[int, str]:
    """Run a command locally via subprocess. Returns (exit_code, output).

    Used for localhost hosts — no SSH overhead, no key needed.
    POSIX is the shared default. Raw-command routes supply the configured
    shell explicitly; internal command builders must not inherit live config.
    When *on_output* is provided, stdout is streamed line-by-line to the
    callback in addition to being collected for the return value.

    *cwd* is the resolved local workspace (``tools.local_working_dir``). It only
    changes where a BARE RELATIVE path lands: explicit ``cd``, absolute paths,
    and ``git -C <path>`` are unaffected, so deliberately working inside the
    install remains possible. ``None`` inherits the process cwd — the
    pre-2026-07-27 behaviour, kept only for internal callers that legitimately
    depend on the application directory.
    """
    from ..observability.diagnostics import command_display, safe_error

    log.info("Local exec: %s", command_display(command))
    from .command_shell import CommandOutput, ShellUnavailableError, resolve_local_shell
    from .local_supervisor import create_supervised_shell

    proc: SupervisedShell | None = None
    choice = None
    try:
        # PWD/OLDPWD are normalized alongside cwd: cwd= alone leaves an
        # inherited OLDPWD pointing at the install, so a bare `cd -` would walk
        # right back into it (review finding, 2026-07-27).
        choice = resolve_local_shell(command_shell)
        env = workspace_env(Path(cwd)) if cwd else None
        # start_new_session puts the shell at the head of its own process
        # group, so timeout/cancellation cleanup can take out descendants
        # (`sh -c 'x & ...'`) instead of just the shell leader.
        proc = await create_supervised_shell(
            command,
            # Nobody can answer a prompt here, and an Odin started from a
            # terminal would otherwise hand the command that terminal.
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
            cwd=cwd,
            env=env,
            shell_choice=choice,
            # A foreground result is complete at leader exit plus output EOF;
            # a late ACK after clean settlement must not turn it into an error.
            allow_foreground_ack_result=True,
        )
        if on_output is not None:
            code, output = await _read_lines_with_callback(
                proc, timeout, on_output, owned_pgid=proc.pid,
            )
            reason = getattr(output, "termination_reason", None)
            return code, CommandOutput(
                output, shell=choice.name, reason=reason, returncode=proc.returncode,
            )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        output = stdout.decode("utf-8", errors="replace")
        return proc.returncode or 0, CommandOutput(
            _truncate_output(output), shell=choice.name, returncode=proc.returncode,
        )

    except ShellUnavailableError as exc:
        return 1, CommandOutput(str(exc), shell="unresolved", reason="shell_unavailable")
    except TimeoutError:
        if proc is not None:
            mark_dispatch_uncertain()
            await terminate_process_tree(proc, owned_pgid=proc.pid)
        return 1, CommandOutput(
            f"Command timed out after {timeout} seconds",
            shell=choice.name if choice else "unresolved", reason="timeout",
            returncode=proc.returncode if proc is not None else None,
        )
    except asyncio.CancelledError:
        # Loop drain at shutdown/restart cancels in-flight commands; the
        # child tree must die with this process, not outlive the exec —
        # owned_pgid keeps the group signallable even when the shell already
        # exited naturally, leaving a descendant holding stdout.
        if proc is not None:
            await terminate_process_tree(proc, owned_pgid=proc.pid)
        raise
    except Exception as e:
        if proc is not None:
            mark_dispatch_uncertain()
            await terminate_process_tree(proc, owned_pgid=proc.pid)
        log.error("Local command failed: %s", safe_error(e))
        return 1, CommandUnavailable(f"Local exec error: {safe_error(e)}")


async def run_ssh_command(
    host: str,
    command: str,
    ssh_key_path: str,
    known_hosts_path: str,
    timeout: int = 30,
    ssh_user: str = "root",
    max_retries: int = 1,
    retry_base_delay: float = 0.5,
    retry_max_delay: float = 10.0,
    pool: SSHConnectionPool | None = None,
    on_output: OutputCallback | None = None,
    port: int = 22,
    host_key_alias: str = "",
    target_id: str = "",
    multiplex: bool = True,
    end_with_channel: bool = False,
    machine_reply: bool = False,
) -> tuple[int, str]:
    """Run a command on a remote host via SSH. Returns (exit_code, output).

    ``multiplex=False`` runs one direct connection with ControlMaster and
    ControlPath disabled, overriding any ssh_config: an effectful start must
    not be dispatched through a mux master and then fall back to a second
    connection inside the same ssh process.

    ``end_with_channel`` (user foreground commands only): the command runs
    under the remote coordinator in ``remote_foreground``, which ends its
    process group when this channel closes, and the client's stdin stays an
    open pipe that is never written. A cancel, a timeout or Odin stopping
    closes the channel. One *timeout* covers the output and the exit.
    Logs, the governor and audit keep the command as given. Such a command is
    never sent twice. With the pool, only its connection phase is retried: a
    master that could not be established has sent nothing. Once the command
    is handed to ssh, every result is returned as is; a timeout and an exit
    status of 255 (ssh's failure status, which the command can also exit
    with) are marked uncertain, because the command may have run. No text in
    the output can prove otherwise, since the command's own output can carry
    the same lines.

    When *pool* is provided, uses OpenSSH ControlMaster multiplexing to
    reuse persistent connections. Otherwise falls back to one-shot SSH.

    Retries on transient SSH connection failures (exit code 255 with known
    error patterns). Command-level failures (nonzero exit from the remote
    command itself) are NOT retried — they represent valid remote results.
    """
    if not multiplex:
        pool = None
    # Only non-streamed machine replies opt in. Print inside the final login
    # shell (also on the no-python fallback), after both startup files. Move
    # the command's own stderr onto stdout there: ssh may deliver earlier
    # login stderr *after* the reply. Never put that stream in the evidence.
    remote_command = command
    boundary = ""
    if machine_reply:
        marker = f"odin-reply-{secrets.token_hex(16)}"
        boundary = f"\n{marker}\n"
        remote_command = f"exec 2>&1; printf '\\n{marker}\\n'; {command}"
    if end_with_channel:
        remote_command = remote_foreground_command(remote_command)
    if pool is not None:
        ssh_args: list[str] = []
    else:
        ssh_args = [
            "ssh",
            *([] if multiplex else ["-o", "ControlMaster=no", "-o", "ControlPath=none"]),
            "-i",
            ssh_key_path,
            "-o",
            known_hosts_option(known_hosts_path),
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ConnectTimeout=10",
            *KEEPALIVE_OPTIONS,
            "-o",
            "BatchMode=yes",
            "-p",
            str(port),
            *(["-o", f"HostKeyAlias={host_key_alias}"] if host_key_alias else []),
            f"{ssh_user}@{host}",
            remote_command,
        ]

    from ..observability.diagnostics import command_display, safe_error

    log.info("SSH to %s@%s: %s", ssh_user, host, command_display(command))
    last_exit_code = 1
    last_output = ""

    # Positive values historically count attempts: keep approved retry policy.
    # Zero disables retries, not the initial attempt.
    for attempt in range(max(1, max_retries)):
        proc: asyncio.subprocess.Process | None = None
        pool_acquired = False
        master: asyncio.subprocess.Process | None = None
        try:
            if pool is not None:
                # Establish a foreground, asyncio-owned master before the
                # command. The lease survives every return/exception arm via
                # finally; release starts the configured idle-expiry timer.
                was_connected = pool.is_connected(host, ssh_user, target_id)
                pool_acquired = await pool.acquire(
                    host,
                    ssh_key_path,
                    known_hosts_path,
                    ssh_user,
                    port=port,
                    host_key_alias=host_key_alias,
                    target_id=target_id,
                )
                if end_with_channel and not pool_acquired and attempt < max_retries - 1:
                    # No master, so nothing has been sent: retrying this
                    # connection phase can never run the command twice.
                    wait = compute_backoff(attempt, retry_base_delay, retry_max_delay)
                    log.warning(
                        "SSH master to %s not established (attempt %d/%d). "
                        "Retrying in %.1fs...",
                        host,
                        attempt + 1,
                        max_retries,
                        wait,
                    )
                    await asyncio.sleep(wait)
                    continue
                ssh_args = pool.get_ssh_args(
                    host,
                    remote_command,
                    ssh_key_path,
                    known_hosts_path,
                    ssh_user,
                    was_connected=was_connected,
                    port=port,
                    host_key_alias=host_key_alias,
                    target_id=target_id,
                )
                if pool_acquired:
                    master = pool.master_process(host, ssh_user, target_id)
            # The ssh client is a direct child (no new session: killing the
            # client is sufficient, and ControlMaster mux masters must stay
            # untouched). With end_with_channel, the closing channel is what
            # ends the remote command; otherwise the remote side runs on.
            proc = await asyncio.create_subprocess_exec(
                *ssh_args,
                stdin=asyncio.subprocess.PIPE if end_with_channel else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE if machine_reply else asyncio.subprocess.STDOUT,
            )
            reply = None
            if on_output is not None and not machine_reply:
                exit_code, output = await _read_lines_with_callback(
                    proc,
                    timeout,
                    on_output,
                    single_deadline=end_with_channel,
                    settled_cleanup=True,
                )
            else:
                if end_with_channel:
                    # communicate() would close channel stdin at once. Drain
                    # both pipes concurrently under the same deadline.
                    assert proc.stdout is not None
                    async with asyncio.timeout(timeout):
                        if machine_reply:
                            assert proc.stderr is not None
                            stdout, stderr = await asyncio.gather(
                                proc.stdout.read(), proc.stderr.read(),
                            )
                        else:
                            stdout, stderr = await proc.stdout.read(), None
                        await proc.wait()
                else:
                    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                output = stdout.decode("utf-8", errors="replace")
                exit_code = proc.returncode or 0
                if machine_reply:
                    # Only stdout carries a reply. Keep both streams intact for
                    # failed connections, with ssh's own final diagnostic last.
                    _, found, body = output.partition(boundary)
                    if found:
                        reply = body
                    if stderr:
                        output += ("\n" if output else "") + stderr.decode("utf-8", "replace")

            if pool is not None:
                # Compatibility with a live socket inherited from the old
                # daemonizing pool during an in-place update. New explicit
                # masters are direct asyncio children and return immediately.
                if not target_id:
                    await pool.ensure_master_registered(host, ssh_user)

            # The connection was lost after the command was sent (no reply to
            # keep-alives): ssh says so itself, or a pooled session's master
            # has ended. The command may have run, as after a timeout.
            lost = exit_code == 255 and bool(_KEEPALIVE_TIMEOUT_LINE.search(output))
            if (exit_code == 255 and not lost and master is not None
                    and pool is not None and await pool.master_ended(master)):
                lost = True
                note = _lost_connection_note(host)
                output = output.rstrip("\n") + "\n" + note if output.strip() else note

            if machine_reply and 0 <= exit_code < 255:
                # No boundary means even a zero exit and plausible text are not
                # evidence. A real empty reply, though, has a settled exit.
                if reply is None:
                    # Unlike validation, file, job and git callers use the
                    # status alone to decide whether to parse a successful reply.
                    code = exit_code if end_with_channel else exit_code or 1
                    return code, CommandUnavailable(_truncate_output(output))
                return exit_code, _truncate_output(reply)

            if end_with_channel:
                # Handed to ssh once, so it is never sent again. 255 is ssh's
                # own failure status (a lost channel) and also a status the
                # command can exit with, whatever the text says: the command
                # may have run, so its outcome stays uncertain.
                if exit_code == 255:
                    mark_dispatch_uncertain()
                # Neither an ambiguous SSH exit nor a killed local client
                # supplies evidence for a command comparison.
                if exit_code == 255 or exit_code < 0:
                    if machine_reply:
                        output = output.replace(boundary, "\n", 1)
                    return exit_code, CommandUnavailable(_truncate_output(output))
                return exit_code, _truncate_output(output)
            if lost:
                # Never sent again: its outcome is unknown, as a timeout's was.
                mark_dispatch_uncertain()
                return exit_code, _truncate_output(output)
            if exit_code == 0 or not _is_ssh_transient_failure(exit_code, output):
                return exit_code, _truncate_output(output)

            last_exit_code = exit_code
            last_output = output

            if attempt < max_retries - 1:
                wait = compute_backoff(attempt, retry_base_delay, retry_max_delay)
                log.warning(
                    "SSH transient failure to %s (attempt %d/%d): %s. Retrying in %.1fs...",
                    host,
                    attempt + 1,
                    max_retries,
                    output.strip()[:200],
                    wait,
                )
                await asyncio.sleep(wait)
            else:
                log.warning(
                    "SSH transient failure to %s (attempt %d/%d, exhausted): %s",
                    host,
                    attempt + 1,
                    max_retries,
                    output.strip()[:200],
                )

        except TimeoutError:
            last_exit_code = 1
            last_output = f"Command timed out after {timeout} seconds"
            # Reap the timed-out client on EVERY arm — the retry path used
            # to leave the previous ssh process running while spawning the
            # next attempt.
            if proc is not None:
                mark_dispatch_uncertain()
                await _cleanup_settled(proc)
            if pool is not None:
                # A legacy socket may still name a detached master; preserve
                # its positive registration evidence until it is replaced.
                if not target_id:
                    await pool.ensure_master_registered(host, ssh_user)
            # A command that timed out may have run: an end_with_channel
            # command is never sent a second time.
            if attempt < max_retries - 1 and not end_with_channel:
                wait = compute_backoff(attempt, retry_base_delay, retry_max_delay)
                log.warning(
                    "SSH timeout to %s (attempt %d/%d). Retrying in %.1fs...",
                    host,
                    attempt + 1,
                    max_retries,
                    wait,
                )
                await asyncio.sleep(wait)
            else:
                return 1, CommandUnavailable(last_output)

        except asyncio.CancelledError:
            # Loop drain at shutdown/restart: the ssh client must not
            # outlive this process, even if cancelled again meanwhile.
            if proc is not None:
                await _cleanup_settled(proc)
            raise

        except Exception as e:
            if proc is not None:
                mark_dispatch_uncertain()
                await _cleanup_settled(proc)
            log.error("SSH command failed: %s", safe_error(e))
            # A failed retry cannot tell us whether a previous attempt ran.
            if attempt == 0 and proc is None and isinstance(e, OSError) and e.errno == errno.E2BIG:
                return 1, SSHCommandTooLong("The SSH command line is too long. Nothing was sent.")
            return 1, CommandUnavailable(f"SSH error: {safe_error(e)}")
        finally:
            stdin = getattr(proc, "stdin", None) if proc is not None else None
            if stdin is not None:
                # The client has exited, or its cleanup has run, by now.
                stdin.close()
            if pool is not None and pool_acquired:
                pool.release(host, ssh_user, target_id)

    return last_exit_code, _truncate_output(last_output)


# Binary payloads must NEVER travel the text pipeline. run_local_command and
# run_ssh_command decode to str and truncate at MAX_OUTPUT_CHARS, so a
# base64-over-stdout read silently lost its tail: base64 crosses 16,000 chars
# at roughly 12,000 source bytes, and the caller got "Incorrect padding" for
# any ordinary PDF or image on a managed host (adversarial review of v3.65.1,
# reproduced with a valid 20,853-byte PDF). This path returns raw bytes with an
# explicit size bound and no truncation.
async def read_binary_file(
    address: str,
    path: str,
    *,
    max_bytes: int,
    ssh_key_path: str = "",
    known_hosts_path: str = "",
    ssh_user: str = "root",
    port: int = 22,
    host_key_alias: str = "",
    timeout: int = 60,
) -> tuple[bytes | None, str]:
    """Read a file as BYTES from a local or remote host.

    Returns ``(data, "")`` on success or ``(None, error_message)``. Oversize is
    an explicit error rather than a silent truncation, because a partial binary
    is indistinguishable from a corrupt one.
    """
    if max_bytes < 0:
        return None, "max_bytes must be >= 0"

    if is_local_address(address):
        def _read() -> tuple[bytes | None, str]:
            try:
                size = os.path.getsize(path)
            except OSError as exc:
                return None, f"cannot stat {path}: {exc}"
            if size > max_bytes:
                return None, f"file is {size} bytes, over the {max_bytes}-byte limit"
            try:
                with open(path, "rb") as handle:
                    return handle.read(max_bytes + 1), ""
            except OSError as exc:
                return None, f"cannot read {path}: {exc}"

        data, err = await asyncio.to_thread(_read)
        if err:
            return None, err
        if data is not None and len(data) > max_bytes:
            return None, f"file exceeds the {max_bytes}-byte limit"
        return data, ""

    # Remote: cap stdout at the SOURCE. `communicate()` buffers all output, so
    # `cat` followed by a post-read length check still let an arbitrarily large
    # remote file exhaust Odin's memory before being rejected. Reading exactly
    # max+1 bytes bounds the transport and preserves an unambiguous oversize
    # signal. `--` stops option parsing for option-like paths.
    quoted = shlex.quote(path)
    remote_command = f"head -c {max_bytes + 1} -- {quoted}"
    ssh_args = [
        "ssh",
        "-i",
        ssh_key_path,
        "-o",
        known_hosts_option(known_hosts_path),
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "ConnectTimeout=10",
        *KEEPALIVE_OPTIONS,
        "-o",
        "BatchMode=yes",
        "-p",
        str(port),
        *(["-o", f"HostKeyAlias={host_key_alias}"] if host_key_alias else []),
        f"{ssh_user}@{address}",
        remote_command,
    ]
    log.info("SSH binary read from %s@%s: %s", ssh_user, address, path)
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *ssh_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        if proc is not None:
            await terminate_process_tree(proc)
        return None, f"timed out reading {path} after {timeout}s"
    except asyncio.CancelledError:
        if proc is not None:
            await terminate_process_tree(proc)
        raise
    except OSError as exc:
        return None, f"ssh failed: {exc}"
    if proc.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()[:200]
        return None, detail or f"remote read failed (exit {proc.returncode})"
    if len(stdout) > max_bytes:
        return None, f"file is over the {max_bytes}-byte limit"
    return stdout, ""
