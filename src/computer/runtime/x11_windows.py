"""Bounded, private EWMH discovery and an observation-local, title-free projection."""

from __future__ import annotations

import math
import re
import time
import uuid
from pathlib import Path

from .x11_app_scope import MAX_INVENTORY_WINDOWS, ScopeFailure, _xid, no_keyboard_owner

MAX_CLIENTS = 96
MAX_CHOICES = 24


def _intersection(a, b):
    x, y = max(a[0], b[0]), max(a[1], b[1])
    w = min(a[0] + a[2], b[0] + b[2]) - x
    h = min(a[1] + a[3], b[1] + b[3]) - y
    return (x, y, w, h) if w > 0 and h > 0 else None


def _uncovered(rect, blockers):
    """Largest remaining tile, not a bounding box over disconnected pieces."""
    pieces = [rect] if rect else []
    for blocker in blockers:
        new = []
        for piece in pieces:
            overlap = _intersection(piece, blocker)
            if not overlap:
                new.append(piece)
                continue
            x, y, w, h = piece
            a, b, c, d = overlap
            new.extend(
                p
                for p in (
                    (x, y, w, b - y),
                    (x, b + d, w, y + h - b - d),
                    (x, b, a - x, d),
                    (a + c, b, x + w - a - c, d),
                )
                if p[2] > 0 and p[3] > 0
            )
        if not new or len(new) > 128:
            return None
        pieces = new
    return max(pieces, key=lambda p: p[2] * p[3], default=None)


def _stack(root, deadline):
    """Conservative root stacking: even an unknown overlay blocks a click hint."""
    from Xlib import X  # type: ignore[import-untyped]

    children = root.query_tree().children
    if len(children) > MAX_INVENTORY_WINDOWS:
        raise ScopeFailure("application_scope_unavailable")
    stack = {}
    for child in reversed(children):
        if time.monotonic() >= deadline:
            raise ScopeFailure("application_scope_unavailable")
        if child.get_attributes().map_state != X.IsViewable:
            continue
        geo = child.get_geometry()
        border = geo.border_width * 2
        stack[_xid(child)] = (geo.x, geo.y, geo.width + border, geo.height + border)
    return stack


def switch_focus(scope, topology, sources):
    """Prior keyboard owner on a granted monitor, not an input mapping."""
    for src in sources:
        current = scope.switch_focus(topology.monitors[src["index"]])
        if current is not None:
            return current
    return None


def discover(scope, topology, sources):
    """Private only. Managed viewable clients in stacking order on granted sources.

    The active focus must itself be understood or there is no switching. A
    partially covered client can be raised without clicking its document.
    """
    from Xlib import X  # type: ignore[import-untyped]

    deadline = time.monotonic() + 0.85
    root = scope.connection.screen().root
    focus = _xid(scope.connection.get_input_focus().focus)
    clients = scope._values(root, "_NET_CLIENT_LIST_STACKING")
    if len(clients) > MAX_CLIENTS or len(set(clients)) != len(clients):
        raise ScopeFailure("application_scope_unavailable")
    stack = _stack(root, deadline)
    focused = switch_focus(scope, topology, sources)
    unowned = focused is None and no_keyboard_owner(scope, root, focus)
    if not clients and not unowned:
        raise ScopeFailure("application_scope_unavailable")
    if focused and focused["focus_window"] != focus:
        raise ScopeFailure("application_scope_changed")
    shell = bool(focused and focused["window_kind"] == "shell")
    blocker = None
    if (focused is None and not unowned) or (
        shell and (focused["window"] not in clients or focused["ancestor_path"][-1] not in stack)
    ):
        blocker = "focus_unavailable_or_outside_grant"
    elif focused and (focused["modal"] or focused["window_kind"] not in {"normal", "shell"}):
        blocker = "dismiss_or_handle_focused_dialog_first"
    rows = []
    blocked = set()
    for wid in reversed(clients):
        if time.monotonic() >= deadline:
            raise ScopeFailure("application_scope_unavailable")
        client = scope._window(wid)
        attrs = client.get_attributes()
        if attrs.map_state != X.IsViewable or attrs.override_redirect:
            continue
        if scope._atom("_NET_WM_STATE_HIDDEN") in scope._values(client, "_NET_WM_STATE"):
            continue
        parents = scope._values(client, "WM_TRANSIENT_FOR")
        blocked.update(parents)
        if shell and wid == focused["window"]:
            continue
        for src in sources:
            monitor = topology.monitors[src["index"]]
            try:
                snap = scope._snapshot(monitor, candidate=client, allow_unfocused=True)
            except (ScopeFailure, PermissionError):
                continue
            if snap["window"] != wid or snap["ancestor_path"][-1] not in stack:
                continue
            active = bool(focused and wid == focused["window"])
            if not active and (
                snap["modal"]
                or snap["window_kind"] != "normal"
                or snap.get("keyboard_focus") != focus
            ):
                continue
            if focused and snap["process"]["uid"] != focused["process"]["uid"]:
                continue
            x, y, w, h = snap["window_rect"]
            interior = _intersection(snap["rect"], (x + 24, y + 80, w - 48, h - 104))
            above = []
            for frame, bounds in stack.items():
                if frame == snap["ancestor_path"][-1]:
                    break
                above.append(bounds)
            rows.append(
                {
                    "source": src,
                    "scope": snap,
                    "active": active,
                    # A shell is a WM-switch origin only. Do not grant a
                    # pointer fallback that cannot re-prove its identity.
                    "interior": None if shell else _uncovered(interior, above),
                }
            )
            if len(rows) > MAX_CHOICES:
                raise ScopeFailure("application_scope_unavailable")
    if shell:
        if switch_focus(scope, topology, sources) != focused:
            raise ScopeFailure("application_scope_changed")
        if focused["window"] in blocked:
            blocker = "transient_open"
    if (
        time.monotonic() > deadline
        or _xid(scope.connection.get_input_focus().focus) != focus
        or (unowned and not no_keyboard_owner(scope, root, focus))
        or scope._values(root, "_NET_CLIENT_LIST_STACKING") != clients
    ):
        raise ScopeFailure("application_scope_changed")
    for row in rows:
        row["blocker"] = (
            "already_focused"
            if row["active"]
            else blocker or ("transient_open" if row["scope"]["window"] in blocked else None)
        )
    return {"windows": rows, "focused": focused, "keyboard_focus": focus, "blocker": blocker}


def _app(snap):
    if not snap:
        return None
    name = Path(snap["process"]["exe"]).name
    return name if re.fullmatch(r"[a-zA-Z0-9_.+-]{1,80}", name) else "application"


def _local(rect, snap):
    x, y, w, h = rect
    return [x - snap["source_origin"][0], y - snap["source_origin"][1], w, h]


def _delivered(rect, frame):
    tx = frame.delivered_to_source.inverse()
    x, y, w, h = rect
    corners = [tx.map_point(i, j) for i in (x, x + w) for j in (y, y + h)]
    left, top = (max(0, math.ceil(min(axis))) for axis in zip(*corners, strict=True))
    right, bottom = (
        min(limit, math.floor(max(axis)))
        for axis, limit in zip(zip(*corners, strict=True), (frame.width, frame.height), strict=True)
    )
    if left < right and top < bottom:
        return {"x": left, "y": top, "width": right - left, "height": bottom - top}
    return None


def project(backend, data, epoch):
    """Mint choices only for this frame. Never expose XIDs, paths, titles or PIDs."""
    frame = backend._frame
    prior = data["focused"]
    shell = bool(prior and prior.get("window_kind") == "shell")
    public = {
        "focused_app": None if shell else _app(prior),
        "blocker": data["blocker"],
        "windows": [],
    }
    if shell and not public["blocker"] and not backend._incarnation_intact(epoch, prior):
        public["blocker"] = "window_continuity_unavailable"
    if not public["blocker"] and frame.crop is None and epoch is not None:
        public["open_apps"] = data.get("open_apps", [])
    choices = {}
    for row in data["windows"]:
        snap = row["scope"]
        sid = next(key for key, src in backend._sources.items() if src == row["source"])
        interior = _local(row["interior"], snap) if row["interior"] else None
        entry = {
            "source_id": sid,
            "app": _app(snap),
            "focused": row["active"],
            "source_rect": _local(snap["rect"], snap),
            "blocker": row["blocker"] or public["blocker"],
            "safe_interior_source": interior,
        }
        if sid == frame.source.source_id and interior:
            entry["safe_interior_delivered"] = _delivered(interior, frame)
        if not entry["blocker"]:
            if not backend._incarnation_intact(epoch, snap):
                entry["blocker"] = "window_continuity_unavailable"
            elif frame.crop is not None:
                entry["blocker"] = "overview_required"
            else:
                choice = uuid.uuid4().hex
                entry["window_choice"] = choice
                choices[choice] = {
                    "scope": snap,
                    "generation": backend._generation,
                    "source_id": sid,
                    "selected": row["source"],
                    "topology_epoch": backend._topology_epoch,
                    "incarnation_epoch": epoch,
                    "prior_focus": data["focused"],
                }
        if interior is None:
            entry["click_blocker"] = "activation_required" if shell else "no_exposed_safe_interior"
        public["windows"].append(entry)
    return public, choices
