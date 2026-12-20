"""Synthetic XRes/EWMH shell focus through the real capture and transition gates."""

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.computer.controller import ComputerController
from src.computer.integration import ComputerIntegration
from src.computer.models import ComputerError, RequestContext
from src.computer.runtime import (
    x11_app_scope,
    x11_attached,
    x11_desktop,
    x11_launcher,
    x11_owned_device,
    x11_windows,
)
from src.computer.runtime import x11_attached_worker as worker
from src.computer.runtime.x11_capture import Monitor, Topology
from src.computer.runtime.x11_recovery import recoverable_scope, scope_windows
from src.computer.store import ComputerStore
from tests.test_computer_dispatch_r3 import dispatch_state, facade
from tests.test_computer_native_vision_r5 import client, serving
from tests.test_computer_review_r3 import call, delivery_runner
from tests.test_computer_slice4_contract import catalog, settings
from tests.test_computer_x11_app_scope_r5 import Window
from tests.test_computer_x11_attached_worker_r10_extra import native as native  # fixture
from tests.test_computer_x11_attached_worker_r10_extra import request

DESKTOP, DOCK, DIALOG, NORMAL, MODAL, HIDDEN = range(700, 706)
APP = "files.desktop"


@pytest.fixture
def scene(native, monkeypatch):
    display = native.display
    desktop, root = display.target, display.root
    atoms = {
        "_NET_WM_WINDOW_TYPE_DESKTOP": DESKTOP,
        "_NET_WM_WINDOW_TYPE_DOCK": DOCK,
        "_NET_WM_WINDOW_TYPE_DIALOG": DIALOG,
        "_NET_WM_WINDOW_TYPE_NORMAL": NORMAL,
        "_NET_WM_STATE_MODAL": MODAL,
        "_NET_WM_STATE_HIDDEN": HIDDEN,
    }
    display.intern_atom = lambda name, only_if_exists: atoms.get(name, name)
    root.geometry = [0, 0, 320, 240]
    desktop.geometry = root.geometry.copy()
    desktop.props.update(_NET_WM_WINDOW_TYPE=[DESKTOP], WM_CLASS=b"nemo-desktop")
    display.monitors[0].width_in_pixels = 320
    display.monitors[0].height_in_pixels = 240
    native.topology = Topology(1, 320, 240, (Monitor((42, (88,)), 0, 0, 320, 240),))
    frame = Window(display, 30, root)
    files = Window(display, 31, frame)
    files.props.update(WM_STATE=[1, 0], _NET_WM_WINDOW_TYPE=[NORMAL], WM_CLASS=b"files")
    files_leaf = Window(display, 32, files)
    for window in (frame, files, files_leaf):
        display.windows[window.id] = window
        display.owners[window.id] = 5678 if window != frame else 9012
    root.children = [desktop, frame]
    root.props["_NET_CLIENT_LIST_STACKING"] = [desktop.id, files.id]
    for window in root.children:
        window.get_geometry = lambda w=window: SimpleNamespace(
            x=w.geometry[0],
            y=w.geometry[1],
            width=w.geometry[2],
            height=w.geometry[3],
            border_width=0,
        )
    identities = {
        pid: dict(pid=pid, uid=1000, start_ticks=10, exe="/usr/bin/" + exe)
        for pid, exe in [(1234, "nemo-desktop"), (5678, "files")]
    }
    monkeypatch.setattr(x11_app_scope, "_process_identity", lambda pid: identities[pid].copy())
    monkeypatch.setattr(x11_launcher, "available_apps", Mock(return_value=[APP]))
    sources = worker.run(request())["sources"]
    scope = x11_app_scope.AppScope(display)
    return SimpleNamespace(
        display=display,
        scope=scope,
        files=files,
        files_leaf=files_leaf,
        desktop=desktop,
        identities=identities,
        monitor=native.topology.monitors[0],
        discover=lambda: x11_windows.discover(scope, native.topology, sources),
        capture=lambda: worker.run(request("capture_map", selected=sources[0], input_enabled=True)),
    )


@pytest.mark.parametrize("kind", [DESKTOP, DOCK])
def test_shell_is_only_a_private_switch_origin_never_an_input_target(scene, kind):
    scene.desktop.props["_NET_WM_WINDOW_TYPE"] = [kind]
    if kind == DOCK:
        scene.desktop.geometry[3] = 24
        scene.display.focus = scene.desktop
    reply = scene.capture()
    assert reply["input_scope"] is reply["focus_candidate_token"] is None
    assert reply["input_scope_reason"] == "no_focused_application"
    desktop = reply["desktop"]
    assert not desktop["blocker"] and desktop["open_apps"] == [APP]
    assert x11_launcher.available_apps.call_args.args[0]["session_uid"] == 1000
    prior = desktop["focused"]
    assert prior["window_kind"] == "shell" and not recoverable_scope(prior)
    assert scope_windows(prior) == {scene.desktop.id, scene.display.focus.id}
    assert scene.scope.snapshot(scene.monitor) is None
    with pytest.raises(x11_app_scope.ScopeFailure):
        scene.scope.assert_snapshot(prior, scene.monitor)
    (row,) = desktop["windows"]
    assert row["scope"]["window"] == scene.files.id and row["scope"]["process"]["pid"] == 5678
    assert row["scope"]["keyboard_focus"] == scene.display.focus.id
    assert row["interior"] is row["blocker"] is None and not row["active"]


@pytest.mark.parametrize(
    "fault",
    [
        "unknown",
        "mixed",
        "modal",
        "hidden",
        "override",
        "unmapped",
        "transient",
        "foreign_leaf",
        "unmanaged",
        "outside",
        "missing_frame",
        "no_xres",
        "child_dialog",
        "nested_prompt",
        "root",
    ],
)
def test_shell_like_or_unproved_focus_cannot_authorize_a_switch(scene, fault):
    shell = scene.desktop
    if fault == "unknown":
        shell.props["_NET_WM_WINDOW_TYPE"] = [999]
    elif fault == "mixed":
        shell.props["_NET_WM_WINDOW_TYPE"].append(DIALOG)
    elif fault == "modal":
        shell.props["_NET_WM_STATE"] = [MODAL]
    elif fault == "hidden":
        shell.props["_NET_WM_STATE"] = [HIDDEN]
    elif fault == "override":
        shell.override = True
    elif fault == "unmapped":
        shell.viewable = 0
    elif fault == "transient":
        shell.props["WM_TRANSIENT_FOR"] = [scene.files.id]
    elif fault == "foreign_leaf":
        scene.display.owners[scene.display.focus.id] = 5678
    elif fault == "unmanaged":
        scene.display.root.props["_NET_CLIENT_LIST_STACKING"].remove(shell.id)
    elif fault == "outside":
        shell.geometry[0] = 320
    elif fault == "missing_frame":
        scene.display.root.children.remove(shell)
    elif fault == "no_xres":
        scene.display.owners[shell.id] = 0
    elif fault == "child_dialog":
        scene.files.props["WM_TRANSIENT_FOR"] = [shell.id]
    elif fault == "nested_prompt":
        scene.display.focus.props["_NET_WM_WINDOW_TYPE"] = [DIALOG]
    elif fault == "root":
        scene.display.focus = scene.display.root
    reply = scene.capture()
    assert reply["input_scope"] is reply["focus_candidate_token"] is None
    assert reply["desktop"]["blocker"] and all(r["blocker"] for r in reply["desktop"]["windows"])
    x11_launcher.available_apps.assert_not_called()


@pytest.mark.parametrize("fault", ["owner", "target", "focus", "role", "modal", "uid"])
def test_dispatch_reproves_both_identities_and_shell_role(scene, fault):
    desktop = scene.discover()
    (row,) = desktop["windows"]
    activation = dict(
        operation="activate_window",
        prior_focus=desktop["focused"],
        keyboard_focus=desktop["keyboard_focus"],
        selected=row["source"],
        scope=row["scope"],
    )
    x11_desktop._preflight(activation, scene.discover())
    if fault in {"owner", "target"}:
        scene.identities[1234 if fault == "owner" else 5678]["start_ticks"] += 1
    elif fault == "focus":
        scene.display.focus = scene.desktop
    elif fault == "role":
        scene.desktop.props["_NET_WM_WINDOW_TYPE"] = [DOCK]
    elif fault == "modal":
        scene.desktop.props["_NET_WM_STATE"] = [MODAL]
    elif fault == "uid":
        scene.identities[5678]["uid"] += 1
    fresh = scene.discover()
    if fault == "uid":
        assert fresh["windows"] == []
    with pytest.raises(RuntimeError, match="target_changed"):
        x11_desktop._preflight(activation, fresh)
    if fault not in {"uid", "target"}:
        with pytest.raises(RuntimeError, match="target_changed"):
            x11_desktop._preflight(dict(activation, operation="open_app"), fresh)


def test_two_null_input_bindings_do_not_hide_a_raced_shell_owner(scene, monkeypatch):
    original = worker.X11MonitorCapture.capture

    def raced(*args, **kwargs):
        result = original(*args, **kwargs)
        scene.identities[1234]["start_ticks"] += 1
        return result

    monkeypatch.setattr(worker.X11MonitorCapture, "capture", raced)
    reply = scene.capture()
    assert reply["input_scope"] is None
    assert reply["desktop"]["blocker"] == "window_map_unavailable"
    x11_launcher.available_apps.assert_not_called()


def test_changed_shell_incarnation_blocks_choices_even_if_files_is_intact(scene):
    desktop = scene.capture()["desktop"]
    backend = SimpleNamespace(
        _frame=SimpleNamespace(crop=None, source=SimpleNamespace(source_id="left")),
        _sources={"left": desktop["windows"][0]["source"]},
        _incarnation_intact=lambda epoch, snap: scene.desktop.id not in scope_windows(snap),
    )
    public, choices = x11_windows.project(backend, desktop, 5)
    assert public["blocker"] == "window_continuity_unavailable"
    assert not choices and "open_apps" not in public


@pytest.fixture
async def attached(scene, tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **kw: pytest.fail("spawn"))
    monkeypatch.setitem(
        sys.modules,
        "src.computer.runtime.x11_accessibility",
        SimpleNamespace(AttachedAccessibility=Mock(return_value=Mock()), public_nodes=Mock()),
    )
    monkeypatch.setattr(x11_attached, "attachment_configuration", lambda *a: request())
    backend = x11_attached.X11AttachedBackend(enabled=True, input_enabled=True)
    monkeypatch.setattr(backend, "startup_descriptor", None)
    monkeypatch.setattr(backend, "_start_topology", AsyncMock())
    backend._incarnation_epoch = 5
    monkeypatch.setattr(backend, "_incarnation_barrier", AsyncMock(return_value=5))

    native = Mock()
    native.identity.return_value = [1]
    native.owned_release_state.return_value = {}
    native.physical_held.return_value = {"keys": [], "buttons": []}
    native.physical_events.return_value = []
    monkeypatch.setattr(x11_owned_device, "ExistingXTest", lambda name: native)
    watch = Mock()
    watch.drain.return_value = 5
    monkeypatch.setattr(x11_desktop, "IncarnationWatch", lambda name: watch)
    monkeypatch.setattr(x11_desktop, "select", SimpleNamespace(select=lambda *a: ([], [], [])))
    monkeypatch.setattr(x11_desktop.lifecycle, "REVOKED", False)
    monkeypatch.setattr(x11_desktop, "_activate", lambda scope, wid: (scene.display.root, wid, 1))
    scene.display.sync = Mock()

    def focus_widget(wid, *, event_mask):
        assert wid == scene.files.id and event_mask == 1
        # The WM delivers focus to the client widget, not the top-level XID.
        scene.display.focus = scene.files_leaf

    scene.display.root.send_event = Mock(side_effect=focus_widget)

    async def read(operation, **kwargs):
        if operation == "input_capabilities":
            backend._shared_cleanup_identity = [1]
            return dict(
                released=True, device_identity=[1], pointer="shared", keyboard_focus="shared"
            )
        return json.loads(json.dumps(worker.run(request(operation, input_enabled=True, **kwargs))))

    async def activate(revoked, job):
        assert job["operation"] == "activate_window" and not revoked.is_set()
        return x11_desktop.execute_transition(job, authorize=lambda: None)

    monkeypatch.setattr(backend, "_read_worker", read)
    monkeypatch.setattr(backend, "_recovery_worker_owned", AsyncMock(side_effect=activate))
    store = ComputerStore(tmp_path / "db", tmp_path / "evidence")
    controller = ComputerController(store, lambda _: backend, lambda _: True, enabled=True)
    try:
        yield controller, backend
    finally:
        await controller.close()
        store.close()


def visual_binding(view):
    binding = {
        key: view["frame_metadata"][key]
        for key in (
            "session_id",
            "observation_id",
            "generation",
            "consent_generation",
            "source_id",
            "source_revision",
        )
    }
    binding["expect"] = {"type": "visual_change"}
    return binding


async def test_observe_window_choice_survives_model_scrubbing_and_activates(attached):
    controller, backend = attached
    service, state = facade(), dispatch_state()
    service.controller = controller
    state._computer_serving = serving(client())
    runner = delivery_runner(service)
    initial = await controller.session(service._context(state), {"operation": "start"})
    block = call(
        session_id=initial["session_id"],
        generation=initial["generation"],
        task_context={"goal": "password=synthetic-canary"},
    )
    # Read the model's tool result, not the pre-delivery image prompt. The
    # synthetic note proves this path still scrubs actual credential patterns.
    result = await runner._run_one_tool(state, block)
    content = result["content"]
    assert "Image loaded" in content and "synthetic-canary" not in content
    seen = json.loads(content.rsplit("\n", 1)[1].removesuffix("]"))
    assert seen["task_context"]["hints"]["goal"] == "[REDACTED]"
    (row,) = seen["window_map"]["windows"]
    assert row["window_choice"] == backend.desktop_map()["windows"][0]["window_choice"]
    assert seen["window_map"] == backend.desktop_map()
    action = dict(
        visual_binding(seen),
        operation="activate_window",
        action_id="choose-files",
        window_choice=row["window_choice"],
    )
    accepted = catalog(settings()).accept("computer_act", {"payload": action})
    result = await runner._run_one_tool(state, call("computer_act", **accepted))
    assert '"focus_confirmed":true' in result["content"]
    assert backend.desktop_map()["focused_app"] == "files"
    backend._recovery_worker_owned.assert_awaited_once()


@pytest.mark.parametrize("kind", [DESKTOP, DOCK])
async def test_start_observe_activate_and_bind_new_focus(scene, attached, kind):
    scene.desktop.props["_NET_WM_WINDOW_TYPE"] = [kind]
    controller, backend = attached
    ctx = RequestContext("owner", "channel", "turn", "host")
    initial = await controller.session(ctx, {"operation": "start"})
    sid = initial["session_id"]
    seen = await controller.observe(ctx, {"session_id": sid, "generation": 1})
    for view in (initial, seen):
        assert not view["focused"] and not view["input_supported"]
        assert not view["focus_available"] and view["input_blocker"] == "no_focused_application"
        public = view["window_map"]
        assert public["focused_app"] is None and public["open_apps"] == [APP]
        (row,) = public["windows"]
        assert row["app"] == "files" and not row["focused"] and row["window_choice"]
        prompt = ComputerIntegration.output_image(view)["__prompt__"]
        assert row["window_choice"] in prompt and "nemo-desktop" not in prompt
    assert backend.desktop_candidate("open_app", APP)["prior_focus"]["window_kind"] == "shell"
    old_choice = initial["window_map"]["windows"][0]["window_choice"]
    assert backend.desktop_candidate("activate_window", old_choice) is None
    obs = controller._live[sid].observations[seen["observation_id"]]
    assert not obs.scope.input_sources and obs.recovery_binding is None
    await controller.validate_observation_delivery(ctx, obs.frame_metadata, obs.image_sha256)
    binding = visual_binding(seen)
    with pytest.raises(ComputerError, match="input_not_granted"):
        await controller.act(ctx, dict(binding, operation="type", text="x", action_id="no"))
    action = dict(binding, operation="activate_window", window_choice=row["window_choice"])
    result = await controller.act(ctx, dict(action, action_id="yes"))
    assert result["verification"].get("focus_confirmed") is True, result
    fresh = result["next_observation"]
    assert fresh["input_supported"] and fresh["focused"]
    assert fresh["window_map"]["focused_app"] == "files"
    assert fresh["observation_id"] != seen["observation_id"]
    assert backend.recovery_binding()["scope"]["focus_window"] == scene.files_leaf.id
    backend._recovery_worker_owned.assert_awaited_once()
    scene.display.root.send_event.assert_called_once()
