"""Process display and poll-cursor fixes (#854, #856).

A finished job's uptime stops at its exit in the poll header, the process list
and /api/processes; the list keeps one row per job; a bad cursor on a known PID
says the cursor is bad instead of claiming the process doesn't exist.
"""
from __future__ import annotations

import time

from src.tools.process_manager import ProcessInfo, ProcessRegistry, runtime_seconds

GEN = "a" * 32


def _finished(pid: int = 7, **fields) -> ProcessInfo:
    now = time.time()
    values = dict(pid=pid, generation=GEN, command="sleep 5", host="localhost",
                  start_time=now - 3600, status="completed", exit_code=0,
                  finished_at=now - 3595)
    values.update(fields)
    return ProcessInfo(**values)


def test_runtime_freezes_at_exit_and_counts_while_running():
    done = _finished()
    assert runtime_seconds(done) == 5
    assert runtime_seconds(done, now=time.time() + 10_000) == 5
    running = _finished(status="running", exit_code=None, finished_at=None)
    assert 3599 <= runtime_seconds(running) <= 3601


def test_poll_header_reports_the_finished_runtime():
    page = ProcessRegistry._output_page(_finished(), b"done\n", 0, 4000, 8000, preview=True)
    header = page.split("\n", 1)[0]
    assert " uptime=5s " in header


def test_list_all_freezes_uptime_and_keeps_one_row_per_job():
    registry = ProcessRegistry()
    registry._processes[7] = _finished()
    registry._processes[8] = _finished(
        pid=8, command="printf 'a\\n'\n  && echo   two\n&& echo three", finished_at=None,
        status="running", exit_code=None,
    )
    registry._processes[9] = _finished(pid=9, command="x" * 80)
    lines = registry.list_all().splitlines()
    assert len(lines) == 2 + 3  # header, rule, one row per job
    row7, row8, row9 = lines[2:]
    assert row7.split()[3] == "5s"
    assert "printf 'a\\n' && echo two && echo three" in row8
    assert row9.endswith("x" * 59 + "…")


async def test_bad_cursor_on_a_known_pid_is_a_cursor_error():
    registry = ProcessRegistry()
    registry._processes[7] = _finished()
    assert await registry.poll(7, cursor="abc:0") == (
        "Error: invalid cursor or process generation no longer retained.")
    assert await registry.poll(7, cursor=GEN[:-3] + ":0") == (
        "Error: invalid cursor or process generation no longer retained.")
    assert await registry.poll(8, cursor="abc:0") == "No process with PID 8."
    assert await registry.poll(8) == "No process with PID 8."


async def test_bad_cursor_still_respects_process_authorization():
    registry = ProcessRegistry()
    registry._processes[7] = _finished()
    assert await registry.poll(7, cursor="abc:0", authorized=lambda info: False) == (
        "Error: process access denied.")
