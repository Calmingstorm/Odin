"""Single-effect X11 desktop transitions. Neither a click nor a read-worker RPC.

The private worker overlaps the attachment's structure watcher before accepting
authority. A WM request or a successful exec is never proof of the resulting
window. Window evidence stays private and must survive another raster capture.
"""

from __future__ import annotations

import json
import select
import time
from contextlib import ExitStack, closing

from . import x11_worker_lifecycle as lifecycle
from .x11_app_scope import AppScope
from .x11_launcher import in_launch_session, launch, session_uid
from .x11_recovery import IncarnationWatch, scope_windows
from .x11_windows import discover


def _activate(scope, window):
    from Xlib import X  # type: ignore[import-untyped]
    from Xlib.protocol.event import ClientMessage  # type: ignore[import-untyped]

    root = scope.connection.screen().root
    atom = scope._atom("_NET_ACTIVE_WINDOW")
    if not atom or atom not in scope._values(root, "_NET_SUPPORTED"):
        raise RuntimeError("activation_unavailable")
    # Explicit user-directed switch: source 2 (pager), never SetInputFocus.
    message = ClientMessage(window=window, client_type=atom, data=(32, [2, X.CurrentTime, 0, 0, 0]))
    return root, message, X.SubstructureRedirectMask | X.SubstructureNotifyMask


def _preflight(request, desktop):
    if (
        desktop["blocker"]
        or desktop["focused"] != request["prior_focus"]
        or desktop["keyboard_focus"] != request["keyboard_focus"]
    ):
        raise RuntimeError("target_changed")
    if request["operation"] == "activate_window" and not any(
        not row["blocker"]
        and not row["active"]
        and row["source"] == request["selected"]
        and row["scope"] == request["scope"]
        for row in desktop["windows"]
    ):
        raise RuntimeError("target_changed")


def _launch_match(scope, launched, snap, changed):
    """Rank native lineage above startup notification and single-instance handoff.

    WM properties are correlation hints, never input authority. A class by itself
    must not turn an unchanged, already-open window into a successful launch.
    """
    process = snap["process"]
    if process.get("trusted_executable") is not True:
        return 0
    if in_launch_session(launched, process):
        return 3
    try:
        for wid in (snap["window"], snap.get("client_leader")):
            if wid:
                prop = scope._property(scope._window(wid), "_NET_STARTUP_ID")
                if (
                    prop is not None
                    and prop.format == 8
                    and bytes(prop.value) == launched.startup_id.encode()
                ):
                    return 2
        if changed and process.get("script_identity") is None:
            prop = scope._property(scope._window(snap["window"]), "WM_CLASS")
            if prop is not None and prop.format == 8:
                names = bytes(prop.value).rstrip(b"\0").decode("latin-1").split("\0")
                if len(names) == 2 and any(name.casefold() in launched.classes for name in names):
                    return 1
    except Exception:
        # The client disappeared or its metadata is unreadable. Keep polling.
        return 0
    return 0


def _locate(request, desktop, uid, scope, launched, before):
    """An unfocused launch window can be shown but not typed into."""
    matches = []
    for row in desktop["windows"]:
        snap = row["scope"]
        if snap["modal"] or snap["window_kind"] != "normal":
            continue
        if request["operation"] == "activate_window":
            if row["source"] != request["selected"] or not row["active"]:
                continue
            expected = request["scope"]
            if any(
                snap[key] != expected[key]
                for key in (
                    "window",
                    "process",
                    "window_rect",
                    "rect",
                    "source_rect",
                    "topology",
                    "transient_chain",
                    "transient_processes",
                    "wm_class",
                    "types",
                    "ancestor_path",
                )
            ):
                continue
            return row
        if snap["process"]["uid"] != uid or (row["blocker"] and not row["active"]):
            continue
        changed = snap["window"] not in before or (row["active"] and not before[snap["window"]])
        rank = _launch_match(scope, launched, snap, changed)
        if rank:
            matches.append(((rank, row["active"]), row))
    if not matches:
        return None
    score, best = max(matches, key=lambda entry: entry[0])
    if score[0] == 1 and len({row["scope"]["window"] for s, row in matches if s == score}) > 1:
        return None
    return best


def execute_transition(request, *, authorize, controller_fd=0):
    """One private worker invocation, one authorization, at most one effect."""
    from .x11_attached import attachment_configuration
    from .x11_attached_worker import AttachedConnection
    from .x11_owned_device import ExistingXTest

    attempted = dispatched = False
    operation = request["operation"]
    opening = operation == "open_app"

    def result(status, row=None):
        return {
            "ok": True,
            "released": True,
            "status": status,
            "attempted": attempted,
            "dispatched": dispatched,
            "located": row,
        }

    try:
        config = attachment_configuration(
            request["display_name"], request["xauthority"], request["monitor_names"]
        )
        if operation not in {"activate_window", "open_app"}:
            return result("unavailable")
        with ExitStack() as resources:

            def own(obj):
                return resources.enter_context(closing(obj))

            connection = own(AttachedConnection(config["display_name"]))
            topology = connection.topology()
            sources = connection.named_sources(topology, config["monitor_names"])
            if request["selected"] not in sources:
                return result("target_changed")
            scope = AppScope(connection._display)
            native = own(ExistingXTest(config["display_name"]))
            watch = own(IncarnationWatch(config["display_name"]))
            epoch = watch.drain()
            prior = request["prior_focus"]
            target_ids = scope_windows(request["scope"])
            watched = target_ids | scope_windows(prior)
            authorize()
            deadline = time.monotonic() + 5

            def guard():
                nonlocal epoch
                if (
                    lifecycle.REVOKED
                    or time.monotonic() >= deadline
                    or select.select([controller_fd], [], [], 0)[0]
                ):
                    raise RuntimeError("desktop_revoked")
                if (
                    connection.power_status() == "display_asleep"
                    or connection.topology() != topology
                    or json.loads(json.dumps(native.identity()))
                    != request["expected_device_identity"]
                    or any(native.owned_release_state().values())
                ):
                    raise RuntimeError("target_changed")
                if watched:
                    current = watch.drain()
                    if current != epoch and (watch.touched is None or watch.touched & watched):
                        raise RuntimeError("target_changed")
                    epoch = current
                held = native.physical_held()
                if native.physical_events(include_motion=True) or held["keys"] or held["buttons"]:
                    raise RuntimeError("user_active")

            before: dict[int, bool] = {}

            def before_effect():
                nonlocal attempted
                guard()
                if attempted:
                    raise RuntimeError("duplicate_effect")
                current = discover(scope, topology, sources)
                _preflight(request, current)
                if opening:
                    before.update(
                        (row["scope"]["window"], row["active"]) for row in current["windows"]
                    )
                guard()
                attempted = True

            uid = launched = None
            if opening:
                uid = session_uid(config)
                if prior and prior["process"]["uid"] != uid:
                    return result("target_changed")
                launched = launch(
                    config, request["desktop_id"], expected_uid=uid, before_effect=before_effect
                )
            else:
                root, message, mask = _activate(scope, request["scope"]["window"])
                before_effect()
                root.send_event(message, event_mask=mask)
                scope.connection.sync()
            dispatched = True
            watched = target_ids if not opening else frozenset()
            # Startup may race a splash screen, transient, or single-instance
            # handoff. Retry discovery only, not the request that caused it.
            until = time.monotonic() + (5 if opening else 1.25)
            deadline = until + 1
            while time.monotonic() < until:
                guard()
                try:
                    desktop = discover(scope, topology, sources)
                except Exception:
                    desktop = None
                if desktop is not None and not desktop["blocker"]:
                    row = _locate(request, desktop, uid, scope, launched, before)
                    if row is not None and (row["active"] or time.monotonic() + 0.3 >= until):
                        guard()
                        return result("located", row)
                time.sleep(0.07)
            return result("not_located")
    except Exception as exc:
        # Only bounded diagnostics cross the private pipe, never native messages.
        blocker = str(exc)
        if blocker not in {
            "user_active",
            "target_changed",
            "activation_unavailable",
            "desktop_session_unverified",
            "desktop_session_user_mismatch",
            "desktop_app_not_available",
            "desktop_session_bus_unverified",
            "desktop_authority_unverified",
            "desktop_session_environment_unverified",
        }:
            blocker = "unavailable"
        return result(blocker)
