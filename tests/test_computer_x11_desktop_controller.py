"""Desktop transition admission, post-action observation and SQLite no-replay fences."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from src.computer.error_guidance import InputBoundaryError, input_outcome
from src.computer.models import ComputerError
from src.computer.store import ComputerStore, canonical_hash
from tests.test_computer_x11_focus_controller import setup

APP = "Editor.desktop"
CHOICE = "ab" * 16
OPEN = "open_app"
RAISE = "activate_window"


@pytest.fixture(params=[OPEN, RAISE])
async def desktop(tmp_path, request):
    async with setup(tmp_path) as (controller, backend, ctx, _, binding):
        binding.pop("x")
        binding.pop("y")
        op = request.param
        public = {"windows": [{"window_choice": CHOICE}], "open_apps": [APP]}
        target = APP if op == OPEN else CHOICE
        backend.desktop_map = lambda: public
        backend.observe_with_map = AsyncMock(side_effect=backend.observe)
        backend.desktop_candidate = lambda operation, key: (
            {"private": 7} if (operation, key) == (op, target) else None
        )
        backend.desktop_matches = lambda proof: not backend.wrong_focus
        sid = binding["session_id"]
        seen = await controller.observe(ctx, {"session_id": sid, "generation": 1})
        assert seen["window_map"] == public
        oid = seen["observation_id"]
        obs = controller._live[sid].observations[oid]
        await controller.validate_observation_delivery(ctx, obs.frame_metadata, obs.image_sha256)
        action = dict(binding, operation=op, action_id="transition", observation_id=oid)
        action["desktop_id" if op == OPEN else "window_choice"] = target

        async def dispatch(operation, key, candidate):
            assert (operation, key, candidate) == (op, target, {"private": 7})
            # Both receipt and charge must already be durable at the effect boundary.
            assert controller.store.get_session(sid).actions == 1
            pending = controller.store.receipt(sid, "transition", canonical_hash(action))
            assert pending["reason"] == "pending_no_replay"
            public["windows"] = [{"app": "Editor", "focused": not backend.no_focus}]
            backend.focused = not backend.no_focus
            return dict(
                attempted=True,
                dispatched=True,
                status="located",
                located={"active": backend.focused},
            )

        backend.desktop_transition = AsyncMock(side_effect=dispatch)
        yield controller, backend, ctx, action
        assert not backend.focus_calls and not backend.click_calls


async def test_matching_capture_delivered_once_and_replay_survives_reopen(desktop, tmp_path):
    controller, backend, ctx, action = desktop
    sid = action["session_id"]
    first, replay = await asyncio.gather(controller.act(ctx, action), controller.act(ctx, action))
    view = first.pop("next_observation")
    assert first == replay
    assert view["observation_id"] != action["observation_id"] and view["focused"]
    assert view["window_map"]["windows"] == [{"app": "Editor", "focused": True}]
    assert first["reason"] == "focus_requires_new_observation"
    assert first["execution"] == dict(
        operation=action["operation"], sent=True, injected=False, released=True
    )
    assert first["verification"]["focus_confirmed"] is True
    assert first["verification"]["window_located"] is True
    assert input_outcome(first) == "released_verified"
    if action["operation"] == OPEN:
        assert first["verification"]["launch_started"] is True
        assert first["verification"]["relaunch_permitted"] is False
    assert backend.observe_with_map.await_count == 2
    with pytest.raises(ComputerError, match="action_id_conflict"):
        await controller.act(ctx, dict(action, observation_id=view["observation_id"]))
    for oid in (action["observation_id"], view["observation_id"]):
        with pytest.raises(InputBoundaryError, match="observation_not_delivered"):
            await controller.act(ctx, dict(action, observation_id=oid, action_id="new"))
    backend.desktop_transition.assert_awaited_once()
    reopened = ComputerStore(tmp_path / "db", tmp_path / "evidence")
    try:
        assert reopened.get_session(sid).actions == 1
        assert reopened.receipt(sid, "transition", canonical_hash(action)) == replay
    finally:
        reopened.close()


async def test_unfocused_launch_is_not_activation_and_never_allows_typing(desktop):
    controller, backend, ctx, action = desktop
    backend.no_focus = True
    result = await controller.act(ctx, action)
    assert result["verification"]["focus_confirmed"] is False
    if action["operation"] == OPEN:
        assert result["reason"] == "app_window_unfocused"
        assert (
            result["verification"]["next_action"] == "inspect_window_map_and_activate_before_typing"
        )
        assert not result["next_observation"]["focused"]
        assert not result["verification"]["relaunch_permitted"]
    else:
        assert result["reason"] == "focus_not_obtained"
        assert "next_observation" not in result


@pytest.mark.parametrize("failure", ["modal", "changed", "unfocused", "capture", "stale"])
async def test_worker_location_never_substitutes_for_fresh_target_proof(desktop, failure):
    controller, backend, ctx, action = desktop
    if failure == "modal":
        backend.modal = "new-dialog"
    elif failure == "changed":
        backend.wrong_focus = True
    elif failure == "capture":
        backend.observe_with_map.side_effect = TimeoutError()
    else:

        async def invalid_frame():
            obs = await backend.observe()
            return (
                replace(obs, focused=False)
                if failure == "unfocused"
                else replace(obs, captured_at=0)
            )

        backend.observe_with_map.side_effect = invalid_frame
    receipt = await controller.act(ctx, action)
    assert receipt["status"] == "not_satisfied" and "next_observation" not in receipt
    assert receipt["verification"]["status"] == "unavailable"
    assert receipt["verification"]["window_located"] is False
    assert receipt["reason"] == (
        "app_started_window_not_located" if action["operation"] == OPEN else "focus_not_obtained"
    )
    assert receipt == await controller.act(ctx, action)
    assert backend.observe_with_map.await_count == 2
    backend.desktop_transition.assert_awaited_once()


@pytest.mark.parametrize(
    "status,attempted,dispatched",
    [
        ("target_changed", False, False),
        ("user_active", False, False),
        ("unavailable", True, False),
        ("user_active", True, True),
        ("not_located", True, True),
    ],
)
async def test_only_affirmative_no_effect_refunds_never_retries(
    desktop, status, attempted, dispatched
):
    controller, backend, ctx, action = desktop
    backend.desktop_transition.side_effect = None
    backend.desktop_transition.return_value = dict(
        status=status, attempted=attempted, dispatched=dispatched
    )
    result = await controller.act(ctx, action)
    assert "next_observation" not in result
    assert controller.store.get_session(action["session_id"]).actions == int(attempted)
    assert result["execution"]["injected"] is False and result["execution"]["released"] is True
    if not attempted:
        assert result["verification"]["blocker"] == status
        assert input_outcome(result) == "not_dispatched"
        reason = (
            "open_app_preflight_refused"
            if action["operation"] == OPEN
            else "focus_preflight_refused"
        )
        assert result["reason"] == ("user_active" if status == "user_active" else reason)
    elif not dispatched:
        assert result["reason"] == "effect_unknown_reconcile_no_replay"
        assert result["execution"]["sent"] is None
    else:
        assert result["status"] == "not_satisfied" and result["execution"]["sent"] is True
        if status == "user_active":
            assert result["verification"]["next_action"] == "wait_for_human"
        if action["operation"] == OPEN:
            assert not result["verification"]["relaunch_permitted"]
    assert await controller.act(ctx, action) == result
    backend.desktop_transition.assert_awaited_once()
    backend.observe_with_map.assert_awaited_once()


@pytest.mark.parametrize("exc", [TimeoutError(), asyncio.CancelledError()])
async def test_lost_worker_reply_is_durably_interrupted_not_a_key_release_failure(desktop, exc):
    controller, backend, ctx, action = desktop
    backend.desktop_transition.side_effect = exc
    if isinstance(exc, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await controller.act(ctx, action)
    else:
        await controller.act(ctx, action)
    replay = await controller.act(ctx, action)
    assert replay["status"] == "interrupted"
    assert replay["execution"]["released"] is True and replay["execution"]["sent"] is None
    assert controller.store.get_session(action["session_id"]).actions == 1
    backend.desktop_transition.assert_awaited_once()


async def test_wrong_binding_or_unoffered_target_never_reaches_worker_or_budget(desktop):
    controller, backend, ctx, action = desktop
    forged = (
        {"desktop_id": "Other.desktop"}
        if action["operation"] == OPEN
        else {"window_choice": "cd" * 16}
    )
    for patch, reason in [
        (forged, "focus_candidate_unavailable"),
        ({"source_revision": 9}, "stale_source_binding"),
        ({"observation_id": "unseen"}, "observation_not_delivered"),
        ({"expect": {"type": "window_gone"}}, "focus_visual_verification_required"),
    ]:
        with pytest.raises(InputBoundaryError, match=reason):
            await controller.act(ctx, {**action, **patch})
    assert controller.store.get_session(action["session_id"]).actions == 0
    backend.desktop_transition.assert_not_awaited()


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("expired", "stale_observation"),
        ("missing_metadata", "focus_full_observation_required"),
        ("disabled", "focus_transition_unavailable"),
    ],
)
async def test_observation_and_adapter_requirements_precede_reservation(desktop, fault, reason):
    controller, backend, ctx, action = desktop
    sid, oid = action["session_id"], action["observation_id"]
    observations = controller._live[sid].observations
    if fault == "expired":
        observations[oid] = replace(observations[oid], captured_at=controller.monotonic() - 3600)
    elif fault == "missing_metadata":
        observations[oid] = replace(observations[oid], frame_metadata=None)
    else:
        backend.desktop_transition = None
    with pytest.raises(InputBoundaryError, match=reason):
        await controller.act(ctx, action)
    assert controller.store.receipt(sid, action["action_id"], canonical_hash(action)) is None
    assert controller.store.get_session(sid).actions == 0


async def test_revoked_budget_after_reservation_persists_no_dispatch(desktop, monkeypatch):
    controller, backend, ctx, action = desktop

    def revoked(*args):
        raise ComputerError("grant_revoked_or_limit")

    monkeypatch.setattr(controller.store, "charge_dispatch", revoked)
    with pytest.raises(InputBoundaryError, match="grant_revoked_or_limit"):
        await controller.act(ctx, action)
    replay = await controller.act(ctx, action)
    assert replay["reason"] == "grant_revoked_or_limit"
    assert input_outcome(replay) == "not_dispatched"
    assert controller.store.get_session(action["session_id"]).actions == 0
    backend.desktop_transition.assert_not_awaited()
