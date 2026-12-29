import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from src.scheduler.scheduler import ConnectionAvailability, ConnectionReason, Scheduler


@pytest.mark.parametrize("edit", [{"max_retries": 0}, {"channel_id": "2"},
                                  {"run_at": "2999-01-01T00:00:00+00:00"}])
async def test_edit_during_success_does_not_repeat_a_one_time_run(tmp_path, edit):
    path = str(tmp_path / "schedules.json")
    scheduler = Scheduler(path)
    await scheduler.add("once", "workflow", "1", steps=[{"tool_name": "get_time"}],
                        max_retries=1, run_at="2000-01-01T00:00:00Z")
    calls = []

    async def callback(record):
        calls.append(record["id"])
        await scheduler.update(record["id"], **edit)

    scheduler._callback = callback
    await scheduler._tick()
    scheduler = Scheduler(path)
    scheduler._callback = callback
    await scheduler._tick()
    assert len(calls) == 1
    [kept] = scheduler.list_all()
    assert kept.get("next_run") == edit.get("run_at")


@pytest.mark.parametrize("timing", [
    {"run_at": "2000-01-01T00:00:00Z"}, {"cron": "0 8 * * *"}, {"trigger": {"source": "github"}},
])
async def test_successful_retry_during_edit_clears_previous_failure(tmp_path, timing):
    path = str(tmp_path / "schedules.json")
    scheduler = Scheduler(path)
    row = await scheduler.add("retry", "workflow", "1", steps=[{"tool_name": "get_time"}],
                              max_retries=1, **timing)
    calls = []

    async def callback(record):
        calls.append(record["id"])
        if len(calls) == 1:
            raise RuntimeError("retry me")
        await scheduler.update(record["id"], max_retries=5)

    scheduler._callback = callback
    scheduler._compute_retry_at = lambda _record: "2000-01-01T00:00:00Z"
    await scheduler.run_now(row["id"])
    [failed] = scheduler.list_all()
    assert failed["last_error"] and failed["last_error_at"]
    assert failed["consecutive_failures"] == failed["retry_count"] == 1
    await scheduler._tick()
    restarted = Scheduler(path)
    [kept] = restarted.list_all()
    assert kept["last_error"] is None and kept["last_error_at"] is None
    assert kept["consecutive_failures"] == kept["retry_count"] == 0
    assert kept["max_retries"] == 5 and "retry_at" not in kept
    assert kept.get("next_run") == (None if row["one_time"] else row.get("next_run"))
    restarted._callback = callback
    await restarted._tick()
    assert len(calls) == 2


@pytest.mark.parametrize("timing", [{"cron": "0 8 * * *"}, {"trigger": {"source": "github"}}])
@pytest.mark.parametrize("action, replay", [
    ("workflow", False), ("reminder", True), ("digest", True),
])
async def test_interrupted_retry_replay_and_regular_timing(tmp_path, timing, action, replay):
    path = str(tmp_path / "schedules.json")
    scheduler = Scheduler(path)
    payload = {"steps": [{"tool_name": "get_time"}]} if action == "workflow" else {}
    row = await scheduler.add("retry", action, "1", max_retries=1, **payload, **timing)
    entered = asyncio.Event()
    calls = []

    async def callback(record):
        calls.append(record["id"])
        if len(calls) == 1:
            raise RuntimeError("retry me")
        if len(calls) == 2:
            entered.set()
            await asyncio.Event().wait()

    scheduler._callback = callback
    scheduler._compute_retry_at = lambda _record: "2000-01-01T00:00:00Z"
    await scheduler.run_now(row["id"])
    await scheduler._tick(wait=False)
    await asyncio.wait_for(entered.wait(), 2)
    await scheduler.stop()

    restarted = Scheduler(path)
    restarted._callback = callback
    await restarted._tick()
    assert len(calls) == (3 if replay else 2)
    [kept] = restarted.list_all()
    assert "retry_at" not in kept
    assert kept.get("next_run") == row.get("next_run")
    assert kept.get("trigger") == row.get("trigger")


@pytest.mark.parametrize("interrupt", ["cancel", "reconnect", "disconnect"])
@pytest.mark.parametrize("timing", [
    {"run_at": "2000-01-01T00:00:00Z"}, {"trigger": {"source": "github"}},
])
async def test_interruption_while_publishing_start_keeps_unstarted_retry(
    tmp_path, timing, interrupt,
):
    path = str(tmp_path / "schedules.json")
    scheduler = Scheduler(path)
    connection = ConnectionAvailability(True, ConnectionReason.AVAILABLE, 1)
    scheduler.set_connection_state_provider(lambda: connection)
    await scheduler.add("retry", "workflow", "1", steps=[{"tool_name": "get_time"}],
                        **timing)
    scheduler._schedules[0]["retry_at"] = "2000-01-01T00:00:00Z"
    before = scheduler.list_all()
    calls = []

    async def callback(record):
        calls.append(record["id"])

    publish = scheduler._publish

    async def interrupt_after_write(candidate):
        nonlocal connection
        await publish(candidate)
        if candidate[0].get("_ordering_retry_at") or candidate[0].get("run_started_at"):
            if interrupt == "cancel":
                raise asyncio.CancelledError
            if interrupt == "reconnect":
                connection = ConnectionAvailability(True, ConnectionReason.AVAILABLE, 2)
            else:
                connection = ConnectionAvailability(False, ConnectionReason.DISCONNECTED, 1)

    scheduler._publish = interrupt_after_write
    scheduler._callback = callback
    await scheduler._tick()
    assert not calls
    restarted = Scheduler(path)
    assert restarted.list_all() == before
    assert await restarted.history.query() == []
    restarted._callback = callback
    await restarted._tick()
    assert len(calls) == 1


@pytest.mark.parametrize("route", ["tick", "one_time", "trigger"])
@pytest.mark.parametrize("change", ["delete", "pause", "payload"])
async def test_queued_obsolete_schedule_never_starts(tmp_path, route, change):
    scheduler = Scheduler(str(tmp_path / "schedules.json"))
    if route == "trigger":
        timing = {"trigger": {"source": "github"}}
    elif route == "one_time":
        timing = {"run_at": "2999-01-01T00:00:00Z"}
    else:
        timing = {"cron": "0 * * * *"}
    first = await scheduler.add("first", "reminder", "1", **timing)
    second = await scheduler.add("second", "reminder", "1", message="old", **timing)
    if route != "trigger":
        for schedule in scheduler._schedules:
            schedule["next_run"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    entered, release = asyncio.Event(), asyncio.Event()
    calls, messages = [], []

    async def callback(schedule):
        calls.append(schedule["id"])
        messages.append(schedule.get("message"))
        if schedule["id"] == first["id"]:
            entered.set()
            await release.wait()

    scheduler._callback = callback
    dispatch = scheduler.fire_triggers("github", {}) if route == "trigger" else scheduler._tick()
    pending = asyncio.create_task(dispatch)
    await asyncio.wait_for(entered.wait(), 2)
    try:
        if change == "delete":
            await scheduler.delete(second["id"])
        elif change == "pause":
            await scheduler.update(second["id"], paused=True)
        else:
            await scheduler.update(second["id"], message="new")
    finally:
        release.set()
    await pending
    if change == "payload" and route != "trigger":
        # A tick reserves a schedule only when its lane can start it (#708):
        # the second waited unreserved, so the change came first and it runs
        # once, as changed, never with the obsolete payload.
        assert calls == [first["id"], second["id"]] and messages[-1] == "new"
        assert len(await scheduler.history.query()) == 2
    else:
        assert calls == [first["id"]]
        assert len(await scheduler.history.query()) == 1
    assert "old" not in messages
    assert scheduler._gate_reservations == {}
    assert scheduler._in_flight == set()


async def test_manual_existing_pause_override_still_runs(tmp_path):
    scheduler = Scheduler(str(tmp_path / "schedules.json"))
    schedule = await scheduler.add("manual", "reminder", "1", cron="0 * * * *")
    await scheduler.update(schedule["id"], paused=True)
    calls = []

    async def callback(record):
        calls.append(record["id"])

    scheduler._callback = callback
    assert (await scheduler.run_now(schedule["id"]))["status"] == "success"
    assert calls == [schedule["id"]]


@pytest.mark.parametrize("trigger", [
    {}, {"source": None}, {"event": ""}, {"source": None, "repo": ""},
])
def test_conditionless_triggers_rejected(trigger):
    with pytest.raises(ValueError, match="at least one condition"):
        Scheduler._validate_trigger(trigger)


@pytest.mark.parametrize("key", ["source", "event", "repo"])
@pytest.mark.parametrize("value", [123, False, [], {}])
def test_trigger_filters_require_strings(key, value):
    with pytest.raises(ValueError, match="string or null"):
        Scheduler._validate_trigger({"source": "github", key: value})


@pytest.mark.parametrize("trigger", [
    {"source": "github", "repo": 123}, {"source": []}, {"source": {}},
    {"source": None}, {"source": "github", "event": False},
])
async def test_bad_persisted_trigger_does_not_block_later_delivery(tmp_path, trigger):
    scheduler = Scheduler(str(tmp_path / "schedules.json"))
    await scheduler.add("bad", "reminder", "1", trigger={"source": "github"})
    valid = await scheduler.add("good", "reminder", "1", trigger={"repo": "odin", "event": None})
    scheduler._schedules[0]["trigger"] = trigger
    scheduler._save()
    scheduler = Scheduler(str(tmp_path / "schedules.json"))
    calls = []

    async def callback(schedule):
        calls.append(schedule["id"])

    scheduler._callback = callback
    assert await scheduler.fire_triggers("github", {"repo": "Calmingstorm/Odin"}) == 1
    assert calls == [valid["id"]]


async def test_retry_stamps_latest_attempt(tmp_path, monkeypatch):
    import src.scheduler.scheduler as module

    now = datetime(2026, 9, 29, 12, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz or UTC)

    monkeypatch.setattr(module, "datetime", Clock)
    scheduler = Scheduler(str(tmp_path / "schedules.json"))
    schedule = await scheduler.add("retry", "reminder", "1", run_at=now.isoformat(), max_retries=2)
    stamps = []

    async def callback(record):
        stamps.append(record["last_run"])
        raise RuntimeError("synthetic failure")

    scheduler._callback = callback
    await scheduler._tick()
    now += timedelta(seconds=61)
    await scheduler._tick()
    assert stamps == ["2026-09-29T12:00:00+00:00", now.isoformat()]
    persisted = next(record for record in scheduler.list_all() if record["id"] == schedule["id"])
    assert persisted["last_run"] == now.isoformat()
