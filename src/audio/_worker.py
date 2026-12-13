"""Fixed, fail-closed Linux execution boundary for untrusted media parsing."""

import os
import subprocess
from threading import Event
from time import monotonic
from typing import BinaryIO

_BIN = "/usr/bin/"
_DIAGNOSTIC_BYTES = 256 * 1024
_CPU_SECONDS = 45
_WALL_SECONDS = 60
_ADDRESS_BYTES = 768 * 1024 * 1024


class _StoppedError(Exception):
    """Internal cancellation signal; never returned to a caller."""


def _argv(program: str, args: list[str], output_limit: int) -> list[str]:
    return [
        _BIN + "bwrap",
        "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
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


def _run(
    program: str,
    args: list[str],
    *,
    source: BinaryIO,
    output: BinaryIO,
    diagnostics: BinaryIO,
    output_limit: int,
    stop: Event,
) -> None:
    if stop.is_set():
        raise _StoppedError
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
    except OSError:
        raise ValueError("The isolated audio worker is unavailable on this host.") from None

    deadline = monotonic() + _WALL_SECONDS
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
            # Killing the outer supervisor also tears down the private PID namespace.
            process.kill()
            process.wait()

    if os.fstat(diagnostics.fileno()).st_size > _DIAGNOSTIC_BYTES:
        raise ValueError("Audio processing exceeded the diagnostic limit.")
    diagnostics.seek(0)
    if status:
        message = diagnostics.read(_DIAGNOSTIC_BYTES)
        if message.startswith((b"bwrap:", b"prlimit:", b"/limit:", b"/worker:",
                               b"Unrecognized option 'fd'", b"Unknown protocol 'fd'")):
            raise ValueError("The isolated audio worker could not start on this host.")
        raise ValueError("Audio is unsupported, damaged, encrypted, or exceeded worker limits.")
    if os.fstat(output.fileno()).st_size > output_limit:
        raise ValueError("Audio processing exceeded the worker output limit.")
    output.seek(0)
