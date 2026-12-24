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


TOKYO, PARIS = "Asia/Tokyo", "Europe/Paris"


@pytest.mark.parametrize("cron,zone,last_run,next_run,loaded", [
    ("0 9,18 * * * 0 2026", TOKYO, "12-31 00:00", "12-31 09:00", "12-31 04:00"),
    # 4.41.1 planned this one after the last date, at a wrong hour. It cannot be told from a
    # run like the one above, so it still happens, once: CHANGELOG 4.42.0 says so.
    ("0 9 * * * 0 2026", TOKYO, "12-31 00:00", "12-31 09:00", "12-31 04:00"),
    # A last run in the hour that the clocks skip, loaded within the hour before it.
    ("0 2 * 3 SUN 0 2026", PARIS, "03-22 01:00", "03-29 01:00", "03-29 00:15"),
    # The same after another run in that hour, or a retry.
    ("0 0,2 29 3 * 0 2026", PARIS, "03-29 00:00", "03-29 01:00", "03-29 00:15"),
    # A random minute is not drawn again.
    ("R 9 * * * 0 2026", None, "12-23 09:41", "12-24 09:28", "12-24 09:10"),
    ("R 9 * * * 0 2026", TOKYO, "12-30 00:41", "12-31 00:28", "12-31 00:20"),
])
async def test_a_start_keeps_a_planned_run_that_is_still_to_come(
    clock, make, tmp_path, cron, zone, last_run, next_run, loaded,
):
    def at(text):
        return f"2026-{text.replace(' ', 'T')}:00+00:00"

    (tmp_path / "schedules.json").write_text(json.dumps([{
        "id": "a1", "description": "standup", "action": "reminder", "channel_id": "1",
        "requester_id": "", "created_at": at("03-01 12:00"), "one_time": False, "cron": cron,
        "timezone": zone, "message": "standup", "last_run": at(last_run),
        "next_run": at(next_run)}]))
    clock.now_utc = datetime.fromisoformat(at(loaded))
    scheduler = make()
    assert scheduler.list_all()[0]["next_run"] == at(next_run)
    clock.now_utc = datetime.fromisoformat(at(next_run)) + timedelta(seconds=1)
    await scheduler._tick()
    await scheduler._tick()
    assert scheduler.ran == ["standup"]
    # No year after 2026 has one.
    clock.now_utc = datetime(2027, 1, 2, tzinfo=UTC)
    await scheduler._tick()
    again = make()
    await again._tick()
    assert "next_run" not in again.list_all()[0] and again.ran == []


async def test_a_last_run_missed_while_odin_was_off_is_skipped_like_any_other(clock, make):
    await _add(make(), "2027")
    clock.now_utc = FIRST + timedelta(days=3)
    scheduler = make()
    await scheduler._tick()
    [schedule] = scheduler.list_all()
    assert scheduler.ran == [] and "next_run" not in schedule and schedule["last_run"] is None
