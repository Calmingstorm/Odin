"""A drag observes a raster delta, not the presence of ink on the drag path."""

import pytest

from tests.test_computer_actions_r4 import persisted_receipt
from tests.test_computer_gui_actions_r5 import changed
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
