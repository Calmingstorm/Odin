"""Real backend state machine, synthetic capture replies and in-memory worker pipes."""

import asyncio
import json
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from src.computer.runtime.x11_attached import AttachedFailure
from tests.test_computer_adapters_r11 import backend, capture
from tests.test_computer_x11_recovery_protocol import worker

APP = "Editor.desktop"
OPEN = "open_app"
RAISE = "activate_window"


def raster(b, active=False):
    reply = capture()
    prior = dict(
        reply["input_scope"], rect=[100, 200, 100, 80], process={"pid": 20, "exe": "/bin/paint"}
    )
    target = dict(prior, window=7, process={"pid": 27, "exe": "/bin/editor"}, focused=active)
    row = dict(
        source=b._sources["right"],
        scope=target,
        active=active,
        interior=None,
        blocker="already_focused" if active else None,
    )
    reply["input_scope"] = target if active else prior
    reply["desktop"] = dict(
        focused=reply["input_scope"],
        windows=[row],
        open_apps=[APP],
        keyboard_focus=7 if active else 3,
        blocker=None,
    )
    return reply


@pytest.fixture
async def desktop(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected native worker")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    b = backend()
    b._sources["right"] = dict(b._sources["source"], name="second", index=1)
    b._device_identity = {"synthetic": 1}
    b._incarnation_epoch = 5
    monkeypatch.setattr(b, "_incarnation_barrier", AsyncMock(return_value=5))
    read = AsyncMock(return_value=raster(b))
    monkeypatch.setattr(b, "_read_worker", read)
    await b.observe_with_map()
    assert read.await_args.args == ("capture_map",)
    return b


def choice(b):
    return b.desktop_map()["windows"][0]["window_choice"]


async def test_public_and_private_choices_cannot_be_mutated_or_reused(desktop):
    b = desktop
    key = choice(b)
    b.desktop_map()["open_apps"].append("Forged.desktop")
    b.window_choice(key)["scope"]["window"] = 99
    assert b.desktop_candidate(OPEN, "Forged.desktop") is None
    assert b.desktop_candidate(RAISE, key)["scope"]["window"] == 7
    original = b.desktop_candidate(OPEN, APP)
    assert original["scope"] is None and original["selected"] == b._sources["source"]
    assert b.desktop_candidate(RAISE, APP) is None
    assert b.desktop_candidate(OPEN, key) is None
    await b.observe_with_map()
    assert choice(b) != key and b.desktop_candidate(RAISE, key) is None
    await b.observe()
    assert b.desktop_map() is None and b.desktop_candidate(OPEN, APP) is None
    assert not (await b.desktop_transition(OPEN, APP, original))["attempted"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("_generation", 2),
        ("_topology_epoch", 9),
        ("_device_identity", None),
        ("_device_state", "session_idle"),
        ("_paused", True),
        ("_release_failed", True),
        ("_topology_error", "changed"),
        ("_closed", True),
        ("_input_enabled", False),
    ],
)
async def test_map_cannot_authorize_after_lifecycle_or_device_change(desktop, field, value):
    b = desktop
    key = choice(b)
    candidate = b.desktop_candidate(RAISE, key)
    setattr(b, field, value)
    assert b.desktop_candidate(RAISE, key) is b.desktop_candidate(OPEN, APP) is None
    result = await b.desktop_transition(RAISE, key, candidate)
    assert result == {"status": "target_changed", "attempted": False, "dispatched": False}
    if field in {"_paused", "_closed", "_topology_error"}:
        assert b.window_choice(key) is None


@pytest.mark.parametrize("op,active", [(RAISE, True), (OPEN, True), (OPEN, False)])
async def test_transition_consumes_map_switches_monitor_and_needs_new_capture(
    desktop, monkeypatch, op, active
):
    b = desktop
    target = choice(b) if op == RAISE else APP
    candidate = b.desktop_candidate(op, target)
    fresh = raster(b, active)
    row = deepcopy(fresh["desktop"]["windows"][0])
    fake = AsyncMock(return_value=dict(attempted=True, dispatched=True, located=row))
    monkeypatch.setattr(b, "_recovery_worker_owned", fake)
    proof = await b.desktop_transition(op, target, candidate)
    request = fake.await_args.args[1]
    assert request["operation"] == op and request["expected_device_identity"] == b._device_identity
    assert request["prior_focus"]["window"] == 3
    assert request["selected"] == b._sources["right" if op == RAISE else "source"]
    assert b.desktop_map() is None and not b.input_supported
    assert proof["source_id"] == b._selected == "right" and proof["proof_epoch"] == 5
    assert not b.desktop_matches(proof)
    assert not (await b.desktop_transition(op, target, candidate))["attempted"]
    fake.assert_awaited_once()
    b._read_worker.return_value = fresh
    await b.observe_with_map()
    assert b.desktop_matches(proof)
    b._incarnation_epoch = 6
    b._incarnation_touched[6] = {98}
    assert b.desktop_matches(proof)
    b._incarnation_touched[6] = {7}
    assert not b.desktop_matches(proof)
    b._incarnation_touched[6] = {98}
    fresh["desktop"]["windows"][0]["scope"]["process"]["pid"] += 1
    await b.observe_with_map()
    assert not b.desktop_matches(proof)


@pytest.mark.parametrize(
    "fault", ["missing", "wrong_source", "inactive", "replaced", "epoch", "topology"]
)
async def test_ambiguous_activation_keeps_attempt_but_drops_location(desktop, monkeypatch, fault):
    b = desktop
    key = choice(b)
    candidate = b.desktop_candidate(RAISE, key)
    row = raster(b, True)["desktop"]["windows"][0]

    async def result(revoked, request):
        if fault == "wrong_source":
            row["source"] = b._sources["source"]
        elif fault == "inactive":
            row["active"] = False
        elif fault == "replaced":
            row["scope"]["window"] = 77
        elif fault == "epoch":
            b._incarnation_barrier.return_value = None
        elif fault == "topology":
            b._topology_epoch += 1
        return dict(attempted=True, dispatched=True, located=None if fault == "missing" else row)

    monkeypatch.setattr(b, "_recovery_worker_owned", result)
    proof = await b.desktop_transition(RAISE, key, candidate)
    assert proof == {"attempted": True, "dispatched": True, "located": None}
    assert b._selected == "source" and b.desktop_map() is None


@pytest.mark.parametrize("op,changed", [(OPEN, 3), (RAISE, 3), (RAISE, 7)])
async def test_worker_overlap_proves_prior_focus_and_activation_target(
    desktop, monkeypatch, op, changed
):
    b = desktop
    child, _, _ = worker(monkeypatch, b)
    candidate = b.desktop_candidate(op, APP if op == OPEN else choice(b))
    b._incarnation_epoch = b._incarnation_barrier.return_value = 6
    b._incarnation_touched[6] = {changed}
    with pytest.raises(AttachedFailure, match="recovery_revoked"):
        await b._recovery_worker_owned(asyncio.Event(), dict(candidate, operation=op))
    assert child.stdin.closed and child.stdin.messages == [dict(candidate, operation=op)]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {"attempted": 1},
        {"released": False},
        {"attempted": False},
        {"dispatched": False, "located": {}},
    ],
)
async def test_desktop_protocol_rejects_contradictory_dispatch_truth(desktop, monkeypatch, bad):
    b = desktop
    child, _, _ = worker(monkeypatch, b)
    request = dict(b.desktop_candidate(OPEN, APP), operation=OPEN)
    reply = dict(ok=True, released=True, attempted=True, dispatched=True, status="not_located")
    reply.update(bad or {})
    child.stdout.readline = AsyncMock(
        side_effect=[b'{"prepared":"recovery"}\n', json.dumps(reply).encode()]
    )
    if bad:
        with pytest.raises(AttachedFailure, match="invalid_desktop_reply"):
            await b._recovery_worker_owned(asyncio.Event(), request)
    else:
        assert await b._recovery_worker_owned(asyncio.Event(), request) == reply
    assert child.stdin.messages == [request, {"proceed": True}]
    assert child.stdin.closed
