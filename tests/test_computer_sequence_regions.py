"""Regional postconditions at the controller boundary, using PNGs and a fake backend."""

from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from src.computer.models import ComputerError
from src.computer.runtime.hyprland_backend import HyprlandRuntimeBackend
from src.computer.runtime.wayland_backend import WaylandRuntimeBackend
from src.computer.store import canonical_hash
from src.tools.defs.computer import computer_definitions
from tests.test_computer_gui_actions_r5 import changed
from tests.test_computer_sequences_r19 import click, plan, raster, rig

REGION = {"type": "region_changed", "x": 0, "y": 0, "width": 32, "height": 32}


def type_step():
    return {"action_id": "edit", "operation": "type", "text": "a", "expect": dict(REGION)}


@pytest.mark.parametrize("profile", ["portal", "hyprland"])
@pytest.mark.parametrize("inside", [True, False])
async def test_wayland_type_verifies_only_the_requested_region(
    tmp_path, monkeypatch, profile, inside,
):
    async with rig(tmp_path, monkeypatch, platform="wayland") as (c, b, ctx, binding, state):
        backend = WaylandRuntimeBackend if profile == "portal" else HyprlandRuntimeBackend
        b.input_limits = backend.input_limits
        cfg = SimpleNamespace(platform="wayland", environment="existing_session",
                              wayland_backend=profile)
        tool = next(t for t in computer_definitions(cfg) if t["name"] == "computer_act")
        request = plan(binding, type_step(), click("later", x=180, y=100))
        Draft202012Validator(tool["input_schema"]).validate(request)

        async def edit(payload):
            state["image"] = raster((31, 31, 31, 31) if inside else (32, 32, 32, 32))
            return changed(payload)  # Native whole-frame change in both cases.

        b.hook = edit
        result = await c.act(ctx, request)
        assert b.calls[0]["expected"] == REGION
        step = result["verification"]["steps"][0]
        assert step["verification"]["scope"] == "region_raster_change_only"
        assert step["status"] == ("verified" if inside else "not_satisfied")
        assert len(b.calls) == (2 if inside else 1)
        assert result["execution"]["completed_steps"] == (2 if inside else 0)


@pytest.mark.parametrize("error", [
    "invalid_bounds", "stale_source_binding", "unsupported_postcondition", "sequence_backend_limit",
])
async def test_wayland_region_preflight_rejects_entire_invalid_plan(tmp_path, monkeypatch, error):
    async with rig(tmp_path, monkeypatch, platform="wayland") as (c, b, ctx, binding, _):
        step = type_step()
        if error == "invalid_bounds":
            step["expect"]["x"] = 209  # One pixel beyond the 240-wide delivered image.
        elif error == "stale_source_binding":
            binding["source_revision"] += 1
        elif error == "unsupported_postcondition":
            b.input_limits = {"effect_expectations": ["visual_change"]}
        else:
            step["text"] = "a" * 257
        with pytest.raises(ComputerError, match=error):
            await c.act(ctx, plan(binding, click("first"), step))
        assert not b.calls
        assert c.store.db.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0


@pytest.mark.parametrize("operation", ["drag", "polyline"])
@pytest.mark.parametrize("sequence", [False, True])
@pytest.mark.parametrize("inside", [True, False])
async def test_stroke_region_verdict_controls_dispatch_and_replay(
    tmp_path, monkeypatch, operation, sequence, inside,
):
    async with rig(tmp_path, monkeypatch) as (c, b, ctx, binding, state):
        stroke = {
            "action_id": "line", "operation": operation, "duration": 0.1,
            "points": [[20, 60], [120, 60]], "expect": REGION,
        }
        request = (plan(binding, stroke, click("later", x=180, y=120)) if sequence
                   else {**binding, **stroke})

        async def draw(payload):
            # A changed region off the path must pass. A changed path outside
            # the region must fail, even after a clean, complete dispatch.
            state["image"] = raster((5, 5, 5, 5) if inside else (20, 60, 120, 60))
            return {**changed(payload), "diagnostics": {
                "phase": "complete", "release": "confirmed", "reason": "complete",
                "steps_planned": 5, "steps_completed": 5,
            }}

        b.hook = draw
        result = await c.act(ctx, request)
        expected = "verified" if inside else "not_satisfied"
        assert result["status"] == expected
        if sequence:
            assert result["execution"]["completed_steps"] == (2 if inside else 0)
            assert result["verification"]["steps"][0]["status"] == expected
        stored = c.store.receipt(
            binding["session_id"], request["action_id"], canonical_hash(request)
        )
        step = stored["verification"]["steps"][0] if sequence else stored
        verification = step["verification"]
        assert verification["type"] == "region_changed"
        assert verification["status"] == ("satisfied" if inside else "not_satisfied")
        assert verification["method"] == "delivered_region_pixels_after_release"
        assert verification["scope"] == "region_raster_change_only"
        assert verification["semantic_mark_verified"] is False
        assert bool(verification["path_evidence"]["path_changed_pixels"]) is not inside
        assert "reason" not in verification
        assert await c.act(ctx, request) == {
            k: v for k, v in result.items() if k != "next_observation"
        }
        assert len(b.calls) == (2 if sequence and inside else 1)
