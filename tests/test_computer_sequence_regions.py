"""Regional postconditions at the controller boundary, using PNGs and a fake backend."""

from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from src.computer.models import ComputerError
from src.computer.runtime.hyprland_backend import HyprlandRuntimeBackend
from src.computer.runtime.wayland_backend import WaylandRuntimeBackend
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
