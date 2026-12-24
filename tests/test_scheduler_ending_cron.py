"""A cron expression with a year field ends: its last date runs too, and only once (#870)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

import src.scheduler.scheduler as scheduler_module
from src.discord.native_tools.scheduling import _when_it_runs
from src.scheduler.scheduler import (
    ConnectionAvailability,
    ConnectionReason,
    Scheduler,
    preview_cron,
)

ZONE = "America/New_York"
FIRST, SECOND = datetime(2027, 1, 1, 5, tzinfo=UTC), datetime(2028, 1, 1, 5, tzinfo=UTC)
SOON = timedelta(seconds=1)


@pytest.fixture
def clock(monkeypatch):
    """The scheduler's clock. Setting ``now`` moves it."""

    class Clock(datetime):
        now_utc = datetime(2026, 12, 23, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.now_utc.astimezone(tz) if tz else cls.now_utc.replace(tzinfo=None)

    monkeypatch.setattr(scheduler_module, "datetime", Clock)
    return Clock


@pytest.fixture
def make(tmp_path):
    def scheduler():
        made = Scheduler(str(tmp_path / "schedules.json"))
        made.ran = []

        async def callback(schedule):
            made.ran.append(schedule["message"])

        made._callback = callback
        return made

    return scheduler


async def _add(scheduler, years: str) -> dict:
    return await scheduler.add(
        "new year", "reminder", "1", cron=f"0 0 1 1 * 0 {years}", cron_timezone=ZONE,
        message="Happy new year")


@pytest.mark.parametrize("years,dates", [("2027", [FIRST]), ("2027,2028", [FIRST, SECOND])])
async def test_every_previewed_run_happens_once(clock, make, tmp_path, years, dates):
    assert preview_cron(f"0 0 1 1 * 0 {years}", ZONE) == [date.isoformat() for date in dates]
    scheduler = make()
    await _add(scheduler, years)
    for count, date in enumerate(dates, 1):
        clock.now_utc = date - SOON
        await scheduler._tick()
        assert len(scheduler.ran) == count - 1
        clock.now_utc = date + SOON
        await scheduler._tick()
        await scheduler._tick()
        assert len(scheduler.ran) == count
    [schedule] = scheduler.list_all()
    assert "next_run" not in schedule and schedule["last_run"] == clock.now_utc.isoformat()
    assert _when_it_runs(schedule) == "It has no next run."
    # The next start reads that as it is, with nothing to run or repair.
    assert "next_run" not in json.loads((tmp_path / "schedules.json").read_text())[0]
    again = make()
    clock.now_utc = date + timedelta(days=400)
    await again._tick()
    assert again.ran == [] and again.list_all() == [schedule]


async def test_a_last_run_that_could_not_start_is_still_due(clock, make):
    scheduler, state = make(), {"up": True}
    await _add(scheduler, "2027")

    def connection():
        # The connection is lost between planning the run and starting it.
        up, state["up"] = state["up"], False
        return ConnectionAvailability(
            up, ConnectionReason.AVAILABLE if up else ConnectionReason.DISCONNECTED, 1)

    scheduler.set_connection_state_provider(connection)
    clock.now_utc = FIRST + SOON
    await scheduler._tick()
    [schedule] = scheduler.list_all()
    assert scheduler.ran == [] and schedule["next_run"] == FIRST.isoformat()
    scheduler.set_connection_state_provider(
        lambda: ConnectionAvailability(True, ConnectionReason.AVAILABLE, 2))
    await scheduler._tick()
    assert scheduler.ran == ["Happy new year"]


@pytest.mark.parametrize("cron,left", [
    # As 4.41.1 wrote it after the last run in Tokyo: 09:00 again, but on UTC's clock.
    ("0 9 * * * 0 2026", None),
    # The same slot is right when the zone has a run then.
    ("0 9,18 * * * 0 2026", "2026-12-31T09:00:00+00:00"),
])
async def test_a_run_that_an_older_version_planned_after_the_last_one_is_dropped(
    clock, make, tmp_path, cron, left,
):
    (tmp_path / "schedules.json").write_text(json.dumps([{
        "id": "a1", "description": "standup", "action": "reminder", "channel_id": "1",
        "requester_id": "", "created_at": "2026-12-30T23:30:00+00:00", "one_time": False,
        "cron": cron, "timezone": "Asia/Tokyo", "message": "standup",
        "last_run": "2026-12-31T00:00:01+00:00", "next_run": "2026-12-31T09:00:00+00:00"}]))
    clock.now_utc = datetime(2026, 12, 31, 4, tzinfo=UTC)
    scheduler = make()
    assert scheduler.list_all()[0].get("next_run") == left
    clock.now_utc = datetime(2026, 12, 31, 9, 0, 1, tzinfo=UTC)
    await scheduler._tick()
    assert scheduler.ran == (["standup"] if left else [])
    assert "next_run" not in scheduler.list_all()[0]


async def test_a_last_run_missed_while_odin_was_off_is_skipped_like_any_other(clock, make):
    await _add(make(), "2027")
    clock.now_utc = FIRST + timedelta(days=3)
    scheduler = make()
    await scheduler._tick()
    [schedule] = scheduler.list_all()
    assert scheduler.ran == [] and "next_run" not in schedule and schedule["last_run"] is None
