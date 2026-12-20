"""X11 title, reparenting and XDND proofs exercised with synthetic X replies."""

from types import SimpleNamespace

import pytest
from Xlib import X
from Xlib.ext import shape

from src.computer.runtime import x11_app_scope as scope
from src.computer.runtime import x11_guardian as guardian
from src.computer.runtime.x11_accessibility import AttachedAccessibility
from tests.test_computer_qt_accessibility_r19 import Node, guard, setup
from tests.test_computer_x11_app_scope_r5 import Display, Window
from tests.test_computer_x11_lifecycle_coverage_r11 import Native, _execute_environment
from tests.test_computer_x11_lifecycle_fixes_r21 import text_property

APP_PID, WM_PID = 101, 202
DND, MODAL = 500, 501
COMPOUND_TITLE = b"\x1b$)B\xa4\xa2"
CHROME = (70, 14)
ORIGIN = (50, 60)
DESTINATION = (120, 90)


def add_window(display, xid, parent, pid, rect):
    window = Window(display, xid, parent)
    window.geometry = list(rect)
    display.windows[xid] = window
    display.owners[xid] = pid
    return window


@pytest.fixture
def native(monkeypatch):
    display = Display()
    display.owners = {wid: APP_PID for wid in display.owners}
    atoms = {"_NET_WM_WINDOW_TYPE_DND": DND, "_NET_WM_STATE_MODAL": MODAL}
    display.intern_atom = lambda name, **_: atoms.get(name, name)
    identity = {
        APP_PID: {"pid": APP_PID, "uid": 1001, "start_ticks": 456},
        WM_PID: {"pid": WM_PID, "uid": 1001, "start_ticks": 123},
    }
    monkeypatch.setattr(scope, "_process_identity", lambda pid: dict(identity[pid]))
    monitor = SimpleNamespace(x=0, y=0, width=800, height=600)
    return display, scope.AppScope(display), monitor, identity


@pytest.mark.parametrize("mutation", ["title", "parent-title", "class", "owner", "incarnation"])
def test_compound_text_modal_scope_still_checks_exact_identity(native, mutation):
    display, checker, monitor, identity = native
    parent = add_window(display, 30, display.root, APP_PID, (0, 0, 400, 300))
    parent.props.update(WM_STATE=[1, 0], WM_NAME=text_property(COMPOUND_TITLE, "COMPOUND_TEXT"))
    display.target.props.update(
        WM_NAME=text_property(COMPOUND_TITLE, "COMPOUND_TEXT"),
        WM_CLASS=text_property(b"xed\x1bX", "STRING"),
        WM_TRANSIENT_FOR=[parent.id],
        _NET_WM_STATE=[MODAL],
    )
    original = checker.snapshot(monitor)
    assert original["modal_kind"] == "safe_application"
    assert original["transient_chain"] == [parent.id]
    assert original["wm_class"] == ""
    assert checker.assert_snapshot(original, monitor, ORIGIN) == original

    if mutation in {"title", "parent-title"}:
        target = parent if mutation == "parent-title" else display.target
        target.props["WM_NAME"] = text_property(COMPOUND_TITLE + b"x", "COMPOUND_TEXT")
    elif mutation == "class":
        display.target.props["WM_CLASS"] = text_property(b"xed\x1bY", "STRING")
    elif mutation == "owner":
        display.owners[display.leaf.id] = WM_PID
    else:
        identity[APP_PID]["start_ticks"] += 1
    with pytest.raises(scope.ScopeFailure, match="^application_scope_changed$"):
        checker.assert_snapshot(original, monitor, ORIGIN)


@pytest.mark.parametrize(
    "state", ["active", "inactive", "ambiguous", "wrong-owner", "wrong-modality"]
)
def test_compound_text_is_not_a_title_match_for_an_unproved_atspi_root(native, state):
    display, checker, monitor, _ = native
    display.target.props["WM_NAME"] = text_property(COMPOUND_TITLE, "COMPOUND_TEXT")
    access, root, _, _, app = setup(attached=True)
    if state == "ambiguous":
        app.children.append(Node("", "frame"))
        app.children[-1].bounds = tuple(display.target.geometry)
    access.scope = checker.snapshot(monitor)
    access.connection = display
    # Keep frame-bound lookup hermetic and distinct from the client bounds.
    access.window = AttachedAccessibility.window.__get__(access)
    root.name = ""
    root.bounds = tuple(display.target.geometry)
    if state == "inactive":
        root.states.discard(access.api.StateType.ACTIVE)
    if state == "wrong-owner":
        root.pid += 1
    if state == "wrong-modality":
        root.states.add(access.api.StateType.MODAL)
    info = access.window()
    assert info["title"] == ""
    nodes, status = access.snapshot(info, "obs", guard)
    if state == "active":
        assert status == "available" and any("replace_field" in n["capabilities"] for n in nodes)
    else:
        assert status == "unsupported" and nodes == []


@pytest.mark.parametrize("bad", ["size", "structural"])
def test_title_tolerance_does_not_hide_unbounded_or_malformed_structural_properties(native, bad):
    display, checker, monitor, _ = native
    if bad == "size":
        prop = text_property(COMPOUND_TITLE, "COMPOUND_TEXT")
        prop.bytes_after = 32
        display.target.props["WM_NAME"] = prop
    else:
        display.target.props["WM_NAME"] = text_property(COMPOUND_TITLE, "COMPOUND_TEXT")
        display.target.props["WM_TRANSIENT_FOR"] = b"not a window list"
    assert checker.inspect(monitor) == (None, "application_scope_unavailable")


@pytest.fixture
def reparented(native):
    display, checker, monitor, identity = native
    frame = add_window(display, 30, display.root, WM_PID, (15, 8, 310, 226))
    caption = add_window(display, 31, frame, WM_PID, (15, 8, 310, 22))
    supporting = add_window(display, 32, display.root, WM_PID, (0, 0, 1, 1))
    selection = add_window(display, 33, display.root, WM_PID, (0, 0, 1, 1))
    supporting.viewable = selection.viewable = X.IsUnmapped
    display.target.parent = frame
    display.target.props["_NET_FRAME_EXTENTS"] = [5, 5, 22, 4]
    display.root.props["_NET_SUPPORTING_WM_CHECK"] = [supporting.id]
    supporting.props["_NET_SUPPORTING_WM_CHECK"] = [supporting.id]
    display.get_default_screen = lambda: 2

    def owner(selection_atom):
        assert selection_atom == "WM_S2"
        return selection

    display.get_selection_owner = owner
    display.root.children = [frame, supporting, selection]
    frame.children = [display.target, caption]
    display.target.children = [display.leaf]
    display.root.child, frame.child = frame, caption
    display.pointer = CHROME
    return display, checker, monitor, identity, frame, caption, supporting, selection


def test_wm_chrome_exception_is_only_for_the_proved_focused_frame(reparented):
    display, checker, monitor, _, frame, caption, _, _ = reparented
    original = checker.snapshot(monitor)
    assert original["ancestor_path"] == [display.leaf.id, display.target.id, frame.id]
    assert checker.assert_snapshot(original, monitor, CHROME, allow_decoration=True) == original
    with pytest.raises(scope.ScopeFailure, match="^pointer_scope_changed$"):
        checker.assert_snapshot(original, monitor, CHROME)
    with pytest.raises(scope.ScopeFailure, match="^pointer_scope_changed$"):
        checker.assert_snapshot(
            original, monitor, CHROME, allow_decoration=True, require_focused_window=True
        )
    assert caption.id in display.pid_queries


@pytest.mark.parametrize(
    "fault",
    [
        "root-claim",
        "support-claim",
        "selection-missing",
        "selection-owner",
        "frame-owner",
        "caption-owner",
        "different-uid",
        "inside-client",
        "outside-extents",
        "bad-extents",
        "huge-extents",
        "overlay",
        "wm-restarted",
        "changed-after-proof",
        "non-reparented",
    ],
)
def test_wm_chrome_requires_native_manager_and_hit_proof(reparented, monkeypatch, fault):
    display, checker, monitor, identity, frame, caption, supporting, selection = reparented
    if fault == "non-reparented":
        display.target.parent = display.root
    original = checker.snapshot(monitor)
    if fault == "root-claim":
        display.root.props["_NET_SUPPORTING_WM_CHECK"] = [0]
    elif fault == "support-claim":
        supporting.props["_NET_SUPPORTING_WM_CHECK"] = [selection.id]
    elif fault == "selection-missing":
        display.get_selection_owner = lambda _: 0
    elif fault == "selection-owner":
        display.owners[selection.id] = APP_PID
    elif fault == "frame-owner":
        display.owners[frame.id] = APP_PID
    elif fault == "caption-owner":
        display.owners[caption.id] = APP_PID
    elif fault == "different-uid":
        identity[WM_PID]["uid"] += 1
    elif fault == "inside-client":
        display.pointer = ORIGIN
    elif fault == "outside-extents":
        display.target.props["_NET_FRAME_EXTENTS"] = [5, 5, 8, 4]
    elif fault == "bad-extents":
        display.target.props["_NET_FRAME_EXTENTS"] = [5, 5, 22]
    elif fault == "huge-extents":
        display.target.props["_NET_FRAME_EXTENTS"] = [5, 5, 800, 4]
    elif fault == "overlay":
        display.root.child = add_window(display, 34, display.root, WM_PID, caption.geometry)
    elif fault in {"wm-restarted", "changed-after-proof"}:
        calls = 0

        def read_identity(pid):
            nonlocal calls
            if pid == WM_PID:
                calls += 1
                if calls == (2 if fault == "wm-restarted" else 3):
                    if fault == "wm-restarted":
                        identity[pid]["start_ticks"] += 1
                    else:
                        display.owners[caption.id] = APP_PID
            return dict(identity[pid])

        monkeypatch.setattr(scope, "_process_identity", read_identity)
    with pytest.raises(scope.ScopeFailure, match="^pointer_scope_changed$"):
        checker.assert_snapshot(original, monitor, display.pointer, allow_decoration=True)


def stack_geometry(window):
    x, y, width, height = window.geometry
    window.get_geometry = lambda: SimpleNamespace(
        x=x, y=y, width=width, height=height, border_width=0
    )
    window.shape_get_rectangles = lambda _: SimpleNamespace(
        rectangles=[SimpleNamespace(x=0, y=0, width=width, height=height)]
    )


@pytest.fixture
def drag_stack(reparented):
    display, checker, monitor, _, frame, _, _, _ = reparented
    icon = add_window(display, 40, display.root, APP_PID, (100, 70, 50, 50))
    icon.props["_NET_WM_WINDOW_TYPE"] = [DND]
    icon.override = True
    display.root.children.append(icon)
    install_drag_geometry(display)
    display.root.child = icon
    display.pointer = DESTINATION
    return display, checker, monitor, frame, icon


def install_drag_geometry(display):
    for win in display.windows.values():
        stack_geometry(win)

        def translate(_, x, y, *, win=win):
            left, top, _, _ = win.geometry
            hit = next(
                (
                    child
                    for child in reversed(getattr(win, "children", ()))
                    if child.viewable == X.IsViewable
                    and child.geometry[0] <= x < child.geometry[0] + child.geometry[2]
                    and child.geometry[1] <= y < child.geometry[1] + child.geometry[3]
                ),
                None,
            )
            return SimpleNamespace(x=x - left, y=y - top, same_screen=True, child=hit)

        if win is not display.root:
            win.translate_coords = translate


@pytest.mark.parametrize("hit", ["icon", "client"])
def test_xdnd_proves_the_real_client_even_if_owned_pointer_hits_drag_icon(drag_stack, hit):
    display, checker, monitor, frame, _ = drag_stack
    if hit == "client":
        display.root.child, frame.child = frame, display.target
    original = checker.snapshot(monitor)
    checker.assert_drag_destination(original, DESTINATION)
    assert checker.assert_snapshot(original, monitor, DESTINATION, held_drag=True) == original
    if hit == "icon":
        with pytest.raises(scope.ScopeFailure, match="^pointer_scope_changed$"):
            checker.assert_snapshot(original, monitor, DESTINATION)


@pytest.mark.parametrize(
    "fault",
    [
        "outside",
        "bounded-stack",
        "foreign-icon",
        "ordinary-overlay",
        "wrong-icon-type",
        "second-icon",
        "obstruction",
        "unmapped-client",
        "bounding-hole",
        "input-hole",
        "shape-limit",
        "screen",
        "foreign-descendant",
        "no-client",
        "changing-stack",
        "depth",
    ],
)
def test_xdnd_rejects_unproved_underlying_destination(drag_stack, monkeypatch, fault):
    display, checker, monitor, frame, icon = drag_stack
    original = checker.snapshot(monitor)
    point = DESTINATION
    if fault == "outside":
        point = (display.target.geometry[0] - 1, DESTINATION[1])
    elif fault == "bounded-stack":
        monkeypatch.setattr(scope, "MAX_INVENTORY_WINDOWS", len(display.root.children) - 1)
    elif fault == "foreign-icon":
        display.owners[icon.id] = WM_PID
    elif fault == "ordinary-overlay":
        icon.override = False
    elif fault == "wrong-icon-type":
        icon.props["_NET_WM_WINDOW_TYPE"].append(MODAL)
    elif fault in {"second-icon", "obstruction", "changing-stack"}:
        rival = add_window(display, 41, display.root, APP_PID, icon.geometry)
        rival.override = fault != "obstruction"
        rival.props["_NET_WM_WINDOW_TYPE"] = [DND]
        stack_geometry(rival)
        if fault == "changing-stack":
            stacks = iter([display.root.children, [*display.root.children[:-1], rival]])
            display.root.query_tree = lambda: SimpleNamespace(children=next(stacks))
        else:
            display.root.children.insert(-1, rival)
    elif fault == "unmapped-client":
        frame.viewable = X.IsUnmapped
    elif fault in {"bounding-hole", "input-hole", "shape-limit"}:
        win = display.target
        valid = win.shape_get_rectangles
        kind_to_block = shape.SK.Input if fault == "input-hole" else shape.SK.Bounding

        def rectangles(kind):
            if kind != kind_to_block:
                return valid(kind)
            if fault == "shape-limit":
                return SimpleNamespace(
                    rectangles=valid(kind).rectangles * (scope.MAX_INVENTORY_WINDOWS + 1)
                )
            return SimpleNamespace(rectangles=[SimpleNamespace(x=0, y=0, width=10, height=10)])

        win.shape_get_rectangles = rectangles
    elif fault == "screen":
        frame.translate_coords = lambda *_: SimpleNamespace(same_screen=False)
    elif fault == "foreign-descendant":
        display.owners[display.leaf.id] = WM_PID
    elif fault == "no-client":
        frame.children = []
    elif fault == "depth":
        monkeypatch.setattr(scope, "MAX_DEPTH", 2)
    with pytest.raises(scope.ScopeFailure, match="^pointer_scope_changed$"):
        checker.assert_drag_destination(original, point)


@pytest.mark.parametrize("fault", ["unknown-hit", "foreign-icon-child", "changing-stack"])
def test_xdnd_held_pointer_requires_verified_hit_and_stable_stack(drag_stack, fault):
    display, checker, monitor, frame, icon = drag_stack
    original = checker.snapshot(monitor)
    if fault == "unknown-hit":
        # The owned pointer returned the frame itself, not the proven client.
        display.root.child, frame.child = frame, 0
    elif fault == "foreign-icon-child":
        icon.child = add_window(display, 41, icon, WM_PID, icon.geometry)
    elif fault == "changing-stack":
        stacks = iter([display.root.children, display.root.children[:-1]])
        display.root.query_tree = lambda: SimpleNamespace(children=next(stacks))
    with pytest.raises(scope.ScopeFailure, match="^pointer_scope_changed$"):
        checker.assert_snapshot(original, monitor, DESTINATION, held_drag=True)


@pytest.mark.parametrize("action", ["drag", "paint", "blocked-drop", "chrome", "counted-click"])
def test_native_guardian_limits_exceptions_and_checks_final_drop_before_move(monkeypatch, action):
    native = Native()
    request, _, proofs = _execute_environment(monkeypatch, native, mode="shared")
    events = []

    def verify_hit(
        _expected, _monitor, *, point=None, held_drag=False, allow_decoration=False, **_kw
    ):
        if point is not None:
            events.append(("hit", point, held_drag, allow_decoration))

    def verify_destination(_expected, point):
        assert native.held()["buttons"] == {1}
        assert native.pointer() != point
        events.append(("destination", point))
        if action == "blocked-drop":
            raise scope.ScopeFailure("pointer_scope_changed")

    proofs.assert_snapshot.side_effect = verify_hit
    proofs.assert_drag_destination = verify_destination
    if action in {"drag", "paint", "blocked-drop"}:
        request["action"] = {"type": "polyline", "points": [[10, 20], [30, 40]], "duration": 0}
        if action != "paint":
            request["action"]["ordinary_drag"] = True
    elif action == "counted-click":
        request["action"]["count"] = 2
    result = guardian.execute(request, controller_fd=None)
    assert result["released"] is True
    assert native.held()["buttons"] == set()
    if action in {"drag", "blocked-drop"}:
        assert events == [
            ("hit", (10, 20), False, False),
            ("hit", (10, 20), True, False),
            ("destination", (30, 40)),
        ]
    elif action == "paint":
        assert events == [("hit", (10, 20), False, False)] * 2
    if action == "blocked-drop":
        assert ("move", 30, 40) not in native.calls
        assert ("button", 1, True) in native.calls
        assert result["reason"] == "pointer_scope_changed"
    else:
        assert result["status"] == "executed"
        if action == "chrome":
            assert events == [("hit", (10, 20), False, True)]
        if action == "counted-click":
            assert events == [("hit", (10, 20), False, False)] * 3
