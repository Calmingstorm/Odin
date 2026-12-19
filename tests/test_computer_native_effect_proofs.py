"""Native map evidence for dialog returns and popup presence, without X11 I/O."""

from types import SimpleNamespace

import pytest

from src.computer.runtime.x11_appearance import appearance_transition, dialog_return_transition
from tests.test_computer_r19_effects import native_transition
from tests.test_computer_x11_app_scope_r5 import Window
from tests.test_computer_x11_popup_r11 import app, popup  # noqa: F401


def closing_dialog(kind="dialog", state="unmapped"):
    new, old, parent, child = native_transition(kind)
    for scope in (parent, child):
        scope.update(focused=True, source_rect=[100, 200, 800, 600], source_origin=[100, 200])
    if state == "destroyed":
        new["windows"].remove([20, 0])
    return old, new, child, parent, state


@pytest.mark.parametrize("state", ["unmapped", "destroyed"])
@pytest.mark.parametrize("kind", ["dialog", "normal"])
def test_only_same_process_direct_transient_return_is_proved(state, kind):
    assert dialog_return_transition(*closing_dialog(kind, state)) == {
        "method": "native_complete_map_inventory_transition",
        "kind": "dialog",
        "appeared": False,
        "returned_to_transient_parent": True,
    }


@pytest.mark.parametrize(
    "change",
    [
        "incomplete",
        "empty",
        "duplicate",
        "missing_root",
        "same_process_sibling",
        "grandparent",
        "wrong_identity",
        "missing_identity",
        "restarted_parent",
        "parent_was_hidden",
        "unviewable_child",
        "mapped_child",
        "destroyed_still_listed",
        "unfocused",
        "unknown_prompt",
        "changed_monitor",
        "menu",
    ],
)
def test_no_close_from_focus_or_ambiguous_provenance(change):
    old, new, child, parent, state = closing_dialog()
    if change == "incomplete":
        new["complete"] = False
    elif change == "empty":
        old["windows"] = []
    elif change == "duplicate":
        new["windows"].append([20, 2])
    elif change == "missing_root":
        old["windows"].remove([2, 2])
    elif change == "same_process_sibling":
        old["windows"].append([30, 2])
        new["windows"].append([30, 2])
        parent["window"] = new["target"] = 30
    elif change == "grandparent":
        child["transient_chain"].insert(0, 30)
        child["transient_processes"].append(child["process"])
    elif change == "wrong_identity":
        child["transient_processes"] = [{"pid": 100, "start_ticks": 51}]
    elif change == "missing_identity":
        child.pop("transient_processes")
    elif change == "restarted_parent":
        parent["process"] = new["process"] = {"pid": 100, "start_ticks": 51}
    elif change == "parent_was_hidden":
        old["windows"][1][1] = 0
    elif change == "unviewable_child":
        new["windows"][2][1] = 1
    elif change == "mapped_child":
        new["windows"][2][1] = 2
    elif change == "destroyed_still_listed":
        state = "destroyed"
    elif change == "unfocused":
        parent["focused"] = False
    elif change == "unknown_prompt":
        parent["modal_kind"] = "unknown"
    elif change == "changed_monitor":
        parent["source_origin"] = [0, 0]
    else:
        child["window_kind"] = "menu"
    assert dialog_return_transition(old, new, child, parent, state) is None


@pytest.mark.parametrize(
    "fault", [None, "foreign", "hidden", "cycle", "non_menu", "other_monitor", "edge"]
)
def test_cropped_submenu_needs_an_unbroken_monitor_local_chain(app, fault):  # noqa: F811
    display, checker, monitor = app
    scope = checker.snapshot(monitor)
    first = popup(display, checker)
    second = Window(display, 31, display.root)
    second.override, second.geometry = True, [500, 100, 40, 40]
    second.props = {"_NET_WM_WINDOW_TYPE": [700], "WM_TRANSIENT_FOR": [30]}
    display.windows[31], display.owners[31] = second, 1234
    display.root.children = [display.target, first, second]
    display.target.children = [display.leaf]
    crop = SimpleNamespace(x=500, y=100, width=50, height=50)
    if fault == "foreign":
        display.owners[30] = 5678
    elif fault == "hidden":
        first.viewable = 0
    elif fault == "cycle":
        first.props["WM_TRANSIENT_FOR"] = [31]
    elif fault == "non_menu":
        first.props["_NET_WM_WINDOW_TYPE"] = [999]
    elif fault == "other_monitor":
        first.geometry[0] = 800
    elif fault == "edge":
        crop.x = 540
    old = checker.window_inventory(scope, crop=crop)
    new = checker.window_inventory(scope, crop=crop)
    assert new["menus"] == ([31] if fault is None else [])
    transition = appearance_transition(old, new, scope, scope)
    assert transition["kind"] == "normal" and transition["appeared"] is False
    assert transition.get("menu_visible", False) is (fault is None)


@pytest.mark.parametrize("x, visible", [(499, True), (500, False)])
def test_focused_menu_must_intersect_the_current_view(app, x, visible):  # noqa: F811
    display, checker, monitor = app
    menu = popup(display, checker)
    display.root.children = [display.target, menu]
    display.target.children = [display.leaf]
    scope = checker._snapshot(monitor, candidate=menu)
    crop = SimpleNamespace(x=x, y=120, width=10, height=10)
    sample = checker.window_inventory(scope, crop=crop)
    assert sample["focused_menu_in_view"] is visible
    transition = appearance_transition(sample, sample, scope, scope)
    assert transition["kind"] == "menu" and transition["appeared"] is False
    assert transition.get("menu_visible", False) is visible
