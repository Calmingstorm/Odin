"""Delayed X11 effects with synthetic replies, without contacting a display."""

import asyncio
import base64
from contextlib import asynccontextmanager
from copy import deepcopy

import pytest

from src.computer.runtime import x11_attached
from tests.test_computer_keyboard_grounding_r6 import fixture, raster
from tests.test_computer_post_release_frame_reuse import enable_reuse
from tests.test_computer_x11_effect_handoffs import assert_no_replay, handoff, request_for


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
        act = backend.act
        samples, raw = [], {}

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

        async def record(payload):
            raw.update(await act(payload))
            return raw

        monkeypatch.setattr(backend, "_input_worker", dispatch)
        monkeypatch.setattr(backend, "_read_worker", read)
        monkeypatch.setattr(backend, "act", record)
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
            from io import BytesIO

            from PIL import Image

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


@pytest.mark.parametrize("fault", ["first_focus", "first_modal", "later_focus", "later_crop",
                                   "later_mapping", "later_power", "later_incarnation"])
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


async def test_first_sample_menu_transition_is_not_replaced_by_later_pixels(tmp_path, monkeypatch):
    async with handoff(tmp_path, monkeypatch, menu=True) as rig:
        controller, ctx, action, state, calls, backend = rig
        state["popup"] = False
        read = backend._read_worker
        act = backend.act
        samples, raw = [], {}

        async def dispatch(request):
            calls.append(request)
            state["popup"] = True
            return {"status": "executed", "released": True, "injected": True}

        async def counted(operation, **kwargs):
            if kwargs.get("verify_scope") is not None:
                samples.append(operation)
            return await read(operation, **kwargs)

        async def record(payload):
            raw.update(await act(payload))
            return raw

        # Capture the before inventory with no visible menu.
        monkeypatch.setattr(backend, "_input_worker", dispatch)
        monkeypatch.setattr(backend, "_read_worker", counted)
        monkeypatch.setattr(backend, "act", record)
        request = request_for(action, "single", "visual_change")
        result = await controller.act(ctx, request)
        assert samples == ["capture"]
        assert raw["postcondition"]["transition"]["appeared"] is True
        assert raw["postcondition"]["transition"]["kind"] == "menu"
        assert raw["postcondition"]["target_state"] == "viewable"
        assert raw["postcondition"]["actual"]["before_sha256"] == (
            raw["postcondition"]["actual"]["after_sha256"]
        )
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
