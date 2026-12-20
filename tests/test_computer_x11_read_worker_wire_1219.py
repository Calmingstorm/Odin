"""Exercise the persistent worker loop and X11 inventory against fake wire replies."""

import io
import json
import runpy
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.computer.runtime import x11_app_scope, x11_launcher, x11_owned_device, x11_windows
from src.computer.runtime import x11_attached_worker as worker
from tests.test_computer_x11_app_scope_r5 import Display, Window
from tests.test_computer_x11_attached_worker_r10_extra import native as native  # fixture
from tests.test_computer_x11_attached_worker_r10_extra import request as make_request


class InputStream(io.BytesIO):
    before_read = None

    def readline(self, size=-1):
        if self.before_read:
            self.before_read()
        return super().readline(size)


def wire(message):
    return json.dumps(message).encode() + b"\n"


def script(monkeypatch, stream):
    output = io.StringIO()
    alarm = Mock()
    monkeypatch.setattr(worker.signal, "alarm", alarm)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stream))
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "argv", ["worker", "--persistent"])
    monkeypatch.setattr(sys, "path", list(sys.path))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(worker.__file__, run_name="__main__")
    assert exc.value.code == 0
    return [json.loads(line) for line in output.getvalue().splitlines()], alarm


def test_one_reader_connection_rechecks_focus_topology_and_capabilities(native, monkeypatch):
    def req(operation, **kwargs):
        return make_request(operation, input_enabled=True, **kwargs)

    selected = worker.run(req("sources"))["sources"][0]
    native.closed = 0
    census = Mock()
    census._topology.return_value = []
    census.identity.return_value = [[7, "XTEST"]]
    census.owned_release_state.return_value = {"keys": [], "buttons": []}
    provision = Mock(return_value=census)
    monkeypatch.setattr(x11_owned_device, "ExistingXTest", provision)
    monkeypatch.setattr(x11_owned_device, "open_input", Mock(side_effect=AssertionError))
    # Bypass no scope checks. Only AT-SPI, which is not part of this proof, is fake.
    monkeypatch.setitem(
        sys.modules,
        "src.computer.runtime.x11_accessibility",
        SimpleNamespace(
            AttachedAccessibility=Mock(return_value=Mock(capture=Mock(side_effect=OSError))),
            public_nodes=Mock(),
        ),
    )
    inventory = Mock(side_effect=OSError("private tree error"))
    monkeypatch.setattr(x11_app_scope.AppScope, "window_inventory", inventory)

    requests = [
        req("input_capabilities"),
        req("scope_readiness"),
        req("capture", selected=selected),
        req("scope", selected=selected),
        req("capture", selected=selected, topology_revision=0),
        req("capture", selected=selected),
        req("input_capabilities"),
        req("reconcile_shared_all_up"),
        {**req("sources"), "input_enabled": False},
        {**req("sources"), "monitor_names": ["other"]},
        req("topology"),
    ]
    stream = InputStream(
        b"".join(wire({**message, "read_id": str(i)}) for i, message in enumerate(requests))
    )
    steps = 0

    def change_display():
        nonlocal steps
        if steps == 3:
            native.display.focus = native.display.root
            native.topology = replace(native.topology, event_revision=2)
        if steps == 6:
            census.owned_release_state.return_value = {"keys": [38], "buttons": []}
        steps += 1

    stream.before_read = change_display
    replies, alarm = script(monkeypatch, stream)
    assert [r["read_id"] for r in replies] == list(map(str, range(len(requests))))
    assert all(type(r["read_ready_ns"]) is int for r in replies)
    assert all(type(r["read_timings_ms"]) is dict for r in replies)
    assert replies[0]["released"] is True and replies[6]["released"] is False
    assert "connection" in replies[0]["read_timings_ms"]
    assert all("connection" not in r["read_timings_ms"] for r in replies[1:])
    assert replies[1]["scope_readiness"] == [{"name": "screen", "eligible": True, "reason": None}]
    assert replies[2]["input_scope"]["window"] == 20
    assert replies[2]["window_inventory"] is None  # failed inventory doesn't drop valid scope
    assert replies[3]["input_scope"] is None and "image" not in replies[3]
    assert replies[4]["error"] == "stale_capture_topology" and "image" not in replies[4]
    assert replies[5]["input_scope"] is None and "image" in replies[5]
    assert replies[5]["input_scope_reason"] in x11_app_scope.SCOPE_REASONS
    assert replies[7]["error"] == "unsupported_operation"
    assert replies[8]["error"] == replies[9]["error"] == "attachment_changed"
    assert replies[10]["topology_revision"] == 2
    assert replies[10]["sources"] == [selected]
    assert native.closed == 1 and native.images == 2
    assert inventory.call_count == 2 and provision.call_count == census.close.call_count == 2
    x11_owned_device.open_input.assert_not_called()
    assert [call.args[0] for call in alarm.call_args_list] == [5] + [5, 0] * len(requests)


@pytest.mark.parametrize("trailing", [b"{}", b"x" * 32768 + b"\n"])
def test_reader_exits_on_unframed_followup_without_accepting_a_later_request(
    native, monkeypatch, trailing
):
    first = make_request("sources", read_id="first")
    second = make_request("sources", read_id="second")
    stream = InputStream(wire(first) + trailing + wire(second))
    if trailing == b"{}":
        # Deliver an incomplete record with no following newline, as on EOF.
        stream = InputStream(wire(first) + trailing)
    replies, _ = script(monkeypatch, stream)
    assert [r["read_id"] for r in replies] == ["first"]
    assert native.closed == 1 and native.images == 0


@pytest.mark.parametrize("change", [None, "topology", "focus", "discover"])
def test_map_candidates_are_published_only_after_a_fresh_scope_and_topology_check(
    native, monkeypatch, change
):
    original = worker.run(make_request("sources"))["sources"][0]
    actual_scope = worker.run(make_request("scope", selected=original, input_enabled=True))[
        "input_scope"
    ]
    unfocused = {**actual_scope, "window": 21, "focused": False, "keyboard_focus": 21}
    monkeypatch.setitem(
        sys.modules,
        "src.computer.runtime.x11_accessibility",
        SimpleNamespace(AttachedAccessibility=Mock(return_value=Mock()), public_nodes=Mock()),
    )

    # The discoverer returns the private evidence measured before these simulated races.
    def discover(scope, topology, sources):
        if change == "topology":
            native.topology = replace(topology, event_revision=topology.event_revision + 1)
        elif change == "focus":
            native.display.focus = native.display.root
        elif change == "discover":
            raise OSError("private X diagnostic")
        return {
            "focused": actual_scope,
            "blocker": None,
            "windows": [
                {
                    "source": sources[0],
                    "blocker": None,
                    "scope": unfocused,
                    "interior": [1, 1, 5, 4],
                },
                {
                    "source": sources[0],
                    "blocker": "blocked",
                    "scope": actual_scope,
                    "interior": [0, 0, 2, 2],
                },
            ],
        }

    monkeypatch.setattr(x11_windows, "discover", discover)
    catalog = Mock(return_value=[{"desktop_id": "fixture.desktop"}])
    monkeypatch.setattr(x11_launcher, "available_apps", catalog)
    request = make_request("capture_map", selected=original, input_enabled=True)
    rendered = worker.run(request)
    assert rendered["ok"] is True and rendered["input_scope"] == actual_scope
    if change:
        assert rendered["desktop"] == {
            "blocker": "window_map_unavailable",
            "focused": None,
            "windows": [],
        }
        assert rendered["focus_candidate_token"] is None
        catalog.assert_not_called()
    else:
        (candidate,) = rendered["focus_candidate_token"]
        assert candidate == {
            "token": worker.focus_token(unfocused),
            "rect": [1, 1, 5, 4],
            "keyboard_focus": unfocused["keyboard_focus"],
        }
        assert rendered["desktop"]["open_apps"] == [{"desktop_id": "fixture.desktop"}]
        assert catalog.call_args.args[0]["session_uid"] == actual_scope["process"]["uid"]


@pytest.mark.parametrize("mutation", ["revision_type", "bad_crop", "legacy_master", "unproven"])
def test_invalid_reader_requests_never_open_input_or_take_a_raster(native, monkeypatch, mutation):
    selected = worker.run(make_request("sources"))["sources"][0]
    census = Mock()
    census._topology.return_value = [(8, "Odin persistent old", 1)]
    census.identity.side_effect = [[7], [8]]
    monkeypatch.setattr(
        x11_owned_device, "ExistingXTest", census_factory := Mock(return_value=census)
    )
    if mutation == "revision_type":
        request = make_request("capture", selected=selected, topology_revision=True)
        reason = "stale_capture_topology"
    elif mutation == "bad_crop":
        request = make_request("capture", selected=selected, crop={"x": 0})
        reason = "invalid_source_crop"
    elif mutation == "legacy_master":
        request = make_request("input_capabilities")
        reason = "other_odin_masters_present"
    else:
        request = make_request("reconcile_shared_all_up", expected_device_identity=[7])
        reason = "input_device_identity_changed"
    with pytest.raises(ValueError, match=reason):
        worker.run(request)
    expected = int(mutation in {"legacy_master", "unproven"})
    assert census_factory.call_count == census.close.call_count == expected
    assert native.images == 0


def inventory_wire(monkeypatch, display, trace, fail):
    class Pending:
        def __init__(self, kind, connection, window, defer):
            assert connection is display and defer is True
            self.kind, self.window = kind, window
            trace.append(("queue", kind, window))

        def reply(self):
            trace.append(("reply", self.kind, self.window))
            if fail == (self.kind, self.window):
                raise LookupError("test BadWindow")
            entry = display.windows[self.window]
            if self.kind == "attributes":
                attrs = entry.get_attributes()
                self.map_state, self.override_redirect = attrs.map_state, attrs.override_redirect
            else:
                self.children = entry.query_tree().children

    def attributes(*, display, window, defer):
        return Pending("attributes", display, window, defer)

    def tree(*, display, window, defer):
        return Pending("tree", display, window, defer)

    monkeypatch.setitem(
        sys.modules,
        "Xlib.protocol",
        SimpleNamespace(request=SimpleNamespace(GetWindowAttributes=attributes, QueryTree=tree)),
    )
    monkeypatch.setitem(sys.modules, "Xlib.xobject.drawable", SimpleNamespace(Window=Window))
    monkeypatch.setitem(
        sys.modules,
        "Xlib",
        SimpleNamespace(X=SimpleNamespace(IsViewable=2, IsUnviewable=1, IsUnmapped=0)),
    )
    monkeypatch.setitem(
        sys.modules, "Xlib.ext", SimpleNamespace(res=SimpleNamespace(LocalClientPIDMask=2))
    )


@pytest.mark.parametrize("fail", [None, ("attributes", 27), ("tree", 27)])
def test_inventory_pipelines_bounded_batches_and_never_proves_absence_after_a_bad_reply(
    monkeypatch, fail
):
    display = Display()
    trace = []
    inventory_wire(monkeypatch, display, trace, fail)
    monkeypatch.setattr(x11_app_scope, "INVENTORY_BATCH", 2)
    monkeypatch.setattr(x11_app_scope, "_process_identity", lambda pid: {"pid": pid})
    extra, unmapped = Window(display, 26, display.root), Window(display, 27, display.root)
    unmapped.viewable = 0
    display.windows.update({26: extra, 27: unmapped})
    display.root.children = [display.target, extra, unmapped]
    display.target.children = [display.leaf]
    scope = x11_app_scope.AppScope(display)
    expected = scope.snapshot(SimpleNamespace(x=0, y=0, width=800, height=600))
    if fail:
        with pytest.raises(LookupError, match="BadWindow"):
            scope.window_inventory(expected)
    else:
        result = scope.window_inventory(expected)
        assert result["complete"] is True
        assert result["windows"] == [(10, 2), (20, 2), (21, 2), (26, 2), (27, 0)]
    assert trace[:8] == [
        ("queue", "attributes", 10),
        ("queue", "tree", 10),
        ("reply", "attributes", 10),
        ("reply", "tree", 10),
        ("queue", "attributes", 27),
        ("queue", "tree", 27),
        ("queue", "attributes", 26),
        ("queue", "tree", 26),
    ]
    if fail:
        assert trace[-1] == ("reply", *fail)
    else:
        assert trace[8:14] == [
            ("reply", "attributes", 27),
            ("reply", "tree", 27),
            ("reply", "attributes", 26),
            ("reply", "tree", 26),
            ("queue", "attributes", 20),
            ("queue", "tree", 20),
        ]
