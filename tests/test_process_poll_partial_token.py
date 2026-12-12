"""#801: reading a running job's output never scans in quadratic time.

The old ``re.sub(rb"\\S+\\Z", b"", snapshot)`` restarted at every byte of a
long unbroken run when the capture ended in whitespace (28 KB of compact JSON
blocked the event loop for about 2 s). The replacement returns the same bytes
in one pass, locally and in the remote coordinator."""

from __future__ import annotations

import io
import json
import random
import re
import time

import pytest

from src.tools.process_manager import (
    _REMOTE_CONTROLLER,
    ProcessInfo,
    ProcessRegistry,
    _withhold_partial_token,
)


def test_same_result_as_the_old_regex():
    rng = random.Random(801)
    alphabet = b"ab \t\n\r\x0b\x0c{}:,0\xc3\xa9"
    for _ in range(20_000):
        data = bytes(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        assert _withhold_partial_token(data) == re.sub(rb"\S+\Z", b"", data), data


@pytest.mark.asyncio
async def test_polling_a_running_job_with_long_unbroken_output_is_fast():
    registry = ProcessRegistry()
    data = json.dumps(list(range(100_000, 130_000)), separators=(",", ":")).encode() + b"\n"
    info = ProcessInfo(1, "fixture", "mock", 0, spool=io.BytesIO(data), retained_bytes=len(data),
                       total_output_bytes=len(data), generation="g")
    info.status = "running"
    registry._processes[1] = info
    started = time.perf_counter()
    await registry.poll(1, cursor="g:0", max_chars=12_000)
    assert time.perf_counter() - started < 0.5  # about 15 s with the old regex


def test_remote_coordinator_uses_the_linear_scan_and_still_compiles():
    assert 're.sub(rb"\\S+\\Z"' not in _REMOTE_CONTROLLER
    assert "rfind(c) for c in" in _REMOTE_CONTROLLER
    compile(_REMOTE_CONTROLLER, "<remote-controller>", "exec")
