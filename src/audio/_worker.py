"""Fixed, fail-closed Linux execution boundary for untrusted media parsing."""

import os
import signal
import subprocess
from contextlib import suppress
from pathlib import Path
from threading import Event
from time import monotonic
from typing import BinaryIO

_BIN = "/usr/bin/"
_DIAGNOSTIC_BYTES = 256 * 1024
_CPU_SECONDS = 45
_WALL_SECONDS = 60
_STOP_GRACE = 0.25
_ADDRESS_BYTES = 768 * 1024 * 1024


class _StoppedError(Exception):
    """Internal cancellation signal; never returned to a caller."""


class _StartError(ValueError):
    """Safe internal diagnosis distinct from rejection of a media file."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _start_error(message: str, reason: str, *, checking: bool) -> _StartError:
    if not checking:
        from ._capability import invalidate

        invalidate()
    return _StartError(message, reason)


def _argv(program: str, args: list[str], output_limit: int) -> list[str]:
    return [
        _BIN + "bwrap",
        "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
        # Otherwise bwrap's separate namespace init can outlive the supervisor
        # and become a zombie under Odin, which is a child subreaper.
        "--as-pid-1",
        "--cap-drop", "ALL", "--new-session", "--clearenv",
        "--setenv", "OPENBLAS_NUM_THREADS", "1",
        # Runtime libraries only; no host /proc, /dev, /tmp, /home or general /etc.
        "--ro-bind", "/usr/lib", "/usr/lib",
        "--ro-bind-try", "/usr/lib64", "/usr/lib64",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
        "--ro-bind-try", "/etc/alternatives", "/etc/alternatives",
        "--ro-bind", _BIN + "prlimit", "/limit",
        "--ro-bind", _BIN + program, "/worker",
        "--remount-ro", "/",
        "--", "/limit", f"--as={_ADDRESS_BYTES}", f"--cpu={_CPU_SECONDS}",
        f"--fsize={max(output_limit, _DIAGNOSTIC_BYTES)}", "--core=0", "--nofile=64",
        "--", "/worker", *args,
    ]


def _child_start(pid: int, parent: int) -> int | None:
    try:
        # comm can contain spaces, parentheses and non-UTF-8 bytes.
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        return int(fields[19]) if int(fields[1]) == parent else None
    except (OSError, IndexError, ValueError):
        return None


def _pin_worker(outer: int) -> int | None:
    """Pin only bwrap's single direct child, while we still own the unreaped outer."""
    try:
        # int rejects both an empty list and multiple children.
        pid = int(Path(f"/proc/{outer}/task/{outer}/children").read_bytes())
        start = _child_start(pid, outer)
        if start is None:
            return None
        fd = os.pidfd_open(pid)
    except (OSError, ValueError):
        return None
    if _child_start(pid, outer) != start:
        os.close(fd)
        return None
    return fd


def _stop_sandbox(process: subprocess.Popen[bytes]) -> None:
    # Cancellation can arrive before bwrap forks. Give it time to either
    # publish its child or exit, rather than killing it in the middle of setup.
    deadline = monotonic() + _STOP_GRACE
    while (fd := _pin_worker(process.pid)) is None:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=min(remaining, 0.01))
            return

    try:
        if fd is not None:
            # Let bwrap reap PID 1 itself. Never signal an unverified numeric PID.
            with suppress(OSError):
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=_STOP_GRACE)
                return

        process.kill()
        process.wait()
        if fd is not None:
            # Reparenting is complete by the time the outer has been reaped.
            # ECHILD means bwrap already reaped it or we aren't a subreaper.
            with suppress(ChildProcessError):
                os.waitid(os.P_PIDFD, fd, os.WEXITED)
    finally:
        if fd is not None:
            os.close(fd)


def _run(
    program: str,
    args: list[str],
    *,
    source: BinaryIO,
    output: BinaryIO,
    diagnostics: BinaryIO,
    output_limit: int,
    stop: Event,
    probe_deadline: float | None = None,
) -> None:
    from ..tools.local_supervisor_worker import prefer_oom_victim

    if stop.is_set():
        raise _StoppedError
    checking = probe_deadline is not None
    deadline = monotonic() + _WALL_SECONDS if probe_deadline is None else probe_deadline
    if deadline <= monotonic():
        raise ValueError("Audio processing exceeded the worker time limit.")
    source.seek(0)
    output.seek(0)
    output.truncate()
    diagnostics.seek(0)
    diagnostics.truncate()
    try:
        # Reopen the anonymous input read-only, with an independent seek offset.
        with open(f"/proc/self/fd/{source.fileno()}", "rb") as readonly:
            process = subprocess.Popen(
                _argv(program, args, output_limit), stdin=readonly, stdout=output,
                stderr=diagnostics, env={}, cwd="/", close_fds=True,
            )
            prefer_oom_victim(process.pid)
    except OSError as exc:
        piece = "bubblewrap (bwrap)" if exc.filename == _BIN + "bwrap" else "worker startup"
        if exc.filename and exc.filename.startswith("/proc/self/fd/"):
            piece = "read-only audio input via /proc/self/fd"
        raise _start_error("The isolated audio worker is unavailable on this host.",
                           f"{piece} unavailable", checking=checking) from None

    try:
        while True:
            if stop.is_set():
                raise _StoppedError
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ValueError("Audio processing exceeded the worker time limit.")
            try:
                status = process.wait(timeout=min(remaining, 0.1))
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            _stop_sandbox(process)

    if os.fstat(diagnostics.fileno()).st_size > _DIAGNOSTIC_BYTES:
        raise ValueError("Audio processing exceeded the diagnostic limit.")
    diagnostics.seek(0)
    if status:
        message = diagnostics.read(_DIAGNOSTIC_BYTES)
        reason = ""
        if message.startswith(b"bwrap:"):
            namespaces = (b"namespace", b"uid map", b"gid map", b"uid_map", b"gid_map")
            reason = ("bubblewrap namespace refused"
                      if any(term in message.lower() for term in namespaces)
                      else "bubblewrap sandbox setup failed")
        elif message.startswith((b"prlimit:", b"/limit:")):
            reason = "prlimit could not apply worker limits"
        elif message.startswith(b"/worker:"):
            reason = f"{program} could not load in the sandbox"
        elif message.startswith((b"Unrecognized option 'fd'", b"Unknown protocol 'fd'")):
            reason = f"{program} lacks the fd protocol required by FFmpeg 6.1 or newer"
        if reason:
            raise _start_error("The isolated audio worker could not start on this host.", reason,
                               checking=checking)
        raise ValueError("Audio is unsupported, damaged, encrypted, or exceeded worker limits.")
    if os.fstat(output.fileno()).st_size > output_limit:
        raise ValueError("Audio processing exceeded the worker output limit.")
    output.seek(0)
