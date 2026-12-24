"""Read-only X11 capture/scope worker, optionally retained for RandR epochs."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import select
import signal
import sys
import time
from dataclasses import asdict
from pathlib import Path

# -I excludes ambient import paths. Only this fixed installed package is added.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.computer.runtime.x11_attached import attachment_configuration  # noqa: E402
from src.computer.runtime.x11_capture import X11MonitorCapture, _XlibConnection  # noqa: E402
from src.computer.timings import collect, measure  # noqa: E402
from src.computer.vision import FrameCrop  # noqa: E402


def focus_token(candidate):
    from src.computer.runtime.x11_attached import X11AttachedBackend

    return X11AttachedBackend._binding_token(candidate)


class AttachedConnection(_XlibConnection):
    def named_sources(self, topology, names):
        result = []
        for index, monitor in enumerate(topology.monitors):
            label = self._display.get_atom_name(monitor.identity[0])
            if label not in names:
                continue
            snapshot = asdict(topology)
            # Physical seals cross connections; event epochs belong to their
            # retained connection and are a separate lifecycle binding.
            snapshot.pop("event_revision")
            seal = hashlib.sha256(repr(snapshot).encode()).hexdigest()
            result.append(
                {
                    "name": label,
                    "index": index,
                    "seal": seal,
                    "width": monitor.width,
                    "height": monitor.height,
                }
            )
        if len(result) != len(names) or len({m["name"] for m in result}) != len(result):
            raise ValueError("selected monitors missing or ambiguous")
        return result


def run(request, capture=None):
    config = attachment_configuration(
        request["display_name"], request["xauthority"], request["monitor_names"]
    )
    owned = capture is None
    if request["operation"] == "reconcile_shared_all_up":
        from src.computer.runtime.x11_owned_device import ExistingXTest

        expected = request.get("expected_device_identity")
        if type(expected) is not list or not expected:
            raise ValueError("expected_device_identity_required")
        # Query only. Never instantiate a guardian or dispatch/release input.
        native = ExistingXTest(config["display_name"])
        try:
            before = json.loads(json.dumps(native.identity()))
            if before != expected:
                raise ValueError("input_device_identity_changed")
            all_up = native.shared_release_all_up()
            after = json.loads(json.dumps(native.identity()))
            if after != expected:
                raise ValueError("input_device_identity_changed")
            return {"ok": True, "all_up": all_up is True,
                    "device_identity": after,
                    "proof_scope": "recorded_synthetic_devices_only",
                    "physical_release_proven": False}
        finally:
            native.close()
    if request["operation"] in {"input_capabilities", "verify_shared_identity"}:
        from src.computer.runtime.x11_owned_device import ExistingXTest, load_xkb_x11

        # Removing even an idle master can crash existing GTK clients.
        native = ExistingXTest(config["display_name"])
        try:
            # A legacy session may have stranded physical devices on an Odin
            # seat. Shared input must not bless that state or delete by name.
            if any(
                row[2] in (1, 2) and row[1].startswith(("Odin session ", "Odin persistent "))
                for row in native._topology()
            ):
                raise ValueError("other_odin_masters_present")
            # Advisory only. A missing keyboard library never disables the pointer.
            warning = {}
            with contextlib.suppress(OSError):
                if request["operation"] == "input_capabilities" and load_xkb_x11() is None:
                    warning["keyboard_blocker"] = "libxkbcommon_x11_missing"
            return {
                **warning,
                "ok": True,
                "released": not any(native.owned_release_state().values()),
                "device_identity": native.identity(),
                "owned_devices": "not_created",
                "session_input_devices": False,
                "persistent_input_devices": False,
                "pointer": "shared",
                "keyboard_focus": "shared",
                "widget_focus": "shared_within_window",
                "shared_pointer": True,
                "shared_keyboard": True,
            }
        finally:
            native.close()
    if owned:
        with measure("connection"):
            capture = X11MonitorCapture(
                config["display_name"], enabled=True, connection_factory=AttachedConnection
            )
    try:
        topology = capture.topology()
        assert isinstance(capture._connection, AttachedConnection)
        sources = capture._connection.named_sources(topology, config["monitor_names"])
        status = {
            "topology_revision": topology.event_revision,
            "power_status": capture.power_status(),
        }
        if request["operation"] == "topology":
            return {"ok": True, "sources": sources, **status}
        if request["operation"] == "sources":
            return {"ok": True, "sources": sources, **status}
        if request["operation"] == "scope_readiness":
            from src.computer.runtime.x11_app_scope import AppScope

            scope = AppScope(capture._connection._display)
            readiness = []
            for source in sources:
                with measure("scope"):
                    binding, reason = scope.inspect(topology.monitors[source["index"]])
                readiness.append(
                    {"name": source["name"], "eligible": binding is not None, "reason": reason}
                )
            return {"ok": True, "scope_readiness": readiness, **status}
        if request["operation"] not in {"capture", "capture_map", "scope"}:
            raise ValueError("unsupported operation")
        if "topology_revision" in request and (
            type(request["topology_revision"]) is not int
            or request["topology_revision"] != topology.event_revision
        ):
            raise ValueError("stale_capture_topology")
        selected = request["selected"]
        if selected not in sources:
            raise ValueError("source changed; renewed consent required")
        if status["power_status"] == "display_asleep":
            return {"ok": False, "error": "display_asleep", "status": "display_asleep", **status}
        crop = request.get("crop")
        if crop is not None:
            if type(crop) is not dict or set(crop) != {"x", "y", "width", "height"}:
                raise ValueError("invalid_source_crop")
            crop = FrameCrop(**crop)
        app_scope = None
        if request.get("input_enabled") is True:
            from src.computer.runtime.x11_app_scope import AppScope

            app_scope = AppScope(capture._connection._display)
        monitor = topology.monitors[selected["index"]]

        def snapshot():
            with measure("scope"):
                return app_scope.snapshot(monitor) if app_scope else None

        if request["operation"] == "scope":
            # Re-prove retained raster focus/geometry without capturing pixels.
            # An absent binding is evidence too, never an input mapping.
            return {"ok": True, "input_scope": snapshot(), **status}
        accessibility: list[dict] = []
        accessibility_status = "unavailable"
        accessibility_private: dict[str, dict] = {}

        # GUI save/close can settle focus and title in separate events. Discard
        # every raced raster and take a wholly new bounded observation, never
        # relax equality or replay the preceding input to obtain a stable frame.
        def inventory(binding):
            if not app_scope or not binding:
                return None
            try:
                with measure("inventory"):
                    return app_scope.window_inventory(binding, crop=crop)
            except Exception:
                # Inventory failure limits appearance verification only. It must
                # not alter the input binding or invalidate unrelated app work.
                return None

        for attempt in range(3):
            binding = snapshot()
            prior_focus = None
            if app_scope and binding is None and request["operation"] == "capture_map":
                # Two absent input bindings need not be the same owner. Bind a
                # shell transition to the actual prior focus across the raster,
                # including when it is on a different granted monitor.
                from src.computer.runtime.x11_windows import switch_focus

                with measure("scope"):
                    prior_focus = switch_focus(app_scope, topology, sources)
            accessibility, accessibility_status, accessibility_private = [], "unavailable", {}
            native_accessibility = None
            try:
                if binding:
                    with measure("accessibility"):
                        from src.computer.runtime.x11_accessibility import (
                            AttachedAccessibility,
                            public_nodes,
                        )

                        native_accessibility = AttachedAccessibility(
                            capture._connection._display, binding
                        )
                    accessibility_deadline = time.monotonic() + 1.0

                    def guard():
                        if time.monotonic() >= accessibility_deadline:
                            raise TimeoutError("bounded accessibility observation expired")

                    def scope_guard():
                        guard()
                        assert app_scope is not None
                        with measure("scope"):
                            app_scope.assert_snapshot(binding, monitor)
                        guard()

                    try:
                        # Discovery is read-only and its intermediate handles have
                        # no authority. Bound every node by the same deadline,
                        # but bracket the traversal with full native scope checks
                        # rather than rereading the X window tree at every node.
                        # Input/guardian guards remain independent and unchanged.
                        scope_guard()
                        with measure("accessibility"):
                            nodes, accessibility_status, private = native_accessibility.capture(
                                guard
                            )
                        scope_guard()
                        rect = (
                            [monitor.x + crop.x, monitor.y + crop.y, crop.width, crop.height]
                            if crop
                            else binding["source_rect"]
                        )
                        with measure("accessibility"):
                            accessibility = public_nodes(nodes, binding["source_origin"], rect)
                            accessibility_private = {
                                row["handle"]: private[row["handle"]] for row in accessibility
                            }
                    except Exception:
                        accessibility, accessibility_private = [], {}
                        accessibility_status = "unavailable"
                before_inventory = inventory(binding)
                observation = capture.capture(topology, selected["index"], crop=crop)
                after_inventory = inventory(binding)
                if native_accessibility and accessibility:
                    try:
                        # Do not publish identities unless both native scope and
                        # every retained AT-SPI identity survived the raster read.
                        scope_guard()
                        with measure("accessibility"):
                            native_accessibility.stable(guard)
                        scope_guard()
                    except Exception:
                        accessibility, accessibility_private = [], {}
                        accessibility_status = "unavailable"
            finally:
                if native_accessibility:
                    with contextlib.suppress(Exception), measure("accessibility"):
                        native_accessibility.close()
            if not app_scope or binding == snapshot():
                break
            if attempt < 2:
                time.sleep(0.03)
        else:
            raise ValueError("application changed during capture")
        # Diagnostic only: never grants a mapping or replaces the private binding.
        reason = None
        if app_scope and binding is None:
            with measure("scope"):
                _, reason = app_scope.inspect(monitor)
        target_state = None
        if app_scope and request.get("verify_scope") is not None:
            try:
                with measure("scope"):
                    target_state = app_scope.target_state(request["verify_scope"], monitor)
            except Exception:
                target_state = "unavailable"
        focus_candidate_token = None
        desktop = None
        if app_scope and request["operation"] == "capture_map":
            from src.computer.runtime.x11_windows import discover

            try:
                with measure("scope"):
                    desktop = discover(app_scope, topology, sources)
                prior = desktop["focused"]
                shell = prior and prior["window_kind"] == "shell"
                if (snapshot() != binding or capture.topology() != topology
                        or (binding is None or shell) and prior != prior_focus):
                    raise ValueError("application_scope_changed")
                if shell and not desktop["blocker"]:
                    reason = "no_focused_application"
                if crop is None and not desktop["blocker"]:
                    focus_candidate_token = [
                        {"token": focus_token(row["scope"]), "rect": list(row["interior"]),
                         "keyboard_focus": row["scope"]["keyboard_focus"]}
                        for row in desktop["windows"] if row["source"] == selected
                        and not row["blocker"] and row["interior"]
                    ] or None
                    # Catalog only. No launch, logind or authority on a read worker.
                    with contextlib.suppress(Exception):
                        from src.computer.runtime.x11_launcher import available_apps

                        uid = prior["process"]["uid"] if prior else None
                        desktop["open_apps"] = list(available_apps({**config, "session_uid": uid}))
            except Exception:
                desktop = {"windows": [], "focused": None, "blocker": "window_map_unavailable"}
        elif app_scope and crop is None and binding is None:
            try:
                with measure("scope"):
                    candidates = app_scope.focus_candidates(monitor)
                focus_candidate_token = [
                    {"token": focus_token(candidate), "rect": candidate["rect"],
                     "keyboard_focus": candidate["keyboard_focus"]}
                    for candidate in candidates
                ] or None
            except Exception:
                focus_candidate_token = None
        return {
            "ok": True,
            "source_width": observation.source.pixel_width,
            "source_height": observation.source.pixel_height,
            "width": observation.width,
            "height": observation.height,
            "delivered_to_source": observation.delivered_to_source.public(),
            "resize_scale": observation.resize_scale,
            "raster_version": observation.raster_version,
            "crop": observation.crop,
            **status,
            "input_scope": binding,
            "focus_source_origin": (
                [monitor.x, monitor.y]
                if focus_candidate_token is not None
                and type(getattr(monitor, "x", None)) is int
                and type(getattr(monitor, "y", None)) is int else None
            ),
            "focus_candidate_token": focus_candidate_token,
            "desktop": desktop,
            "window_inventory": (after_inventory if before_inventory == after_inventory else None),
            "input_scope_reason": reason,
            "prior_target_state": target_state,
            "accessibility": accessibility,
            "accessibility_status": accessibility_status,
            "accessibility_private": accessibility_private,
            "image": base64.b64encode(observation.image_bytes).decode("ascii"),
        }
    finally:
        if owned:
            capture.close()


def safe_run(request, capture=None):
    try:
        return run(request, capture)
    except Exception as exc:
        # Only a fixed allowlist of pixel-free capability reasons crosses IPC.
        reason = str(exc)
        if reason not in {
            "display_asleep",
            "display_power_unavailable",
            "stale_capture_topology",
            "topology_changed_during_capture",
            "topology_changed_during_render",
        }:
            reason = "explicit_x11_capture_unavailable"
        return {"ok": False, "error": reason, "status": reason}


def serve(request):
    """Keep only the read connection, never a binding, raster or input lease."""
    config = attachment_configuration(
        request["display_name"], request["xauthority"], request["monitor_names"]
    )
    input_enabled = request.get("input_enabled")
    capture = None
    try:
        while True:
            signal.alarm(5)
            with contextlib.redirect_stdout(sys.stderr), collect() as costs:
                ready = time.monotonic_ns()
                if (any(request.get(k) != v for k, v in config.items())
                        or request.get("input_enabled") is not input_enabled):
                    reply = {"ok": False, "error": "attachment_changed"}
                elif request.get("operation") not in {
                    "sources", "scope_readiness", "input_capabilities", "scope",
                    "capture", "capture_map", "topology",
                }:
                    reply = {"ok": False, "error": "unsupported_operation"}
                else:
                    if capture is None:
                        with measure("connection"):
                            capture = X11MonitorCapture(
                                config["display_name"], enabled=True,
                                connection_factory=AttachedConnection,
                            )
                    reply = safe_run(request, capture)
                if "read_id" in request:
                    reply.update(read_id=request["read_id"], read_ready_ns=ready,
                                 read_timings_ms=dict(costs.ms))
            print(json.dumps(reply, separators=(",", ":")), flush=True)
            del reply, request
            signal.alarm(0)
            line = sys.stdin.buffer.readline(32769)
            if not line:
                break
            if len(line) > 32768 or not line.endswith(b"\n"):
                break
            request = json.loads(line)
            del line
    finally:
        if capture is not None:
            capture.close()


def watch_topology(request):
    """Emit initial state and each event/power change until the parent closes us.

    Every record contains sources (including snapshot seals), topology_revision,
    and power_status. A watcher exit/error must invalidate observations. This is
    a change notification channel, not an input authorization channel. Each
    incarnation_changed names the windows of its structure change in touched,
    or null when it names every window.
    """
    config = attachment_configuration(
        request["display_name"], request["xauthority"], request["monitor_names"]
    )
    with contextlib.redirect_stdout(sys.stderr):
        capture = X11MonitorCapture(
            config["display_name"], enabled=True, connection_factory=AttachedConnection
        )
    request = {**request, "operation": "topology"}
    previous = None
    from src.computer.runtime.x11_recovery import EnduringIncarnationWatch

    incarnation = EnduringIncarnationWatch(config["display_name"])
    incarnation_epoch = None
    incarnation_announced = False
    barrier = None
    try:
        while True:
            signal.alarm(5)
            with contextlib.redirect_stdout(sys.stderr):
                epoch = incarnation.drain()
                reply = safe_run(request, capture)
            if epoch is None and (incarnation_epoch is not None or not incarnation_announced):
                print(json.dumps({"ok": True, "event": "incarnation_unavailable"}), flush=True)
                incarnation_epoch = None
                incarnation_announced = True
            elif epoch is not None and epoch != incarnation_epoch:
                touched = getattr(incarnation, "touched", None)
                print(json.dumps({"ok": True, "event": "incarnation_changed",
                                  "incarnation_epoch": epoch,
                                  "touched": sorted(touched) if type(touched) is frozenset
                                  else None}), flush=True)
                incarnation_epoch = epoch
                incarnation_announced = True
            if barrier is not None:
                print(json.dumps({"ok": True, "event": "incarnation_barrier",
                                  "barrier": barrier, "incarnation_epoch": epoch}), flush=True)
                barrier = None
            if reply != previous:
                reply = {**reply, "event": "topology_changed" if previous else "topology_ready"}
                print(json.dumps(reply, separators=(",", ":")), flush=True)
                previous = {k: v for k, v in reply.items() if k != "event"}
            if not reply.get("ok"):
                break
            signal.alarm(0)
            # Parent-owned stdin is a liveness lease. EOF stops the read-only
            # watcher cleanly; this stream accepts no commands after its gate.
            ready, _, _ = select.select([sys.stdin.buffer], [], [], 0.1)
            if ready:
                line = sys.stdin.buffer.readline(1025)
                if line:
                    command = json.loads(line)
                    if (len(line) > 1024 or set(command) != {"incarnation_barrier"}
                            or type(command["incarnation_barrier"]) is not str
                            or len(command["incarnation_barrier"]) != 32):
                        raise ValueError("invalid_incarnation_barrier")
                    barrier = command["incarnation_barrier"]
                    continue
                # Read-only final census on the already owned watcher. No new
                # privileged child is spawned after the controller revokes it.
                with contextlib.redirect_stdout(sys.stderr):
                    final = safe_run({**request, "operation": "verify_shared_identity"})
                print(json.dumps({**final, "event": "shared_identity_at_close"}), flush=True)
                break
    finally:
        capture.close()
        incarnation.close()


if __name__ == "__main__":
    signal.alarm(5)
    try:
        if "--identity-gate" in sys.argv:
            from src.computer.runtime.x11_worker_lifecycle import announce, read_gate

            announce("capture")
            request = read_gate()
        else:
            line = sys.stdin.buffer.readline(32769)
            if len(line) > 32768 or not line.endswith(b"\n"):
                raise ValueError("invalid request")
            request = json.loads(line)
        if "--watch-topology" in sys.argv:
            watch_topology(request)
            sys.exit(0)
        if "--persistent" in sys.argv:
            serve(request)
            sys.exit(0)
        # python-xlib emits authority warnings to stdout. Protocol records must
        # remain pure JSON and never leak native connection diagnostics.
        with contextlib.redirect_stdout(sys.stderr), collect() as costs:
            ready = time.monotonic_ns()
            reply = safe_run(request)
            reply.update(read_ready_ns=ready, read_timings_ms=dict(costs.ms))
    except Exception:
        reply = {"ok": False, "error": "explicit_x11_capture_unavailable"}
    print(json.dumps(reply, separators=(",", ":")), flush=True)
