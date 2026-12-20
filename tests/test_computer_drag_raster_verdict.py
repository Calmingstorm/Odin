"""A drag observes a raster delta, not the presence of ink on the drag path."""

import asyncio
import threading
from unittest.mock import AsyncMock

import pytest

from src.computer.controller import ComputerController
from src.computer.models import RequestContext
from src.computer.runtime.backend import LinuxDesktopBackend
from src.computer.runtime.protocol import decode, encode
from src.computer.runtime.worker import Worker
from src.computer.store import ComputerStore
from tests.test_computer_actions_r4 import persisted_receipt
from tests.test_computer_gui_actions_r5 import changed
from tests.test_computer_runtime_grounding_r4 import Desktop
from tests.test_computer_sequences_r19 import click, plan, raster, rig


@pytest.mark.parametrize("sequence", [False, True])
@pytest.mark.parametrize(
    "case, verdict",
    [
        ("off_path", "verified"),
        ("no_change", "not_satisfied"),
        ("unbound", "not_satisfied"),
        ("unmeasured", "executed"),
    ],
)
async def test_visual_drag_preserves_only_the_bound_raster_verdict(
    tmp_path, monkeypatch, sequence, case, verdict
):
    async with rig(tmp_path, monkeypatch) as (controller, backend, ctx, binding, state):

        async def redraw(payload):
            if payload["type"] == "click":
                state["image"] = raster((0, 100, 10, 109))
                return changed(payload)
            if case == "off_path":
                # A slider updates its numeric readout, not the track under the pointer.
                state["image"] = raster((0, 100, 9, 109))
            elif case != "no_change":
                state["image"] = raster((20, 20, 160, 20))
            if case == "unmeasured":
                return {"status": "executed", "released": True, "injected": True}
            return changed(payload, change=case != "no_change", binding=case != "unbound")

        backend.hook = redraw
        drag = {
            "action_id": "slide",
            "operation": "drag",
            "points": [[20, 20], [160, 20]],
            "duration": 0.1,
            "expect": {"type": "visual_change"},
        }
        request = plan(binding, drag, click("later", 210, 145)) if sequence else {**binding, **drag}
        result = await controller.act(ctx, request)
        step = result["verification"]["steps"][0] if sequence else result
        assert step["status"] == verdict
        proof = step["verification"]
        assert proof["type"] == "visual_change" and proof["scope"] == "raster_change_only"
        assert proof["semantic_mark_verified"] is False
        if case == "off_path":
            assert proof["status"] == "satisfied"
            counts = {
                "changed_pixels": 100,
                "path_changed_pixels": 0,
                "outside_path_changed_pixels": 100,
            }
            if sequence:
                assert proof["path_evidence"] == counts
                assert result["execution"]["verified_steps"] == 2
            else:
                assert proof["path_evidence"].items() >= counts.items()
        else:
            assert proof["status"] == ("unavailable" if case == "unmeasured" else "not_satisfied")
            changed_on_path = 0 if case == "no_change" else 141
            assert proof["path_evidence"]["path_changed_pixels"] == changed_on_path
            if sequence:
                assert result["reason"] == "sequence_step_not_verified"
                assert result["execution"]["completed_steps"] == 0
        assert await controller.act(ctx, request) == persisted_receipt(result)
        assert len(backend.calls) == (2 if sequence and case == "off_path" else 1)


@pytest.mark.parametrize("sequence", [False, True], ids=["single", "sequence"])
@pytest.mark.parametrize(
    "change", ["outside-crop", "inside-crop-off-path", "missing", "malformed", "different-scale"]
)
async def test_isolated_drag_verdict_uses_delivered_crop(tmp_path, monkeypatch, sequence, change):
    inside = change == "inside-crop-off-path"

    async def forbidden(*args, **kwargs):
        pytest.fail("isolated drag regression attempted native process launch")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    desktop = Desktop()
    desktop.extent = (1680, 140)
    desktop.window.update(width=1665, height=125)
    pixels = bytearray(1680 * 140 * 3)

    def capture():
        desktop._root_extent = desktop.extent
        return bytes(pixels), *desktop.extent, "RGB"

    def redraw():
        x, y = (100, 90) if inside else (5, 5)
        offset = (y * 1680 + x) * 3
        pixels[offset : offset + 3] = b"\xff" * 3

    desktop._capture = capture
    desktop.after_release = redraw
    # Substitute transport and native I/O, not the adapter or worker verdict.
    worker = object.__new__(Worker)
    worker.desktop, worker.seen, worker.cancelled = desktop, set(), threading.Event()
    dispatched = []

    async def rpc(operation, *, timeout=None, **kwargs):
        if operation == "act":
            dispatched.append(kwargs["action"]["type"])
        request = decode(encode({"id": str(len(worker.seen)), "op": operation, **kwargs}))
        try:
            reply = await asyncio.to_thread(worker.operation, request, -1)
        except Exception as exc:
            pytest.fail(f"worker refused {operation}: {exc!r}")
        if operation == "act" and not reply["receipt"]["injected"]:
            pytest.fail(f"worker declined input: {reply['receipt']}")
        if operation == "act" and kwargs["action"].get("return_visual_sample"):
            if change == "missing":
                del reply["receipt"]["visual_sample"]
            elif change == "malformed":
                reply["receipt"]["visual_sample"]["image"] = "!"
        return decode(encode(reply))

    backend = LinuxDesktopBackend(enabled=True)
    monkeypatch.setattr(backend, "start", AsyncMock())
    monkeypatch.setattr(backend, "startup_descriptor", None)
    monkeypatch.setattr(backend, "_rpc", rpc)
    store = ComputerStore(tmp_path / "db", tmp_path / "evidence")
    controller = ComputerController(store, lambda _: backend, lambda _: True, enabled=True)
    ctx = RequestContext("owner", "channel", "turn", "host")
    try:
        grant = await controller.session(ctx, {"operation": "start", "app": "drawing"})
        binding = {"session_id": grant["session_id"], "generation": 1}
        crop = {"x": 20, "y": 25, "width": 1640, "height": 96}
        observed = await controller.observe(ctx, {**binding, "crop": crop})
        obs = controller._live[grant["session_id"]].observations[observed["observation_id"]]
        assert obs.width < crop["width"] and obs.frame_metadata.public()["crop"] == crop
        await controller.validate_observation_delivery(ctx, obs.frame_metadata, obs.image_sha256)
        binding.update(
            observation_id=obs.observation_id,
            source_id=obs.source.source_id,
            source_revision=obs.source.source_revision,
            consent_generation=obs.source.consent_generation,
        )
        drag = {
            "action_id": "slide", "operation": "drag", "points": [[20, 20], [65, 20]],
            "duration": 0, "expect": {"type": "visual_change"},
        }
        suffix = click("later", 75, 70, "pointer_at")
        suffix["expect"].update(x=75, y=70)
        request = plan(binding, drag, suffix) if sequence else {**binding, **drag}
        if change == "different-scale":
            # Simulate a PNG-budget retry at smaller dimensions for the sample
            # only. A subsequent ordinary capture cannot supply the missing proof.
            from src.computer import render

            original = render.render_frame

            def smaller(*args, **kwargs):
                if "max_size" in kwargs:
                    kwargs["max_size"] = (800, 500)
                return original(*args, **kwargs)

            monkeypatch.setattr(render, "render_frame", smaller)
        result = await controller.act(ctx, request)
        step = result["verification"]["steps"][0] if sequence else result
        assert step["execution"] == {"sent": True, "injected": True, "released": True}
        proof = step["verification"]
        assert proof["semantic_mark_verified"] is False
        if change in {"missing", "malformed", "different-scale"}:
            assert step["status"] == "executed" and proof["status"] == "unavailable"
            assert await controller.act(ctx, request) == persisted_receipt(result)
            assert dispatched == ["polyline"]
            return
        assert step["status"] == ("verified" if inside else "not_satisfied"), step
        if not sequence:
            assert proof["actual"]["before_sha256"] == obs.image_sha256
        path = proof["path_evidence"]
        assert path["path_changed_pixels"] == 0
        assert path["changed_pixels"] == path["outside_path_changed_pixels"]
        assert (path["changed_pixels"] > 0) is inside
        if sequence:
            assert result["execution"]["verified_steps"] == (2 if inside else 0)
        assert await controller.act(ctx, request) == persisted_receipt(result)
        assert dispatched == (["polyline", "click"] if sequence and inside else ["polyline"])
    finally:
        await controller.close()
        store.close()
