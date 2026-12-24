"""list_schedules shows the zone a cron schedule runs in (#860).

next_run is stored in UTC while a cron expression fires on its schedule's own
wall clock, so the listing names the zone and the local next run beside the UTC
instant (a zone-less cron schedule runs on UTC).
"""
from __future__ import annotations

from types import SimpleNamespace

from src.discord.native_tools.scheduling import SchedulingTools


def _listing(*schedules):
    return SchedulingTools(
        scheduler=SimpleNamespace(list_all=lambda: list(schedules)),
    )._handle_list_schedules()


def test_cron_schedule_names_its_zone_and_local_next_run():
    out = _listing({"id": "a1", "description": "standup", "cron": "0 9 * * *",
                    "timezone": "America/New_York", "next_run": "2026-12-22T14:00:00+00:00"})
    assert "(cron `0 9 * * *` in America/New_York)" in out
    assert "next: 2026-12-22T14:00:00+00:00 (2026-12-22 09:00 EST)" in out


def test_daylight_time_uses_the_summer_offset():
    out = _listing({"id": "a2", "description": "s", "cron": "0 9 * * *",
                    "timezone": "America/New_York", "next_run": "2027-07-01T13:00:00+00:00"})
    assert "(2027-07-01 09:00 EDT)" in out


def test_zone_less_cron_runs_on_utc_and_other_kinds_are_unchanged():
    out = _listing(
        {"id": "b1", "description": "utc job", "cron": "*/5 * * * *",
         "next_run": "2026-12-22T14:05:00+00:00"},
        {"id": "b2", "description": "once", "run_at": "2026-12-23T10:00:00+00:00",
         "next_run": "2026-12-23T10:00:00+00:00"},
        {"id": "b3", "description": "on push", "trigger": {"event": "push"}},
    )
    assert "(cron `*/5 * * * *` in UTC) | next: 2026-12-22T14:05:00+00:00 |" in out
    assert "(one-time) | next: 2026-12-23T10:00:00+00:00 |" in out
    assert "(trigger: event=push) | next: on trigger |" in out


def test_unreadable_zone_or_time_keeps_the_stored_value():
    out = _listing({"id": "c1", "description": "odd", "cron": "0 9 * * *",
                    "timezone": "Not/AZone", "next_run": "2026-12-22T14:00:00+00:00"},
                   {"id": "c2", "description": "odd2", "cron": "0 9 * * *",
                    "timezone": "Europe/Paris", "next_run": "not a time"})
    assert "in Not/AZone) | next: 2026-12-22T14:00:00+00:00 |" in out
    assert "in Europe/Paris) | next: not a time |" in out


def test_six_field_cron_keeps_its_seconds_on_the_local_clock():
    out = _listing({"id": "d1", "description": "s", "cron": "0 9 * * * 45",
                    "timezone": "America/New_York", "next_run": "2026-12-22T14:00:45+00:00"})
    assert "next: 2026-12-22T14:00:45+00:00 (2026-12-22 09:00:45 EST)" in out


def test_only_cron_entries_are_converted_and_an_overflow_keeps_the_stored_value():
    out = _listing(
        {"id": "e1", "description": "far", "run_at": "9999-12-31T23:00:00+00:00",
         "timezone": "Asia/Tokyo", "next_run": "9999-12-31T23:00:00+00:00"},
        {"id": "e2", "description": "far cron", "cron": "0 23 31 12 *", "timezone": "Asia/Tokyo",
         "next_run": "9999-12-31T23:00:00+00:00"},
    )
    assert "(one-time) | next: 9999-12-31T23:00:00+00:00 |" in out
    assert "in Asia/Tokyo) | next: 9999-12-31T23:00:00+00:00 |" in out


def test_a_stored_time_without_an_offset_is_shown_as_stored():
    out = _listing({"id": "f1", "description": "naive", "cron": "0 9 * * *",
                    "timezone": "America/New_York", "next_run": "2026-12-22T14:00:00"})
    assert "in America/New_York) | next: 2026-12-22T14:00:00 |" in out


def test_waiting_retry_precedes_regular_slot_and_replaces_expired_one_time_slot():
    failed = {"description": "backup", "retry_at": "2026-12-22T14:10:00.123456+00:00",
              "last_run": "2026-12-22T14:00:00+00:00", "last_error": "offline"}
    scheduler = SimpleNamespace(list_all=lambda: [
        dict(failed, id="a", cron="0 9 * * *", timezone="America/New_York",
             next_run="2026-12-23T14:00:00+00:00"),
        dict(failed, id="b", one_time=True, next_run=failed["last_run"]),
        dict(failed, id="c", one_time=True, next_run=failed["last_run"]),
        dict(failed, id="d", retry_at=None, next_run="later"),
    ], is_running=lambda sid: sid == "c")
    _, cron, once, running, ordinary = SchedulingTools(
        scheduler=scheduler)._handle_list_schedules().splitlines()
    assert ("next: 2026-12-22T14:10:00+00:00 (2026-12-22 09:10 EST), a retry of its failed run. "
            "Regular slot: 2026-12-23T14:00:00+00:00 (2026-12-23 09:00 EST)" in cron)
    assert "next: 2026-12-22T14:10:00+00:00, a retry of its failed run. | last:" in once
    assert "retry" not in running
    assert ordinary == "- **d**: backup (one-time) | next: later | last: 2026-12-22T14:00:00+00:00"
