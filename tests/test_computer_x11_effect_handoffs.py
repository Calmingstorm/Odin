"""Post-release evidence through the real attached backend, controller and store."""

from contextlib import asynccontextmanager

import pytest

from src.computer.error_guidance import action_next_step
from src.computer.models import ComputerError
from tests.test_computer_actions_r4 import persisted_receipt
from tests.test_computer_keyboard_grounding_r6 import fixture, raster
from tests.test_computer_post_release_frame_reuse import enable_reuse
from tests.test_computer_sequences_r19 import click, plan


@asynccontextmanager
async def handoff(tmp_path, monkeypatch, *, dialog=False, menu=False, nested=False):
    async with fixture(tmp_path, monkeypatch) as (c, ctx, action, state, calls):
        sid = action["session_id"]
        backend = c._live[sid].backend
        enable_reuse(backend, monkeypatch)

        async def barrier():
            return backend._incarnation_epoch

        monkeypatch.setattr(backend, "_incarnation_barrier", barrier)
        scope = state["binding"]
        scope.update(
            topology={"root": 2},
            window_kind="normal",
            fingerprint="parent",
            window_rect=scope["rect"],
        )
        if dialog:
            chain = [90, 89] if nested else [90]
            scope.update(
                window=91,
                focus_window=91,
                focus_path=[91],
                window_kind="dialog",
                fingerprint="child",
                modal=True,
                modal_kind="safe_application",
                transient_chain=chain,
                transient_processes=[scope["process"]] * len(chain),
            )
        read = backend._read_worker
        state.update(prior="viewable" if menu else "destroyed", popup=menu)

        async def capture(operation, **kwargs):
            reply = await read(operation, **kwargs)
            if operation != "capture":
                return reply
            if kwargs.get("verify_scope") is not None:
                reply["prior_target_state"] = state["prior"]
            windows = [[2, 2], [89, 2]]
            for xid in (90, 91):
                if xid == scope["window"] or (xid == 90 and dialog):
                    windows.append([xid, 2])
                elif calls and not menu and state["prior"] != "destroyed":
                    windows.append([xid, 0 if state["prior"] == "unmapped" else 2])
            if state["popup"]:
                windows.append([92, 2])
            reply["window_inventory"] = {
                "complete": True,
                "root": 2,
                "process": scope["process"],
                "target": scope["window"],
                "windows": windows,
                "menus": [92] if state["popup"] else [],
            }
            return reply

        async def dispatch(request):
            before = state["image"]
            calls.append(request)
            state["image"] = raster(255)
            raw = {"status": "executed", "injected": True, "released": True}
            if menu:
                return raw
            if not dialog:
                # A completely different process takes focus with identical pixels.
                state["image"] = before
                scope.update(process={"pid": 18, "start_ticks": 301})
            target = 90 if dialog else 91
            scope.update(
                window=target,
                focus_window=target,
                focus_path=[target],
                window_kind="dialog" if nested else "normal",
                fingerprint="parent" if dialog else "other-app",
                modal=nested,
                modal_kind="safe_application" if nested else None,
                transient_chain=[89] if nested else [],
                transient_processes=[scope["process"]] if nested else [],
            )
            if state["prior"] == "destroyed":
                backend._incarnation_epoch += 1
                touched = {90, 91} if state.get("replaced") else {91 if dialog else 90}
                backend._incarnation_touched[backend._incarnation_epoch] = frozenset(touched)
            return raw

        monkeypatch.setattr(backend, "_read_worker", capture)
        monkeypatch.setattr(backend, "_input_worker", dispatch)
        observed = await c.observe(ctx, {"session_id": sid, "generation": 1})
        obs = c._live[sid].observations[observed["observation_id"]]
        await c.validate_observation_delivery(ctx, obs.frame_metadata, obs.image_sha256)
        action.update(observation_id=obs.observation_id, source_revision=obs.source.source_revision)
        if dialog:
            assert obs.modal and obs.modal_kind == "safe_application"
            action["expected_modal"] = obs.modal
        action.pop("expect")
        yield c, ctx, action, state, calls, backend


def request_for(binding, mode, expectation):
    step = click("first", 2, 2, expectation)
    if mode == "single":
        return {**binding, **step}
    if mode == "suffix":
        return plan(binding, step, click("never", 3, 3))
    return plan(binding, step)


async def assert_no_replay(c, ctx, request, result, calls):
    assert result["execution"]["released"] is True
    assert request["session_id"] not in c._delivered_observations
    assert await c.act(ctx, request) == persisted_receipt(result)
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["single", "final", "suffix"])
@pytest.mark.parametrize("prior", ["destroyed", "unmapped"])
async def test_confirmed_close_survives_foreign_focus_without_refocus(
    tmp_path, monkeypatch, mode, prior
):
    async with handoff(tmp_path, monkeypatch) as (c, ctx, binding, state, calls, backend):
        state["prior"] = prior
        request = request_for(binding, mode, "window_gone")
        result = await c.act(ctx, request)
        backend.recover_target.assert_not_awaited()
        assert result["next_observation"]["image_bytes"] == raster(128)
        assert result["next_observation"]["source"]["source_revision"] != binding["source_revision"]
        if mode == "single":
            proof = result["verification"]
            assert proof["target_disappeared"] is True
            assert proof["method"] == "native_window_state_after_release"
            assert proof["target_application_matches"] is False
        else:
            assert result["execution"]["verified_steps"] == 1
            steps = result["verification"]["steps"]
            assert steps[0]["status"] == "verified"
            assert steps[0]["verification"]["type"] == "window_gone"
        if mode == "suffix":
            assert result["reason"] == "sequence_sampled_target_changed"
            assert steps[1]["reason"] == "sequence_not_dispatched"
        else:
            assert result["status"] == "verified"
        await assert_no_replay(c, ctx, request, result, calls)


@pytest.mark.parametrize("mode", ["single", "final", "suffix"])
@pytest.mark.parametrize("expectation", ["visual_change", "window_gone"])
async def test_verified_dialog_return_requires_delivery_before_parent_input(
    tmp_path, monkeypatch, mode, expectation
):
    nested = mode == "suffix"
    async with handoff(tmp_path, monkeypatch, dialog=True, nested=nested) as rig:
        c, ctx, binding, state, calls, backend = rig
        if expectation == "window_gone":
            state["prior"] = "unmapped"
        request = request_for(binding, mode, expectation)
        result = await c.act(ctx, request)
        backend.recover_target.assert_not_awaited()
        step = result if mode == "single" else result["verification"]["steps"][0]
        assert step["status"] == "verified"
        assert step["verification"]["native_transition"] == {
            "method": "native_complete_map_inventory_transition",
            "kind": "dialog",
            "appeared": False,
            "returned_to_transient_parent": True,
        }
        view = result["next_observation"]
        assert view["image_bytes"] == raster(255)
        assert view["modal"] != binding["expected_modal"]
        if nested:
            assert view["modal"] and view["modal_kind"] == "safe_application"
            assert result["reason"] == "sequence_sampled_target_changed"
            assert result["execution"]["completed_steps"] == 1
            assert result["verification"]["steps"][1]["status"] == "unavailable"
        else:
            assert result["status"] == "verified" and view["modal"] is None
        assert c.store.get_session(binding["session_id"]).state == "active"
        followup = {**binding, **click("later", 2, 2)}
        followup.update(
            observation_id=view["observation_id"], source_revision=view["source"]["source_revision"]
        )
        if nested:
            followup["expected_modal"] = view["modal"]
        else:
            followup.pop("expected_modal")
        with pytest.raises(ComputerError, match="observation_not_delivered"):
            await c.act(ctx, followup)
        await assert_no_replay(c, ctx, request, result, calls)


@pytest.mark.parametrize("mode", ["single", "suffix"])
@pytest.mark.parametrize("fault", ["replaced", "different_frame", "fingerprint", "epoch"])
async def test_sampled_return_cannot_certify_a_different_checkpoint(
    tmp_path, monkeypatch, mode, fault
):
    async with handoff(tmp_path, monkeypatch, dialog=True) as rig:
        c, ctx, binding, state, calls, backend = rig
        state["replaced"] = fault == "replaced"
        take = backend.take_post_release_frame

        async def recapture(*args, **kwargs):
            # Force a new checkpoint rather than reuse the sampled raster.
            backend._post_release_frame["captured_at"] -= 10
            if fault == "different_frame":
                state["image"] = raster(254)
            elif fault == "fingerprint":
                state["binding"]["fingerprint"] = "sibling"
            elif fault == "epoch":
                backend._incarnation_epoch += 1
                backend._incarnation_touched[backend._incarnation_epoch] = frozenset({90})
            return await take(*args, **kwargs)

        monkeypatch.setattr(backend, "take_post_release_frame", recapture)
        request = request_for(binding, mode, "visual_change")
        result = await c.act(ctx, request)
        step = result if mode == "single" else result["verification"]["steps"][0]
        assert step["status"] in {"executed", "not_satisfied"}
        transition = step["verification"]["native_transition"]
        assert transition["kind"] == "dialog" and transition["appeared"] is False
        assert "returned_to_transient_parent" not in transition
        if mode == "suffix":
            assert result["execution"]["completed_steps"] == 0
            assert result["verification"]["steps"][1]["reason"] == "sequence_not_dispatched"
        await assert_no_replay(c, ctx, request, result, calls)


@pytest.mark.parametrize("mode", ["single", "final", "suffix"])
async def test_hovered_menu_is_observed_not_newly_mapped_or_permission_to_continue(
    tmp_path, monkeypatch, mode
):
    async with handoff(tmp_path, monkeypatch, menu=True) as (c, ctx, binding, _, calls, backend):
        request = request_for(binding, mode, "menu_appeared")
        result = await c.act(ctx, request)
        proof = result["verification"]
        step = result if mode == "single" else proof["steps"][0]
        assert step["status"] == "executed"
        assert step["verification"]["status"] == "observed"
        assert step["verification"]["native_transition"]["appeared"] is False
        assert proof["menu_visible"] and proof["visual_review_required"]
        assert proof["newly_mapped"] is False
        assert "visible menu" in action_next_step(result, result["next_observation"])
        if mode == "suffix":
            assert result["reason"] == "sequence_step_not_verified"
            assert proof["steps"][1]["reason"] == "sequence_not_dispatched"
        else:
            assert result["status"] == "executed"
        if mode == "final":
            assert proof["status"] == "visual_review_required"
            assert result["execution"]["completed_steps"] == 1
            assert result["execution"]["verified_steps"] == 0
        backend.recover_target.assert_not_awaited()
        await assert_no_replay(c, ctx, request, result, calls)


@pytest.mark.parametrize("mode", ["single", "final"])
async def test_menu_lost_before_fallback_view_is_release_evidence_only(tmp_path, monkeypatch, mode):
    async with handoff(tmp_path, monkeypatch, menu=True) as rig:
        c, ctx, binding, state, calls, backend = rig

        take = backend.take_post_release_frame

        async def lost(*args, **kwargs):
            state["popup"] = False
            backend._post_release_frame["captured_at"] -= 10
            return await take(*args, **kwargs)

        monkeypatch.setattr(backend, "take_post_release_frame", lost)
        request = request_for(binding, mode, "menu_appeared")
        result = await c.act(ctx, request)
        step = result if mode == "single" else result["verification"]["steps"][0]
        assert step["verification"]["menu_visible_at_release"] is True
        assert "menu_visible" not in step["verification"]
        assert step["verification"]["status"] == "unavailable"
        assert "visible menu" not in action_next_step(result, result["next_observation"])
        await assert_no_replay(c, ctx, request, result, calls)
