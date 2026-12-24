"""Synthetic EWMH inventory. No display connection or real native windows."""

import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from Xlib import X

from src.computer.geometry import AffineTransform
from src.computer.runtime import x11_windows as wm

SOURCE = {"index": 0}


class Window:
    def __init__(self, xid, x=-400, y=100, width=400, height=300, border=0):
        self.id = xid
        self.attrs = SimpleNamespace(map_state=X.IsViewable, override_redirect=False)
        self.geo = SimpleNamespace(x=x, y=y, width=width, height=height, border_width=border)
        self.props = {}
        self.snap = {
            "window": xid,
            "ancestor_path": [xid],
            "focus_window": xid,
            "keyboard_focus": 10,
            "modal": False,
            "window_kind": "normal",
            "source_origin": [-400, 100],
            "process": {"exe": "/private/path/editor++", "pid": 12345, "uid": 7},
            "title": "private document",
            "rect": [x, y, width, height],
            "window_rect": [x, y, width, height],
        }

    def get_geometry(self):
        return self.geo

    def get_attributes(self):
        return self.attrs


class Inventory:
    id = 1000  # root XID

    def __init__(self, *windows):
        self.windows = {w.id: w for w in windows}
        self.children = list(windows)
        self.clients = list(self.windows)
        self.connection = self
        self.focus = 10
        self.root = self
        self.monitors = ["left"]

    def screen(self):
        return self

    def query_tree(self):
        return self

    def get_input_focus(self):
        return self

    def _window(self, wid):
        return self.windows[wid]

    def _values(self, window, prop):
        if window is self:
            assert prop == "_NET_CLIENT_LIST_STACKING"
            return self.clients
        return window.props.get(prop, [])

    def _atom(self, name):
        assert name == "_NET_WM_STATE_HIDDEN"
        return 77

    def switch_focus(self, monitor):
        return self.windows[10].snap if 10 in self.windows else None

    def _snapshot(self, monitor, *, candidate, allow_unfocused):
        assert monitor == "left" and allow_unfocused
        if isinstance(candidate.snap, Exception):
            raise candidate.snap
        return candidate.snap

    def discover(self):
        return wm.discover(self, self, [SOURCE])


def projection(*, crop=None, intact=True):
    frame = SimpleNamespace(
        width=200,
        height=150,
        delivered_to_source=AffineTransform(a=2, e=2),
        source=SimpleNamespace(source_id="left"),
        crop=crop,
    )
    return SimpleNamespace(
        _frame=frame,
        _generation=4,
        _topology_epoch=2,
        _sources={"left": SOURCE, "right": {"index": 1}},
        _incarnation_intact=lambda epoch, snap: intact and epoch == 8,
    )


def test_overlay_border_excluded_and_public_map_is_local_private_and_ephemeral():
    target = Window(20)
    active = Window(10, -400, 100, 60, 200)
    scene = Inventory(target, active)
    # Even an unmanaged overlay occludes the document. Its outer right edge is -195.
    scene.children.append(Window(30, -250, 120, 51, 260, border=2))
    data = scene.discover()
    data["open_apps"] = ["Editor.desktop"]
    public, choices = wm.project(projection(), data, 8)
    focused, other = public["windows"]
    assert focused["focused"] and focused["blocker"] == "already_focused"
    assert "window_choice" not in focused
    assert public["focused_app"] == "editor++"
    assert public["open_apps"] == ["Editor.desktop"]
    choice = other.pop("window_choice")
    assert re.fullmatch("[0-9a-f]{32}", choice)
    assert other == {
        "source_id": "left",
        "app": "editor++",
        "focused": False,
        "blocker": None,
        "source_rect": [0, 0, 400, 300],
        "safe_interior_source": [205, 80, 171, 196],
        "safe_interior_delivered": {"x": 103, "y": 40, "width": 85, "height": 98},
    }
    assert choices == {
        choice: {
            "scope": target.snap,
            "generation": 4,
            "source_id": "left",
            "selected": SOURCE,
            "topology_epoch": 2,
            "incarnation_epoch": 8,
            "prior_focus": active.snap,
        }
    }
    assert choice not in wm.project(projection(), data, 8)[1]


def test_no_click_hint_when_covered_but_raise_does_not_require_a_click():
    data = Inventory(Window(20), Window(10)).discover()
    public, choices = wm.project(projection(), data, 8)
    other = public["windows"][1]
    assert other["safe_interior_source"] is None
    assert other["click_blocker"] == "no_exposed_safe_interior"
    assert other["window_choice"] in choices
    assert "safe_interior_delivered" not in other


def test_fragmentation_budget_and_tiny_or_off_monitor_tiles_never_widen_hint():
    assert wm._uncovered((0, 0, 300, 1), [(x, 0, 1, 1) for x in range(1, 260, 2)]) is None
    assert wm._uncovered((0, 0, 40, 40), [(50, 0, 8, 9)]) == (0, 0, 40, 40)
    assert wm._delivered((1, 2, 1, 9), projection()._frame) is None
    assert wm._delivered((-40, 280, 100, 50), projection()._frame) == {
        "x": 0,
        "y": 140,
        "width": 30,
        "height": 10,
    }


@pytest.mark.parametrize(
    "crop,epoch,reason",
    [
        ((0, 0, 50, 50), 8, "overview_required"),
        (None, None, "window_continuity_unavailable"),
    ],
)
def test_view_only_maps_never_mint_authority(crop, epoch, reason):
    scene = Inventory(Window(20))
    scene.focus = scene.windows[20].snap["keyboard_focus"] = 1
    scene.windows[20].snap["process"]["exe"] = "/private/invalid name"
    data = scene.discover()
    data["windows"][0]["source"] = {"index": 1}
    public, choices = wm.project(projection(crop=crop), data, epoch)
    assert public["focused_app"] is None and "open_apps" not in public and not choices
    (entry,) = public["windows"]
    assert entry["blocker"] == reason and entry["app"] == "application"
    assert entry["source_id"] == "right" and "safe_interior_delivered" not in entry


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("unknown", "focus_unavailable_or_outside_grant"),
        ("dialog", "dismiss_or_handle_focused_dialog_first"),
        ("modal", "dismiss_or_handle_focused_dialog_first"),
    ],
)
def test_untrusted_or_dialog_focus_blocks_both_operations(mode, reason):
    scene = Inventory(Window(20)) if mode == "unknown" else Inventory(Window(20), Window(10))
    if mode == "modal":
        scene.windows[10].snap["modal"] = True
    elif mode == "dialog":
        scene.windows[10].snap["window_kind"] = "dialog"
    data = scene.discover()
    assert data["blocker"] == data["windows"][-1]["blocker"] == reason
    public, choices = wm.project(projection(), data, 8)
    assert not choices and "open_apps" not in public


def test_hidden_untrusted_and_non_normal_clients_filtered_but_transients_block_parents():
    scene = Inventory(*(Window(i) for i in range(10, 23)))
    windows = scene.windows
    windows[11].attrs.map_state = X.IsUnmapped
    windows[12].attrs.override_redirect = True
    windows[13].props["_NET_WM_STATE"] = [77]
    windows[14].snap = PermissionError()
    windows[15].snap = wm.ScopeFailure()
    windows[16].snap["window"] = 91
    windows[17].snap["ancestor_path"] = [17, 92]
    windows[18].snap["process"]["uid"] = 9
    windows[19].snap["keyboard_focus"] = 98
    windows[20].snap["modal"] = True
    windows[21].snap["window_kind"] = "dialog"
    windows[21].props["WM_TRANSIENT_FOR"] = [22]
    rows = scene.discover()["windows"]
    assert [(r["scope"]["window"], r["blocker"]) for r in rows] == [
        (22, "transient_open"),
        (10, "already_focused"),
    ]


@pytest.mark.parametrize("fault", ["duplicate", "missing", "clients", "tree", "choices"])
def test_ambiguous_or_oversized_inventory_never_returns_a_partial_map(fault):
    scene = Inventory(Window(10))
    if fault == "duplicate":
        scene.clients *= 2
    elif fault == "missing":
        scene.clients.clear()
    elif fault == "clients":
        scene.clients = list(range(wm.MAX_CLIENTS + 1))
    elif fault == "tree":
        scene.children *= wm.MAX_INVENTORY_WINDOWS + 1
    else:
        scene = Inventory(*(Window(i + 10) for i in range(wm.MAX_CHOICES + 1)))
    with pytest.raises(wm.ScopeFailure, match="application_scope_unavailable"):
        scene.discover()


@pytest.mark.parametrize("fault", ["snapshot", "focus", "stacking"])
def test_changing_inventory_is_not_a_choice(fault):
    scene = Inventory(Window(10))
    if fault == "snapshot":
        scene.windows[10].snap["focus_window"] = 11
    elif fault == "focus":
        scene.get_input_focus = Mock(side_effect=[scene, SimpleNamespace(focus=11)])
    else:
        scene._values = Mock(side_effect=[[10], [], [], [11]])
    with pytest.raises(wm.ScopeFailure, match="application_scope_changed"):
        scene.discover()


@pytest.mark.parametrize("before_timeout", [1, 2, 3])
def test_single_time_budget_includes_root_tree_clients_and_final_proof(monkeypatch, before_timeout):
    clock = Mock(side_effect=[0.0] * before_timeout + [1.0])
    monkeypatch.setattr(wm, "time", SimpleNamespace(monotonic=clock))
    with pytest.raises(wm.ScopeFailure):
        Inventory(Window(10)).discover()
