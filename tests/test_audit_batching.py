"""Public audit writes share a durable append without blocking the event loop."""

import asyncio
import json
import logging
import os
import threading
import time
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.audit.logger import AuditLogger
from src.audit.tool_context import _pending_observers, start_observer


@pytest.fixture(scope="module")
def closed_loop_observer():
    # Seed the previous test's leftover before function-scoped autouse fixtures run.
    loop = asyncio.new_event_loop()
    try:
        task = loop.create_task(asyncio.sleep(0))
        loop.run_until_complete(task)
        _pending_observers.add(task)
    finally:
        loop.close()
    yield task
    _pending_observers.discard(task)


async def test_closed_loop_observer_is_dropped_before_gather(closed_loop_observer):
    start_observer(asyncio.sleep(0))
    await asyncio.gather(*_pending_observers)
    assert closed_loop_observer not in _pending_observers


def _event(audit, index):
    return audit.log_event(event_type="test", action=str(index))


async def _verified(audit, count):
    report = await audit.verify_integrity()
    assert report["valid"] and report["verified"] == report["total"] == count
    assert report["durability"] == "durable"


async def test_slow_fsync_allows_heartbeat_during_mixed_group(tmp_path, monkeypatch):
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture")
    await audit.initialize_chain()
    fsync, loop_thread = os.fsync, threading.get_ident()
    ticks = 0
    flushes = []

    def slow_fsync(fd):
        before = ticks
        time.sleep(0.03)
        flushes.append((threading.get_ident(), ticks - before))
        fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)
    writes = asyncio.gather(
        _event(audit, 0),
        audit.log_web_action(method="POST", path="/test", status=200),
        audit.log_execution(
            user_id="u", user_name="U", channel_id="c", tool_name="test",
            tool_input={}, approved=True, result_summary="ok", execution_time_ms=1,
        ),
    )
    while not writes.done():
        await asyncio.sleep(0.005)
        ticks += 1
    await writes
    assert len(flushes) == 4  # intent, directory, log, directory
    assert all(thread != loop_thread for thread, _ in flushes)
    assert sum(beats for _, beats in flushes) >= 3
    await _verified(audit, 3)


async def test_cancel_middle_caller_during_shared_log_fsync(tmp_path, monkeypatch):
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture")
    await audit.initialize_chain()
    marker = tmp_path / "audit.jsonl.repair-required"
    entered, release = threading.Event(), threading.Event()
    fsync = os.fsync

    def pause(fd):
        if audit.path.exists() and os.path.samestat(os.fstat(fd), audit.path.stat()):
            entered.set()
            release.wait(3)
        fsync(fd)

    monkeypatch.setattr(os, "fsync", pause)
    tasks = [asyncio.create_task(_event(audit, i)) for i in range(3)]
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert marker.exists() and len(audit.path.read_bytes().splitlines()) == 3
        tasks[1].cancel()
        await asyncio.sleep(0)
        assert tasks[1].cancelled() and not tasks[0].done() and not tasks[2].done()
    finally:
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert results[0] is results[2] is None
    assert isinstance(results[1], asyncio.CancelledError)
    assert not marker.exists()
    assert [row["action"] for row in await audit.search()] == ["2", "1", "0"]
    await _verified(audit, 3)


async def test_cancelled_writer_leaves_queued_entry_and_cleanup_to_observer(tmp_path):
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture")
    seen = []

    async def notify(row):
        seen.append(row["action"])

    async def dispatch():
        try:
            await _event(audit, "start")
        finally:
            await _event(audit, "end")

    audit.set_event_callback(notify)
    async with audit._persist_lock:  # Another transaction has not settled yet.
        writer = asyncio.create_task(dispatch())
        await asyncio.sleep(0)
        writer.cancel()
        await asyncio.sleep(0)
        detached = writer.cancelled()
    await asyncio.gather(writer, return_exceptions=True)
    await _event(audit, "after")
    assert detached
    assert seen == ["start", "end", "after"]
    await _verified(audit, 3)


async def test_listener_can_await_nested_write_in_file_order(tmp_path):
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture")
    seen = []

    async def notify(row):
        if row["action"] == "outer":
            await _event(audit, "nested")
        seen.append(row["action"])

    audit.set_event_callback(notify)
    writes = [asyncio.create_task(_event(audit, name)) for name in ("outer", "peer")]
    _, pending = await asyncio.wait(writes, timeout=3)
    assert not pending, "listener blocked on its own nested audit entry"
    await asyncio.gather(*writes)
    assert seen == ["outer", "peer", "nested"]
    assert [row["action"] for row in await audit.search()] == seen[::-1]
    await _verified(audit, 3)


async def test_bounded_groups_rotate_and_notify_in_order_outside_lock(tmp_path):
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture", max_bytes=1)
    await audit.initialize_chain()
    seen = []

    async def notify(row):
        if row["action"] == "0":  # Re-enter a reader that needs the persistence lock.
            await asyncio.wait_for(audit.search(limit=1), timeout=2)
        seen.append(row["action"])

    audit.set_event_callback(notify)
    await asyncio.gather(*(_event(audit, i) for i in range(130)))
    assert seen == [str(i) for i in range(130)]
    assert [row["action"] for row in await audit.search(limit=130)] == seen[::-1]
    report = await audit.verify_integrity()
    assert report["valid"] and report["verified"] == 130
    assert [segment["verified"] for segment in report["segments"]] == [2, 64, 64]


async def test_pre_intent_failure_rejects_group_without_advancing_chain(tmp_path):
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture")
    await _event(audit, "before")
    callback = AsyncMock()
    audit.set_event_callback(callback)
    with patch("src.audit.logger.write_private_atomic", side_effect=OSError) as intent:
        await asyncio.gather(*(_event(audit, i) for i in range(3)))
    intent.assert_called_once()
    marks = [c.args[0]["audit_durability"] for c in callback.await_args_list]
    assert marks == ["not_persisted"] * 3
    assert not (tmp_path / "audit.jsonl.repair-required").exists()
    await _event(audit, "after")
    assert [row["action"] for row in await audit.search()] == ["after", "before"]
    await _verified(audit, 2)


async def test_bad_entry_only_fails_its_own_caller(tmp_path):
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture")
    seen = []

    class BadValue:
        calls = 0

        def __str__(self):
            self.calls += 1
            if self.calls == 1:
                return "signable"
            raise ValueError("cannot serialize")

    async def notify(row):
        seen.append(row["action"])
        if row["action"] == "0":
            raise RuntimeError("offline subscriber")

    audit.set_event_callback(notify)
    bad = audit.log_event(event_type="test", action="bad", metadata={"x": BadValue()})
    with patch.object(audit, "_append_sync", wraps=audit._append_sync) as append:
        results = await asyncio.gather(_event(audit, 0), bad, _event(audit, 1),
                                       return_exceptions=True)
        assert isinstance(results[1], ValueError) and str(results[1]) == "cannot serialize"
        assert results[0] is results[2] is None
        append.assert_called_once()
        [failure] = await asyncio.gather(
            audit.log_event(event_type="test", action="bad", metadata={"n": 10**5000}),
            return_exceptions=True,
        )
        assert isinstance(failure, ValueError)
        append.assert_called_once()
    await _event(audit, 2)
    assert seen == ["0", "1", "2"]
    assert [row["action"] for row in await audit.search()] == seen[::-1]
    await _verified(audit, 3)


async def test_short_group_write_preserves_torn_tail_and_fences_restart(tmp_path):
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture")
    await audit.initialize_chain()
    marker = tmp_path / "audit.jsonl.repair-required"
    callback = AsyncMock()
    audit.set_event_callback(callback)
    real_open, attempts = open, []

    def short_open(file, mode="r", *args, **kwargs):
        stream = real_open(file, mode, *args, **kwargs)
        if file == audit.path and mode == "a" and kwargs.get("encoding") == "utf-8":
            write = stream.write

            def short_write(text):
                attempts.append((marker.read_text(), text))
                return write(text[: text.index("\n") + 9])  # One row and eight torn characters.

            stream.write = short_write
        return stream

    with patch("builtins.open", short_open):
        await asyncio.gather(*(_event(audit, i) for i in range(3)))
    [(intent, text)] = attempts
    assert intent
    assert [json.loads(line)["action"] for line in text.splitlines()] == ["0", "1", "2"]
    damaged = audit.path.read_bytes()
    first, second, _ = text.splitlines(keepends=True)
    assert damaged == (first + second[:8]).encode()
    assert marker.exists() and audit.repair_required
    await _event(audit, 3)
    marks = [c.args[0]["audit_durability"] for c in callback.await_args_list]
    assert marks == ["repair_required"] * 4
    reopened = AuditLogger(str(audit.path), hmac_key="fixture")
    await _event(reopened, 4)
    assert marker.exists() and audit.path.read_bytes() == damaged
    report = await reopened.verify_integrity()
    assert not report["valid"] and report["verified"] == 1 and report["first_bad"] == 2
    assert report["durability"] == "repair_required"


async def test_readers_respect_original_snapshot_end(tmp_path, monkeypatch):
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture")
    await _event(audit, 0)
    snapshot = audit._open_read_snapshot

    async def grow_after_open():
        handles = await snapshot()
        await _event(audit, 1)
        return handles

    monkeypatch.setattr(audit, "_open_read_snapshot", grow_after_open)
    assert [row["action"] for row in await audit.search()] == ["0"]
    assert (await audit.get_log_stats())["total"] == 2
    assert len([row async for row in audit.iter_entries_newest_first()]) == 3
    await _verified(audit, 4)


async def test_cancelled_group_waiting_on_lock_does_not_poison_next_write(tmp_path):
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture")
    async with audit._persist_lock:
        caller = asyncio.create_task(_event(audit, 0))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        _, group = audit._pending
        group.cancel()
        [result] = await asyncio.gather(caller, return_exceptions=True)
        assert isinstance(result, asyncio.CancelledError)
    await _event(audit, 1)
    assert [row["action"] for row in await audit.search()] == ["1"]
    await _verified(audit, 1)


def test_finalize_drains_queued_writes_and_late_terminal_observer(tmp_path, monkeypatch):
    from src.__main__ import _finalize_loop

    loop = asyncio.new_event_loop()
    audit = AuditLogger(str(tmp_path / "audit.jsonl"), hmac_key="fixture")
    entered, release = asyncio.Event(), threading.Event()
    fsync = os.fsync

    def pause(fd):
        if not release.is_set():
            loop.call_soon_threadsafe(entered.set)
            release.wait(1)
        fsync(fd)

    async def dispatch():
        try:
            await _event(audit, 1)
        finally:
            start_observer(_event(audit, 2))

    async def arm():
        start_observer(_event(audit, 0))
        await entered.wait()
        loop.create_task(dispatch())
        await asyncio.sleep(0)
        loop.call_soon(release.set)

    monkeypatch.setattr(os, "fsync", pause)
    loop.run_until_complete(arm())
    reaper = Mock()
    reaper.drain_at_teardown.return_value = (0, True)
    assert _finalize_loop(loop, reaper, logging.getLogger("test")) is None
    rows = audit.path.read_text().splitlines()
    assert [json.loads(row)["action"] for row in rows] == ["0", "1", "2"]
    asyncio.run(_verified(audit, 3))
