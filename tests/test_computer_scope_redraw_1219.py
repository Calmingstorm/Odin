"""Redraw contracts exercised with real PNGs, no window server or input."""

from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from src.computer.geometry import AffineTransform
from src.computer.grounding import (
    accept_own_ink,
    control_redraw,
    pointer_anchor,
    pointer_target_stable,
)
from src.computer.models import ComputerError
from tests.test_computer_gui_actions_r5 import changed
from tests.test_computer_identity_sequences_r21 import field
from tests.test_computer_sequences_r19 import click, plan, rig

ANCHOR = (120, 70)
# AT-SPI ENABLED, SENSITIVE, SHOWING, VISIBLE.
ACTIONABLE = [8, 24, 25, 30]


def controls(*, surround=False, offset=0, landmark=True, shifted_rule=False, one_rule=False):
    image = Image.new("RGB", (240, 160), "white")
    draw = ImageDraw.Draw(image)
    if surround:
        draw.rectangle((0, 0, 103, 159), fill="gray")
    divider = 104 + shifted_rule
    draw.line((divider, 0, divider, 159), fill="black")
    if landmark:
        right = 120 if one_rule else 123
        draw.rectangle((120 + offset, 67, right + offset, 73), fill="black")
    stream = BytesIO()
    image.save(stream, "PNG")
    return stream.getvalue()


@pytest.mark.parametrize(
    "case",
    ["stationary", "moved", "shifted_rule", "flat", "one_rule", "predispatch", "no_prefix"],
)
def test_pixel_landmark_requires_stationary_glyph_and_divider_after_prefix(case):
    initial = controls(landmark=case != "flat", one_rule=case == "one_rule")
    changed_image = controls(
        surround=True,
        offset=case == "moved",
        landmark=case != "flat",
        shifted_rule=case == "shifted_rule",
        one_rule=case == "one_rule",
    )
    first_image = {"predispatch": changed_image, "no_prefix": None}.get(case, initial)
    diagnostics = {}
    assert pointer_target_stable(
        initial, changed_image, *ANCHOR, plan_start=first_image, diagnostics=diagnostics
    ) is (case == "stationary")
    if case != "stationary":
        assert diagnostics["status"] == "threshold_exceeded"
        assert diagnostics["changed_pixels"] > diagnostics["allowed_changed_pixels"]
        assert bool(diagnostics["center_changed_pixels"]) is (case == "moved")


def observation(*nodes, transform=None):
    return SimpleNamespace(accessibility=nodes, delivered_to_source=transform or AffineTransform())


def native_field(handle="original", **extra):
    return field(handle) | {"states": ACTIONABLE} | extra


@pytest.mark.parametrize(
    "change",
    [
        {"node_identity": "replacement"},
        {"root_identity": "different-root"},
        {"ancestor_identity": "different-parent"},
        {"ancestor_identity": ""},
        {"bounds": {"x": 101, "y": 60, "width": 80, "height": 20}},
        {"states": ACTIONABLE + [5]},
        {"text_complete": False},
        {"capabilities": []},
        {"role": "password text"},
        {"bounds_space": "screen"},
    ],
)
def test_native_redraw_cannot_rebind_a_control(change):
    old = native_field()
    new = native_field("fresh", text="#123456") | change
    assert control_redraw(observation(old), observation(new), *ANCHOR) is False


def test_native_redraw_requires_unique_source_local_identity():
    old = native_field()
    new = native_field("fresh", text="#123456")
    other = native_field("other", node_identity="different-widget")
    elsewhere = old | {"bounds": {"x": 0, "y": 0, "width": 4, "height": 4}}
    assert control_redraw(observation(old, elsewhere), observation(new), *ANCHOR) is False
    assert control_redraw(observation(old), observation(new, other), *ANCHOR) is False
    assert control_redraw(observation(old), observation(), *ANCHOR) is False
    assert control_redraw(observation(), observation(new), *ANCHOR) is False
    assert (
        control_redraw(observation(old), observation(new | {"node_identity": ""}), *ANCHOR) is False
    )


@pytest.mark.parametrize("capabilities,complete", [([], True), (["replace_field"], False)])
def test_unverified_text_does_not_explain_native_redraw(capabilities, complete):
    old = native_field(capabilities=capabilities, text_complete=complete)
    assert control_redraw(observation(old), observation(old | {"text": "new"}), *ANCHOR) is False


def test_native_selection_bounds_round_outward_and_focus_only_is_not_explanatory():
    old = native_field(bounds={"x": 21, "y": 43, "width": 26, "height": 18})
    transform = AffineTransform(a=2, e=2)
    before = observation(old, transform=transform)
    focus_only = observation(old | {"states": ACTIONABLE + [12]}, transform=transform)
    selected = observation(old | {"states": ACTIONABLE + [12, 23]}, transform=transform)
    assert control_redraw(before, focus_only, 15, 25) is None
    assert control_redraw(before, selected, 15, 25) == (10, 21, 24, 31)


@pytest.mark.parametrize(
    "before,after,point,reason",
    [
        (controls(), controls(), (-1, 70), "anchor_out_of_bounds"),
        (controls(), None, ANCHOR, "size_mismatch"),
    ],
)
def test_redraw_invalid_rasters_keep_explicit_diagnostics(before, after, point, reason):
    if after is None:
        stream = BytesIO()
        Image.new("RGB", (22, 22)).save(stream, "PNG")
        after = stream.getvalue()
    diagnostics = {}
    assert not pointer_target_stable(before, after, *point, diagnostics=diagnostics)
    assert diagnostics == {"status": reason}
    with pytest.raises(ComputerError, match="visual_target_unavailable"):
        pointer_target_stable(before, b"not PNG", *point)


def test_edge_anchor_without_room_for_a_landmark_cannot_explain_a_redraw():
    original = controls()
    assert not pointer_target_stable(original, controls(surround=True), 3, 70, plan_start=original)


def test_ink_reference_refuses_a_checkpoint_of_a_different_size():
    stream = BytesIO()
    Image.new("RGB", (22, 22)).save(stream, "PNG")
    with pytest.raises(ComputerError, match="visual_target_unavailable"):
        accept_own_ink(controls(), controls(), stream.getvalue(), [[2, 2], [3, 3]], 1)


def test_region_and_drag_use_the_original_dispatch_anchor():
    assert pointer_anchor({"operation": "drag", "points": [[10, 12], [30, 40]]}) == [10, 12]
    assert pointer_anchor(
        {"operation": "click", "region": {"x": 10, "y": 12, "width": 4, "height": 7}}
    ) == (11, 15)


@pytest.mark.parametrize(
    "scenario,platform,environment,reason",
    [
        ("native", "x11", "existing_session", None),
        ("pixels", "x11", "existing_session", None),
        ("container", "x11", "existing_session", None),
        ("moved", "x11", "existing_session", "sequence_visual_target_changed"),
        ("replaced", "x11", "existing_session", "sequence_visual_target_changed"),
        ("outside", "x11", "existing_session", "sequence_visual_target_changed"),
        ("native-and-surround", "x11", "existing_session", "sequence_visual_target_changed"),
        ("password", "x11", "existing_session", "sequence_visual_target_changed"),
        ("disabled", "x11", "existing_session", "sequence_visual_target_changed"),
        ("unverified", "x11", "existing_session", "sequence_step_not_verified"),
        ("predispatch", "x11", "existing_session", "sequence_visual_target_changed"),
        ("predispatch_native", "x11", "existing_session", "sequence_visual_target_changed"),
        ("scroll", "x11", "existing_session", "sequence_visual_target_changed"),
        ("pixels", "wayland", "existing_session", "sequence_visual_target_changed"),
        ("pixels", "x11", "isolated", "sequence_visual_target_changed"),
    ],
)
async def test_sequence_redraw_requires_verified_safe_prefix(
    tmp_path, monkeypatch, scenario, platform, environment, reason
):
    async with rig(tmp_path, monkeypatch, platform=platform, environment=environment) as values:
        controller, backend, ctx, binding, pixels = values
        native = scenario in ("native", "replaced", "outside", "predispatch_native")
        original_node = native_field(bounds={"x": 105, "y": 58, "width": 35, "height": 24})
        nodes = [original_node] if native else []
        if scenario in {"container", "password", "disabled", "native-and-surround"}:
            target = {
                "container": {"role": "panel"},
                "password": {"role": "password text", "capabilities": [], "text": ""},
                "disabled": {"states": [25, 30], "capabilities": []},
                "native-and-surround": {},
            }[scenario]
            nodes = [original_node | target]
        capture = backend.observe
        serial = 0

        async def observe(**kwargs):
            nonlocal serial
            serial += 1
            return replace(
                await capture(**kwargs),
                accessibility=tuple(
                    node | {"handle": f"capture-{serial}-{i}", "parent": f"parent-{serial}"}
                    for i, node in enumerate(nodes)
                ),
            )

        backend.observe = observe
        pixels["image"] = controls(landmark=not native)
        frame = await controller.observe(
            ctx, {"session_id": binding["session_id"], "generation": 1}
        )
        binding["observation_id"] = frame["observation_id"]
        obs = controller._live[binding["session_id"]].observations[frame["observation_id"]]
        await controller.validate_observation_delivery(ctx, obs.frame_metadata, obs.image_sha256)
        if scenario == "predispatch":
            pixels["image"] = controls(surround=True)
        if scenario == "predispatch_native":
            nodes[0] |= {"text": "already changed"}

        async def perform(payload):
            if len(backend.calls) == 1:
                if native:
                    nodes[0] |= {"text": "after input"}
                    if scenario == "replaced":
                        nodes[0] |= {"node_identity": "other widget"}
                    image = Image.open(BytesIO(controls(landmark=False)))
                    ImageDraw.Draw(image).rectangle((110, 62, 130, 78), fill="black")
                    if scenario == "outside":
                        ImageDraw.Draw(image).rectangle((98, 62, 104, 78), fill="black")
                    stream = BytesIO()
                    image.save(stream, "PNG")
                    pixels["image"] = stream.getvalue()
                else:
                    pixels["image"] = controls(surround=True, offset=scenario == "moved")
                    if scenario == "native-and-surround":
                        nodes[0] |= {"text": "after input"}
            return changed(payload, change=scenario != "unverified")

        backend.hook = perform
        first = click("first", x=200, y=30)
        if scenario == "scroll":
            first |= {"operation": "scroll", "direction": "down", "count": 1}
        request = plan(binding, first, click("later", x=ANCHOR[0], y=ANCHOR[1]))
        result = await controller.act(ctx, request)
        assert len(backend.calls) == (1 if reason else 2)
        assert result.get("reason") == reason
        assert result["execution"]["completed_steps"] == (
            0 if scenario == "unverified" else 1 if reason else 2
        )
        if not reason:
            assert result["status"] == "verified"
        await controller.act(ctx, request)
        assert len(backend.calls) == (1 if reason else 2)
