"""Delayed X11 effects with synthetic replies, without contacting a display."""

import asyncio
import base64
from contextlib import asynccontextmanager
from copy import deepcopy
from hashlib import sha256
from io import BytesIO

import pytest
from PIL import Image

from src.computer import controller as control
from src.computer import sequences
from src.computer.models import ComputerError
from src.computer.runtime import x11_attached
from tests.test_computer_keyboard_grounding_r6 import fixture, raster
from tests.test_computer_post_release_frame_reuse import enable_reuse
from tests.test_computer_x11_effect_handoffs import assert_no_replay, handoff, request_for


def record_verification(backend, monkeypatch):
    verify = backend._verify_post_release
    raw = {}

    async def record(action, receipt, *args):
        await verify(action, receipt, *args)
        raw.update(receipt)

    monkeypatch.setattr(backend, "_verify_post_release", record)
    return raw


@asynccontextmanager
async def repaint(tmp_path, monkeypatch, *, kind="visual_change", on_sample):
    async with fixture(tmp_path, monkeypatch) as (controller, ctx, action, state, calls):
        backend = controller._live[action["session_id"]].backend
        enable_reuse(backend, monkeypatch)

        async def barrier():
            return backend._incarnation_epoch

        monkeypatch.setattr(backend, "_incarnation_barrier", barrier)
        input_worker = backend._input_worker
        read_worker = backend._read_worker
        raw = record_verification(backend, monkeypatch)
        samples = []

        async def dispatch(request):
            before = state["image"]
            result = await input_worker(request)
            state["image"] = before
            return result

        async def read(operation, **kwargs):
            reply = await read_worker(operation, **kwargs)
            if operation == "capture" and kwargs.get("verify_scope") is not None:
                samples.append((deepcopy(kwargs), reply))
                await on_sample(len(samples), reply, backend)
            return reply

        monkeypatch.setattr(backend, "_input_worker", dispatch)
        monkeypatch.setattr(backend, "_read_worker", read)
        monkeypatch.setattr(x11_attached, "POST_RELEASE_SETTLE_INTERVAL", 0)
        action.update(operation="key", key="ctrl+shift+n", expect={"type": kind})
        if kind == "region_changed":
            action["expect"].update(x=5, y=5, width=1, height=1)
        result = await controller.act(ctx, action)
        yield controller, ctx, action, result, raw, samples, calls


@pytest.mark.parametrize("kind", ["visual_change", "region_changed"])
async def test_key_repaint_settles_and_delivers_the_measured_frame(tmp_path, monkeypatch, kind):
    async def paint(index, reply, backend):
        if index == 2 and kind == "region_changed":
            with Image.open(BytesIO(raster(128))) as image:
                image.putpixel((2, 2), (255, 255, 255))
                output = BytesIO()
                image.save(output, format="PNG")
                reply["image"] = base64.b64encode(output.getvalue()).decode()
        if index == (2 if kind == "visual_change" else 3):
            reply["image"] = base64.b64encode(raster(255)).decode()

    async with repaint(tmp_path, monkeypatch, kind=kind, on_sample=paint) as rig:
        controller, ctx, action, result, raw, samples, calls = rig
        assert len(samples) == (2 if kind == "visual_change" else 3)
        assert all(sample[0] == samples[0][0] for sample in samples)
        assert result["status"] == "verified"
        assert result["next_observation"]["image_bytes"] == raster(255)
        assert not raw["sampled_target_changed"]
        await assert_no_replay(controller, ctx, action, result, calls)


@pytest.mark.parametrize(
    "fault",
    [
        "first_focus",
        "first_modal",
        "later_focus",
        "later_crop",
        "later_mapping",
        "later_power",
        "later_incarnation",
    ],
)
async def test_repaint_does_not_cross_sampled_identity_changes(tmp_path, monkeypatch, fault):
    async def change(index, reply, backend):
        if index != (1 if fault.startswith("first") else 2):
            return
        if fault in {"first_focus", "later_focus"}:
            reply["input_scope"]["focused"] = False
        elif fault == "first_modal":
            reply["input_scope"].update(modal=True, modal_kind="safe_application")
        else:
            reply["image"] = base64.b64encode(raster(255)).decode()
            if fault == "later_crop":
                reply["crop"] = [0, 0, 2, 2]
            elif fault == "later_mapping":
                reply["delivered_to_source"]["a"] = [3, 1]
            elif fault == "later_power":
                reply["power_status"] = "display_asleep"
            else:
                backend._incarnation_epoch += 1
                backend._incarnation_touched[backend._incarnation_epoch] = frozenset({90})

    async with repaint(tmp_path, monkeypatch, on_sample=change) as rig:
        _, _, _, result, raw, samples, calls = rig
        assert len(samples) == (1 if fault.startswith("first") else 2)
        assert len(calls) == 1
        assert result["status"] != "verified"
        actual = raw["postcondition"]["actual"]
        assert actual["before_sha256"] == actual["after_sha256"]
        assert raw["sampled_target_changed"] is True


async def test_region_does_not_verify_after_focus_returns_from_an_interruption(
    tmp_path, monkeypatch
):
    async def focus_away(index, reply, backend):
        if index == 2:
            reply["input_scope"]["focused"] = False
            # The ordinary observation after settling sees focus restored and
            # the changed region. It may be shown, but not used to verify.
            read = backend._read_worker

            async def focused_again(operation, **kwargs):
                frame = await read(operation, **kwargs)
                if operation == "capture" and not kwargs.get("verify_scope"):
                    frame["image"] = base64.b64encode(raster(255)).decode()
                return frame

            monkeypatch.setattr(backend, "_read_worker", focused_again)

    async with repaint(tmp_path, monkeypatch, kind="region_changed", on_sample=focus_away) as rig:
        _, _, _, result, raw, samples, calls = rig
        assert len(samples) == 2 and len(calls) == 1
        assert raw["postcondition"]["target_application_matches"] is True
        assert raw["post_release_settle_interrupted"] is True
        assert result["status"] != "verified"
        assert result["next_observation"]["image_bytes"] == raster(255)


async def test_repaint_has_independent_count_and_time_bounds(tmp_path, monkeypatch):
    async def unchanged(index, reply, backend):
        pass

    async with repaint(tmp_path, monkeypatch, on_sample=unchanged) as rig:
        _, _, _, result, _, samples, calls = rig
        assert result["status"] == "not_satisfied"
        assert len(samples) == 1 + x11_attached.POST_RELEASE_RESAMPLES
        assert len(calls) == 1

    cancelled = asyncio.Event()

    async def stuck(index, reply, backend):
        if index == 2:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    monkeypatch.setattr(x11_attached, "POST_RELEASE_SETTLE_SECONDS", 0.02)
    async with repaint(tmp_path / "timeout", monkeypatch, on_sample=stuck) as rig:
        _, _, _, result, _, samples, calls = rig
        assert result["status"] == "not_satisfied"
        assert len(samples) == 2
        await asyncio.wait_for(cancelled.wait(), 0.3)
        assert len(calls) == 1


@pytest.mark.parametrize("mode", ["single", "sequence"])
@pytest.mark.parametrize("stall_at", [0, 1, 2], ids=["no_budget", "first_sample", "late_resample"])
async def test_action_deadline_preserves_confirmed_release_during_verification(
    tmp_path, monkeypatch, mode, stall_at
):
    async with handoff(tmp_path, monkeypatch, menu=True) as rig:
        controller, ctx, binding, state, calls, backend = rig
        state["popup"] = False
        module = control if mode == "single" else sequences
        monkeypatch.setattr(module, "action_rpc_seconds", lambda _: 0.1)
        monkeypatch.setattr(x11_attached, "POST_RELEASE_SETTLE_INTERVAL", 0)
        read = backend._read_worker
        samples = []
        cancelled = asyncio.Event()

        async def dispatch(request):
            calls.append(request)
            if stall_at == 0:
                now = controller.monotonic()
                monkeypatch.setattr(controller, "monotonic", lambda: now + 0.2)
            return {"status": "executed", "injected": True, "released": True}

        async def stalled(operation, **kwargs):
            if kwargs.get("verify_scope") is not None:
                samples.append(operation)
                if len(samples) == stall_at:
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cancelled.set()
            return await read(operation, **kwargs)

        monkeypatch.setattr(backend, "_input_worker", dispatch)
        monkeypatch.setattr(backend, "_read_worker", stalled)
        mode_arg = "single" if mode == "single" else "suffix"
        request = request_for(binding, mode_arg, "visual_change")
        result = await asyncio.wait_for(controller.act(ctx, request), 2)
        if stall_at:
            await asyncio.wait_for(cancelled.wait(), 1)
        assert samples == ["capture"] * stall_at
        assert controller.store.get_session(binding["session_id"]).state == "active"
        assert backend._post_release_frame is None
        step = result
        if mode == "sequence":
            step, suffix = result["verification"]["steps"]
            assert suffix["reason"] == "sequence_not_dispatched"
            assert result["execution"]["completed_steps"] == 0
        assert step["status"] == "executed"
        assert step["execution"]["injected"] and step["execution"]["released"]
        assert step["verification"]["status"] == "unavailable"
        assert "actual" not in step["verification"]
        await assert_no_replay(controller, ctx, request, result, calls)


async def test_preflight_refusal_skips_verification_and_preserves_refund(tmp_path, monkeypatch):
    async with fixture(tmp_path, monkeypatch) as (controller, ctx, action, state, calls):
        backend = controller._live[action["session_id"]].backend
        operations = enable_reuse(backend, monkeypatch)

        async def refuse(request):
            calls.append(request)
            return {
                "status": "unavailable",
                "reason": "application_scope_changed",
                "injected": False,
                "released": True,
                "diagnostics": {"phase": "preflight"},
            }

        monkeypatch.setattr(backend, "_input_worker", refuse)
        action.update(operation="key", key="Right")
        result = await controller.act(ctx, action)
        assert result["status"] == "unavailable"
        assert result["execution"]["injected"] is False
        assert operations == ["capture"]  # Only pre-dispatch revalidation.
        assert controller.store.get_session(action["session_id"]).actions == 0
        await assert_no_replay(controller, ctx, action, result, calls)


async def test_first_sample_menu_transition_is_not_replaced_by_later_pixels(tmp_path, monkeypatch):
    async with handoff(tmp_path, monkeypatch, menu=True) as rig:
        controller, ctx, action, state, calls, backend = rig
        state["popup"] = False
        read = backend._read_worker
        raw = record_verification(backend, monkeypatch)
        samples = []

        async def dispatch(request):
            calls.append(request)
            state["popup"] = True
            return {"status": "executed", "released": True, "injected": True}

        async def counted(operation, **kwargs):
            if kwargs.get("verify_scope") is not None:
                samples.append(operation)
            return await read(operation, **kwargs)

        # Capture the before inventory with no visible menu.
        monkeypatch.setattr(backend, "_input_worker", dispatch)
        monkeypatch.setattr(backend, "_read_worker", counted)
        request = request_for(action, "single", "visual_change")
        result = await controller.act(ctx, request)
        assert samples == ["capture"]
        assert raw["postcondition"]["transition"]["appeared"] is True
        assert raw["postcondition"]["transition"]["kind"] == "menu"
        assert raw["postcondition"]["target_state"] == "viewable"
        assert (
            raw["postcondition"]["actual"]["before_sha256"]
            == raw["postcondition"]["actual"]["after_sha256"]
        )
        await assert_no_replay(controller, ctx, request, result, calls)


@asynccontextmanager
async def opening_dialog(tmp_path, monkeypatch, *, animate):
    async with handoff(tmp_path, monkeypatch, menu=True) as rig:
        controller, ctx, action, state, calls, backend = rig
        state["popup"] = False
        state["prior"] = "present"
        parent = deepcopy(state["binding"])
        read = backend._read_worker
        raw = record_verification(backend, monkeypatch)
        samples, ordinary = [], []

        async def dispatch(request):
            calls.append(request)
            state["binding"].update(
                window=91,
                focus_window=91,
                focus_path=[91],
                window_kind="dialog",
                modal=True,
                modal_kind="safe_application",
                transient_chain=[90],
                transient_processes=[parent["process"]],
                rect=[102, 202, 30, 15],
                window_rect=[102, 202, 30, 15],
                fingerprint="opening",
            )
            state["image"] = raster(150)
            # New XID before first capture is allowed, not its later reuse.
            backend._incarnation_epoch += 1
            backend._incarnation_touched[backend._incarnation_epoch] = frozenset({91})
            return {"status": "executed", "released": True, "injected": True}

        async def capture(operation, **kwargs):
            verified = kwargs.get("verify_scope") is not None
            if verified:
                await animate(len(samples) + 1, state, backend)
            reply = await read(operation, **kwargs)
            if operation == "capture" and state["binding"]["window"] == 91:
                reply["window_inventory"]["windows"].append([90, 2])
            if verified:
                samples.append(reply)
            else:
                ordinary.append(operation)
            return reply

        monkeypatch.setattr(backend, "_input_worker", dispatch)
        monkeypatch.setattr(backend, "_read_worker", capture)
        monkeypatch.setattr(x11_attached, "POST_RELEASE_SETTLE_INTERVAL", 0)
        yield controller, ctx, action, state, calls, backend, samples, ordinary, raw


@pytest.mark.parametrize("kind", ["visual_change", "dialog_appeared"])
@pytest.mark.parametrize("mode", ["single", "final", "suffix"])
async def test_new_dialog_delivers_settled_pixels_but_preserves_opening_sample(
    tmp_path, monkeypatch, kind, mode
):
    async def animate(index, state, backend):
        if index == 2:
            state["binding"].update(
                rect=[100, 200, 40, 20], window_rect=[100, 200, 40, 20], fingerprint="settled"
            )
        if index == 3:
            state["image"] = raster(255)

    async with opening_dialog(tmp_path, monkeypatch, animate=animate) as rig:
        controller, ctx, action, state, calls, backend, samples, ordinary, raw = rig
        request = request_for(action, mode, kind)
        result = await controller.act(ctx, request)
        step = result if mode == "single" else result["verification"]["steps"][0]
        assert step["status"] == "verified"
        assert raw["postcondition"]["transition"]["appeared"] is True
        assert raw["postcondition"]["actual"]["after_sha256"] == sha256(raster(150)).hexdigest()
        assert raw["sampled_target_changed"] is True
        assert "post_release_settle_interrupted" not in raw
        assert len(samples) == 4 and ordinary == ["capture", "scope"]
        assert len(calls) == 1
        backend.recover_target.assert_not_awaited()
        if mode == "suffix":
            assert result["reason"] == "sequence_sampled_target_changed"
            assert result["verification"]["steps"][1]["reason"] == "sequence_not_dispatched"
            # Existing batch pause policy is stricter than the single-action path.
            assert controller.store.get_session(action["session_id"]).state == "paused"
            await assert_no_replay(controller, ctx, request, result, calls)
            return

        view = result["next_observation"]
        assert view["image_bytes"] == raster(255)
        assert view["modal"] and view["modal_kind"] == "safe_application"
        create = request_for(action, "single", "visual_change")
        create.update(
            action_id="create",
            observation_id=view["observation_id"],
            source_revision=view["source"]["source_revision"],
            expected_modal=view["modal"],
        )
        with pytest.raises(ComputerError, match="observation_not_delivered"):
            await controller.act(ctx, create)
        await assert_no_replay(controller, ctx, request, result, calls)

        if mode == "single":
            obs = controller._live[action["session_id"]].observations[view["observation_id"]]
            await controller.validate_observation_delivery(
                ctx, obs.frame_metadata, obs.image_sha256
            )
            output = BytesIO()
            Image.new("RGB", (20, 10), "white").save(output, format="PNG")
            state["image"] = output.getvalue()
            with pytest.raises(ComputerError, match="visual_target_changed"):
                await controller.act(ctx, create)
            assert len(calls) == 1


@pytest.mark.parametrize("fault", ["focus_child", "same_process_focus", "unsafe", "incarnation"])
async def test_dialog_settle_cannot_hide_sampled_interruption(tmp_path, monkeypatch, fault):
    async def animate(index, state, backend):
        if index != 2:
            return
        if fault == "incarnation":
            backend._incarnation_epoch += 1
            backend._incarnation_touched[backend._incarnation_epoch] = frozenset({91})
        elif fault == "unsafe":
            state["binding"]["modal_kind"] = "security_prompt"
        elif fault == "same_process_focus":
            state["binding"].update(window=90, focus_window=90, focus_path=[90])
        else:
            state["binding"].update(focus_window=93, focus_path=[93, 91])

    async with opening_dialog(tmp_path, monkeypatch, animate=animate) as rig:
        controller, ctx, action, state, calls, backend, samples, ordinary, raw = rig
        take = backend.take_post_release_frame

        async def returned_focus(*args, **kwargs):
            assert backend._post_release_frame is None
            state["binding"].update(deepcopy(samples[0]["input_scope"]))
            state["image"] = raster(255)
            return await take(*args, **kwargs)

        monkeypatch.setattr(backend, "take_post_release_frame", returned_focus)
        request = request_for(action, "suffix", "dialog_appeared")
        result = await controller.act(ctx, request)
        step = result["verification"]["steps"][0]
        assert step["status"] != "verified"
        assert step["verification"]["native_transition"]["appeared"] is True
        assert result["verification"]["steps"][1]["reason"] == "sequence_not_dispatched"
        assert raw["postcondition"]["actual"]["after_sha256"] == sha256(raster(150)).hexdigest()
        assert raw["sampled_target_changed"] is True
        assert raw["post_release_settle_interrupted"] is True
        assert len(samples) == 2 and "scope" not in ordinary
        assert controller.store.get_session(action["session_id"]).state == "paused"
        await assert_no_replay(controller, ctx, request, result, calls)


async def test_click_can_dispatch_on_delivered_stable_dialog(tmp_path, monkeypatch):
    async def animate(index, state, backend):
        if index == 2:
            state["image"] = raster(255)

    async with opening_dialog(tmp_path, monkeypatch, animate=animate) as rig:
        controller, ctx, action, state, calls, backend, *_ = rig
        result = await controller.act(ctx, request_for(action, "single", "dialog_appeared"))
        view = result["next_observation"]
        obs = controller._live[action["session_id"]].observations[view["observation_id"]]
        await controller.validate_observation_delivery(ctx, obs.frame_metadata, obs.image_sha256)

        async def create_click(request):
            calls.append(request)
            assert request["scope"] == state["binding"]
            state["image"] = raster(0)
            return {"status": "executed", "released": True, "injected": True}

        monkeypatch.setattr(backend, "_input_worker", create_click)
        create = request_for(action, "single", "visual_change")
        create.update(
            action_id="create",
            observation_id=view["observation_id"],
            source_revision=view["source"]["source_revision"],
            expected_modal=view["modal"],
        )
        result = await controller.act(ctx, create)
        assert result["status"] == "verified"
        assert len(calls) == 2


@pytest.mark.parametrize("stall", [False, True])
async def test_dialog_settle_is_bounded_and_discards_unsettled_raster(tmp_path, monkeypatch, stall):
    cancelled = asyncio.Event()

    async def animate(index, state, backend):
        if index == 2 and stall:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        if index > 1:
            state["image"] = raster(150 + index)

    async with opening_dialog(tmp_path, monkeypatch, animate=animate) as rig:
        controller, ctx, action, state, calls, backend, samples, ordinary, raw = rig
        if stall:
            monkeypatch.setattr(x11_attached, "POST_RELEASE_DIALOG_SETTLE_SECONDS", 0.02)
        take = backend.take_post_release_frame

        async def fresh(*args, **kwargs):
            assert backend._post_release_frame is None
            state["image"] = raster(255)
            return await take(*args, **kwargs)

        monkeypatch.setattr(backend, "take_post_release_frame", fresh)
        request = request_for(action, "single", "dialog_appeared")
        result = await controller.act(ctx, request)
        if stall:
            await asyncio.wait_for(cancelled.wait(), 0.3)
        assert len(samples) == (1 if stall else 1 + x11_attached.POST_RELEASE_RESAMPLES)
        assert ordinary == ["capture", "capture"]
        assert result["status"] == "verified"
        assert result["next_observation"]["image_bytes"] == raster(255)
        assert raw["postcondition"]["actual"]["after_sha256"] == sha256(raster(150)).hexdigest()
        assert raw["sampled_target_changed"] is True
        await assert_no_replay(controller, ctx, request, result, calls)


@pytest.mark.parametrize("mode", ["single", "final", "suffix"])
@pytest.mark.parametrize(
    "handoff_at,initial,terminal",
    [
        (1, "present", "destroyed"),
        (1, "present", "unmapped"),
        (1, "unavailable", "unmapped"),
        (2, "present", "unmapped"),
    ],
)
async def test_window_gone_settles_original_client_before_recovery(
    tmp_path, monkeypatch, mode, handoff_at, initial, terminal
):
    async with handoff(tmp_path, monkeypatch) as rig:
        controller, ctx, binding, state, calls, backend = rig
        original = deepcopy(state["binding"])
        state["prior"] = initial
        capture = backend._read_worker
        samples = []

        async def delayed(operation, **kwargs):
            reply = await capture(operation, **kwargs)
            if kwargs.get("verify_scope") is None:
                return reply
            samples.append(deepcopy(kwargs["verify_scope"]))
            index = len(samples)
            if index < handoff_at:
                reply["input_scope"] = original
            elif index == 2:
                # The WM frame is hidden, but the client itself is still mapped.
                reply.update(
                    input_scope=None,
                    input_scope_reason="no_focused_application",
                    prior_target_state="unviewable",
                )
            elif index == 3:
                reply["prior_target_state"] = terminal
                state["image"] = raster(255)
                reply["image"] = base64.b64encode(state["image"]).decode()
            if terminal == "destroyed" and index == 1:
                # A structure event can race the first native read. A subsequent
                # BadWindow is proof; an unmap of a reused XID would not be.
                backend._incarnation_epoch += 1
                backend._incarnation_touched[backend._incarnation_epoch] = {original["window"]}
            return reply

        monkeypatch.setattr(backend, "_read_worker", delayed)
        monkeypatch.setattr(x11_attached, "POST_RELEASE_SETTLE_INTERVAL", 0)
        request = request_for(binding, mode, "window_gone")
        result = await controller.act(ctx, request)
        assert samples == [original] * 3
        backend.recover_target.assert_not_awaited()
        step = result if mode == "single" else result["verification"]["steps"][0]
        assert step["status"] == "verified"
        assert step["verification"]["method"] == "native_window_state_after_release"
        assert step["verification"]["target_disappeared"] is True
        assert step["verification"]["target_state"] == terminal
        assert result["next_observation"]["image_bytes"] == raster(255)
        if mode == "suffix":
            assert result["verification"]["steps"][1]["reason"] == "sequence_not_dispatched"
        await assert_no_replay(controller, ctx, request, result, calls)


@pytest.mark.parametrize(
    "fault",
    [
        "present",
        "unviewable",
        "unavailable",
        "replaced",
        "reuse",
        "mapping",
        "first_mapping",
        "first_reuse",
    ],
)
async def test_window_gone_never_infers_close_from_foreign_focus(tmp_path, monkeypatch, fault):
    async with handoff(tmp_path, monkeypatch) as rig:
        controller, ctx, binding, state, calls, backend = rig
        state["prior"] = "present"
        capture = backend._read_worker
        events = []

        async def pending(operation, **kwargs):
            reply = await capture(operation, **kwargs)
            if kwargs.get("verify_scope") is None:
                return reply
            events.append("sample")
            if fault == "first_mapping":
                reply["prior_target_state"] = "destroyed"
                reply["delivered_to_source"]["a"] = [3, 1]
            elif len(events) == 1 and fault in {"reuse", "first_reuse"}:
                backend._incarnation_epoch += 1
                backend._incarnation_touched[backend._incarnation_epoch] = {90}
                if fault == "first_reuse":
                    reply["prior_target_state"] = "unmapped"
            if len(events) >= 2:
                reply["prior_target_state"] = fault
                if fault in {"reuse", "mapping"}:
                    reply["prior_target_state"] = "unmapped"
                if fault == "mapping":
                    reply["delivered_to_source"]["a"] = [3, 1]
            return reply

        async def recover(*args):
            events.append("recover")
            return {"status": "target_changed", "focus_requested": False, "attempts": 0}

        monkeypatch.setattr(backend, "_read_worker", pending)
        monkeypatch.setattr(backend.recover_target, "side_effect", recover)
        monkeypatch.setattr(x11_attached, "POST_RELEASE_SETTLE_INTERVAL", 0)
        request = request_for(binding, "single", "window_gone")
        result = await controller.act(ctx, request)
        count = 1 + x11_attached.POST_RELEASE_RESAMPLES
        if fault.startswith("first_"):
            count = 1
        elif fault in {"replaced", "reuse", "mapping"}:
            count = 2
        assert events == ["sample"] * count + ["recover"]
        assert result["status"] != "verified"
        assert result["verification"].get("target_disappeared") is not True
        assert result["verification"].get("method") != "raster_digest_after_release"
        if fault in {"present", "unviewable"}:
            assert result["verification"]["method"] == "native_window_state_after_release"
            assert result["verification"]["target_disappeared"] is False
        await assert_no_replay(controller, ctx, request, result, calls)


@pytest.mark.parametrize("kind", ["window_gone", "visual_change"])
@pytest.mark.parametrize("terminal_state", ["unmapped", "destroyed"])
@pytest.mark.parametrize("initial_state", ["present", "unavailable"])
async def test_save_as_dialog_disappears_only_on_a_later_sample(
    tmp_path, monkeypatch, kind, terminal_state, initial_state
):
    async with handoff(tmp_path, monkeypatch, dialog=True) as rig:
        controller, ctx, action, state, calls, backend = rig
        state["prior"] = initial_state
        dispatch = backend._input_worker
        capture = backend._read_worker
        actuated = []
        samples = []

        async def start(request):
            actuated.append(request)
            return {"status": "executed", "released": True, "injected": True}

        async def delayed(operation, **kwargs):
            if operation == "capture" and kwargs.get("verify_scope") is not None:
                samples.append(state["prior"])
                if len(samples) == 2:
                    state["prior"] = terminal_state
                    await dispatch(actuated[0])  # Apply the previously dispatched fake effect.
            return await capture(operation, **kwargs)

        monkeypatch.setattr(backend, "_input_worker", start)
        monkeypatch.setattr(backend, "_read_worker", delayed)
        monkeypatch.setattr(x11_attached, "POST_RELEASE_SETTLE_INTERVAL", 0)
        request = request_for(action, "single", kind)
        result = await controller.act(ctx, request)
        assert samples == [initial_state, initial_state]
        assert len(actuated) == 1
        assert result["status"] == "verified"
        assert result["verification"]["native_transition"]["returned_to_transient_parent"]
        if kind == "window_gone":
            assert result["verification"]["method"] == "native_window_state_after_release"
            assert result["verification"]["target_disappeared"]
        assert not result["next_observation"]["modal"]
        await assert_no_replay(controller, ctx, request, result, calls)
