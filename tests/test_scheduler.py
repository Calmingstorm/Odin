"""Tests for Scheduler — add/delete/tick/fire_triggers with async lock safety.

Covers:
- Basic add (cron, one-time, trigger, workflow, digest)
- Validation errors (missing fields, invalid cron, etc.)
- Delete existing and missing schedules
- Persistence (save/load round-trip)
- Tick fires due schedules and advances cron next_run
- One-time schedules removed after firing
- fire_triggers matches and fires webhook-triggered schedules
- Concurrent add/delete/tick operations are serialized by _lock
- Retry with exponential backoff on failure
- Failure tracking (consecutive_failures, last_error, last_error_at)
- Failure alert callback at threshold
- Reset failures API
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.scheduler.scheduler import (
    NonRetryableScheduleError,
    Scheduler,
    _cron_next_run,
    _failure_text,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_scheduler(tmp_path: Path) -> Scheduler:
    return Scheduler(str(tmp_path / "schedules.json"))


# ---------------------------------------------------------------------------
# Tests — add()
# ---------------------------------------------------------------------------

class TestSchedulerAdd:
    """Test schedule creation and validation."""

    async def test_add_cron_schedule(self, tmp_path):
        s = _make_scheduler(tmp_path)
        result = await s.add("test cron", "reminder", "chan1", cron="*/5 * * * *")
        assert result["description"] == "test cron"
        assert result["action"] == "reminder"
        assert result["cron"] == "*/5 * * * *"
        assert result["one_time"] is False
        assert "next_run" in result
        assert len(s.list_all()) == 1

    async def test_add_one_time_schedule(self, tmp_path):
        s = _make_scheduler(tmp_path)
        run_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        result = await s.add("one-time", "reminder", "chan1", run_at=run_at)
        assert result["one_time"] is True
        assert result["next_run"] == run_at

    async def test_add_trigger_schedule(self, tmp_path):
        s = _make_scheduler(tmp_path)
        trigger = {"source": "github", "event": "push"}
        result = await s.add("gh push", "reminder", "chan1", trigger=trigger)
        assert result["trigger"] == trigger
        assert result["one_time"] is False

    async def test_add_check_schedule(self, tmp_path):
        s = _make_scheduler(tmp_path)
        result = await s.add(
            "disk check", "check", "chan1",
            cron="0 * * * *", tool_name="run_command", tool_input={"command": "df -h"},
        )
        assert result["tool_name"] == "run_command"
        assert result["tool_input"] == {"command": "df -h"}

    async def test_add_workflow_schedule(self, tmp_path):
        s = _make_scheduler(tmp_path)
        steps = [{"tool_name": "run_command", "tool_input": {"command": "echo hi"}}]
        result = await s.add("wf", "workflow", "chan1", cron="0 0 * * *", steps=steps)
        assert result["steps"] == steps

    async def test_add_digest_schedule(self, tmp_path):
        s = _make_scheduler(tmp_path)
        result = await s.add("daily digest", "digest", "chan1", cron="0 9 * * *")
        assert result["action"] == "digest"

    async def test_add_no_cron_or_run_at_or_trigger_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="Either 'cron', 'run_at', or 'trigger'"):
            await s.add("bad", "reminder", "chan1")

    async def test_add_invalid_cron_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="Invalid cron"):
            await s.add("bad cron", "reminder", "chan1", cron="not-a-cron")

    async def test_add_check_missing_tool_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="tool_name is required"):
            await s.add("no tool", "check", "chan1", cron="* * * * *")

    async def test_add_check_disallowed_tool_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="not allowed"):
            await s.add("bad tool", "check", "chan1", cron="* * * * *", tool_name="apply_patch")

    async def test_add_workflow_missing_steps_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="'steps'"):
            await s.add("no steps", "workflow", "chan1", cron="* * * * *")

    async def test_add_invalid_run_at_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="Invalid ISO datetime"):
            await s.add("bad time", "reminder", "chan1", run_at="not-a-date")

    async def test_add_invalid_trigger_key_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="Unknown trigger keys"):
            await s.add("bad", "reminder", "chan1", trigger={"bogus_key": "x"})


# ---------------------------------------------------------------------------
# Tests — delete()
# ---------------------------------------------------------------------------

class TestOneTimingModeOnly:
    """A schedule fires one way, and used to keep whichever won a hidden race.

    add() and update() preferred trigger, then cron, then run_at, and dropped
    the rest silently — so a form that left Cron populated while the operator
    filled in a one-time date created a RECURRING schedule and reported
    success. Rejecting is the only answer that cannot surprise anyone.
    """

    async def test_cron_and_run_at_together_are_rejected(self, tmp_path):
        s = _make_scheduler(tmp_path)
        run_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        with pytest.raises(ValueError, match="exactly one"):
            await s.add("both", "reminder", "chan1", cron="*/5 * * * *", run_at=run_at)
        assert s.list_all() == []

    async def test_trigger_and_cron_together_are_rejected(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="exactly one"):
            await s.add(
                "both", "reminder", "chan1",
                cron="*/5 * * * *", trigger={"type": "webhook", "name": "x"},
            )

    async def test_the_message_names_what_was_supplied(self, tmp_path):
        s = _make_scheduler(tmp_path)
        run_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        with pytest.raises(ValueError) as exc:
            await s.add("both", "reminder", "chan1", cron="*/5 * * * *", run_at=run_at)
        assert "cron" in str(exc.value) and "run_at" in str(exc.value)

    async def test_update_rejects_two_timing_modes(self, tmp_path):
        s = _make_scheduler(tmp_path)
        created = await s.add("job", "reminder", "chan1", cron="*/5 * * * *")
        run_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        with pytest.raises(ValueError, match="exactly one"):
            await s.update(created["id"], cron="0 * * * *", run_at=run_at)
        # The original timing survives a rejected update.
        assert s.list_all()[0]["cron"] == "*/5 * * * *"

    async def test_a_single_mode_still_works(self, tmp_path):
        s = _make_scheduler(tmp_path)
        created = await s.add("job", "reminder", "chan1", cron="*/5 * * * *")
        updated = await s.update(created["id"], cron="0 * * * *")
        assert updated["cron"] == "0 * * * *"


class TestAmbiguousRunAt:
    """An offsetless run_at names a wall clock, not an instant.

    It was stamped UTC regardless, so a New York install fired five hours
    early and a fall-back night ran it twice. The rule lives HERE rather than
    at the web boundary so every caller is covered — the Discord tool path
    included, where schedule_task directs the model through parse_time, which
    always returns an offset-aware value.
    """

    async def test_a_naive_run_at_is_rejected(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="explicit offset"):
            await s.add("job", "reminder", "chan1", run_at="2026-11-01T01:30:30")
        assert s.list_all() == []

    async def test_update_rejects_a_naive_run_at(self, tmp_path):
        s = _make_scheduler(tmp_path)
        created = await s.add("job", "reminder", "chan1", cron="*/5 * * * *")
        with pytest.raises(ValueError, match="explicit offset"):
            await s.update(created["id"], run_at="2026-11-01T01:30:30")
        assert s.list_all()[0]["cron"] == "*/5 * * * *"

    @pytest.mark.parametrize(
        "stamp", ["2026-11-01T01:30:30Z", "2026-11-01T01:30:30-04:00"]
    )
    async def test_offset_aware_values_are_accepted(self, tmp_path, stamp):
        s = _make_scheduler(tmp_path)
        created = await s.add("job", "reminder", "chan1", run_at=stamp)
        assert created["one_time"] is True

    async def test_parse_time_output_is_always_acceptable(self, tmp_path):
        """The tool tells the model to use parse_time, so its output must
        satisfy this rule — otherwise the rule breaks reminders."""
        from src.tools.time_parser import parse_time

        s = _make_scheduler(tmp_path)
        created = await s.add(
            "job", "reminder", "chan1", run_at=parse_time("tomorrow at 9am")
        )
        assert created["one_time"] is True

    async def test_a_malformed_value_falls_through_to_the_iso_check(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="Invalid ISO datetime"):
            await s.add("job", "reminder", "chan1", run_at="not-a-date")


class TestSchedulerDelete:
    async def test_delete_existing(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("to delete", "reminder", "chan1", cron="* * * * *")
        assert await s.delete(sched["id"]) is True
        assert len(s.list_all()) == 0

    async def test_delete_missing(self, tmp_path):
        s = _make_scheduler(tmp_path)
        assert await s.delete("nonexistent") is False


# ---------------------------------------------------------------------------
# Tests — persistence
# ---------------------------------------------------------------------------

class TestSchedulerPersistence:
    async def test_save_and_load_round_trip(self, tmp_path):
        s = _make_scheduler(tmp_path)
        await s.add("persist me", "reminder", "chan1", cron="0 * * * *")
        assert len(s.list_all()) == 1

        # Create a new scheduler pointing at the same file — it should load
        s2 = _make_scheduler(tmp_path)
        assert len(s2.list_all()) == 1
        assert s2.list_all()[0]["description"] == "persist me"

    async def test_delete_persists(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("delete me", "reminder", "chan1", cron="0 * * * *")
        await s.delete(sched["id"])

        s2 = _make_scheduler(tmp_path)
        assert len(s2.list_all()) == 0


# ---------------------------------------------------------------------------
# Tests — _tick()
# ---------------------------------------------------------------------------

class TestSchedulerTick:
    async def test_tick_fires_due_schedule(self, tmp_path):
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        # Add a schedule with next_run in the past
        past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        sched = await s.add("fire me", "reminder", "chan1", run_at=past)

        await s._tick()
        cb.assert_called_once()
        assert cb.call_args[0][0]["id"] == sched["id"]

    async def test_tick_removes_one_time_after_firing(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        await s.add("one-shot", "reminder", "chan1", run_at=past)
        assert len(s.list_all()) == 1

        await s._tick()
        assert len(s.list_all()) == 0

    async def test_tick_advances_cron_next_run(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        # Manually set next_run to the past so tick fires it
        sched = await s.add("cron job", "reminder", "chan1", cron="*/5 * * * *")
        sched["next_run"]

        # Force next_run far enough into the past that the next cron fire differs
        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(minutes=10)
            ).isoformat()
        forced_next = s.list_all()[0]["next_run"]

        await s._tick()
        new_next = s.list_all()[0]["next_run"]
        assert new_next != forced_next  # next_run was advanced past the forced value
        assert s._callback.called

    async def test_tick_overlap_with_long_run_now_keeps_cron_advance(self, tmp_path):
        """A cron slot overlapped by run_now is dropped, not retried each tick."""
        s = _make_scheduler(tmp_path)
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def long_callback(_schedule):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()

        s._callback = long_callback
        sched = await s.add("overlap", "reminder", "chan1", cron="*/5 * * * *")
        manual = asyncio.create_task(s.run_now(sched["id"]))
        await asyncio.wait_for(started.wait(), timeout=2)

        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(minutes=1)
            ).isoformat()
        await s._tick()

        advanced = s.list_all()[0]["next_run"]
        assert datetime.fromisoformat(advanced).astimezone(UTC) > datetime.now(UTC)
        assert calls == 1

        # A subsequent tick must not see the missed slot again while the
        # manual execution is still in flight.
        await s._tick()
        assert s.list_all()[0]["next_run"] == advanced
        assert calls == 1

        release.set()
        assert (await asyncio.wait_for(manual, timeout=2))["status"] == "success"

    async def test_tick_skips_future_schedules(self, tmp_path):
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        await s.add("not yet", "reminder", "chan1", run_at=future)

        await s._tick()
        cb.assert_not_called()
        assert len(s.list_all()) == 1  # still there

    async def test_tick_callback_error_does_not_crash(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("boom"))

        past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        await s.add("boom", "reminder", "chan1", run_at=past)

        # Should not raise
        await s._tick()


# ---------------------------------------------------------------------------
# Tests — fire_triggers()
# ---------------------------------------------------------------------------

class TestSchedulerFireTriggers:
    async def test_removed_trigger_source_is_rejected_for_new_schedules(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="Invalid trigger source"):
            await s.add("removed", "reminder", "chan1", trigger={"source": "grafana"})

    async def test_removed_alert_filter_is_rejected_for_new_schedules(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="Unknown trigger keys"):
            await s.add("removed", "reminder", "chan1", trigger={"alert_name": "cpu"})

    async def test_fire_triggers_matching(self, tmp_path):
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        trigger = {"source": "github", "event": "push"}
        await s.add("gh push", "reminder", "chan1", trigger=trigger)

        fired = await s.fire_triggers("github", {"event": "push"})
        assert fired == 1
        cb.assert_called_once()

    async def test_fire_triggers_no_match(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        trigger = {"source": "github", "event": "push"}
        await s.add("gh push", "reminder", "chan1", trigger=trigger)

        fired = await s.fire_triggers("gitlab", {"event": "push"})
        assert fired == 0

    async def test_fire_triggers_no_callback(self, tmp_path):
        s = _make_scheduler(tmp_path)
        trigger = {"source": "github"}
        await s.add("no cb", "reminder", "chan1", trigger=trigger)
        assert await s.fire_triggers("github", {}) == 0


# ---------------------------------------------------------------------------
# Tests — concurrency safety
# ---------------------------------------------------------------------------

class TestSchedulerConcurrency:
    async def test_concurrent_adds_are_serialized(self, tmp_path):
        """Multiple concurrent add() calls should all succeed without data loss."""
        s = _make_scheduler(tmp_path)
        tasks = [
            s.add(f"task-{i}", "reminder", "chan1", cron="* * * * *")
            for i in range(20)
        ]
        results = await asyncio.gather(*tasks)
        assert len(results) == 20
        assert len(s.list_all()) == 20
        # Verify persisted
        s2 = _make_scheduler(tmp_path)
        assert len(s2.list_all()) == 20

    async def test_concurrent_add_and_delete(self, tmp_path):
        """Add and delete running concurrently should not corrupt state."""
        s = _make_scheduler(tmp_path)
        # Pre-populate
        schedules = []
        for i in range(10):
            sched = await s.add(f"pre-{i}", "reminder", "chan1", cron="* * * * *")
            schedules.append(sched)

        # Concurrently delete half and add new ones
        delete_tasks = [s.delete(schedules[i]["id"]) for i in range(5)]
        add_tasks = [
            s.add(f"new-{i}", "reminder", "chan1", cron="* * * * *")
            for i in range(5)
        ]
        await asyncio.gather(*delete_tasks, *add_tasks)
        # 10 - 5 deleted + 5 added = 10
        assert len(s.list_all()) == 10

    async def test_concurrent_add_and_tick(self, tmp_path):
        """add() and _tick() should not interfere with each other."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        # Add a schedule that will fire on tick
        past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        await s.add("fire me", "reminder", "chan1", run_at=past)

        # Run tick and add concurrently
        add_task = s.add("concurrent", "reminder", "chan1", cron="* * * * *")
        tick_task = s._tick()
        await asyncio.gather(add_task, tick_task)

        # The one-time was removed, the new cron was added
        remaining = s.list_all()
        assert len(remaining) == 1
        assert remaining[0]["description"] == "concurrent"


# ---------------------------------------------------------------------------
# Tests — update()
# ---------------------------------------------------------------------------

class TestSchedulerUpdate:
    """Test schedule update (partial modification)."""

    async def test_update_description(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("original", "reminder", "chan1", cron="*/5 * * * *")
        updated = await s.update(sched["id"], description="renamed")
        assert updated is not None
        assert updated["description"] == "renamed"
        assert s.list_all()[0]["description"] == "renamed"

    async def test_update_message(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("reminder", "reminder", "chan1", cron="0 9 * * *", message="old msg")
        updated = await s.update(sched["id"], message="new msg")
        assert updated["message"] == "new msg"

    async def test_update_channel_id(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("test", "reminder", "chan1", cron="0 * * * *")
        updated = await s.update(sched["id"], channel_id="chan2")
        assert updated["channel_id"] == "chan2"

    async def test_update_cron_expression(self, tmp_path):
        """next_run must follow the NEW cron.

        This used to assert only that next_run CHANGED, which is a coincidence
        of the wall clock: between 11:55 and 12:00 UTC, "*/5 * * * *" and
        "0 12 * * *" both resolve to 12:00:00 and the test failed for five
        minutes a day. Compare against the new expression instead.
        """
        s = _make_scheduler(tmp_path)
        sched = await s.add("cron job", "reminder", "chan1", cron="*/5 * * * *")
        updated = await s.update(sched["id"], cron="0 12 * * *")
        assert updated["cron"] == "0 12 * * *"
        assert updated["next_run"] == _cron_next_run("0 12 * * *")
        assert updated["one_time"] is False

    async def test_update_cron_to_one_time(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("was cron", "reminder", "chan1", cron="*/5 * * * *")
        run_at = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        updated = await s.update(sched["id"], run_at=run_at)
        assert "cron" not in updated
        assert updated["run_at"] == run_at
        assert updated["one_time"] is True

    async def test_update_one_time_to_cron(self, tmp_path):
        s = _make_scheduler(tmp_path)
        run_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        sched = await s.add("was one-time", "reminder", "chan1", run_at=run_at)
        updated = await s.update(sched["id"], cron="0 * * * *")
        assert "run_at" not in updated
        assert updated["cron"] == "0 * * * *"
        assert updated["one_time"] is False

    async def test_update_to_trigger(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("was cron", "reminder", "chan1", cron="0 * * * *")
        trigger = {"source": "github", "event": "push"}
        updated = await s.update(sched["id"], trigger=trigger)
        assert "cron" not in updated
        assert "next_run" not in updated
        assert updated["trigger"] == trigger
        assert updated["one_time"] is False

    async def test_update_nonexistent_returns_none(self, tmp_path):
        s = _make_scheduler(tmp_path)
        result = await s.update("bogus", description="nope")
        assert result is None

    async def test_update_invalid_cron_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("test", "reminder", "chan1", cron="0 * * * *")
        with pytest.raises(ValueError, match="Invalid cron"):
            await s.update(sched["id"], cron="not-valid")

    async def test_update_invalid_run_at_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("test", "reminder", "chan1", cron="0 * * * *")
        with pytest.raises(ValueError, match="Invalid ISO datetime"):
            await s.update(sched["id"], run_at="not-a-date")

    async def test_update_invalid_trigger_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("test", "reminder", "chan1", cron="0 * * * *")
        with pytest.raises(ValueError, match="Unknown trigger keys"):
            await s.update(sched["id"], trigger={"bad_key": "x"})

    async def test_update_check_disallowed_tool_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add(
            "check", "check", "chan1",
            cron="0 * * * *", tool_name="run_command", tool_input={"command": "df -h"},
        )
        with pytest.raises(ValueError, match="not allowed"):
            await s.update(sched["id"], tool_name="apply_patch")

    async def test_update_workflow_invalid_steps_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        steps = [{"tool_name": "run_command", "tool_input": {"command": "echo hi"}}]
        sched = await s.add("wf", "workflow", "chan1", cron="0 0 * * *", steps=steps)
        with pytest.raises(ValueError, match="Step 0"):
            await s.update(sched["id"], steps=[{"bad": "step"}])

    async def test_update_persists(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("persist", "reminder", "chan1", cron="0 * * * *")
        await s.update(sched["id"], description="updated")
        # Reload from disk
        s2 = _make_scheduler(tmp_path)
        assert s2.list_all()[0]["description"] == "updated"

    async def test_update_tool_input(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add(
            "check", "check", "chan1",
            cron="0 * * * *", tool_name="run_command",
            tool_input={"command": "df -h", "host": "server1"},
        )
        updated = await s.update(sched["id"], tool_input={"command": "free -m", "host": "server1"})
        assert updated["tool_input"]["command"] == "free -m"

    async def test_strict_metadata_update_does_not_certify_legacy_nested_payload(self, tmp_path):
        s = _make_scheduler(tmp_path)
        legacy_steps = [{"tool_name": "web_search", "tool_input": {"query": "old"}}]
        sched = await s.add("legacy", "workflow", "chan1", cron="0 * * * *", steps=legacy_steps)
        assert sched["_nested_payload_validated"] is False
        updated = await s.update(sched["id"], description="renamed", nested_payload_validated=True)
        assert updated["_nested_payload_validated"] is False
        assert updated["steps"] == legacy_steps

    async def test_replacing_legacy_nested_payload_certifies_only_its_new_content(self, tmp_path):
        s = _make_scheduler(tmp_path)
        check = await s.add(
            "legacy check", "check", "chan1", cron="0 * * * *",
            tool_name="run_command", tool_input={"command": "old"},
        )
        updated_check = await s.update(
            check["id"], tool_input={"command": "new"}, nested_payload_validated=True,
        )
        assert updated_check["_nested_payload_validated"] is True
        assert updated_check["tool_input"] == {"command": "new"}

        workflow = await s.add(
            "legacy workflow", "workflow", "chan1", cron="0 * * * *",
            steps=[{"tool_name": "web_search", "tool_input": {"query": "old"}}],
        )
        new_steps = [{"tool_name": "web_search", "tool_input": {"query": "new"}}]
        updated_workflow = await s.update(
            workflow["id"], steps=new_steps, nested_payload_validated=True,
        )
        assert updated_workflow["_nested_payload_validated"] is True
        assert updated_workflow["steps"] == new_steps

        # A legacy caller's replacement never gains certification by itself.
        legacy = await s.add(
            "uncertified", "check", "chan1", cron="0 * * * *",
            tool_name="run_command", tool_input={"command": "old"},
        )
        unchanged = await s.update(legacy["id"], tool_input={"command": "again"})
        assert unchanged["_nested_payload_validated"] is False

    async def test_update_no_fields_still_persists(self, tmp_path):
        """Calling update with no changed fields returns the schedule unchanged."""
        s = _make_scheduler(tmp_path)
        sched = await s.add("stable", "reminder", "chan1", cron="0 * * * *")
        updated = await s.update(sched["id"])
        assert updated["description"] == "stable"

    async def test_concurrent_updates_serialized(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("concurrent", "reminder", "chan1", cron="0 * * * *")
        tasks = [
            s.update(sched["id"], description=f"v{i}")
            for i in range(10)
        ]
        results = await asyncio.gather(*tasks)
        assert all(r is not None for r in results)
        # Final state should be one of the updates
        final = s.list_all()[0]["description"]
        assert final.startswith("v")


# ---------------------------------------------------------------------------
# Tests — retry & failure tracking
# ---------------------------------------------------------------------------

class TestSchedulerRetry:
    """Test retry with exponential backoff and failure tracking."""

    async def test_non_retryable_failure_never_schedules_retry(self, tmp_path):
        scheduler = Scheduler(str(tmp_path / "schedules.json"))
        schedule = {
            "id": "uncertain",
            "description": "uncertain MCP effect",
            "action": "workflow",
            "max_retries": 5,
            "retry_count": 0,
            "one_time": True,
            "next_run": "2099-01-01T00:00:00+00:00",
        }

        async def callback(_schedule):
            raise NonRetryableScheduleError("manual resolution required")

        scheduler._callback = callback
        await scheduler._execute_and_record_inner(schedule)
        assert "retry_at" not in schedule
        assert schedule["retry_count"] == 0
        assert "next_run" not in schedule
        assert schedule["last_error"] == "manual resolution required"
        records = await scheduler.history.query(limit=1)
        assert "retry_attempt" not in records[0]

    async def test_add_with_retry_config(self, tmp_path):
        s = _make_scheduler(tmp_path)
        result = await s.add(
            "retryable", "reminder", "chan1",
            cron="*/5 * * * *", max_retries=3, retry_backoff_seconds=30,
        )
        assert result["max_retries"] == 3
        assert result["retry_backoff_seconds"] == 30
        assert result["consecutive_failures"] == 0
        assert result["retry_count"] == 0
        assert result["last_error"] is None

    async def test_add_default_retry_config(self, tmp_path):
        s = _make_scheduler(tmp_path)
        result = await s.add("no retry", "reminder", "chan1", cron="*/5 * * * *")
        assert result["max_retries"] == 0
        assert result["retry_backoff_seconds"] == 60
        assert result["consecutive_failures"] == 0

    async def test_add_negative_max_retries_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="max_retries must be >= 0"):
            await s.add("bad", "reminder", "chan1", cron="* * * * *", max_retries=-1)

    async def test_add_zero_backoff_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="retry_backoff_seconds must be >= 1"):
            await s.add("bad", "reminder", "chan1", cron="* * * * *", retry_backoff_seconds=0)

    async def test_tick_failure_increments_counters(self, tmp_path):
        """Failure should increment consecutive_failures and record error."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("disk full"))

        past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        await s.add("fail me", "reminder", "chan1", run_at=past)

        await s._tick()

        # Use an independent persistence file for the recurring case.
        recurring_path = tmp_path / "recurring"
        recurring_path.mkdir()
        s2 = _make_scheduler(recurring_path)
        s2._callback = AsyncMock(side_effect=RuntimeError("disk full"))
        await s2.add("cron fail", "reminder", "chan1", cron="*/5 * * * *")

        # Force next_run into the past
        async with s2._lock:
            s2._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(minutes=1)
            ).isoformat()

        await s2._tick()
        state = s2.list_all()[0]
        assert state["consecutive_failures"] == 1
        assert state["last_error"] == "disk full"
        assert state["last_error_at"] is not None

    async def test_tick_success_resets_counters(self, tmp_path):
        """Success after failure should reset consecutive_failures."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        await s.add("recover", "reminder", "chan1", cron="*/5 * * * *")

        # Manually set failure state
        async with s._lock:
            s._schedules[0]["consecutive_failures"] = 5
            s._schedules[0]["last_error"] = "old error"
            s._schedules[0]["last_error_at"] = datetime.now(UTC).isoformat()
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(minutes=1)
            ).isoformat()

        await s._tick()
        state = s.list_all()[0]
        assert state["consecutive_failures"] == 0
        assert state["retry_count"] == 0

    async def test_tick_schedules_retry_on_failure(self, tmp_path):
        """With max_retries > 0, failure should schedule a retry."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("timeout"))

        await s.add(
            "retryable", "reminder", "chan1",
            cron="*/5 * * * *", max_retries=3, retry_backoff_seconds=60,
        )

        # Force next_run into the past
        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(minutes=1)
            ).isoformat()

        await s._tick()
        state = s.list_all()[0]
        assert state["retry_count"] == 1
        assert state["consecutive_failures"] == 1
        assert "retry_at" in state

    async def test_retry_fires_on_tick(self, tmp_path):
        """Pending retry should fire when retry_at is in the past."""
        s = _make_scheduler(tmp_path)

        # First call fails, second succeeds
        call_count = 0
        async def flaky_callback(schedule):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("transient")

        s._callback = flaky_callback

        await s.add(
            "flaky", "reminder", "chan1",
            cron="*/5 * * * *", max_retries=3, retry_backoff_seconds=60,
        )

        # Force next_run into the past for first tick
        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(minutes=1)
            ).isoformat()

        await s._tick()
        assert call_count == 1
        state = s.list_all()[0]
        assert state["retry_count"] == 1
        assert "retry_at" in state

        # Force retry_at into the past
        async with s._lock:
            s._schedules[0]["retry_at"] = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()

        await s._tick()
        assert call_count == 2
        state = s.list_all()[0]
        assert state["retry_count"] == 0  # reset on success
        assert state["consecutive_failures"] == 0
        assert "retry_at" not in state

    async def test_retry_exhaustion(self, tmp_path):
        """When retries are exhausted, retry_at should be cleared."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("permanent"))

        await s.add(
            "doomed", "reminder", "chan1",
            cron="*/5 * * * *", max_retries=2, retry_backoff_seconds=10,
        )

        # Fire initial — schedules retry 1
        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(minutes=1)
            ).isoformat()
        await s._tick()
        assert s.list_all()[0]["retry_count"] == 1

        # Fire retry 1 — schedules retry 2
        async with s._lock:
            s._schedules[0]["retry_at"] = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()
        await s._tick()
        assert s.list_all()[0]["retry_count"] == 2

        # Fire retry 2 — exhausted, no more retries
        async with s._lock:
            s._schedules[0]["retry_at"] = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()
        await s._tick()
        state = s.list_all()[0]
        assert "retry_at" not in state  # no more retries
        assert state["consecutive_failures"] == 3

    async def test_every_new_run_has_its_own_retries(self, tmp_path):
        """#885: after one run used all its retries, later runs got none."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("host unreachable"))
        alerts = []

        async def alert(_schedule, failures):
            alerts.append(failures)

        s._failure_callback = alert
        sched = await s.add(
            "nightly", "reminder", "chan1",
            cron="0 3 * * *", max_retries=2, retry_backoff_seconds=60,
        )

        async def due(field):
            async with s._lock:
                s._schedules[0][field] = (
                    datetime.now(UTC) - timedelta(seconds=1)
                ).isoformat()
            await s._tick()
            state = s.list_all()[0]
            return state["retry_count"], "retry_at" in state

        for _night in range(3):
            assert await due("next_run") == (1, True)
            assert await due("retry_at") == (2, True)
            assert await due("retry_at") == (2, False)
        # The failures still add up over the nights, and so do the alerts.
        assert s.list_all()[0]["consecutive_failures"] == 9 and alerts == [3, 6, 9]
        attempts = [run["retry_attempt"] for run in await s.history.query(sched["id"])]
        assert sorted(attempts) == [1, 1, 1, 2, 2, 2, 3, 3, 3]

        # A run started by hand has them too.
        assert (await s.run_now(sched["id"]))["status"] == "failure"
        assert s.list_all()[0]["retry_count"] == 1 and s.list_all()[0]["retry_at"]

    async def test_a_triggered_run_has_its_own_retries(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("host unreachable"))
        await s.add(
            "on push", "reminder", "chan1", trigger={"source": "github", "event": "push"},
            max_retries=1, retry_backoff_seconds=60,
        )
        for _push in range(2):
            assert await s.fire_triggers("github", {"event": "push"}) == 1
            assert s.list_all()[0]["retry_count"] == 1 and s.list_all()[0]["retry_at"]
            async with s._lock:
                s._schedules[0]["retry_at"] = (
                    datetime.now(UTC) - timedelta(seconds=1)
                ).isoformat()
            await s._tick()
            assert "retry_at" not in s.list_all()[0]

    async def test_one_time_not_removed_while_retrying(self, tmp_path):
        """One-time schedule should not be removed if retry is pending."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("fail"))

        past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        await s.add(
            "one-shot retry", "reminder", "chan1",
            run_at=past, max_retries=2, retry_backoff_seconds=10,
        )

        await s._tick()
        # Should NOT be removed — retry is pending
        assert len(s.list_all()) == 1
        assert s.list_all()[0].get("retry_at") is not None

    async def test_exponential_backoff_grows(self, tmp_path):
        """Each retry should have a longer backoff (exponential)."""
        s = _make_scheduler(tmp_path)
        schedule = {
            "id": "test",
            "retry_count": 0,
            "retry_backoff_seconds": 60,
        }
        t1 = datetime.fromisoformat(s._compute_retry_at(schedule))

        schedule["retry_count"] = 1
        t2 = datetime.fromisoformat(s._compute_retry_at(schedule))

        schedule["retry_count"] = 2
        t3 = datetime.fromisoformat(s._compute_retry_at(schedule))

        # Each should be progressively further in the future
        # (relative to now, backoff doubles: 60, 120, 240)
        # We can't check exact times, but t2 > t1 and t3 > t2
        assert t2 > t1
        assert t3 > t2

    async def test_backoff_capped_at_max(self, tmp_path):
        """Backoff should not exceed MAX_BACKOFF_SECONDS."""
        from src.scheduler.scheduler import MAX_BACKOFF_SECONDS
        s = _make_scheduler(tmp_path)
        schedule = {
            "id": "test",
            "retry_count": 20,  # very high, would be 60 * 2^20 without cap
            "retry_backoff_seconds": 60,
        }
        now = datetime.now(UTC)
        retry_at = datetime.fromisoformat(s._compute_retry_at(schedule))
        # Should be at most MAX_BACKOFF_SECONDS from now (+ small tolerance)
        diff = (retry_at - now).total_seconds()
        assert diff <= MAX_BACKOFF_SECONDS + 2  # 2s tolerance for execution time

    async def test_fire_triggers_tracks_failure(self, tmp_path):
        """fire_triggers should also track failures."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("webhook fail"))

        trigger = {"source": "github", "event": "push"}
        await s.add("gh push", "reminder", "chan1", trigger=trigger)

        await s.fire_triggers("github", {"event": "push"})
        state = s.list_all()[0]
        assert state["consecutive_failures"] == 1
        assert state["last_error"] == "webhook fail"

    async def test_fire_triggers_resets_on_success(self, tmp_path):
        """Successful trigger should reset failure state."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        trigger = {"source": "github", "event": "push"}
        await s.add("gh push", "reminder", "chan1", trigger=trigger)

        # Set pre-existing failures
        async with s._lock:
            s._schedules[0]["consecutive_failures"] = 3
            s._schedules[0]["last_error"] = "old"

        await s.fire_triggers("github", {"event": "push"})
        state = s.list_all()[0]
        assert state["consecutive_failures"] == 0


# ---------------------------------------------------------------------------
# Tests — failure alert callback
# ---------------------------------------------------------------------------

class TestSchedulerFailureAlerts:
    """Test failure alert callback firing at threshold."""

    async def test_alert_fires_at_threshold(self, tmp_path):
        """Failure callback fires when consecutive_failures hits threshold."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("down"))
        alert_cb = AsyncMock()
        s._failure_callback = alert_cb

        await s.add("alertable", "reminder", "chan1", cron="*/5 * * * *")

        # Run 3 failures (DEFAULT_FAILURE_ALERT_THRESHOLD = 3)
        for i in range(3):
            async with s._lock:
                s._schedules[0]["next_run"] = (
                    datetime.now(UTC) - timedelta(minutes=1)
                ).isoformat()
                # Clear retry_at to allow next_run to fire
                s._schedules[0].pop("retry_at", None)
            await s._tick()

        # Alert should have been called once (at failure #3)
        alert_cb.assert_called_once()
        call_args = alert_cb.call_args
        assert call_args[0][1] == 3  # consecutive_failures count

    async def test_alert_fires_again_at_multiple(self, tmp_path):
        """Alert fires again at 2x threshold."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("still down"))
        alert_cb = AsyncMock()
        s._failure_callback = alert_cb

        await s.add("multi-alert", "reminder", "chan1", cron="*/5 * * * *")

        for i in range(6):
            async with s._lock:
                s._schedules[0]["next_run"] = (
                    datetime.now(UTC) - timedelta(minutes=1)
                ).isoformat()
                s._schedules[0].pop("retry_at", None)
            await s._tick()

        # Alert at 3 and 6
        assert alert_cb.call_count == 2

    async def test_alert_not_fired_below_threshold(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("flaky"))
        alert_cb = AsyncMock()
        s._failure_callback = alert_cb

        await s.add("below", "reminder", "chan1", cron="*/5 * * * *")

        for i in range(2):
            async with s._lock:
                s._schedules[0]["next_run"] = (
                    datetime.now(UTC) - timedelta(minutes=1)
                ).isoformat()
                s._schedules[0].pop("retry_at", None)
            await s._tick()

        alert_cb.assert_not_called()


# ---------------------------------------------------------------------------
# Tests — reset_failures()
# ---------------------------------------------------------------------------

class TestSchedulerResetFailures:
    async def test_reset_does_not_replay_spent_one_time_slot(self, tmp_path):
        s = _make_scheduler(tmp_path)
        cb = AsyncMock(side_effect=[RuntimeError("failed"), None])
        s._callback = cb
        sched = await s.add(
            "once", "reminder", "chan1", max_retries=2, retry_backoff_seconds=3600,
            run_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        )
        await s._tick()
        assert s.list_all()[0]["retry_at"]
        reset = await s.reset_failures(sched["id"])
        assert reset["retry_count"] == reset["consecutive_failures"] == 0
        assert "retry_at" not in reset

        reloaded = _make_scheduler(tmp_path)
        reloaded._callback = cb
        await reloaded._tick()
        cb.assert_awaited_once()
        assert "next_run" not in reloaded.list_all()[0]
        assert (await reloaded.run_now(sched["id"]))["status"] == "success"
        assert cb.await_count == 2

    async def test_reset_preserves_future_slot_after_early_manual_failure(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("failed"))
        sched = await s.add(
            "later", "reminder", "chan1", max_retries=2,
            run_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        )
        await s.run_now(sched["id"])
        assert s.list_all()[0]["retry_at"]
        reset = await s.reset_failures(sched["id"])
        assert "retry_at" not in reset
        assert reset["next_run"] == sched["next_run"]

    async def test_reset_failures(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("failing", "reminder", "chan1", cron="*/5 * * * *")

        # Simulate failure state
        async with s._lock:
            s._schedules[0]["consecutive_failures"] = 5
            s._schedules[0]["retry_count"] = 2
            s._schedules[0]["last_error"] = "some error"
            s._schedules[0]["last_error_at"] = datetime.now(UTC).isoformat()
            s._schedules[0]["retry_at"] = datetime.now(UTC).isoformat()

        result = await s.reset_failures(sched["id"])
        assert result is not None
        assert result["consecutive_failures"] == 0
        assert result["retry_count"] == 0
        assert result["last_error"] is None
        assert result["last_error_at"] is None
        assert "retry_at" not in result

    async def test_reset_failures_nonexistent(self, tmp_path):
        s = _make_scheduler(tmp_path)
        result = await s.reset_failures("bogus")
        assert result is None

    async def test_reset_failures_persists(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("persist reset", "reminder", "chan1", cron="*/5 * * * *")

        async with s._lock:
            s._schedules[0]["consecutive_failures"] = 3
            s._schedules[0]["last_error"] = "err"

        await s.reset_failures(sched["id"])

        # Reload from disk
        s2 = _make_scheduler(tmp_path)
        assert s2.list_all()[0]["consecutive_failures"] == 0
        assert s2.list_all()[0]["last_error"] is None

    async def test_update_retry_config(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("update retry", "reminder", "chan1", cron="*/5 * * * *")
        updated = await s.update(sched["id"], max_retries=5, retry_backoff_seconds=120)
        assert updated["max_retries"] == 5
        assert updated["retry_backoff_seconds"] == 120

    async def test_update_invalid_retry_config(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("bad retry", "reminder", "chan1", cron="*/5 * * * *")
        with pytest.raises(ValueError, match="max_retries must be >= 0"):
            await s.update(sched["id"], max_retries=-1)
        with pytest.raises(ValueError, match="retry_backoff_seconds must be >= 1"):
            await s.update(sched["id"], retry_backoff_seconds=0)


class TestSchedulerWebhookAction:
    async def test_add_webhook_schedule(self, tmp_path):
        s = _make_scheduler(tmp_path)
        result = await s.add(
            "ping endpoint",
            "webhook",
            "chan1",
            cron="*/5 * * * *",
            webhook_config={
                "url": "https://example.com/hook",
                "method": "post",
                "headers": {"Authorization": "Bearer test"},
                "body": '{"ok":true}',
                "timeout": 10,
                "expected_status_codes": [200, 202],
            },
        )
        assert result["action"] == "webhook"
        assert result["webhook_config"] == {
            "url": "https://example.com/hook",
            "method": "POST",
            "headers": {"Authorization": "Bearer test"},
            "body": '{"ok":true}',
            "timeout": 10,
            "expected_status_codes": [200, 202],
        }

    async def test_add_webhook_requires_config(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="webhook_config"):
            await s.add("bad webhook", "webhook", "chan1", cron="*/5 * * * *")

    async def test_add_webhook_rejects_invalid_method(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="Invalid webhook method"):
            await s.add(
                "bad webhook",
                "webhook",
                "chan1",
                cron="*/5 * * * *",
                webhook_config={"url": "https://example.com/hook", "method": "TRACE"},
            )

    async def test_add_webhook_rejects_invalid_expected_status_codes(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="expected_status_codes"):
            await s.add(
                "bad webhook",
                "webhook",
                "chan1",
                cron="*/5 * * * *",
                webhook_config={
                    "url": "https://example.com/hook",
                    "expected_status_codes": [99],
                },
            )

    async def test_execute_and_record_webhook_success(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._execute_webhook = AsyncMock(return_value={"status_code": 204})
        schedule = await s.add(
            "webhook success",
            "webhook",
            "chan1",
            cron="*/5 * * * *",
            webhook_config={"url": "https://example.com/hook"},
        )

        await s._execute_and_record(schedule)

        s._execute_webhook.assert_awaited_once()
        entries = await s.history.query(schedule["id"])
        assert len(entries) == 1
        assert entries[0]["action"] == "webhook"
        assert entries[0]["status"] == "success"

    async def test_execute_and_record_webhook_failure_tracks_error(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._execute_webhook = AsyncMock(side_effect=RuntimeError("bad status"))
        schedule = await s.add(
            "webhook failure",
            "webhook",
            "chan1",
            cron="*/5 * * * *",
            webhook_config={
                "url": "https://example.com/hook",
                "expected_status_codes": [200],
            },
            max_retries=1,
        )

        await s._execute_and_record(schedule)

        state = s.list_all()[0]
        assert state["consecutive_failures"] == 1
        assert state["last_error"] == "bad status"
        entries = await s.history.query(schedule["id"])
        assert len(entries) == 1
        assert entries[0]["action"] == "webhook"
        assert entries[0]["status"] == "failure"
        assert entries[0]["error"] == "bad status"

    async def test_update_webhook_config(self, tmp_path):
        s = _make_scheduler(tmp_path)
        schedule = await s.add(
            "webhook update",
            "webhook",
            "chan1",
            cron="*/5 * * * *",
            webhook_config={"url": "https://example.com/old"},
        )

        updated = await s.update(
            schedule["id"],
            webhook_config={
                "url": "https://example.com/new",
                "method": "patch",
                "timeout": 5,
                "expected_status_codes": [202],
            },
        )

        assert updated is not None
        assert updated["webhook_config"] == {
            "url": "https://example.com/new",
            "method": "PATCH",
            "headers": {},
            "body": None,
            "timeout": 5,
            "expected_status_codes": [202],
        }


class TestSchedulerAdaptiveTickDelay:
    """Regression for the class of bug Odin hit: scheduler slept 60s flat,
    so a one-off run_at due in 2s missed by up to 58s."""

    def test_compute_tick_delay_empty_schedules(self, tmp_path):
        s = _make_scheduler(tmp_path)
        assert s._compute_tick_delay() == 60.0

    async def test_compute_tick_delay_picks_soonest(self, tmp_path):
        s = _make_scheduler(tmp_path)
        soon = (datetime.now(UTC) + timedelta(seconds=10)).isoformat()
        later = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
        await s.add("soon", "reminder", "c", run_at=soon, message="x")
        await s.add("later", "reminder", "c", run_at=later, message="x")
        delay = s._compute_tick_delay()
        assert 1.0 <= delay <= 11.0, f"expected ~10s, got {delay}"

    async def test_add_wakes_loop(self, tmp_path):
        s = _make_scheduler(tmp_path)
        assert not s._wake.is_set()
        soon = (datetime.now(UTC) + timedelta(seconds=5)).isoformat()
        await s.add("wake-me", "reminder", "c", run_at=soon, message="x")
        assert s._wake.is_set(), "adding a schedule must set _wake for the loop"

    def test_compute_tick_delay_caps_at_60(self, tmp_path):
        s = _make_scheduler(tmp_path)
        far_future = (datetime.now(UTC) + timedelta(days=7)).isoformat()
        s._schedules.append({"next_run": far_future, "id": "x", "action": "reminder"})
        assert s._compute_tick_delay() == 60.0

    def test_compute_tick_delay_floors_at_1(self, tmp_path):
        s = _make_scheduler(tmp_path)
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        s._schedules.append({"next_run": past, "id": "x", "action": "reminder"})
        assert s._compute_tick_delay() == 1.0


# ---------------------------------------------------------------------------
# Tests — pause / resume
# ---------------------------------------------------------------------------

class TestSchedulerPause:
    """Test that paused schedules are skipped by _tick and fire_triggers."""

    async def test_unpause_recomputes_next_run_to_a_future_slot(self, tmp_path):
        """M3: resume fires at the next defined interval, not immediately."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()
        sched = await s.add("cadence", "reminder", "chan1", cron="*/5 * * * *")

        await s.update(sched["id"], paused=True)
        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(days=3)
            ).isoformat()

        resumed = await s.update(sched["id"], paused=False)
        assert datetime.fromisoformat(resumed["next_run"]).astimezone(UTC) > datetime.now(UTC)

    async def test_unpause_does_not_catch_up_missed_cron_slots(self, tmp_path):
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb
        sched = await s.add("no catch up", "reminder", "chan1", cron="*/5 * * * *")
        await s.update(sched["id"], paused=True)
        async with s._lock:
            # Many slots were missed while paused.
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(hours=6)
            ).isoformat()

        await s.update(sched["id"], paused=False)
        await s._tick()

        cb.assert_not_called()
        assert len(s.list_all()) == 1

    async def test_unpause_preserves_explicitly_supplied_timing(self, tmp_path):
        """Resume recomputation must not override timing in the same request."""
        s = _make_scheduler(tmp_path)
        sched = await s.add("explicit", "reminder", "chan1", cron="*/5 * * * *")
        await s.update(sched["id"], paused=True)

        updated = await s.update(sched["id"], paused=False, cron="0 9 * * *")
        assert updated["cron"] == "0 9 * * *"
        assert updated["next_run"] == _cron_next_run("0 9 * * *")

    async def test_unpause_preserves_one_time_instant(self, tmp_path):
        """A paused one-time schedule keeps the single instant it names."""
        s = _make_scheduler(tmp_path)
        instant = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
        sched = await s.add("one shot", "reminder", "chan1", run_at=instant)
        await s.update(sched["id"], paused=True)

        resumed = await s.update(sched["id"], paused=False)
        assert resumed["next_run"] == sched["next_run"]

    async def test_expired_one_time_paused_schedule_is_inert_until_rearmed(self, tmp_path):
        """An elapsed one-time instant is retained visibly and never caught up."""
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb
        elapsed = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        sched = await s.add("expired one shot", "reminder", "chan1", run_at=elapsed)
        await s.update(sched["id"], paused=True)
        async with s._lock:
            s._schedules[0]["retry_at"] = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()
            s._schedules[0]["retry_count"] = 1

        resumed = await s.update(sched["id"], paused=False)
        assert resumed["paused"] is True
        assert "was not run because run_at" in resumed["inert_reason"]
        assert "passed while it was paused" in resumed["inert_reason"]
        assert "retry_at" in resumed  # a pause does not silently discard retry state

        await s._tick()
        await s._tick()
        cb.assert_not_awaited()
        assert s.list_all()[0]["id"] == sched["id"]

        rearmed = await s.update(
            sched["id"], run_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        )
        assert rearmed["paused"] is False
        assert "inert_reason" not in rearmed
        assert "retry_at" not in rearmed
        await s._tick()
        cb.assert_not_awaited()

    async def test_expired_paused_slot_after_prior_run_stays_inert(self, tmp_path, monkeypatch):
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb
        sched = await s.add("converted", "reminder", "chan1", cron="0 9 * * *")
        await s.run_now(sched["id"])
        last_run = s.list_all()[0]["last_run"]
        now = datetime.now(UTC)
        slot = (now + timedelta(hours=1)).isoformat()
        await s.update(sched["id"], run_at=slot, paused=True)

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return (now + timedelta(hours=2)).astimezone(tz)

        monkeypatch.setattr("src.scheduler.scheduler.datetime", Later)
        resumed = await s.update(sched["id"], paused=False)
        await s._tick()
        cb.assert_awaited_once()
        assert resumed["last_run"] == last_run
        assert resumed["paused"] is True
        assert "passed while it was paused" in resumed["inert_reason"]
        assert _make_scheduler(tmp_path).list_all()[0]["inert_reason"] == resumed["inert_reason"]
        rearmed = await s.update(sched["id"], run_at=(now + timedelta(hours=3)).isoformat())
        assert not rearmed["paused"] and "inert_reason" not in rearmed

    async def test_resuming_failed_one_time_slot_respects_future_retry(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("failed"))
        sched = await s.add(
            "retry", "reminder", "chan1", max_retries=1, retry_backoff_seconds=3600,
            run_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        )
        await s._tick()
        paused = await s.update(sched["id"], paused=True)
        resumed = await s.update(sched["id"], paused=False)
        assert resumed["retry_at"] == paused["retry_at"]
        assert not resumed["paused"] and "inert_reason" not in resumed
        await s._tick()
        s._callback.assert_awaited_once()

    async def test_expired_one_time_retry_does_not_tick_during_manual_run(self, tmp_path):
        s = _make_scheduler(tmp_path)
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def slow_callback(_schedule):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()

        s._callback = slow_callback
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        sched = await s.add("overlap retry", "reminder", "chan1", run_at=future)
        async with s._lock:
            s._schedules[0]["retry_at"] = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()

        manual = asyncio.create_task(s.run_now(sched["id"]))
        await asyncio.wait_for(started.wait(), timeout=2)
        assert s._compute_tick_delay() == 60.0
        publish = AsyncMock(wraps=s._publish)
        s._publish = publish
        await s._tick()
        assert calls == 1
        assert publish.await_count == 0

        release.set()
        await asyncio.wait_for(manual, timeout=2)

    async def test_failed_early_run_retry_expired_while_paused_has_truthful_reason(self, tmp_path):
        s = _make_scheduler(tmp_path)
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        sched = await s.add("failed early one shot", "reminder", "chan1", run_at=future)
        await s.update(sched["id"], paused=True)
        async with s._lock:
            s._schedules[0].update(
                last_run=(datetime.now(UTC) - timedelta(minutes=2)).isoformat(),
                last_error="manual run failed",
                retry_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
                retry_count=1,
            )

        resumed = await s.update(sched["id"], paused=False)
        assert resumed["paused"] is True
        assert resumed["inert_reason"].startswith("One-time schedule ran and failed")
        assert "passed while paused" in resumed["inert_reason"]
        assert "was not run" not in resumed["inert_reason"]

    async def test_unpause_cancels_pending_retry_without_catching_up(self, tmp_path):
        """A paused retry is discarded; a recurring schedule resumes by cadence."""
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb
        sched = await s.add("paused retry", "reminder", "chan1", cron="*/5 * * * *")
        await s.update(sched["id"], paused=True)

        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(minutes=10)
            ).isoformat()
            s._schedules[0]["retry_at"] = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()
            s._schedules[0]["retry_count"] = 1

        resumed = await s.update(sched["id"], paused=False)

        assert "retry_at" not in resumed
        assert datetime.fromisoformat(resumed["next_run"]).astimezone(UTC) > datetime.now(UTC)
        await s._tick()
        cb.assert_not_awaited()

    async def test_unpause_respects_cron_timezone(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add(
            "tz", "reminder", "chan1", cron="0 9 * * *", cron_timezone="America/New_York",
        )
        await s.update(sched["id"], paused=True)
        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(days=1)
            ).isoformat()

        resumed = await s.update(sched["id"], paused=False)
        assert resumed["next_run"] == _cron_next_run("0 9 * * *", "America/New_York")
        # 09:00 New York is 13:00 or 14:00 UTC, never midnight UTC.
        resumed_utc = datetime.fromisoformat(resumed["next_run"]).astimezone(UTC)
        assert resumed_utc.hour in (13, 14)

    async def test_unpause_does_nothing_without_a_cron(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add(
            "trigger", "reminder", "chan1", trigger={"source": "github"},
        )
        await s.update(sched["id"], paused=True)
        resumed = await s.update(sched["id"], paused=False)
        assert "next_run" not in resumed

    async def test_update_pause(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("pausable", "reminder", "chan1", cron="*/5 * * * *")
        updated = await s.update(sched["id"], paused=True)
        assert updated["paused"] is True

    async def test_update_unpause(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("pausable", "reminder", "chan1", cron="*/5 * * * *")
        await s.update(sched["id"], paused=True)
        updated = await s.update(sched["id"], paused=False)
        assert updated["paused"] is False

    async def test_pause_persists(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("persist pause", "reminder", "chan1", cron="*/5 * * * *")
        await s.update(sched["id"], paused=True)
        s2 = _make_scheduler(tmp_path)
        assert s2.list_all()[0].get("paused") is True

    async def test_tick_skips_paused_cron(self, tmp_path):
        """Paused cron schedule must not fire even when next_run is past."""
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        sched = await s.add("paused cron", "reminder", "chan1", cron="*/5 * * * *")
        await s.update(sched["id"], paused=True)

        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(minutes=5)
            ).isoformat()

        await s._tick()
        cb.assert_not_called()

    async def test_tick_skips_paused_one_time(self, tmp_path):
        """Paused one-time schedule must not fire."""
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        sched = await s.add("paused one-time", "reminder", "chan1", run_at=past)
        await s.update(sched["id"], paused=True)

        await s._tick()
        cb.assert_not_called()
        assert len(s.list_all()) == 1  # not removed

    async def test_tick_skips_paused_retry(self, tmp_path):
        """Paused schedule with pending retry must not fire."""
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        sched = await s.add(
            "paused retry", "reminder", "chan1",
            cron="*/5 * * * *", max_retries=3,
        )
        await s.update(sched["id"], paused=True)

        async with s._lock:
            s._schedules[0]["retry_at"] = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()
            s._schedules[0]["retry_count"] = 1

        await s._tick()
        cb.assert_not_called()

    async def test_trigger_skips_paused(self, tmp_path):
        """Paused trigger-based schedule must not fire on matching webhook."""
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        trigger = {"source": "github", "event": "push"}
        sched = await s.add("paused trigger", "reminder", "chan1", trigger=trigger)
        await s.update(sched["id"], paused=True)

        fired = await s.fire_triggers("github", {"event": "push"})
        assert fired == 0
        cb.assert_not_called()

    async def test_unpause_allows_firing(self, tmp_path):
        """Unpausing recomputes next_run, and firing still works afterwards.

        Operator ruling (2026-09-22): an unpaused schedule fires only at its
        next defined interval. A stale next_run left over from before the pause
        is a slot that was deliberately skipped, so resume must not fire once
        immediately to catch up — it resumes on its cadence instead. Normal
        firing is unchanged once the schedule genuinely becomes due.
        """
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        sched = await s.add("toggle", "reminder", "chan1", cron="*/5 * * * *")
        await s.update(sched["id"], paused=True)

        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(minutes=1)
            ).isoformat()

        await s._tick()
        cb.assert_not_called()

        resumed = await s.update(sched["id"], paused=False)
        # Resume recomputed the slot forward instead of preserving the stale one.
        assert datetime.fromisoformat(resumed["next_run"]).astimezone(UTC) > datetime.now(UTC)

        # No catch-up fire for the missed slot.
        await s._tick()
        cb.assert_not_called()

        # The schedule still fires normally once its (recomputed) slot passes.
        async with s._lock:
            s._schedules[0]["next_run"] = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()
        await s._tick()
        cb.assert_called_once()


# ---------------------------------------------------------------------------
# Tests — run_now()
# ---------------------------------------------------------------------------

class TestTickSurvivesMalformedPersistedTime:
    """M1: one unreadable timestamp must not stall every schedule."""

    async def test_malformed_next_run_is_quarantined_and_tick_continues(self, tmp_path):
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        broken = await s.add("broken", "reminder", "chan1", cron="*/5 * * * *")
        healthy = await s.add("healthy", "reminder", "chan1", cron="*/5 * * * *")
        async with s._lock:
            for entry in s._schedules:
                if entry["id"] == broken["id"]:
                    entry["next_run"] = "not-a-timestamp"
                else:
                    entry["next_run"] = (
                        datetime.now(UTC) - timedelta(seconds=1)
                    ).isoformat()

        await s._tick()

        # The healthy schedule behind the broken one still fired.
        cb.assert_called_once()
        assert cb.await_args.args[0]["id"] == healthy["id"]
        by_id = {item["id"]: item for item in s.list_all()}
        # The broken record is inert and visible, not silently skipped.
        assert by_id[broken["id"]]["paused"] is True
        assert "not-a-timestamp" in by_id[broken["id"]]["inert_reason"]
        # The quarantine is durable, so a restart does not re-parse it.
        reloaded = _make_scheduler(tmp_path)
        persisted = {item["id"]: item for item in reloaded.list_all()}
        assert "inert_reason" in persisted[broken["id"]]

    async def test_malformed_retry_at_is_quarantined_and_tick_continues(self, tmp_path):
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        broken = await s.add("broken retry", "reminder", "chan1", cron="*/5 * * * *")
        healthy = await s.add("healthy retry", "reminder", "chan1", cron="*/5 * * * *")
        async with s._lock:
            for entry in s._schedules:
                if entry["id"] == broken["id"]:
                    entry["retry_at"] = "never"
                    entry["next_run"] = (
                        datetime.now(UTC) - timedelta(hours=1)
                    ).isoformat()
                else:
                    entry["next_run"] = (
                        datetime.now(UTC) - timedelta(seconds=1)
                    ).isoformat()

        await s._tick()

        cb.assert_called_once()
        assert cb.await_args.args[0]["id"] == healthy["id"]
        by_id = {item["id"]: item for item in s.list_all()}
        assert by_id[broken["id"]]["paused"] is True
        assert "retry_at" in by_id[broken["id"]]["inert_reason"]

    async def test_quarantined_schedule_recovers_when_new_timing_is_supplied(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()
        sched = await s.add("recover", "reminder", "chan1", cron="*/5 * * * *")
        async with s._lock:
            s._schedules[0]["next_run"] = "garbage"

        await s._tick()
        assert s.list_all()[0]["paused"] is True

        # Explicitly supplying timing is the documented recovery path: it
        # clears the inert marker and admits the schedule again.
        recovered = await s.update(sched["id"], cron="0 3 * * *", paused=False)
        assert recovered["paused"] is False
        assert "inert_reason" not in recovered
        assert recovered["next_run"] == _cron_next_run("0 3 * * *")

    async def test_quarantined_retry_at_recovers_with_new_timing(self, tmp_path):
        """Replacing timing clears the unreadable retry that caused quarantine."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()
        sched = await s.add("recover retry", "reminder", "chan1", cron="*/5 * * * *")
        async with s._lock:
            s._schedules[0]["retry_at"] = "never"

        await s._tick()
        quarantined = s.list_all()[0]
        assert quarantined["paused"] is True
        assert "retry_at" in quarantined["inert_reason"]

        recovered = await s.update(sched["id"], cron="0 3 * * *", paused=False)

        assert recovered["paused"] is False
        assert "inert_reason" not in recovered
        assert "retry_at" not in recovered
        assert recovered["next_run"] == _cron_next_run("0 3 * * *")
        await s._tick()
        s._callback.assert_not_awaited()

    async def test_unusable_cron_is_quarantined_before_firing(self, tmp_path):
        """A damaged cron must surface once, not fire-then-raise every tick."""
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb
        broken = await s.add("bad cron", "reminder", "chan1", cron="*/5 * * * *")
        healthy = await s.add("ok cron", "reminder", "chan1", cron="*/5 * * * *")
        async with s._lock:
            for entry in s._schedules:
                entry["next_run"] = (
                    datetime.now(UTC) - timedelta(seconds=1)
                ).isoformat()
                if entry["id"] == broken["id"]:
                    entry["cron"] = "not a cron"

        await s._tick()

        # The broken schedule never reached the executor.
        cb.assert_called_once()
        assert cb.await_args.args[0]["id"] == healthy["id"]
        by_id = {item["id"]: item for item in s.list_all()}
        assert by_id[broken["id"]]["paused"] is True
        assert "not a cron" in by_id[broken["id"]]["inert_reason"]

        # A second tick does not re-fire or re-raise for the same record.
        await s._tick()
        assert cb.await_count == 1

    async def test_is_usable_cron_guards_malformed_expressions(self, tmp_path):
        s = _make_scheduler(tmp_path)
        assert s._is_usable_cron("*/5 * * * *") is True
        assert s._is_usable_cron("0 9 * * 1-5") is True
        for bad in ("", None, "not a cron", 12345, [], {"a": 1}):
            assert s._is_usable_cron(bad) is False

    async def test_parse_persisted_time_accepts_both_naive_and_offset(self, tmp_path):
        s = _make_scheduler(tmp_path)
        naive = s._parse_persisted_time("2030-01-01T00:00:00")
        offset = s._parse_persisted_time("2030-01-01T00:00:00+00:00")
        assert naive is not None and naive.tzinfo is None
        assert offset is not None and offset.tzinfo is None
        assert naive == offset
        for bad in ("", "not-a-date", None, 12345, {}, []):
            assert s._parse_persisted_time(bad) is None

    async def test_rollback_reservation_restores_fields_and_handles_missing_key(self, tmp_path):
        s = _make_scheduler(tmp_path)
        schedule = {"id": "rollback", "last_run": "old", "next_run": "later"}
        key = s._capture_reservation_before_mutation(schedule, None)
        schedule["last_run"] = "new"
        schedule.pop("next_run")
        schedule["extra"] = "candidate-only"

        s._rollback_reservation_in_place(schedule, key)

        assert schedule == {
            "id": "rollback", "last_run": "old", "next_run": "later",
            "extra": "candidate-only",
        }
        # A stale or already-consumed reservation is a harmless no-op.
        s._rollback_reservation_in_place(schedule, key)
        s._rollback_reservation_in_place(schedule, "unknown")
        assert schedule["last_run"] == "old"

    async def test_rollback_reservation_removes_fields_absent_before_reservation(self, tmp_path):
        s = _make_scheduler(tmp_path)
        schedule = {"id": "rollback-empty"}
        key = s._capture_reservation_before_mutation(schedule, None)
        schedule.update(last_run="new", next_run="later")

        s._rollback_reservation_in_place(schedule, key)

        assert schedule == {"id": "rollback-empty"}

    async def test_cron_validator_contains_unexpected_errors(self, tmp_path, monkeypatch):
        s = _make_scheduler(tmp_path)

        def broken_validator(_expr):
            raise ValueError("validator rejected damaged input")

        monkeypatch.setattr("src.scheduler.scheduler.croniter.is_valid", broken_validator)
        assert s._is_usable_cron("damaged") is False


class TestSchedulerRunNow:
    """Test manual schedule execution via run_now()."""

    async def test_run_now_fires_callback(self, tmp_path):
        s = _make_scheduler(tmp_path)
        cb = AsyncMock()
        s._callback = cb

        sched = await s.add("manual run", "reminder", "chan1", cron="0 * * * *")
        result = await s.run_now(sched["id"])

        assert result["status"] == "success"
        assert result["schedule_id"] == sched["id"]
        assert "error" not in result
        cb.assert_called_once()

    async def test_run_now_updates_last_run(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        sched = await s.add("track time", "reminder", "chan1", cron="0 * * * *")
        assert sched["last_run"] is None

        await s.run_now(sched["id"])
        assert s.list_all()[0]["last_run"] is not None

    async def test_run_now_warns_when_paused(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        sched = await s.add("paused manual", "reminder", "chan1", cron="0 * * * *")
        await s.update(sched["id"], paused=True)

        result = await s.run_now(sched["id"])
        assert result["status"] == "success"
        assert "paused" in result.get("warning", "")

    async def test_run_now_no_warning_when_active(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        sched = await s.add("active", "reminder", "chan1", cron="0 * * * *")
        result = await s.run_now(sched["id"])
        assert "warning" not in result

    async def test_run_now_not_found_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        with pytest.raises(ValueError, match="not found"):
            await s.run_now("nonexistent")

    async def test_run_now_no_callback_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        sched = await s.add("no cb", "reminder", "chan1", cron="0 * * * *")

        with pytest.raises(ValueError, match="callback not configured"):
            await s.run_now(sched["id"])

    async def test_run_now_records_history(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()

        sched = await s.add("with history", "reminder", "chan1", cron="0 * * * *")
        await s.run_now(sched["id"])

        entries = await s.history.query(sched["id"])
        assert len(entries) == 1
        assert entries[0]["status"] == "success"
        assert s.list_all()[0]["last_run"] is not None

    async def test_skipped_overlapping_run_now_leaves_no_run_trace(self, tmp_path):
        """M2: a manual run that never started must not appear as a run.

        run_now used to publish last_run before admission, so an overlapping
        call that was refused by the in-flight guard still advanced persisted
        state. The refusal must now be indistinguishable from a run that was
        never requested.
        """
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()
        sched = await s.add("busy", "reminder", "chan1", run_at="2099-01-01T00:00:00+00:00")

        s._in_flight.add(sched["id"])
        result = await s.run_now(sched["id"])

        assert result == {
            "status": "skipped",
            "schedule_id": sched["id"],
            "error": "schedule is already executing",
        }
        assert s.list_all()[0]["last_run"] is None
        # Nothing was reserved, so no reservation metadata was left behind
        # either, and no history row was written for the refusal.
        assert s._gate_reservations == {}
        assert await s.history.query(sched["id"]) == []

    async def test_overlapping_race_does_not_publish_a_phantom_last_run(self, tmp_path):
        """M2 (race remnant): the in-flight guard firing inside
        _execute_and_record must roll the already-published stamp back.

        The pre-check in run_now cannot close the window between admission and
        the guard, so the guard path itself must restore the reservation.
        """
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()
        sched = await s.add("race", "reminder", "chan1", run_at="2099-01-01T00:00:00+00:00")

        original = s._execute_and_record
        injected = False

        async def racing(schedule, reservation=None, admitted_epoch=None):
            nonlocal injected
            if not injected:
                injected = True
                # A tick claims the schedule after run_now published its stamp.
                s._in_flight.add(sched["id"])
            return await original(schedule, reservation, admitted_epoch)

        s._execute_and_record = racing
        result = await s.run_now(sched["id"])

        assert result["status"] == "skipped"
        assert s.list_all()[0]["last_run"] is None
        assert s._gate_reservations == {}
        assert await s.history.query(sched["id"]) == []



    async def test_tick_does_not_complete_one_time_already_in_flight(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        sched = await s.add("busy tick", "reminder", "chan1", run_at=past)
        s._in_flight.add(sched["id"])

        await s._tick()

        assert [item["id"] for item in s.list_all()] == [sched["id"]]
        s._callback.assert_not_awaited()

    async def test_run_now_does_not_complete_one_time_already_in_flight(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        sched = await s.add("busy", "reminder", "chan1", run_at=future)
        s._in_flight.add(sched["id"])

        result = await s.run_now(sched["id"])

        assert result == {
            "status": "skipped",
            "schedule_id": sched["id"],
            "error": "schedule is already executing",
        }
        assert [item["id"] for item in s.list_all()] == [sched["id"]]
        s._callback.assert_not_awaited()

    async def test_run_now_reports_failure(self, tmp_path):
        """run_now returns failure status when callback raises."""
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("broke"))

        sched = await s.add("failing manual", "reminder", "chan1", cron="0 * * * *")
        result = await s.run_now(sched["id"])

        assert result["status"] == "failure"
        assert "broke" in result["error"]

        entries = await s.history.query(sched["id"])
        assert len(entries) == 1
        assert entries[0]["status"] == "failure"


class TestOneTimeDeliveryCorrectness:
    async def test_failed_one_time_without_retries_survives_and_is_persisted(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=RuntimeError("discord unavailable"))
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        sched = await s.add("keep me", "reminder", "chan1", run_at=past)

        await s._tick()

        remaining = s.list_all()
        assert [item["id"] for item in remaining] == [sched["id"]]
        assert remaining[0]["consecutive_failures"] == 1
        assert remaining[0]["last_error"] == "discord unavailable"
        assert "next_run" not in remaining[0]
        reloaded = _make_scheduler(tmp_path)
        assert [item["id"] for item in reloaded.list_all()] == [sched["id"]]
        assert reloaded.list_all()[0]["last_error"] == "discord unavailable"
        assert "next_run" not in reloaded.list_all()[0]
        history = await s.history.query(sched["id"])
        assert history[-1]["status"] == "failure"

    async def test_failed_one_time_is_removed_after_later_success(self, tmp_path):
        s = _make_scheduler(tmp_path)
        callback = AsyncMock(side_effect=[RuntimeError("offline"), None])
        s._callback = callback
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        sched = await s.add("eventually", "reminder", "chan1", run_at=past)

        await s._tick()
        assert s.list_all()[0]["last_error"] == "offline"
        assert "next_run" not in s.list_all()[0]
        await s._tick()
        assert callback.await_count == 1

        result = await s.run_now(sched["id"])
        assert result["status"] == "success"
        assert s.list_all() == []
        history = await s.history.query(sched["id"])
        assert [entry["status"] for entry in reversed(history)] == ["failure", "success"]


async def _timeout_without_text(_config: dict) -> dict:
    # The same exception an aiohttp total timeout raises: TimeoutError, str() == "".
    async with asyncio.timeout(0):
        await asyncio.sleep(1)
    raise AssertionError("unreachable")


class TestFailureWithoutText:
    """#777: a failure whose exception carries no text must still read as a failure."""

    def test_failure_text_names_the_exception_when_it_has_no_text(self):
        assert _failure_text(TimeoutError()) == "TimeoutError"
        assert _failure_text(RuntimeError("   ")) == "RuntimeError"
        assert _failure_text(RuntimeError("discord unavailable")) == "discord unavailable"

    async def test_real_aiohttp_total_timeout_has_no_text(self, tmp_path):
        from aiohttp import web

        release = asyncio.Event()

        async def never_answers(_request):
            await release.wait()
            return web.Response(text="late")

        app = web.Application()
        app.router.add_post("/hook", never_answers)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        s = _make_scheduler(tmp_path)
        try:
            with pytest.raises(TimeoutError) as caught:
                await s._execute_webhook(
                    {"url": f"http://127.0.0.1:{port}/hook", "method": "POST", "timeout": 0.2}
                )
        finally:
            release.set()
            await s.stop()
            await runner.cleanup()
        assert str(caught.value) == ""
        assert _failure_text(caught.value) == "TimeoutError"

    @pytest.mark.parametrize("max_retries", [0, 2])
    async def test_one_time_webhook_timeout_is_kept_with_its_retry(self, tmp_path, max_retries):
        s = _make_scheduler(tmp_path)
        s._execute_webhook = _timeout_without_text
        later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        sched = await s.add(
            "one-time hook", "webhook", "chan1", run_at=later,
            webhook_config={"url": "https://example.com/hook"}, max_retries=max_retries,
        )

        result = await s.run_now(sched["id"])

        assert result["status"] == "failure"
        assert result["error"] == "TimeoutError"
        remaining = s.list_all()
        assert [item["id"] for item in remaining] == [sched["id"]]
        row = remaining[0]
        assert row["last_error"] == "TimeoutError"
        assert row["consecutive_failures"] == 1
        if max_retries:
            assert row["retry_at"]
            assert row["retry_count"] == 1
        else:
            assert "retry_at" not in row
            assert "next_run" not in row
        reloaded = _make_scheduler(tmp_path)
        assert [item["id"] for item in reloaded.list_all()] == [sched["id"]]
        history = await s.history.query(sched["id"])
        assert history[-1]["status"] == "failure"
        assert history[-1]["error"] == "TimeoutError"

    async def test_successful_retry_after_a_blank_failure_removes_the_row(self, tmp_path):
        s = _make_scheduler(tmp_path)
        calls = []

        async def flaky(config):
            calls.append(config["url"])
            if len(calls) == 1:
                return await _timeout_without_text(config)
            return {"status_code": 204}

        s._execute_webhook = flaky
        later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        sched = await s.add(
            "one-time hook", "webhook", "chan1", run_at=later,
            webhook_config={"url": "https://example.com/hook"}, max_retries=2,
        )

        first = await s.run_now(sched["id"])
        assert first["status"] == "failure"
        assert [item["id"] for item in s.list_all()] == [sched["id"]]
        async with s._lock:
            s._schedules[0]["retry_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        await s._tick()

        assert len(calls) == 2
        assert s.list_all() == []
        history = await s.history.query(sched["id"])
        assert [entry["status"] for entry in reversed(history)] == ["failure", "success"]

    async def test_one_time_reminder_failure_without_text_is_kept(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock(side_effect=TimeoutError())
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        sched = await s.add("keep me", "reminder", "chan1", run_at=past)

        await s._tick()

        remaining = s.list_all()
        assert [item["id"] for item in remaining] == [sched["id"]]
        assert remaining[0]["last_error"] == "TimeoutError"
        assert "next_run" not in remaining[0]
        history = await s.history.query(sched["id"])
        assert history[-1]["error"] == "TimeoutError"

    async def test_one_time_success_is_still_removed(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._execute_webhook = AsyncMock(return_value={"status_code": 204})
        later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        sched = await s.add(
            "one-time hook", "webhook", "chan1", run_at=later,
            webhook_config={"url": "https://example.com/hook"},
        )

        result = await s.run_now(sched["id"])

        assert result["status"] == "success"
        assert s.list_all() == []


_SCHEDULE_STEPS = [
    {"tool_name": "run_command", "tool_input": {"host": "synthetic", "command": "deploy"}}
]


async def _side_effecting_once(s: Scheduler, action: str, when: str) -> dict:
    kwargs = {"run_at": when}
    if action == "workflow":
        kwargs["steps"] = _SCHEDULE_STEPS
    elif action == "check":
        kwargs.update(
            tool_name="run_command", tool_input={"host": "synthetic", "command": "deploy"}
        )
    elif action == "webhook":
        kwargs["webhook_config"] = {"url": "http://192.0.2.1/hook", "method": "POST"}
    return await s.add(action, action, "chan1", **kwargs)


class TestInterruptedOneTimeRuns:
    @pytest.mark.parametrize("action", ["workflow", "check", "webhook"])
    async def test_interrupted_side_effecting_run_is_quarantined_not_replayed(
        self, tmp_path, action
    ):
        s = _make_scheduler(tmp_path)
        entered = asyncio.Event()

        async def blocking(*_args):
            entered.set()
            await asyncio.sleep(3600)

        s._callback = blocking
        s._execute_webhook = blocking
        sched = await _side_effecting_once(
            s, action, (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        )
        s.start(blocking)
        await asyncio.wait_for(entered.wait(), timeout=5)
        await s.stop()

        restarted = _make_scheduler(tmp_path)
        (record,) = restarted.list_all()
        assert record["paused"] and "started at" in record["inert_reason"]
        assert "run_started_at" not in record
        replay = AsyncMock()
        restarted._callback = replay
        restarted._execute_webhook = replay
        await restarted._tick()
        replay.assert_not_awaited()
        with pytest.raises(ValueError, match="started at"):
            await restarted.run_now(sched["id"])
        with pytest.raises(ValueError, match="started at"):
            await restarted.update(sched["id"], paused=False)
        rearmed = await restarted.update(
            sched["id"], run_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat()
        )
        assert not rearmed["paused"] and "inert_reason" not in rearmed

    async def test_started_but_unsaved_completion_quarantines_in_process(self, tmp_path):
        s = _make_scheduler(tmp_path)
        effects = []

        async def effect(*_args):
            effects.append("sent")

        s._callback = effect
        await _side_effecting_once(
            s, "workflow", (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        )
        publish = s._publish

        async def fail_completion(candidate):
            # The start marker publishes successfully. Fail the write that
            # would remove it, after the callback has made its effect.
            if effects:
                raise OSError("synthetic persistence failure")
            await publish(candidate)

        s._publish = fail_completion
        with pytest.raises(OSError, match="synthetic persistence"):
            await s._tick()
        assert effects == ["sent"]
        s._publish = publish
        await s._tick()
        assert effects == ["sent"]
        assert s.list_all()[0]["paused"]
        assert "completion was never recorded" in s.list_all()[0]["inert_reason"]

    async def test_failed_job_clears_marker_and_retry_runs(self, tmp_path):
        s = _make_scheduler(tmp_path)
        attempted = []

        async def fail_then_succeed(*_args):
            attempted.append("attempt")
            if len(attempted) == 1:
                raise RuntimeError("synthetic failure")

        s._callback = fail_then_succeed
        sched = await s.add(
            "retry", "workflow", "chan1",
            run_at=(datetime.now(UTC) - timedelta(seconds=5)).isoformat(),
            steps=_SCHEDULE_STEPS, max_retries=1, retry_backoff_seconds=1,
        )
        await s._tick()
        (record,) = _make_scheduler(tmp_path).list_all()
        assert record["id"] == sched["id"] and not record.get("paused")
        assert record["last_error"] == "synthetic failure"
        assert "run_started_at" not in record
        async with s._lock:
            s._schedules[0]["retry_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            s._save()
        await s._tick()
        assert attempted == ["attempt", "attempt"]
        assert s.list_all() == []

    async def test_recurring_and_digest_are_not_quarantined(self, tmp_path):
        s = _make_scheduler(tmp_path)
        entered = asyncio.Event()

        async def blocking(*_args):
            entered.set()
            await asyncio.sleep(3600)

        s._callback = blocking
        sched = await s.add(
            "recurring", "workflow", "chan1", cron="* * * * *", steps=_SCHEDULE_STEPS
        )
        async with s._lock:
            s._schedules[0]["next_run"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        s.start(blocking)
        await asyncio.wait_for(entered.wait(), timeout=5)
        await s.stop()
        (record,) = _make_scheduler(tmp_path).list_all()
        assert record["id"] == sched["id"] and not record.get("paused")
        assert "run_started_at" not in record

        digest = _make_scheduler(tmp_path / "digest")
        await digest.add(
            "digest", "digest", "chan1",
            run_at=(datetime.now(UTC) - timedelta(seconds=5)).isoformat(),
        )
        digest._callback = blocking
        entered.clear()
        digest.start(blocking)
        await asyncio.wait_for(entered.wait(), timeout=5)
        await digest.stop()
        (record,) = _make_scheduler(tmp_path / "digest").list_all()
        assert not record.get("paused") and "run_started_at" not in record

    async def test_queued_one_time_that_never_started_runs_after_restart(self, tmp_path):
        s = _make_scheduler(tmp_path)
        for index in range(2):
            await s.add(
                f"job {index}", "workflow", "chan1",
                run_at=(datetime.now(UTC) - timedelta(seconds=5)).isoformat(),
                steps=_SCHEDULE_STEPS,
            )
        entered = asyncio.Event()

        async def blocking(*_args):
            entered.set()
            await asyncio.sleep(3600)

        s.start(blocking)
        await asyncio.wait_for(entered.wait(), timeout=5)
        await s.stop()
        restarted = _make_scheduler(tmp_path)
        assert len(restarted.list_all()) == 2
        started = [record for record in restarted.list_all() if record.get("paused")]
        assert len(started) == 1
        replay = AsyncMock()
        restarted._callback = replay
        await restarted._tick()
        replay.assert_awaited_once()
        assert replay.await_args.args[0]["id"] != started[0]["id"]

    async def test_reminders_and_webhooks_start_on_time_beside_running_work(
        self, tmp_path, monkeypatch
    ):
        """#708: a long check or workflow no longer holds the schedules due with
        or after it. Lanes by kind: a reminder or a webhook starts on time."""
        s = _make_scheduler(tmp_path)
        started = {}
        release = asyncio.Event()

        async def callback(schedule):
            started[schedule["description"]] = asyncio.get_running_loop().time()
            if schedule["description"] == "slow work":
                await release.wait()

        async def webhook(_config):
            started["ping"] = asyncio.get_running_loop().time()
            await release.wait()

        monkeypatch.setattr(s, "_execute_webhook", webhook)
        soon = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        await s.add("slow work", "workflow", "chan1", run_at=soon, steps=_SCHEDULE_STEPS)
        await s.add("ping", "webhook", "chan1", run_at=soon,
                    webhook_config={"url": "http://192.168.1.13/hook"})
        await s.add("reminder", "reminder", "chan1", run_at=soon, message="y")
        s.start(callback)
        try:
            for _ in range(200):
                if len(started) == 3:
                    break
                await asyncio.sleep(0.01)
            assert set(started) == {"slow work", "ping", "reminder"}  # work still running
            await s.add("later", "reminder", "chan1",
                        run_at=(datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
                        message="z")
            for _ in range(300):
                if "later" in started:
                    break
                await asyncio.sleep(0.01)
            assert "later" in started  # due meanwhile: also on time
        finally:
            release.set()
            await s.stop()

    async def test_due_work_waits_unreserved_and_runs_earliest_first(self, tmp_path, caplog):
        """Checks, workflows and digests still run one at a time, as before: a
        second one is not started beside the first (whose spawned agents a
        concurrent run could have refused). It is not reserved meanwhile, the
        loop does not poll for it, and the earliest due starts next."""
        caplog.set_level("INFO", logger="odin.scheduler")
        s = _make_scheduler(tmp_path)
        release = asyncio.Event()
        order = []

        async def callback(schedule):
            order.append(schedule["description"])
            if schedule["description"] == "first":
                await release.wait()

        s._callback = callback
        now = datetime.now(UTC)
        await s.add("first", "workflow", "chan1",
                    run_at=(now - timedelta(minutes=3)).isoformat(), steps=_SCHEDULE_STEPS)
        await s.add("due last", "workflow", "chan1",
                    run_at=(now - timedelta(minutes=1)).isoformat(), steps=_SCHEDULE_STEPS)
        await s.add("due second", "check", "chan1",
                    run_at=(now - timedelta(minutes=2)).isoformat(),
                    tool_name="run_command", tool_input={"host": "synthetic", "command": "x"})
        publishes = []
        publish = s._publish

        async def counting(candidate):
            publishes.append(len(candidate))
            return await publish(candidate)

        s._publish = counting
        await s._tick(wait=False)
        for _ in range(100):
            if order:
                break
            await asyncio.sleep(0.01)
        assert order == ["first"]
        settled = len(publishes)
        for _ in range(3):
            await s._tick(wait=False)
        assert len(publishes) == settled  # the waiting work is not reserved
        assert s._compute_tick_delay() == 60.0  # nor polled: the run's end wakes the loop
        waiting = [r for r in s.list_all() if r["description"] != "first"]
        assert all(record.get("last_run") is None for record in waiting)
        assert caplog.text.count("it starts when the running work schedule ends") == 2
        release.set()
        await asyncio.gather(*list(s._dispatches))
        await s._tick()
        assert order == ["first", "due second", "due last"]
        assert s.list_all() == []

    async def test_a_waiting_tick_fires_each_due_schedule_once(self, tmp_path):
        s = _make_scheduler(tmp_path)
        calls = []

        async def failing(schedule):
            calls.append(schedule["description"])
            raise RuntimeError("synthetic failure")

        s._callback = failing
        past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        await s.add("a", "workflow", "chan1", run_at=past, steps=_SCHEDULE_STEPS,
                    max_retries=2, retry_backoff_seconds=1)
        await s.add("b", "workflow", "chan1", run_at=past, steps=_SCHEDULE_STEPS)
        # Its retry is due at once; one tick still fires each schedule once.
        s._compute_retry_at = lambda _schedule: past
        await s._tick()
        assert sorted(calls) == ["a", "b"]

    async def test_a_running_one_time_schedule_is_not_reserved_again(self, tmp_path):
        """PR #729 review R3: ticks kept running beside it, and its due next_run
        was reserved, refused by the overlap guard and rolled back on every
        one-second tick: two schedule-file rewrites per second."""
        s = _make_scheduler(tmp_path)
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def callback(schedule):
            calls.append(schedule["id"])
            entered.set()
            await release.wait()

        s._callback = callback
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        await s.add("once", "reminder", "chan1", run_at=past, message="x")
        publishes = []
        publish = s._publish

        async def counting(candidate):
            publishes.append(len(candidate))
            return await publish(candidate)

        s._publish = counting
        await s._tick(wait=False)
        await asyncio.wait_for(entered.wait(), timeout=2)
        settled = len(publishes)
        for _ in range(3):
            await s._tick(wait=False)
        assert len(publishes) == settled  # nothing reserved or rolled back
        assert s._compute_tick_delay() == 60.0  # ticks are not pinned to one second
        release.set()
        await asyncio.gather(*list(s._dispatches))
        assert calls == [calls[0]] and s.list_all() == []

    async def test_a_recurring_slot_due_during_its_own_run_runs_when_it_ends(self, tmp_path):
        """While ticks waited for every run, a slot that came due during a long
        run fired as soon as it ended. Running beside the loop must keep that,
        and must not reserve and roll back the slot on every tick meanwhile."""
        s = _make_scheduler(tmp_path)
        entered = asyncio.Event()
        release = asyncio.Event()
        runs = []

        async def callback(schedule):
            runs.append(schedule["id"])
            entered.set()
            if len(runs) == 1:
                await release.wait()

        s._callback = callback
        await s.add("every five minutes", "reminder", "chan1", cron="*/5 * * * *")
        overdue = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        async with s._lock:
            s._schedules[0]["next_run"] = overdue
        await s._tick(wait=False)
        await asyncio.wait_for(entered.wait(), timeout=2)
        async with s._lock:  # the next slot comes due while the first run is going
            s._schedules[0]["next_run"] = overdue
        publishes = []
        publish = s._publish

        async def counting(candidate):
            publishes.append(len(candidate))
            return await publish(candidate)

        s._publish = counting
        for _ in range(3):
            await s._tick(wait=False)
        assert publishes == [] and len(runs) == 1
        assert s._compute_tick_delay() == 60.0
        release.set()
        await asyncio.gather(*list(s._dispatches))
        await s._tick()  # the run's end wakes the loop: the missed slot runs now
        assert len(runs) == 2
        nxt = datetime.fromisoformat(s.list_all()[0]["next_run"])
        assert nxt.astimezone(UTC) > datetime.now(UTC)

    async def test_a_dispatch_cancelled_before_it_starts_releases_its_reservation(
        self, tmp_path
    ):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        await s.add("once", "reminder", "chan1", run_at=past, message="x")
        await s._tick(wait=False)
        assert s._gate_reservations  # reserved, its dispatch not started yet
        dispatches = list(s._dispatches)
        for task in dispatches:
            task.cancel()
        await asyncio.gather(*dispatches, return_exceptions=True)
        s._callback.assert_not_awaited()
        assert s._gate_reservations == {}

    async def test_interrupted_run_is_quarantined_after_reload(self, tmp_path):
        s = _make_scheduler(tmp_path)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def callback(_schedule):
            entered.set()
            await release.wait()

        s._callback = callback
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        sched = await s.add(
            "once", "workflow", "chan1", run_at=past,
            steps=[{"tool_name": "run_command", "tool_input": {"command": "true"}}],
        )
        task = asyncio.create_task(s._tick())
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        reloaded = _make_scheduler(tmp_path)
        record = reloaded.list_all()[0]
        assert record["paused"] is True
        assert "completion was never recorded" in record["inert_reason"]
        assert "run_started_at" not in record
        assert "run_started_at" in sched or "run_started_at" in s.list_all()[0]
        with pytest.raises(ValueError, match="completion was never recorded"):
            await reloaded.run_now(sched["id"])
        rearmed = await reloaded.update(
            sched["id"], run_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat()
        )
        assert rearmed["paused"] is False
        assert "inert_reason" not in rearmed

    async def test_reminder_does_not_persist_run_start_marker(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s._callback = AsyncMock()
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        await s.add("remind", "reminder", "chan1", run_at=past)
        await s._tick()
        assert "run_started_at" not in s.data_path.read_text()
