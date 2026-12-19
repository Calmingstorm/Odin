"""Local pointer-target raster checks, after exact source/focus revalidation.

Unrelated animation is not target movement. Compare a bounded neighbourhood of
the intended point; allow only a small changed-pixel footprint there, such as a
caret blink. This is visual stability evidence, not element semantics.
"""

from dataclasses import dataclass
from io import BytesIO
from math import ceil, floor

from .models import ComputerError
from .policy import FRAME_FRESH_SECONDS, observation_input

STROKE_OPERATIONS = frozenset({"drag", "polyline"})
POINTER_OPERATIONS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "middle_click",
        "scroll",
        "replace_field_pixels",
        *STROKE_OPERATIONS,
    }
)
TARGET_RADIUS = 24
# Minimum protected area for an untouched control, also reported on refusal.
CENTER_RADIUS = 8
LANDMARK_RADIUS = 5
MAX_CHANGED_FRACTION = 0.02
MAX_CHANGED_PIXELS = 48
CHANNEL_TOLERANCE = 12
# Half-width (delivered pixels) of the corridor around ink this same plan
# already drew: inside it, change is the plan's own effect, not a moved target.
# The default applies when no measured ink width is available. A measured width
# adds a margin for anti-aliasing and the app's brush outline, up to a cap.
OWN_STROKE_RADIUS = 12
OWN_STROKE_MARGIN = 6
OWN_STROKE_MAX_RADIUS = 48


def native_keyboard_focus_trusted(grant, live, original, current, *, now):
    """Raster exemption only, never permission to dispatch or re-arm input.

    The native Hyprland adapter authenticates ownership, native focus and modal
    membership at capture, encoding their binding in source_revision. Require
    that actual adapter's current frame, not a backend/platform label supplied
    by another adapter. Exact geometry includes source, scope, focus and modal.
    Callers still enforce authorization, delivery, deadlines and native leases.
    """
    capabilities = live.capabilities
    if (
        capabilities is None
        or live.revoked
        or grant.environment != "existing_session"
        or capabilities.environment != grant.environment
        or capabilities.platform != grant.platform
        or original.geometry != current.geometry
        or not 0 <= now - current.captured_at <= FRAME_FRESH_SECONDS
    ):
        return False
    try:
        observation_input(grant, live, original)
        observation_input(grant, live, current)
    except ComputerError:
        return False
    if capabilities.platform == "x11":
        return True
    if capabilities.platform != "wayland" or capabilities.backend != "hyprland":
        return False
    from .runtime.hyprland_backend import HyprlandRuntimeBackend

    backend = live.backend
    if not isinstance(backend, HyprlandRuntimeBackend):
        return False
    frame = backend._frame
    scope = backend._scope
    return (
        not backend._paused
        and not backend._closed
        and not backend._release_failed
        and backend._owner_handle is not None
        and frame is not None
        and isinstance(scope, dict)
        and scope.get("authenticated") is True
        and scope.get("native_wayland") is True
        and scope.get("safe_focus") is True
        and frame.source == current.source
        and frame.scope == current.scope
        and frame.width == current.width
        and frame.height == current.height
        and frame.delivered_to_source == current.delivered_to_source
        and frame.focused is True
        and frame.modal == current.modal
        and frame.modal_kind == current.modal_kind
        and (current.modal is None or current.modal_kind == "safe_application")
    )


def accept_own_ink(
    reference: bytes, preimage: bytes, checkpoint: bytes, points, radius: int
) -> bytes:
    """The plan's reference view plus exactly the pixels one stroke changed.

    preimage is the capture this stroke's own dispatch was validated against;
    checkpoint is the capture after its confirmed release. Only pixels that
    changed between the two, inside the stroke's measured corridor, are taken.
    Unchanged pixels keep the reference, so foreign content that predates the
    stroke, and anything that changes later, still differs and still refuses a
    later anchor.
    """
    from PIL import Image, ImageChops, ImageDraw

    try:
        with (
            Image.open(BytesIO(reference)) as old,
            Image.open(BytesIO(preimage)) as pre,
            Image.open(BytesIO(checkpoint)) as new,
        ):
            if not old.size == pre.size == new.size:
                raise ValueError("checkpoint size mismatch")
            base, before, ink = old.convert("RGB"), pre.convert("RGB"), new.convert("RGB")
            corridor = Image.new("L", base.size, 0)
            draw = ImageDraw.Draw(corridor)
            shape = [tuple(point) for point in points]
            if len(shape) > 1:
                draw.line(shape, fill=255, width=2 * radius + 1)
            for px, py in shape:
                draw.ellipse((px - radius, py - radius, px + radius, py + radius), fill=255)
            r, g, b = ImageChops.difference(before, ink).split()
            stroked = ImageChops.lighter(ImageChops.lighter(r, g), b).point(
                lambda value: 255 if value > CHANNEL_TOLERANCE else 0
            )
            stream = BytesIO()
            Image.composite(ink, base, ImageChops.multiply(corridor, stroked)).save(stream, "PNG")
            return stream.getvalue()
    except (OSError, ValueError):
        raise ComputerError("visual_target_unavailable") from None


def pointer_anchor(action):
    """Delivered-image anchor checked once, BEFORE dispatch and button-down.

    A stroke changes its own canvas. Neither this raster comparison nor its
    neighbourhood tolerance belongs in the held-input loop. The native guardian
    still verifies the hit before pressing, source/focus during movement, and
    revocation, overlap, deadlines and unconditional owned-input release.
    """
    if action["operation"] in STROKE_OPERATIONS:
        return action["points"][0]
    if "region" in action:
        region = action["region"]
        return (region["x"] + (region["width"] - 1) // 2, region["y"] + (region["height"] - 1) // 2)
    return action["x"], action["y"]


REDRAW_CONTROL_ROLES = frozenset(
    {
        "push button",
        "button",
        "radio button",
        "check box",
        "toggle button",
        "spin button",
        "entry",
        "text",
        "slider",
        "combo box",
        "table cell",
        "row header",
        "column header",
        "menu item",
        "page tab",
        "list item",
    }
)
REDRAW_CONTAINER_ROLES = frozenset(
    {
        "alert",
        "canvas",
        "dialog",
        "drawing area",
        "file chooser",
        "filler",
        "frame",
        "layered pane",
        "panel",
        "root pane",
        "scroll pane",
        "split pane",
        "tool bar",
        "viewport",
        "window",
    }
)
# AT-SPI ENABLED, SENSITIVE, SHOWING, VISIBLE; DEFUNCT and STALE invalidate a hit.
REDRAW_REQUIRED_STATES = frozenset({8, 24, 25, 30})
REDRAW_INVALID_STATES = frozenset({6, 27})


def _control_at(observation, x, y):
    """Classify a source-local control separately from a containing surface."""
    sx, sy = observation.delivered_to_source.map_point(x + 0.5, y + 0.5)
    hits = []
    for node in observation.accessibility:
        role = node.get("role")
        if role in REDRAW_CONTAINER_ROLES:
            continue
        if node.get("bounds_space") != "source":
            # Cannot rule out a hit. Never treat unlocatable metadata as a
            # pixel-only target (in particular, a disabled or password field).
            return False
        bounds = node["bounds"]
        if (
            bounds["x"] <= sx < bounds["x"] + bounds["width"]
            and bounds["y"] <= sy < bounds["y"] + bounds["height"]
        ):
            states = set(node.get("states", ()))
            if (
                role not in REDRAW_CONTROL_ROLES
                or not REDRAW_REQUIRED_STATES <= states
                or REDRAW_INVALID_STATES & states
            ):
                return False
            hits.append(node)
    if not hits:
        return None
    identity = hits[0].get("node_identity")
    if (
        len(hits) != 1
        or not identity
        or sum(n.get("node_identity") == identity for n in observation.accessibility) != 1
    ):
        return False
    return hits[0]


@dataclass(frozen=True)
class StationaryControl:
    """Native extent to protect, NOT permission to ignore its interior."""

    bounds: tuple[int, int, int, int]


def control_redraw(original, current, x, y):
    """False vetoes a changed native target; None still requires visual proof.

    Handles are capture-local. Only a measured selection or editable value
    change on a uniquely identified control can explain an interior redraw.
    """
    old, new = (_control_at(obs, x, y) for obs in (original, current))
    if old is None and new is None:
        return None
    if not old or not new:
        return False
    for key in ("node_identity", "root_identity", "ancestor_identity"):
        if not isinstance(old.get(key), str) or not old[key] or old[key] != new.get(key):
            return False

    # AT-SPI CHECKED, FOCUSED, SELECTED. Visibility, sensitivity, etc. must stay put.
    def fixed(node):
        return {
            k: v
            for k, v in node.items()
            if k not in {"handle", "parent", "focused", "states", "text"}
        }

    before, after = (set(n.get("states", ())) for n in (old, new))
    changed = before ^ after
    if fixed(old) != fixed(new) or changed - {4, 12, 23}:
        return False
    value_changed = old.get("text") != new.get("text")
    if value_changed and (
        "replace_field" not in old.get("capabilities", ()) or old.get("text_complete") is not True
    ):
        return False
    # Round source bounds out to delivered pixels. A value/selection change
    # explains only the interior. Otherwise protect it against ANY change.
    bounds = old["bounds"]
    transform = original.delivered_to_source.inverse()
    corners = [
        transform.map_point(i, j)
        for i in (bounds["x"], bounds["x"] + bounds["width"])
        for j in (bounds["y"], bounds["y"] + bounds["height"])
    ]
    xs, ys = zip(*corners, strict=True)
    extent = floor(min(xs)), floor(min(ys)), ceil(max(xs)), ceil(max(ys))
    return extent if value_changed or changed & {4, 23} else StationaryControl(extent)


def _inside_control(maximum, box, control, allowed):
    left, top, right, bottom = control
    exterior = maximum.copy()
    exterior.paste(0, (left - box[0], top - box[1], right - box[0], bottom - box[1]))
    return (left > box[0] or top > box[1] or right < box[2] or bottom < box[3]) and sum(
        exterior.histogram()[CHANNEL_TOLERANCE + 1 :]
    ) <= allowed


def _stationary_interior(old, new, maximum, cx, cy):
    """Ignore only paint beyond a straight divider visible in BOTH rasters.

    Require a fixed two-dimensional landmark near the click (not a blank
    patch or a single rule). Grow its protected rectangle out to the first
    separator on each side. Without a separator protect the entire extent.
    """
    radius = LANDMARK_RADIUS
    if min(cx, cy, old.width - 1 - cx, old.height - 1 - cy) < radius:
        return False
    images = old.convert("L").load(), new.convert("L").load()

    def limits(axis, center, size):
        def pixel(i, j):
            return (i, cy + j) if axis == 0 else (cx + j, i)

        span = range(-radius, radius + 1)
        # Contrast in multiple scan lines in both directions pins a glyph or icon.
        if (
            sum(
                any(
                    abs(images[0][pixel(i, j)] - images[0][pixel(i - 1, j)]) >= 40
                    for i in range(center - radius + 1, center + radius + 1)
                )
                for j in span
            )
            < 3
        ):
            return None

        def edge(direction, end):
            for i in range(center + direction * (radius + 1), end, direction):
                # A one-pixel shift of a rule can leave an edge at the old
                # coordinate, but its polarity reverses. Require the same side.
                if any(
                    all(
                        sign * (image[pixel(i, j)] - image[pixel(i - direction, j)])
                        > CHANNEL_TOLERANCE
                        for image in images
                        for j in span
                    )
                    for sign in (-1, 1)
                ):
                    return i
            return end

        return edge(-1, -1) + 1, edge(1, size)

    horizontal, vertical = limits(0, cx, old.width), limits(1, cy, old.height)
    if not horizontal or not vertical:
        return False
    left, right = horizontal
    top, bottom = vertical
    return maximum.crop((left, top, right, bottom)).getextrema()[1] <= CHANNEL_TOLERANCE


def _solid_tile(image, cx, cy):
    """Locate a flat landmark by four complete, contrasting RGB edges.

    A swatch has no glyph. Find the extent of its colour on the two centre
    lines, then verify the whole rectangle and each adjacent row/column.
    Blank space, strips, incomplete outlines and clipped tiles do not count.
    """
    pixels = image.load()
    colour = pixels[cx, cy]

    def edge(dx, dy):
        x, y = cx, cy
        while 0 <= x < image.width and 0 <= y < image.height and pixels[x, y] == colour:
            x, y = x + dx, y + dy
        return x if dx else y

    left, right = edge(-1, 0), edge(1, 0)
    top, bottom = edge(0, -1), edge(0, 1)
    if (
        left < 0
        or top < 0
        or right >= image.width
        or bottom >= image.height
        or min(cx - left, right - cx, cy - top, bottom - cy) <= LANDMARK_RADIUS
    ):
        return None
    interior = image.crop((left + 1, top + 1, right, bottom))
    if any(low != high for low, high in interior.getextrema()):
        return None

    def contrast(x, y):
        channels = zip(colour, pixels[x, y], strict=True)
        return any(abs(a - b) > CHANNEL_TOLERANCE for a, b in channels)

    if all(contrast(x, y) for x in (left, right) for y in range(top + 1, bottom)) and all(
        contrast(x, y) for y in (top, bottom) for x in range(left + 1, right)
    ):
        return left + 1, top + 1, right, bottom
    return None


def _untouched_control(original, maximum, box, cx, cy, native):
    """Keep the whole stationary control, a one-pixel rim and the centre exact."""
    if native is None:
        extent = _solid_tile(original, cx, cy)
        if extent is None:
            return False
        left, top, right, bottom = extent
    else:
        x1, y1, x2, y2 = native.bounds
        left, top, right, bottom = x1 - box[0], y1 - box[1], x2 - box[0], y2 - box[1]
    protected = (
        min(left - 1, cx - CENTER_RADIUS),
        min(top - 1, cy - CENTER_RADIUS),
        max(right + 1, cx + CENTER_RADIUS + 1),
        max(bottom + 1, cy + CENTER_RADIUS + 1),
    )
    return (
        protected[0] >= 0
        and protected[1] >= 0
        and protected[2] <= maximum.width
        and protected[3] <= maximum.height
        and maximum.crop(protected).getbbox() is None
    )


def pointer_target_stable(
    before: bytes,
    after: bytes,
    x: int,
    y: int,
    *,
    diagnostics: dict | None = None,
    plan_start: bytes | None = None,
    native_redraw: tuple | StationaryControl | None = None,
) -> bool:
    """Optionally describe a refusal using the same diff that decided it."""
    from PIL import Image, ImageChops

    try:
        with Image.open(BytesIO(before)) as old, Image.open(BytesIO(after)) as new:
            if old.size != new.size:
                if diagnostics is not None:
                    diagnostics["status"] = "size_mismatch"
                return False
            if not (0 <= x < old.width and 0 <= y < old.height):
                if diagnostics is not None:
                    diagnostics["status"] = "anchor_out_of_bounds"
                return False
            box = (
                max(0, x - TARGET_RADIUS),
                max(0, y - TARGET_RADIUS),
                min(old.width, x + TARGET_RADIUS + 1),
                min(old.height, y + TARGET_RADIUS + 1),
            )
            original = old.crop(box).convert("RGB")
            current = new.crop(box).convert("RGB")
            difference = ImageChops.difference(original, current)
            r, g, b = difference.split()
            maximum = ImageChops.lighter(ImageChops.lighter(r, g), b)
            changed = sum(maximum.histogram()[CHANNEL_TOLERANCE + 1 :])
            allowed = min(
                MAX_CHANGED_PIXELS, int(maximum.width * maximum.height * MAX_CHANGED_FRACTION)
            )
            if changed <= allowed:
                return True
            cx, cy = x - box[0], y - box[1]
            # A change present before dispatch is not this plan's effect. Never
            # substitute a checkpoint for the model's original control pixels.
            if plan_start is not None and (
                plan_start == before or pointer_target_stable(before, plan_start, x, y)
            ):
                # Native proof restricts where the measured redraw can be. A
                # visual landmark cannot excuse changes outside that control.
                if isinstance(native_redraw, tuple):
                    if _inside_control(maximum, box, native_redraw, allowed):
                        return True
                elif _stationary_interior(original, current, maximum, cx, cy):
                    return True
                elif _untouched_control(original, maximum, box, cx, cy, native_redraw):
                    # Unlike a general anchor check, even one pre-existing
                    # changed pixel can hide a shifted tile or control edge.
                    if plan_start == before:
                        return True
                    with Image.open(BytesIO(plan_start)) as first:
                        if first.crop(box).convert("RGB") == original:
                            return True
            if diagnostics is not None:
                radius = CENTER_RADIUS
                center = maximum.crop(
                    (
                        max(0, cx - radius),
                        max(0, cy - radius),
                        min(maximum.width, cx + radius + 1),
                        min(maximum.height, cy + radius + 1),
                    )
                )
                center_changed = sum(center.histogram()[CHANNEL_TOLERANCE + 1 :])
                center_pixels = center.width * center.height
                diagnostics.update(
                    status="threshold_exceeded",
                    changed_pixels=changed,
                    allowed_changed_pixels=allowed,
                    center_radius_pixels=radius,
                    center_changed_pixels=center_changed,
                    center_pixels=center_pixels,
                    surround_changed_pixels=changed - center_changed,
                    surround_pixels=maximum.width * maximum.height - center_pixels,
                )
            return False
    except (OSError, ValueError):
        raise ComputerError("visual_target_unavailable") from None
