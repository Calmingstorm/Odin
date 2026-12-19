"""Native-pixel detail navigation and BOX v1 with a fake X11 transport."""

import base64
from contextlib import asynccontextmanager
from dataclasses import replace
from fractions import Fraction
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from src.computer import render
from src.computer.geometry import (
    AffineTransform,
    GeometryError,
    crop_transform,
    delivered_crop_to_source,
)
from src.computer.integration import ComputerIntegration
from src.computer.models import ComputerError
from src.computer.render import render_frame
from src.computer.vision import FrameCrop, VisionError, frame_summary, observation_image
from tests.test_computer_keyboard_grounding_r6 import fixture
from tests.test_computer_render import decode, rendered, source


@pytest.mark.parametrize(
    "rotation,expected",
    [(0, (12, 22, 4, 5)), (90, (14, 23, 6, 4)), (180, (19, 20, 4, 5)), (270, (15, 20, 6, 4))],
)
def test_detail_edges_round_outward_after_rotation_and_crop_translation(rotation, expected):
    size = (6, 8) if rotation in (90, 270) else (8, 6)
    affine = crop_transform(11, 19, 13, 9, *size, rotation)
    assert delivered_crop_to_source((1, 2, 2, 3), affine, size, (30, 40)) == expected


def test_outward_crop_does_not_lose_sub_float_edges_or_off_diagonal_extrema():
    epsilon = Fraction(1, 2**60)
    affine = AffineTransform(c=epsilon, f=-epsilon)
    assert delivered_crop_to_source((3, 3, 1, 1), affine, (10, 10), (10, 10)) == (3, 2, 2, 2)
    # x increases while y decreases in the first row of this affine, so
    # restricting the bounding box to the diagonal would lose source pixels.
    shear = AffineTransform(a=1, b=-2, c=10, d=1, e=1)
    assert delivered_crop_to_source((2, 3, 4, 3), shear, (10, 10), (20, 20)) == (0, 5, 10, 7)


@pytest.mark.parametrize(
    "rect,transform,reason",
    [
        ((True, 0, 1, 1), AffineTransform(), "outside_delivered_image"),
        ((9, 0, 2, 1), AffineTransform(), "outside_delivered_image"),
        ((0, 0, 1, 1), None, "invalid_capture_transform"),
        ((0, 0, 1, 1), AffineTransform(c=-Fraction(1, 2)), "outside_source"),
        ((9, 9, 1, 1), AffineTransform(f=Fraction(1, 2)), "outside_source"),
    ],
)
def test_outside_detail_edges_are_refused_not_clipped(rect, transform, reason):
    with pytest.raises(GeometryError, match=reason):
        delivered_crop_to_source(rect, transform, (10, 10), (10, 10))


def test_box_keeps_subpixel_contrast_instead_of_aliasing_checkerboard():
    colors = [0, 255, 0, 255, 255, 0, 255, 0] * 2
    image = rendered(
        bytes(c for v in colors for c in (v, v, v)), source(4, 4), mode="RGB", max_size=(2, 2)
    )
    with decode(image) as png:
        assert png.tobytes() == bytes([128] * 12)


def test_box_uses_premultiplied_alpha_but_never_changes_one_to_one_detail_bytes():
    transparent = (255, 0, 0, 0)
    opaque = (0, 0, 255, 255)
    pixels = bytes((*transparent, *opaque, *transparent, *opaque))
    overview = rendered(pixels, source(2, 2), mode="RGBA", max_size=(1, 1))
    with decode(overview) as png:
        assert png.getpixel((0, 0)) == (0, 0, 255, 128)
    detail = rendered(pixels, source(2, 2), mode="RGBA", crop=FrameCrop(0, 1, 2, 1), rotation=90)
    with decode(detail) as png:
        assert png.size == (1, 2)
        assert png.tobytes() == bytes((*transparent, *opaque))
    meta = detail.metadata
    legacy = replace(meta, raster_version=None)
    assert "raster_version" not in frame_summary(observation_image(detail.png, legacy))
    assert frame_summary(observation_image(detail.png, meta))["raster_version"] == "box-v1"
    assert meta.binding != legacy.binding
    with pytest.raises(VisionError, match="raster version"):
        replace(meta, raster_version="nearest-v0")


def test_renderer_reports_availability_when_pillow_is_present():
    assert render.renderer_available()


def test_renderer_refuses_aspect_ratio_that_cannot_fit_positive_dimensions():
    with pytest.raises(render.RenderError, match="aspect_ratio_cannot_fit_delivered_bounds"):
        rendered(b"abc" * 8, source(8, 1), mode="RGB", max_size=(1, 1))


def test_budget_retry_that_would_erase_short_axis_refuses(monkeypatch):
    monkeypatch.setattr(render, "MAX_PNG_BYTES", 1)
    with pytest.raises(render.RenderError, match="aspect_ratio_cannot_fit_png_budget"):
        rendered(b"abc" * 16, source(16, 1), mode="RGB", max_size=(9, 1))


@asynccontextmanager
async def detail_rig(tmp_path, monkeypatch, *, incarnation=7, **kwargs):
    async with fixture(tmp_path, monkeypatch, **kwargs) as (controller, ctx, action, state, calls):
        sid = action["session_id"]
        live = controller._live[sid]
        backend = live.backend
        original = live.observations[action["observation_id"]]
        scope = state["binding"]
        # Nonzero (including negative) desktop origin is private. Native scope has
        # already intersected the window with the selected monitor.
        scope.update(
            window_kind="normal",
            rect=[-97, 204, 23, 11],
            window_rect=[-97, 204, 23, 11],
            source_origin=[-100, 200],
            source_rect=[-100, 200, 40, 20],
        )
        backend._incarnation_epoch = incarnation
        monkeypatch.setattr(backend, "_incarnation_barrier", AsyncMock(return_value=incarnation))
        read = backend._read_worker
        captures = []
        marker = state["image"]

        async def capture(operation, **opts):
            reply = await read(operation, **opts)
            if operation not in {"capture", "capture_map"}:
                return reply
            rect = opts.get("crop")
            captures.append((operation, opts["selected"]["name"], rect))
            pixels = bytes(
                v
                for y in range(20)
                for x in range(40)
                for v in (x, y, 19 if state["image"] == marker else 230)
            )
            frame = render_frame(
                pixels,
                original.source,
                mode="RGB",
                observation_id="worker",
                session_id="worker",
                generation=1,
                captured_monotonic_ns=1,
                crop=FrameCrop(**rect) if rect else None,
                max_size=(40, 20) if rect else (13, 10),
            )
            m = frame.metadata
            reply.update(
                width=m.width,
                height=m.height,
                resize_scale=m.resize_scale,
                raster_version=m.raster_version,
                delivered_to_source=m.delivered_to_source.public(),
                crop=[rect[k] for k in ("x", "y", "width", "height")] if rect else None,
                image=base64.b64encode(frame.png).decode(),
            )
            return reply

        monkeypatch.setattr(backend, "_read_worker", capture)
        overview = await controller.observe(
            ctx, {"session_id": sid, "generation": 1, "source_id": original.source.source_id}
        )
        await deliver(controller, ctx, overview)
        # Neither detail nor return-to-overview may implicitly follow focus.
        follow = AsyncMock(side_effect=AssertionError("must remain on the bound source"))
        monkeypatch.setattr(backend, "follow_focus", follow)
        assert not calls
        yield controller, ctx, action, state, backend, overview, captures, calls


async def deliver(controller, ctx, view):
    obs = controller._live[view["session_id"]].observations[view["observation_id"]]
    await controller.validate_observation_delivery(ctx, obs.frame_metadata, obs.image_sha256)


def detail_request(view, **options):
    return {
        "session_id": view["session_id"],
        "generation": view["generation"],
        "detail": {"observation_id": view["observation_id"], **options},
    }


def region(x=2, y=1, width=3, height=2):
    return {"x": x, "y": y, "width": width, "height": height}


@pytest.mark.parametrize(
    "options,overrides",
    [
        ({}, {}),
        ({"preset": "focused_window", "region": region()}, {}),
        ({"preset": "arbitrary_window"}, {}),
        ({"region": region(), "observation_id": ""}, {}),
        ({"region": region()}, {"source_id": "another"}),
        ({"preset": "focused_window"}, {"crop": region()}),
        *[
            ({"region": region()}, {"image_detail": bad})
            for bad in (None, False, [], "low", "HIGH")
        ],
    ],
)
async def test_conflicting_or_incomplete_detail_requests_do_not_capture(
    tmp_path,
    monkeypatch,
    options,
    overrides,
):
    async with detail_rig(tmp_path, monkeypatch) as (c, ctx, _, _, _, base, reads, calls):
        with pytest.raises(ComputerError, match="invalid_arguments"):
            await c.observe(ctx, detail_request(base, **options) | overrides)
        assert reads == [("capture_map", "fixture", None)]
        assert not calls


@pytest.mark.parametrize("kind", ["superseded", "undelivered", "expired"])
async def test_only_latest_delivered_fresh_view_can_anchor_detail(tmp_path, monkeypatch, kind):
    async with detail_rig(tmp_path, monkeypatch) as (c, ctx, _, _, _, base, reads, calls):
        sid = base["session_id"]
        if kind == "expired":
            old = c._live[sid].observations[base["observation_id"]]
            c._live[sid].observations[base["observation_id"]] = replace(
                old, captured_at=old.captured_at - 3600
            )
        else:
            fresh = await c.observe(
                ctx, {"session_id": sid, "generation": 1, "source_id": base["source"]["source_id"]}
            )
            if kind == "undelivered":
                base = fresh
            else:
                await deliver(c, ctx, fresh)
        previous = list(reads)
        with pytest.raises(ComputerError, match="stale_observation"):
            await c.observe(ctx, detail_request(base, region=region()))
        assert reads == previous
        assert not calls


async def test_crop_preset_requires_native_focus_evidence_but_region_can_use_capture_binding(
    tmp_path,
    monkeypatch,
):
    async with detail_rig(tmp_path, monkeypatch, incarnation=None) as (
        c,
        ctx,
        _,
        _,
        backend,
        base,
        reads,
        calls,
    ):
        with pytest.raises(ComputerError, match="detail_focused_window_unavailable"):
            await c.observe(ctx, detail_request(base, preset="focused_window"))
        assert reads == [("capture_map", "fixture", None)]
        with pytest.raises(ComputerError, match="detail_focused_window_unavailable"):
            await backend.observe_detail(backend._frame.source)
        with pytest.raises(ComputerError, match="invalid_bounds"):
            await c.observe(ctx, detail_request(base, region=region(x=12)))
        assert (await c.observe(ctx, detail_request(base, region=region())))["width"] == 10
        assert not calls


@pytest.mark.parametrize(
    "environment,platform", [("isolated", "x11"), ("existing_session", "wayland")]
)
async def test_detail_requires_attached_x11(tmp_path, monkeypatch, environment, platform):
    async with detail_rig(tmp_path, monkeypatch, environment=environment, platform=platform) as (
        c,
        ctx,
        _,
        _,
        _,
        base,
        reads,
        calls,
    ):
        previous = list(reads)
        with pytest.raises(ComputerError, match="unsupported_operation"):
            await c.observe(ctx, detail_request(base, region=region()))
        assert reads == previous
        assert not calls


@pytest.mark.parametrize("change", ["selected_binding", "incarnation", "focus", "source_extent"])
async def test_detail_never_returns_pixels_after_selected_source_or_native_identity_changes(
    tmp_path,
    monkeypatch,
    change,
):
    async with detail_rig(tmp_path, monkeypatch) as (c, ctx, _, _, backend, base, reads, calls):
        read = backend._read_worker
        if change == "selected_binding":
            # Invalidate the underlying source without publishing another controller view.
            await backend.select_source(base["source"]["source_id"])

        async def changed(operation, **opts):
            reply = await read(operation, **opts)
            assert operation == "capture_map" and opts.get("crop") is not None
            if change == "incarnation":
                backend._incarnation_epoch += 1
                backend._incarnation_touched[backend._incarnation_epoch] = {90}
                backend._incarnation_barrier.return_value = backend._incarnation_epoch
            elif change == "focus":
                reply["input_scope"]["window"] = 91
            elif change == "source_extent":
                reply["source_width"] += 1
            return reply

        monkeypatch.setattr(backend, "_read_worker", changed)
        with pytest.raises(ComputerError, match="stale_source_binding"):
            await c.observe(ctx, detail_request(base, preset="focused_window"))
        assert len(reads) == (1 if change == "selected_binding" else 2)
        assert not calls
        with pytest.raises(ComputerError, match="stale_observation"):
            await c.observe(ctx, detail_request(base, preset="focused_window"))


@pytest.mark.parametrize("scope_override", [{"window_kind": "menu"}, {"source_origin": [0, 0]}])
async def test_focused_preset_refuses_unqualified_window_or_inconsistent_monitor_geometry(
    tmp_path,
    monkeypatch,
    scope_override,
):
    async with detail_rig(tmp_path, monkeypatch) as (c, ctx, _, state, _, base, reads, calls):
        state["binding"].update(scope_override)
        current = await c.observe(
            ctx,
            {
                "session_id": base["session_id"],
                "generation": 1,
                "source_id": base["source"]["source_id"],
            },
        )
        await deliver(c, ctx, current)
        previous = list(reads)
        with pytest.raises(ComputerError, match="detail_focused_window_unavailable"):
            await c.observe(ctx, detail_request(current, preset="focused_window"))
        assert reads == previous
        assert not calls


async def test_detail_controller_refuses_adapter_reply_without_fresh_crop_binding(
    tmp_path, monkeypatch
):
    async with detail_rig(tmp_path, monkeypatch) as (c, ctx, _, _, backend, base, _, calls):
        # A faulty adapter returns its original full view instead of a detail.
        monkeypatch.setattr(backend, "observe_detail", AsyncMock(return_value=backend._frame))
        with pytest.raises(ComputerError, match="stale_source_binding"):
            await c.observe(ctx, detail_request(base, preset="focused_window"))
        assert not calls


async def test_detail_controller_rejects_source_edge_rounding_outside_binding(
    tmp_path, monkeypatch
):
    async with detail_rig(tmp_path, monkeypatch) as (c, ctx, _, _, _, base, _, calls):
        # Corrupt adapter provenance: its claimed transform extends below the source.
        live = c._live[base["session_id"]]
        oid = base["observation_id"]
        live.observations[oid] = replace(
            live.observations[oid], delivered_to_source=AffineTransform(f=20)
        )
        with pytest.raises(ComputerError, match="invalid_bounds"):
            await c.observe(ctx, detail_request(base, region=region()))
        assert not calls


async def test_legacy_preflight_raster_cannot_authorize_action_on_box_detail(tmp_path, monkeypatch):
    async with detail_rig(tmp_path, monkeypatch) as (c, ctx, action, _, backend, base, _, calls):
        crop = await c.observe(ctx, detail_request(base, region=region()))
        await deliver(c, ctx, crop)
        read = backend._read_worker

        async def unstamped(operation, **opts):
            reply = await read(operation, **opts)
            if operation == "capture":
                # Even identical pixels are not comparable across raster recipes.
                reply.pop("raster_version")
            return reply

        monkeypatch.setattr(backend, "_read_worker", unstamped)
        recover = AsyncMock(return_value={"status": "recovered", "focus_requested": False})
        monkeypatch.setattr(backend, "recover_target", recover)
        action.update(
            observation_id=crop["observation_id"],
            source_revision=crop["source"]["source_revision"],
            operation="click",
            x=0,
            y=0,
        )
        result = await c.act(ctx, action)
        assert result["status"] == "unavailable"
        assert result["reason"] == "x11_recovery_view_required"
        assert result["execution"] == {"injected": False, "sent": False, "released": True}
        assert "raster_version" not in result["next_observation"]["frame_metadata"]
        assert result["next_observation"]["image_bytes"] == crop["image_bytes"]
        recover.assert_awaited_once()
        assert not calls


@pytest.mark.parametrize("kind", ["region", "focused_window"])
async def test_controller_detail_returns_fresh_native_pixels_and_overview_binding(
    tmp_path,
    monkeypatch,
    kind,
):
    async with detail_rig(tmp_path, monkeypatch) as (c, ctx, _, state, _, base, reads, calls):
        assert (base["width"], base["height"]) == (13, 7)
        assert "return_to_overview" not in base
        opts = {"region": region()} if kind == "region" else {"preset": kind}
        crop = region(6, 2, 10, 7) if kind == "region" else region(3, 4, 23, 11)
        state["image"] = b"changed before fresh capture"
        view = await c.observe(ctx, detail_request(base, **opts))
        assert reads == [("capture_map", "fixture", None), ("capture_map", "fixture", crop)]
        assert view["source"] == base["source"]
        x, y, w, h = (crop[key] for key in ("x", "y", "width", "height"))
        assert view["frame_metadata"]["crop"] == crop
        assert view["frame_metadata"]["raster_version"] == "box-v1"
        assert view["evidence_id"] != base["evidence_id"]
        assert view["observation_id"] != base["observation_id"]
        with Image.open(BytesIO(view["image_bytes"])) as image:
            assert image.size == (w, h)
            assert image.getpixel((0, 0)) == (x, y, 230)
            assert image.getpixel((w - 1, h - 1)) == (x + w - 1, y + h - 1, 230)
        assert (
            "crop's NEW observation binding" in ComputerIntegration.output_image(view)["__prompt__"]
        )
        back = view["return_to_overview"]
        assert back == {
            "session_id": base["session_id"],
            "generation": 1,
            "source_id": view["source"]["source_id"],
        }
        overview = await c.observe(ctx, back)
        assert overview["observation_id"] not in {base["observation_id"], view["observation_id"]}
        assert overview["source"] == view["source"]
        assert (overview["width"], overview["height"]) == (13, 7)
        assert overview["frame_metadata"]["crop"] is None
        assert "return_to_overview" not in overview
        assert reads[-1] == ("capture_map", "fixture", None)
        assert not calls


@pytest.mark.parametrize("kind", ["region", "focused_window", "overview"])
async def test_high_detail_belongs_only_to_requested_frame_including_resends(
    tmp_path, monkeypatch, kind
):
    from src.computer.vision import plan_model_frames
    from src.llm.openai_codex import CodexChatClient

    async with detail_rig(tmp_path, monkeypatch) as (c, ctx, _, _, _, base, _, calls):
        overview = {
            "session_id": base["session_id"],
            "generation": 1,
            "source_id": base["source"]["source_id"],
        }
        request = overview
        if kind != "overview":
            opts = {"region": region()} if kind == "region" else {"preset": kind}
            request = detail_request(base, **opts)
        high = await c.observe(ctx, request | {"image_detail": "high"})
        if kind != "overview":
            assert high["return_to_overview"] == overview
        auto = await c.observe(ctx, overview | {"image_detail": "auto"})
        after = await c.observe(ctx, overview)
        images = [
            ComputerIntegration.output_image(view)["__image_block__"]
            for view in (base, high, auto, after)
        ]
        ordinary = {
            "type": "image",
            "source": {"type": "base64", "data": "QQ==", "detail": "high"},
            "__computer_image_detail__": "high",
        }
        messages = [{"role": "user", "content": [*images, ordinary]}]
        expected = [
            {
                "type": "input_image",
                "image_url": "data:image/png;base64," + block["source"]["data"],
                **({"detail": "high"} if i == 1 else {}),
            }
            for i, block in enumerate([*images, ordinary])
        ]
        client = CodexChatClient(auth=object(), model="test")
        for _ in range(2):
            plan = plan_model_frames(messages)
            assert plan.frame_count == 4
            for convert in (client._convert_messages, client._convert_messages_with_tools):
                assert convert(plan.messages)[0]["content"] == expected
            messages = plan.messages
        assert not calls


async def test_post_action_crop_includes_overview_return_and_keeps_click_transform(
    tmp_path, monkeypatch
):
    async with detail_rig(tmp_path, monkeypatch) as (c, ctx, action, _, _, base, reads, calls):
        crop = await c.observe(ctx, detail_request(base, region=region()))
        await deliver(c, ctx, crop)
        action.update(
            observation_id=crop["observation_id"],
            source_revision=crop["source"]["source_revision"],
            operation="click",
            x=0,
            y=0,
        )
        acted = await c.act(ctx, action)
        assert acted["status"] == "verified"
        assert calls[0]["action"] == {"type": "click", "x": -94, "y": 202}
        after = acted["next_observation"]
        assert after["observation_id"] != crop["observation_id"]
        assert after["frame_metadata"]["crop"] == crop["frame_metadata"]["crop"]
        assert after["return_to_overview"] == crop["return_to_overview"]
        assert "return_to_overview" in ComputerIntegration.output_image(after)["__prompt__"]
        overview = await c.observe(ctx, after["return_to_overview"])
        assert overview["source"] == crop["source"]
        assert overview["frame_metadata"]["crop"] is None
        assert reads[-1] == ("capture_map", "fixture", None)
