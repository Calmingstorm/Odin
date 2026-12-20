"""Private desktop transitions against simulated X11 and launch boundaries."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from Xlib import X

from src.computer.runtime import x11_attached_worker, x11_owned_device
from src.computer.runtime import x11_desktop as desktop
from src.computer.runtime.x11_launcher import Launch, LauncherError

UID = 4123
APP = "org.x.editor.desktop"
MONITOR = {"index": 0, "name": "fixture-monitor"}
OTHER_MONITOR = {"index": 1, "name": "other-monitor"}


def _scope(window, uid=UID, **changes):
    return {
        "window": window,
        "focus_window": window + 1,
        "focus_path": [window + 1, window],
        "process": {"uid": uid, "exe": "/usr/bin/editor", "trusted_executable": True, "pid": 87},
        "window_rect": [5, 5, 20, 20],
        "rect": [5, 5, 20, 20],
        "source_rect": [0, 0, 100, 100],
        "topology": ["fixture"],
        "transient_chain": [],
        "transient_processes": [],
        "wm_class": ["test"],
        "types": ["normal"],
        "ancestor_path": [window, window + 2],
        "modal": False,
        "window_kind": "normal",
        **changes,
    }


def _row(scope, *, active=False, source=MONITOR, blocker=None):
    return {"source": source, "scope": scope, "active": active, "blocker": blocker}


def _inventory(*rows, focused=None, keyboard_focus=1, blocker=None):
    return {
        "windows": list(rows),
        "focused": focused,
        "keyboard_focus": keyboard_focus,
        "blocker": blocker,
    }


def _receipt(status, *, attempted=False, dispatched=False, located=None):
    return {
        "ok": True,
        "released": True,
        "status": status,
        "attempted": attempted,
        "dispatched": dispatched,
        "located": located,
    }


@pytest.fixture
def worker(monkeypatch):
    """All native reads, effects, fds, and time are fixture-controlled."""
    activation_atom = 111
    root = SimpleNamespace(send_event=Mock())
    display = SimpleNamespace(screen=lambda: SimpleNamespace(root=root), sync=Mock())
    app_scope = SimpleNamespace(
        connection=display,
        _atom=Mock(return_value=activation_atom),
        _values=Mock(return_value=[activation_atom]),
        _window=lambda wid: wid,
        _property=Mock(return_value=None),
    )
    topology = {"fixture": "topology"}
    conn = SimpleNamespace(
        _display=display,
        topology=Mock(return_value=topology),
        named_sources=Mock(return_value=[MONITOR, OTHER_MONITOR]),
        power_status=Mock(return_value="display_awake"),
        close=Mock(),
    )
    device_id = {"native": (6, 8)}
    native = SimpleNamespace(
        identity=Mock(return_value=device_id),
        owned_release_state=Mock(return_value={"keys": []}),
        physical_held=Mock(return_value={"keys": [], "buttons": []}),
        physical_events=Mock(return_value=[]),
        close=Mock(),
    )
    watch = SimpleNamespace(drain=Mock(return_value=1), touched=None, close=Mock())
    log = Mock()
    attach = Mock(return_value=conn)
    device = Mock(return_value=native)
    observe = Mock(return_value=watch)
    authorize = Mock()
    discover = Mock()
    for name, mock in (
        ("attach", attach),
        ("device", device),
        ("watch", observe),
        ("drain", watch.drain),
        ("authorize", authorize),
        ("discover", discover),
        ("send", root.send_event),
        ("sync", display.sync),
        ("close_conn", conn.close),
        ("close_native", native.close),
        ("close_watch", watch.close),
    ):
        log.attach_mock(mock, name)
    monkeypatch.setattr(x11_attached_worker, "AttachedConnection", attach)
    monkeypatch.setattr(x11_owned_device, "ExistingXTest", device)
    monkeypatch.setattr(desktop, "IncarnationWatch", observe)
    monkeypatch.setattr(desktop, "AppScope", Mock(return_value=app_scope))
    monkeypatch.setattr(desktop, "discover", discover)
    monkeypatch.setattr(desktop.lifecycle, "REVOKED", False)
    poll = Mock(return_value=([], [], []))
    monkeypatch.setattr(desktop, "select", SimpleNamespace(select=poll))
    clock = SimpleNamespace(now=100.0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(desktop, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    session_uid = Mock(return_value=UID)
    monkeypatch.setattr(desktop, "session_uid", session_uid)
    spawn = Mock()

    def launch(config, desktop_id, *, expected_uid, before_effect):
        assert config == {
            "display_name": ":918",
            "xauthority": "",
            "monitor_names": [MONITOR["name"]],
        }
        assert desktop_id == APP and expected_uid == UID
        before_effect()
        spawn()
        return Launch("/fixture/editor.service", "fixture-startup-id", ("editor",))

    launch_adapter = Mock(side_effect=launch)
    monkeypatch.setattr(desktop, "launch", launch_adapter)
    matches = Mock(side_effect=lambda launched, process: process["pid"] == 87)
    monkeypatch.setattr(desktop, "in_launch_session", matches)
    prior, target = _scope(20), _scope(30)
    request = {
        "operation": "activate_window",
        "display_name": ":918",
        "xauthority": "",
        "monitor_names": [MONITOR["name"]],
        "selected": MONITOR,
        "scope": target,
        "prior_focus": prior,
        "keyboard_focus": prior["focus_window"],
        "expected_device_identity": {"native": [6, 8]},
    }
    before = _inventory(_row(target), focused=prior, keyboard_focus=prior["focus_window"])
    discover.return_value = before
    return SimpleNamespace(
        request=request,
        before=before,
        target=target,
        prior=prior,
        log=log,
        run=lambda: desktop.execute_transition(request, authorize=authorize, controller_fd=44),
        conn=conn,
        native=native,
        watch=watch,
        authorize=authorize,
        discover=discover,
        display=display,
        root=root,
        app_scope=app_scope,
        poll=poll,
        clock=clock,
        session_uid=session_uid,
        launch=launch_adapter,
        spawn=spawn,
        matches=matches,
    )


def test_pager_activation_sends_one_ewmh_event_then_verifies_focus(worker):
    w = worker
    focused = _row({**w.target, "focus_window": 34}, active=True, blocker="already_focused")
    w.discover.side_effect = [w.before, _inventory(focused)]
    assert w.run() == _receipt("located", attempted=True, dispatched=True, located=focused)
    w.authorize.assert_called_once_with()
    w.root.send_event.assert_called_once()
    event = w.root.send_event.call_args.args[0]
    assert event.type == X.ClientMessage
    assert event.window == w.target["window"]
    assert event.client_type == 111
    assert event.data == (32, [2, X.CurrentTime, 0, 0, 0])
    assert w.root.send_event.call_args.kwargs == {
        "event_mask": X.SubstructureRedirectMask | X.SubstructureNotifyMask,
    }
    assert [call[0] for call in w.log.mock_calls] == [
        "attach",
        "device",
        "watch",
        "drain",
        "authorize",
        "drain",
        "discover",
        "drain",
        "send",
        "sync",
        "drain",
        "discover",
        "drain",
        "close_watch",
        "close_native",
        "close_conn",
    ]
    w.native.physical_events.assert_called_with(include_motion=True)
    w.poll.assert_called_with([44], [], [], 0)
    w.launch.assert_not_called()


@pytest.mark.parametrize("kind", ["missing-display", "unsupported-op", "missing-monitor"])
def test_invalid_request_is_refused_without_authority_or_effect(worker, kind):
    w = worker
    if kind == "missing-display":
        w.request["display_name"] = None
    elif kind == "unsupported-op":
        w.request["operation"] = "click"
    else:
        w.conn.named_sources.return_value = [OTHER_MONITOR]
    assert w.run() == _receipt("target_changed" if kind == "missing-monitor" else "unavailable")
    w.authorize.assert_not_called()
    w.root.send_event.assert_not_called()
    w.discover.assert_not_called()
    assert w.conn.close.call_count == (kind == "missing-monitor")


@pytest.mark.parametrize("no_atom", [False, True])
def test_wm_must_advertise_activation_without_falling_back_to_focus_input(worker, no_atom):
    w = worker
    if no_atom:
        w.app_scope._atom.return_value = 0
    else:
        w.app_scope._values.return_value = [222]
    assert w.run() == _receipt("activation_unavailable")
    w.root.send_event.assert_not_called()
    w.discover.assert_not_called()
    w.display.sync.assert_not_called()
    w.launch.assert_not_called()


@pytest.mark.parametrize(
    "kind",
    [
        "unknown-focus",
        "hotkey-focus",
        "keyboard-focus",
        "blocked",
        "moved-monitor",
        "already-active",
        "replaced-window",
        "window-gone",
    ],
)
def test_preflight_requires_same_focus_and_matching_inactive_window(worker, kind):
    w = worker
    varied = deepcopy(w.before)
    row = varied["windows"][0]
    if kind == "unknown-focus":
        varied["blocker"] = "focus_unavailable_or_outside_grant"
    elif kind == "hotkey-focus":
        varied["focused"] = _scope(40)
    elif kind == "keyboard-focus":
        varied["keyboard_focus"] = 88
    elif kind == "blocked":
        row["blocker"] = "transient_open"
    elif kind == "moved-monitor":
        row["source"] = OTHER_MONITOR
    elif kind == "already-active":
        row["active"] = True
    elif kind == "replaced-window":
        row["scope"]["process"]["exe"] = "/usr/bin/wrong-exe"
    else:
        varied["windows"].clear()
    w.discover.return_value = varied
    assert w.run() == _receipt("target_changed")
    w.authorize.assert_called_once_with()
    w.root.send_event.assert_not_called()


@pytest.mark.parametrize(
    ("kind", "status"),
    [
        ("revoked", "unavailable"),
        ("controller-readable", "unavailable"),
        ("expired", "unavailable"),
        ("asleep", "target_changed"),
        ("topology", "target_changed"),
        ("device", "target_changed"),
        ("owned-held", "target_changed"),
        ("target-reused", "target_changed"),
        ("prior-reparented", "target_changed"),
        ("watch-unknown", "target_changed"),
        ("key-held", "user_active"),
        ("button-held", "user_active"),
        ("motion", "user_active"),
    ],
)
def test_native_guard_rechecks_after_discovery_and_before_sending(
    worker, monkeypatch, kind, status
):
    w = worker

    def changed(*args):
        if kind == "revoked":
            monkeypatch.setattr(desktop.lifecycle, "REVOKED", True)
        elif kind == "controller-readable":
            w.poll.return_value = ([44], [], [])
        elif kind == "expired":
            w.clock.now += 5
        elif kind == "asleep":
            w.conn.power_status.return_value = "display_asleep"
        elif kind == "topology":
            w.conn.topology.return_value = {"fixture": "hotplug"}
        elif kind == "device":
            w.native.identity.return_value = {"native": (6, 11)}
        elif kind == "owned-held":
            w.native.owned_release_state.return_value = {"key": [37]}
        elif kind in {"target-reused", "prior-reparented", "watch-unknown"}:
            w.watch.drain.return_value = 2
            w.watch.touched = {
                "target-reused": {w.target["window"]},
                "prior-reparented": {w.prior["ancestor_path"][-1]},
                "watch-unknown": None,
            }[kind]
        elif kind == "key-held":
            w.native.physical_held.return_value = {"keys": [37], "buttons": []}
        elif kind == "button-held":
            w.native.physical_held.return_value = {"keys": [], "buttons": [1]}
        elif kind == "motion":
            w.native.physical_events.return_value = ["motion"]
        return w.before

    w.discover.side_effect = changed
    assert w.run() == _receipt(status)
    assert w.discover.call_count == 1
    w.root.send_event.assert_not_called()
    w.watch.close.assert_called_once_with()
    w.native.close.assert_called_once_with()
    w.conn.close.assert_called_once_with()


def test_authorization_failure_closes_resources_and_redacts_private_details(worker):
    w = worker
    w.authorize.side_effect = RuntimeError("private native/session details")
    assert w.run() == _receipt("unavailable")
    w.root.send_event.assert_not_called()
    w.discover.assert_not_called()
    assert [call[0] for call in w.log.mock_calls][-4:] == [
        "authorize",
        "close_watch",
        "close_native",
        "close_conn",
    ]


def test_failed_wm_sync_is_an_attempt_and_never_retried(worker):
    w = worker
    w.display.sync.side_effect = RuntimeError("native error mentions a private window")
    assert w.run() == _receipt("unavailable", attempted=True)
    w.root.send_event.assert_called_once()
    assert w.discover.call_count == 1


def test_activation_discovery_retries_without_resending_and_still_requires_exact_target(worker):
    w = worker
    focus = _row(w.target, active=True, blocker="already_focused")
    wrong_source = {**focus, "source": OTHER_MONITOR}
    modal = {**focus, "scope": {**w.target, "modal": True}}
    moved = {**focus, "scope": {**w.target, "window_rect": [12, 13, 20, 20]}}
    switched = _inventory(focus)
    w.watch.drain.side_effect = [1, 2, 2] + [2] * 32
    w.watch.touched = {987}
    w.discover.side_effect = [
        w.before,
        RuntimeError("transitional private error"),
        _inventory(blocker="transient"),
        _inventory(_row(w.target), wrong_source, modal, moved),
        switched,
    ]
    assert w.run() == _receipt("located", attempted=True, dispatched=True, located=focus)
    w.root.send_event.assert_called_once()
    assert w.discover.call_count == 5


def test_wm_event_is_not_focus_proof_and_times_out_without_retrying_effect(worker):
    w = worker
    assert w.run() == _receipt("not_located", attempted=True, dispatched=True)
    assert 1.25 <= w.clock.now - 100.0 < 1.4
    assert w.discover.call_count > 2
    w.root.send_event.assert_called_once()


def _open(worker, *, has_prior=True):
    worker.request.update(operation="open_app", scope=None, desktop_id=APP)
    if not has_prior:
        worker.request.update(prior_focus=None, keyboard_focus=1)
        worker.before.update(focused=None, keyboard_focus=1)


@pytest.mark.parametrize("has_prior", [True, False])
def test_launch_waits_for_trusted_focus_rather_than_selecting_first_visible_row(worker, has_prior):
    w = worker
    _open(w, has_prior=has_prior)
    first_visible = _row(_scope(44), source=OTHER_MONITOR)
    focus = _row(_scope(48), active=True, blocker="already_focused")
    candidates = _inventory(
        _row(_scope(40, uid=UID + 1), active=True),
        _row(_scope(50, window_kind="splash"), active=True),
        _row(_scope(41, process={"uid": UID, "exe": "/unexpected/xed"}), active=True),
        _row(_scope(42), blocker="transient_open"),
        first_visible,
        _row(_scope(46)),
    )
    w.discover.side_effect = [w.before, candidates, _inventory(first_visible, focus)]
    assert w.run() == _receipt("located", attempted=True, dispatched=True, located=focus)
    w.session_uid.assert_called_once()
    w.launch.assert_called_once()
    w.spawn.assert_called_once_with()
    w.root.send_event.assert_not_called()


def test_launch_only_reports_an_unfocused_window_near_deadline_when_no_focus_arrives(worker):
    w = worker
    _open(w)
    first = _row(_scope(42), source=OTHER_MONITOR)

    def discover(*args):
        if w.discover.call_count == 1:
            return w.before
        return _inventory(_row(_scope(41), blocker="transient_open"), first, _row(_scope(43)))

    w.discover.side_effect = discover
    assert w.run() == _receipt("located", attempted=True, dispatched=True, located=first)
    assert 4.7 <= w.clock.now - 100.0 < 5
    assert not first["active"]
    w.spawn.assert_called_once_with()


@pytest.mark.parametrize(
    "match",
    ["startup", "leader", "class", "handoff", "stale", "spoof", "other", "ambiguous", "unreadable"],
)
def test_single_instance_requires_new_launch_evidence_and_no_ambiguous_class(worker, match):
    w = worker
    _open(w)
    snap = _scope(45, client_leader=906)
    snap["process"]["pid"] = 90
    if match == "spoof":
        snap["process"]["trusted_executable"] = False
    active = match != "ambiguous"
    row = _row(snap, active=active, blocker="already_focused" if active else None)
    if match in {"stale", "handoff"}:
        w.before["windows"].append(_row(snap, active=match == "stale"))
    after = _inventory(row)
    if match == "ambiguous":
        after["windows"].append(_row({**snap, "window": 46}))

    def property_for(wid, name):
        if match == "unreadable":
            raise OSError("gone")
        if name == "WM_CLASS":
            value = (
                b"tool\0Editor\0"
                if match not in {"other", "leader", "startup"}
                else b"tool\0other-Editor\0"
            )
        else:
            value = (
                b"fixture-startup-id"
                if (match, wid) in {("startup", 45), ("leader", 906)}
                else b"different"
            )
        return SimpleNamespace(format=8, value=value)

    w.app_scope._property.side_effect = property_for
    w.discover.side_effect = lambda *args: w.before if w.discover.call_count == 1 else after
    if match in {"startup", "leader", "class", "handoff"}:
        assert w.run() == _receipt("located", attempted=True, dispatched=True, located=row)
    else:
        assert w.run() == _receipt("not_located", attempted=True, dispatched=True)
        assert 5 <= w.clock.now - 100 < 5.1
    w.spawn.assert_called_once_with()


def test_launch_refuses_other_users_and_does_not_call_adapter(worker):
    w = worker
    _open(w)
    w.session_uid.return_value = UID + 1
    assert w.run() == _receipt("target_changed")
    w.launch.assert_not_called()
    w.discover.assert_not_called()


@pytest.mark.parametrize(
    ("blocker", "status"),
    [
        ("desktop_session_unverified", "desktop_session_unverified"),
        ("desktop_app_not_available", "desktop_app_not_available"),
        ("opaque runtime error", "unavailable"),
    ],
)
def test_launch_adapter_failure_before_guard_has_no_attempt(worker, blocker, status):
    w = worker
    _open(w)
    w.launch.side_effect = LauncherError(blocker)
    assert w.run() == _receipt(status)
    w.spawn.assert_not_called()
    w.discover.assert_not_called()


def test_failed_user_service_start_is_attempted_without_window_guess_or_retry(worker):
    w = worker
    _open(w)

    def failed_start(*args, before_effect, **kwargs):
        before_effect()
        w.spawn()
        raise LauncherError("desktop_app_dispatch_failed")

    w.launch.side_effect = failed_start
    assert w.run() == _receipt("unavailable", attempted=True)
    w.spawn.assert_called_once_with()
    assert w.discover.call_count == 1
    w.matches.assert_not_called()


def test_launch_adapter_may_request_the_effect_guard_only_once(worker):
    w = worker
    _open(w)

    def duplicate(*args, before_effect, **kwargs):
        before_effect()
        w.spawn()
        before_effect()
        pytest.fail("duplicate guard authorized a second effect")

    w.launch.side_effect = duplicate
    assert w.run() == _receipt("unavailable", attempted=True)
    w.spawn.assert_called_once_with()
    assert w.discover.call_count == 1


def test_activation_guard_rejects_lost_target_after_apparent_focus(worker):
    w = worker
    focus = _row(w.target, active=True, blocker="already_focused")

    def discover(*args):
        if w.discover.call_count == 1:
            return w.before
        w.watch.drain.return_value = 2
        w.watch.touched = {w.target["window"]}
        return _inventory(focus)

    w.discover.side_effect = discover
    assert w.run() == _receipt("target_changed", attempted=True, dispatched=True)
    w.root.send_event.assert_called_once()
