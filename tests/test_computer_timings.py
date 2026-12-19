"""Capture telemetry is call-local, bounded, and never a source of authority."""

import asyncio
from types import SimpleNamespace

import pytest

from src.computer import timings


def test_worker_clocks_use_only_known_bounded_durations(monkeypatch):
    monkeypatch.setattr(timings, "time", SimpleNamespace(monotonic_ns=lambda: 12_000_000))
    reply = {
        "ok": True,
        "read_ready_ns": 3_000_000,
        "read_timings_ms": {
            "scope": 9,
            "connection": 0.1254,
            "inventory": True,
            "resize": 9.0001,
            "accessibility": -0.1,
            "image_read": float("nan"),
            "encode": "2",
            "private window title": 1,
        },
    }
    with timings.collect():
        timings.record_read(1_000_000, reply)
        assert reply == {"ok": True}
        timings.record_read(
            5_000_000, {"read_ready_ns": 7_000_000, "read_timings_ms": {"scope": 1}}, reused=True
        )
        for bad in [True, 0, 1_000_000.0, 12_000_001, None]:
            timings.record_read(1_000_000, {"read_ready_ns": bad, "read_timings_ms": {"scope": 1}})
        timings.record_read(0, [])
        receipt = {"phase_timings_ms": {"total": 25}}
        timings.publish(receipt)
    assert receipt == {
        "phase_timings_ms": {"total": 25, "spawn": 2, "scope": 10, "connection": 0.125},
        "capture_counts": {"read_workers": 6, "read_worker_reuses": 1, "timed_workers": 2},
    }


async def test_task_local_counts_are_snapshots_and_exceptional_scopes_restore_parent(monkeypatch):
    ticks = iter([1, 1.0123456])
    monkeypatch.setattr(timings, "time", SimpleNamespace(perf_counter=lambda: next(ticks)))

    async def child(miss):
        await asyncio.sleep(0)
        timings.record_reuse(miss)

    @timings.timed_capture
    async def capture(miss, result):
        await asyncio.create_task(child(miss))
        return result

    with timings.collect():
        with pytest.raises(ValueError, match="write failed"), timings.measure("evidence_write"):
            raise ValueError("write failed")
        hit, miss, skipped = await asyncio.gather(
            capture(None, {"image_bytes": b"one"}),
            capture("scope", {"image_bytes": b"two"}),
            capture("state", {"status": "unavailable"}),
        )
        assert hit["capture_counts"] == {"reuse_hit": 1}
        assert miss["capture_counts"] == {"reuse_miss": 1, "reuse_miss_scope": 1}
        assert skipped == {"status": "unavailable"}
        timings.record_reuse(None)
        snapshot = {}
        timings.publish(snapshot)
        timings.record_reuse(None)
    assert snapshot == {
        "phase_timings_ms": {"evidence_write": 12.346},
        "capture_counts": {"reuse_hit": 1},
    }
    # No collection: diagnostics still leave the wire payload, but no clock is read.
    with timings.measure("unused"):
        reply = {"read_ready_ns": 1, "read_timings_ms": {}, "ok": False}
        timings.record_read(0, reply)
        timings.record_reuse(None)
        timings.publish(reply)
        assert reply == {"ok": False}
