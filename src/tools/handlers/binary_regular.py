"""Read a bounded, verified regular file on a managed host.

On Linux, O_PATH pins the inode before /proc/self/fd opens it for I/O.
macOS has no O_PATH: check the path with lstat, open without following a
symlink or blocking on a FIFO, then verify the inode before reading anything.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import shlex
import stat
import sys
from typing import TYPE_CHECKING

from ..ssh import terminate_process_tree
from ..ssh_options import KEEPALIVE_OPTIONS, known_hosts_option

if TYPE_CHECKING:
    from ..hosts import HostTarget

HOST_AUDIO_MAX_BYTES = 256 * 1024 * 1024
_WINDOWS_READ_SECONDS = 3600  # the tool's own limit ends a read before this


def _check_regular(info: os.stat_result, max_bytes: int) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise ValueError("Audio source must be a non-empty regular file, not a symlink.")
    if info.st_size > max_bytes:
        raise ValueError("Managed audio file exceeds its byte limit.")


def _read_checked(fd: int, info: os.stat_result, max_bytes: int) -> bytes:
    with os.fdopen(fd, "rb", closefd=False) as stream:
        data = stream.read(max_bytes + 1)
        after = os.fstat(fd)
    if len(data) > max_bytes:
        raise ValueError("Managed audio file exceeds its byte limit.")
    if (len(data) != info.st_size or info.st_size != after.st_size
            or info.st_mtime_ns != after.st_mtime_ns or info.st_ctime_ns != after.st_ctime_ns):
        raise ValueError("Managed audio file changed while being read.")
    return data


def _read_regular(path: str, max_bytes: int) -> bytes:
    if not hasattr(os, "O_PATH"):
        raise OSError("Managed audio file reads require Linux with procfs.")
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        _check_regular(info, max_bytes)
        read_fd = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            return _read_checked(read_fd, info, max_bytes)
        finally:
            os.close(read_fd)
    finally:
        os.close(fd)


def _read_regular_macos(path: str, max_bytes: int) -> bytes:
    if sys.platform != "darwin":
        raise OSError("The macOS audio reader requires Darwin.")
    before = os.lstat(path)
    _check_regular(before, max_bytes)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        _check_regular(info, max_bytes)
        if (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("Managed audio path changed before it could be read.")
        return _read_checked(fd, info, max_bytes)
    finally:
        os.close(fd)


async def read_regular_binary(
    target: HostTarget, path: str, *, max_bytes: int = HOST_AUDIO_MAX_BYTES,
) -> bytes:
    if target.local:
        local_reader = _read_regular_macos if sys.platform == "darwin" else _read_regular
        try:
            return await asyncio.to_thread(local_reader, path, max_bytes)
        except OSError:
            raise ValueError("Could not read regular audio file on managed host.") from None
    if target.os == "windows":
        from ..windows_host.windows_read import read_windows_file

        data, error = await read_windows_file(
            target, path, max_bytes=max_bytes, timeout=_WINDOWS_READ_SECONDS, unchanged=True)
        if not data:
            raise ValueError(f"Could not read regular audio file on managed host: {error}"
                             if error else "Audio source must be a non-empty regular file.")
        return data
    reader = {"linux": _read_regular, "macos": _read_regular_macos}.get(target.os)
    if reader is None:
        raise ValueError("Managed audio file reads require a Linux, macOS or Windows host.")
    # Constant Python program, fixed argv (no caller-controlled program text).
    # Isolated Python prevents cwd/user-site imports and PYTHON* inheritance.
    script = ("import os, stat, sys\n"
              + inspect.getsource(_check_regular) + "\n" + inspect.getsource(_read_checked)
              + "\n" + inspect.getsource(reader)
              + f"\ntry:\n    data = {reader.__name__}(sys.argv[1], int(sys.argv[2]))\n"
              + "except (OSError, ValueError):\n    sys.exit(2)\n"
              + "sys.stdout.buffer.write(data)\n")
    command = shlex.join(["python3", "-I", "-S", "-c", script, path, str(max_bytes)])
    ssh_args = [
        "ssh", "-T", "-i", target.key_path,
        "-o", known_hosts_option(target.known_hosts_path),
        "-o", "StrictHostKeyChecking=yes", "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=10", *KEEPALIVE_OPTIONS, "-o", "BatchMode=yes",
        "-p", str(target.port),
        *(["-o", f"HostKeyAlias={target.host_key_alias}"] if target.host_key_alias else []),
        "--", f"{target.ssh_user}@{target.address}", command,
    ]
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *ssh_args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        )
        assert proc.stdout is not None
        data_buffer = bytearray()
        while chunk := await proc.stdout.read(65536):
            if len(data_buffer) + len(chunk) > max_bytes:
                raise ValueError("Managed audio file exceeds its byte limit.")
            data_buffer.extend(chunk)
        if await proc.wait() or not data_buffer:
            raise ValueError("Could not read the regular audio file within the host byte limit.")
        return bytes(data_buffer)
    except OSError:
        raise ValueError("Could not read regular audio file on managed host.") from None
    finally:
        if proc is not None and proc.returncode is None:
            await terminate_process_tree(proc, owned_pgid=proc.pid)
