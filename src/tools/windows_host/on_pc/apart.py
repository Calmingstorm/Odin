"""Starts a process on the Windows PC that the end of the SSH connection leaves alone.

Windows' SSH server keeps what it starts in a job object and ends all of it with the
connection. A patch would stop halfway then, and a background job would be gone.
"""

from __future__ import annotations

import subprocess
import sys

if sys.platform != "win32":
    raise ImportError("this program runs on the Windows PC, not in Odin")

CREATE_BREAKAWAY_FROM_JOB = 0x1000000


def start(argv: list[str], data: bytes, **options) -> subprocess.Popen:
    """Start ``argv`` out of the SSH server's job and give it ``data`` as its whole input."""
    process = subprocess.Popen(
        argv, stdin=subprocess.PIPE,
        creationflags=CREATE_BREAKAWAY_FROM_JOB | subprocess.CREATE_NO_WINDOW, **options)
    process.stdin.write(data)
    process.stdin.close()
    return process
