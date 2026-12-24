"""Attached capture with task-owned XI2 masters, removed on verified detach."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import os
import re
import sys
import time
import uuid
from fractions import Fraction
from pathlib import Path
from typing import Any

from ..geometry import AffineTransform, SourceGeometry
from ..models import BackendCapabilities, BackendObservation, CaptureScope, ComputerError
from ..timings import record_read, record_reuse
from .profile import validate_session

MAX_REPLY = 3 * 1024 * 1024
# Structure changes retained for per-target incarnation proofs. An older proof
# fails closed: its target must be observed again.
INCARNATION_HISTORY = 1024
CAPTURE_TIMEOUT = 5.0
POST_RELEASE_SETTLE_SECONDS = 0.45
POST_RELEASE_DIALOG_SETTLE_SECONDS = 0.8
POST_RELEASE_SETTLE_INTERVAL = 0.05
POST_RELEASE_RESAMPLES = 3
CLEANUP_TIMEOUT = 9.0
INPUT_BLOCKER = "existing_x11_input_not_enabled"


class AttachedFailure(RuntimeError):  # noqa: N818 - Mirrors runtime adapter failure API.
    """Static failure with no native IDs, pixels, titles or credentials."""


def attachment_configuration(display_name, xauthority, monitor_names, app_profile=None):
    if type(display_name) is not str or not re.fullmatch(r":[0-9]{1,5}", display_name):
        raise AttachedFailure("explicit_local_display_required")
    if (
        type(xauthority) is not str
        or (xauthority and not xauthority.startswith("/"))
        or any(ord(c) < 32 for c in xauthority)
    ):
        raise AttachedFailure("explicit_authority_path_required")
    if (
        not isinstance(monitor_names, (tuple, list))
        or not 1 <= len(monitor_names) <= 16
        or any(
            type(n) is not str or not 1 <= len(n) <= 128 or any(ord(c) < 32 for c in n)
            for n in monitor_names
        )
        or len(set(monitor_names)) != len(monitor_names)
    ):
        raise AttachedFailure("explicit_monitor_names_required")
    return {
        "display_name": display_name,
        "monitor_names": list(monitor_names),
        "xauthority": xauthority,
    }


def worker_environment(xauthority):
    return {
        "PATH": "/usr/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": "/nonexistent",
        "XAUTHORITY": xauthority or "/dev/null",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def same_application_scope(before, after):
    """Fresh trusted process/source and same top-level family, not exact focus.

    Postcondition evidence only, never permission to reuse an observation.
    Both scopes originate in AppScope's XRes/process and geometry checks.
    """
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    if (
        not before.get("process")
        or before.get("process") != after.get("process")
        or after.get("focused") is not True
        or after.get("modal_kind") not in {None, "safe_application"}
    ):
        return False
    for field in ("topology", "source_rect", "source_origin"):
        if field not in before or before[field] != after.get(field):
            return False

    def root(scope):
        # All of one Qt app's windows share its hidden client leader, including a
        # dialog transient for that leader rather than for a visible window.
        leader = scope.get("client_leader")
        if type(leader) is int and leader > 1:
            return leader
        chain = scope.get("transient_chain") or []
        return chain[-1] if chain else scope.get("window")

    return bool(root(before)) and root(before) == root(after)


def _touched_record(value):
    """A watcher's touched XIDs as a frozenset, or None when it names every window."""
    from .x11_recovery import TOUCHED_LIMIT

    if value is None:
        return None
    if (type(value) is not list or not 0 < len(value) <= TOUCHED_LIMIT
            or any(type(xid) is not int or xid < 0 for xid in value)):
        raise AttachedFailure("incarnation_monitor_unavailable")
    return frozenset(value)


def _touches(touched, scope):
    """Whether a structure change can re-identify scope's target. Unknown means yes."""
    from .x11_recovery import scope_windows

    identity = scope_windows(scope)
    return touched is None or not identity or bool(touched & identity)


def merge_text_receipts(receipts):
    """One receipt for a text entry typed in one or more input leases.

    Each lease after the first planned only what its predecessor left, so the
    entry's plan is every earlier lease's completed steps plus the last plan.
    A last lease that still yielded means the entry did not finish.
    """
    final = {key: value for key, value in receipts[-1].items()
             if key not in {"text_chords_completed", "text_lease_yielded"}}
    unfinished = receipts[-1].get("text_lease_yielded") is True
    if len(receipts) == 1 and not unfinished:
        return final
    counts = [receipt.get("diagnostics") or {} for receipt in receipts]
    if any(type(c.get(key)) is not int for c in counts
           for key in ("steps_planned", "steps_completed")):
        unfinished = True
    completed = sum(c.get("steps_completed") or 0 for c in counts)
    planned = completed - (counts[-1].get("steps_completed") or 0) + (
        counts[-1].get("steps_planned") or 0)
    injected = any(receipt.get("injected") is True for receipt in receipts)
    diagnostics = {**counts[-1], "steps_planned": planned, "steps_completed": completed,
                   "text_leases": len(receipts)}
    if unfinished:
        diagnostics.update(phase="dispatch", reason="input_dispatch_expired")
        final["reason"] = "input_dispatch_expired"
    elif injected and diagnostics.get("phase") == "preflight":
        diagnostics["phase"] = "dispatch"  # earlier leases already typed
    final.update(
        diagnostics=diagnostics,
        injected=injected,
        overlap_uncertain=any(r.get("overlap_uncertain") is True for r in receipts),
        motion_only=all(r.get("motion_only") is True for r in receipts),
    )
    if any(r.get("sampled_target_changed") is True for r in receipts):
        final["sampled_target_changed"] = True
    if unfinished or final.get("status") != "executed":
        final["status"] = "unknown" if injected else final.get("status", "unavailable")
    return final


class X11AttachedBackend:
    creates_devices = False
    input_limits: dict[str, Any] = {
        "text": "unicode_existing_keymap_only",
        "lease_seconds": 2,
        "widget_focus": "shared_within_window",
        "keyboard_overlap": "uncertain_no_replay",
        "shared_x11_release": "surviving_guardian_acknowledgment_required",
        "shared_x11_abrupt_guardian_death": "sole_ledger_lost_server_release_unproven",
        "click_count": {"minimum": 1, "maximum": 3},
        "click_modifiers": ["ctrl", "alt", "shift", "super"],
        "scroll_modifiers": ["ctrl", "alt", "shift", "super"],
        "drag_modifiers": ["ctrl", "alt", "shift", "super"],
        "constrained_drag": "shift_held_application_defined_no_geometric_snapping",
        "key_chords": "active_group_base_symbols_explicit_modifiers_only",
        "modifier_mapping": "conventional_unambiguous_xkb_slots_only",
        "accessible_targets": "unavailable",
        "replace_field": "unavailable",
        "element_targeting": "observed_pixel_region_click",
        "replace_field_pixels": "explicit_region_click_select_type_visual_only",
        "pixel_field_requires": [
            "fresh_observed_editable_region",
            "single_line_text",
            "same_native_window_focus",
            "visual_inspection",
        ],
        "effect_expectations": [
            "visual_change",
            "pointer_at",
            "region_changed",
            "dialog_appeared",
            "menu_appeared",
            "window_gone",
        ],
    }
    capabilities = BackendCapabilities(
        "x11", "existing_session", "unknown", "unknown", "unknown", "verified"
    )
    input_supported = False
    input_blocker: str | None = INPUT_BLOCKER

    def __init__(
        self,
        *,
        enabled=False,
        display_name="",
        xauthority="",
        monitor_names=(),
        app_profile="drawing",
        input_enabled=False,
        runtime_sudo=False,
        open_app_allowlist=("*",),
    ):
        self.enabled = enabled
        self._config = attachment_configuration(
            display_name, xauthority, monitor_names, app_profile
        )
        if type(input_enabled) is not bool:
            raise AttachedFailure("invalid_input_configuration")
        self._input_enabled = input_enabled
        if type(runtime_sudo) is not bool:
            raise AttachedFailure("invalid_runtime_privilege_configuration")
        self._runtime_sudo = runtime_sudo
        self._open_app_allowlist = tuple(open_app_allowlist)
        self.input_supported = False  # Probed at startup, never a configured lifecycle claim.
        self.input_readiness = "not_checked"
        self.input_blocker = None if self._input_enabled else INPUT_BLOCKER
        self._started = self._closed = self._paused = False
        self._generation = 1
        self._revision = 0
        self._sources = {}
        self._selected = None
        self._children = set()
        self._guardians = set()
        self._worker_identities = {}
        self._jobs = {}
        self._workers = {}
        self._reapers = {}
        self._read_lock = asyncio.Lock()
        self._read_child = None
        # Retain the exact reader even after its pipe and capture job are gone.
        self._reader_children = set()
        self._release_failed = False
        self._persistent_devices = False
        self._device_state = "not_created"
        self._device_capabilities = {}
        self._device_identity = None
        self._topology_task = None
        self._topology_child = None
        self._topology_epoch = 0
        self._incarnation_epoch = None
        self._frame_incarnation_epoch = None
        self._incarnation_touched = {}
        self._incarnation_barriers = {}
        self._recovery_scopes = {}
        self._topology_error = None
        self._power_status = "unknown"
        self._frame = self._scope = self._fingerprint = None
        self._window_inventory = None
        self._desktop = None
        self._desktop_binding = None
        self._window_choices = {}
        self._modal_id = None
        self._modal_material = self._modal_material_id = None
        self._captured_at = 0.0
        self._post_release_frame = None
        self._runtime_descriptor = None
        self.runtime_identity_callback = None
        self._spawn_lock = asyncio.Lock()
        self._lock = asyncio.Lock()
        self._stop_lock = asyncio.Lock()
        self._lifecycle = None
        self._lifecycle_job = None
        self._session_lease_fd = None
        self._session_prefix = "Odin session " + uuid.uuid4().hex
        self._restoration = {}
        self._detach_job = None
        self._pause_job = None
        self._lease_revoked = False
        self._shared_cleanup_identity = None
        self._shared_reconciliation = None
        self._accessibility_private = {}
        self.input_limits = copy.deepcopy(type(self).input_limits)

    def startup_descriptor(self, session_id):
        from .recovery import boot_id

        validate_session(session_id)
        if self._runtime_descriptor is None:
            self._runtime_descriptor = {
                "version": 1,
                "kind": "processes",
                "session_id": session_id,
                "boot_id": boot_id(),
                "no_persistent_devices": not self._input_enabled,
                "input_was_enabled": self._input_enabled,
                "launch_pending": False,
                "processes": [],
            }
        return copy.deepcopy(self._runtime_descriptor)

    @property
    def application_provenance(self):
        from ..provenance import canonical_application_provenance

        return canonical_application_provenance(self._scope)

    def _accept_device_receipt(self, receipt):
        """Only a fenced, released guardian receipt can prove persistent idle."""
        identity = receipt.get("device_identity")
        if self._device_identity is not None and identity != self._device_identity:
            self._release_failed = True
            self._device_state = (
                "session_release_unverified"
                if self.creates_devices
                else "persistent_release_unverified"
            )
            raise AttachedFailure("input_device_identity_changed")
        if identity is not None:
            self._device_identity = copy.deepcopy(identity)
        if receipt.get("session_input_devices") is True:
            self.creates_devices = True
            self._device_state = (
                "session_idle" if receipt.get("released") is True else "session_release_unverified"
            )
        elif receipt.get("persistent_input_devices") is True:
            self.creates_devices = True
            self._persistent_devices = True
            self._device_state = (
                "retained_inactive"
                if receipt.get("released") is True
                and receipt.get("owned_devices") in {"persistent_idle", "retained_inactive"}
                else "persistent_release_unverified"
            )
        elif (
            receipt.get("persistent_input_devices") is False
            and not self._persistent_devices
            and not self.creates_devices
        ):
            self._device_state = "not_created"
        pointer, keyboard = receipt.get("pointer"), receipt.get("keyboard_focus")
        if pointer in {"independent", "shared"} and keyboard in {
            "independent_per_window",
            "shared",
        }:
            self.capabilities = BackendCapabilities(
                self.capabilities.platform,
                self.capabilities.environment,
                pointer,
                "independent" if keyboard == "independent_per_window" else "shared",
                "verified",
                "verified",
            )
            self._device_capabilities = {
                key: receipt[key]
                for key in (
                    "pointer",
                    "keyboard_focus",
                    "widget_focus",
                    "shared_pointer",
                    "shared_keyboard",
                    "persistent_input_devices",
                )
                if key in receipt
            }

    def _record_spawn(self, child=None, *, identity=None, pending=False):
        if self._runtime_descriptor is None:
            return
        from .recovery import process_identity

        descriptor = copy.deepcopy(self._runtime_descriptor)
        if child is None and identity is None:
            if len(descriptor["processes"]) >= 2048:
                raise AttachedFailure("runtime_process_limit")
            descriptor["launch_pending"] = True
        else:
            identity = identity or process_identity(child.pid)
            if not identity:
                raise AttachedFailure("runtime_process_identity_unavailable")
            descriptor["processes"].append({k: identity[k] for k in ("pid", "start_ticks")})
            descriptor["launch_pending"] = pending
        if self.runtime_identity_callback is not None:
            self.runtime_identity_callback(copy.deepcopy(descriptor))
        self._runtime_descriptor = descriptor

    def reader_launch_owner(self):
        """Only the serialized persistent reader owner may complete its launch."""
        job = self._jobs.get(asyncio.current_task())
        if job and job[0] == "capture" and self._spawn_lock.locked():
            return job[1], self._runtime_sudo
        return None, False

    def _worker_argv(self, filename):
        if filename not in {
            "x11_attached_worker.py",
            "x11_guardian.py",
            "x11_session_lifecycle.py",
            "x11_recovery.py",
        }:
            raise AttachedFailure("unapproved_worker")
        argv = [sys.executable, "-I", str(Path(__file__).with_name(filename))]
        if self._runtime_sudo:
            # Explicit operator privilege, no fallback. Clear ambient X authority.
            preserve = (
                ["-C", str(self._session_lease_fd + 1)]
                if self._session_lease_fd is not None and filename != "x11_attached_worker.py"
                else []
            )
            argv = (
                ["/usr/bin/sudo", "-n", *preserve, "--", "/usr/bin/env", "-i"]
                + [
                    f"{key}={value}"
                    for key, value in worker_environment(self._config["xauthority"]).items()
                ]
                + argv
                + ["--identity-gate"]
            )
        return argv

    async def _worker_ready(self, child, role, *, parent=None, pending=False, line=None):
        """Private stdout identity, verified against proc before persistence/ACK."""
        from .recovery import process_identity

        assert child.stdout is not None
        if line is None:
            line = await asyncio.wait_for(child.stdout.readline(), 2)
        message = json.loads(line)
        identity = message.get("identity")
        if (
            message.get("ready") != role
            or type(identity) is not dict
            or set(identity) != {"pid", "start_ticks"}
            or any(type(v) is not int or v <= 0 for v in identity.values())
            or process_identity(identity["pid"]) != identity
        ):
            raise AttachedFailure("worker_identity_unverified")
        pid = identity["pid"]
        status = Path(f"/proc/{pid}/status").read_text()
        uids = next(line for line in status.splitlines() if line.startswith("Uid:")).split()[1:]
        if uids != ["0"] * 4:
            raise AttachedFailure("worker_privilege_unverified")
        # sudo may insert a monitor. Require exact ancestry, not argv or wrapper absence.
        ancestor = pid
        for _ in range(8):
            if ancestor == (parent or child.pid):
                break
            text = Path(f"/proc/{ancestor}/stat").read_text()
            ancestor = int(text[text.rindex(")") + 2 :].split()[1])
        else:
            raise AttachedFailure("worker_ancestry_unverified")
        self._worker_identities.setdefault(child, []).append(identity)
        self._record_spawn(identity=identity, pending=pending)
        return identity

    async def _identities_gone(self, child, timeout=1):
        from .recovery import process_identity

        if not self._worker_identities.get(child):
            return False
        deadline = time.monotonic() + timeout
        while True:
            remaining = False
            for identity in self._worker_identities.get(child, []):
                try:
                    remaining |= process_identity(identity["pid"]) == identity
                except FileNotFoundError:
                    pass
                except (OSError, ValueError):
                    return False
            if not remaining:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.02)

    async def _reap(self, child):
        # A cancelled observer and Stop can arrive together. Exactly one owner
        # settles this child; cancelling a waiter never cancels its reaper.
        task = self._reapers.get(child)
        if task is None:
            task = asyncio.create_task(self._reap_owned(child))
            self._reapers[child] = task
        await asyncio.shield(task)

    async def _reap_owned(self, child: asyncio.subprocess.Process):
        assert child.stdin is not None
        if self._topology_child is not None and child is self._topology_child:
            child.stdin.close()
            try:
                await asyncio.wait_for(child.wait(), 3)
            except TimeoutError:
                self._release_failed = True
        if self._runtime_sudo:
            child.stdin.close()
            try:
                await asyncio.wait_for(child.wait(), 6)
                if not await self._identities_gone(child):
                    raise AttachedFailure("privileged_worker_remaining")
            except Exception:
                # A reader cannot inject. Keep its unsettled ownership, not a
                # permanent negative input receipt, until a later exact check.
                if child not in self._reader_children:
                    self._release_failed = True
            else:
                self._children.discard(child)
                self._reader_children.discard(child)
            return
        if child.returncode is None:
            try:
                child.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(child.wait(), 0.3)
            except TimeoutError:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(child.wait(), 0.3)
                except TimeoutError:
                    self._release_failed = True
                    return
        self._children.discard(child)
        self._reader_children.discard(child)

    async def _read_worker(self, operation, *, selected=None, crop=None, verify_scope=None):
        return await self._work(
            "capture",
            self._read_worker_owned,
            operation,
            selected=selected,
            crop=crop,
            verify_scope=verify_scope,
        )

    async def _start_topology(self):
        ready = asyncio.get_running_loop().create_future()
        # Resume has fenced the previous watcher. Its census cannot certify
        # cleanup for a new watcher, including one that fails before readiness.
        self._shared_cleanup_identity = None
        self._topology_error = None
        self._incarnation_epoch = None
        self._incarnation_touched.clear()
        self._topology_task = asyncio.create_task(
            self._work("topology", self._watch_topology, ready)
        )
        self._topology_task.add_done_callback(
            lambda task: task.exception() if not task.cancelled() else None
        )
        await asyncio.wait_for(asyncio.shield(ready), CAPTURE_TIMEOUT)

    def _topology_event(self, event):
        if (
            type(event) is not dict
            or event.get("ok") is not True
            or event.get("event") not in {"topology_ready", "topology_changed"}
            or type(event.get("topology_revision")) is not int
            or event.get("power_status") not in {"on", "disabled", "unsupported", "display_asleep"}
            or type(event.get("sources")) is not list
        ):
            raise AttachedFailure("topology_monitor_unavailable")
        sources = event["sources"]
        names = [source.get("name") for source in sources if type(source) is dict]
        if len(names) != len(sources) or len(set(names)) != len(names):
            raise AttachedFailure("topology_monitor_unavailable")
        self._topology_epoch += 1
        self._revision += 1
        self._frame = self._fingerprint = None
        self._power_status = event["power_status"]
        for source_id, previous in tuple(self._sources.items()):
            matches = [source for source in sources if source["name"] == previous["name"]]
            if len(matches) != 1:
                raise AttachedFailure("selected_sources_unavailable")
            self._sources[source_id] = matches[0]

    async def _watch_topology(self, revoked, ready):
        child = None
        try:
            async with self._spawn_lock:
                if self._closed or self._paused or revoked.is_set():
                    raise AttachedFailure("capture_revoked")
                self._record_spawn()
                child = await asyncio.create_subprocess_exec(
                    *self._worker_argv("x11_attached_worker.py"),
                    "--watch-topology",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=worker_environment(self._config["xauthority"]),
                    start_new_session=True,
                    limit=MAX_REPLY + 1,
                )
                self._topology_child = child
                self._children.add(child)
                self._workers[revoked] = child
            self._record_spawn(child, pending=self._runtime_sudo)
            if self._runtime_sudo:
                await self._worker_ready(child, "capture")
            if self._closed or self._paused or revoked.is_set():
                raise AttachedFailure("capture_revoked")
            assert child.stdin is not None and child.stdout is not None
            child.stdin.write(json.dumps(self._config).encode() + b"\n")
            await child.stdin.drain()
            while not revoked.is_set() and not self._closed and not self._paused:
                line = await child.stdout.readline()
                if revoked.is_set() or self._closed or self._paused:
                    self._accept_shutdown_identity(line)
                    break
                if not line or len(line) > MAX_REPLY:
                    raise AttachedFailure("topology_monitor_unavailable")
                event = json.loads(line)
                if type(event) is dict and event.get("event") == "incarnation_unavailable":
                    self._incarnation_epoch = None
                    self._incarnation_touched.clear()
                    for kind, revoke in tuple(self._jobs.values()):
                        if kind == "recovery":
                            self._revoke_job(kind, revoke)
                    continue
                if type(event) is dict and event.get("event") == "incarnation_barrier":
                    epoch = event.get("incarnation_epoch")
                    if epoch is not None and (
                            type(epoch) is not int or epoch < 1
                            or epoch != self._incarnation_epoch):
                        raise AttachedFailure("incarnation_monitor_unavailable")
                    future = self._incarnation_barriers.get(event.get("barrier"))
                    if future is not None and not future.done():
                        future.set_result(epoch)
                    continue
                if type(event) is dict and event.get("event") == "incarnation_changed":
                    epoch = event.get("incarnation_epoch")
                    if type(epoch) is not int or epoch < 1:
                        raise AttachedFailure("incarnation_monitor_unavailable")
                    touched = _touched_record(event.get("touched"))
                    self._incarnation_epoch = epoch
                    self._incarnation_touched[epoch] = touched
                    for stale in [serial for serial in self._incarnation_touched
                                  if serial <= epoch - INCARNATION_HISTORY]:
                        del self._incarnation_touched[stale]
                    for kind, revoke in tuple(self._jobs.values()):
                        if kind == "recovery" and _touches(
                                touched, self._recovery_scopes.get(revoke)):
                            self._revoke_job(kind, revoke)
                    continue
                self._topology_event(event)
                if not ready.done():
                    ready.set_result(True)
        except Exception as exc:
            if not self._closed and not self._paused and not revoked.is_set():
                self._topology_error = "topology_monitor_unavailable"
                self._revoke_reader()
                self._frame = self._fingerprint = None
                self._topology_epoch += 1
                self._revision += 1
            if not ready.done():
                ready.set_exception(exc)
        finally:
            if not ready.done():
                ready.set_exception(AttachedFailure("capture_revoked"))
            if child is not None:
                assert child.stdin is not None
                child.stdin.close()
                if child.stdout is not None:
                    try:
                        while line := await asyncio.wait_for(child.stdout.readline(), 2):
                            self._accept_shutdown_identity(line)
                    except Exception:
                        pass
                await self._reap(child)

    def _accept_shutdown_identity(self, line):
        try:
            receipt = json.loads(line)
            if receipt.get("event") == "shared_identity_at_close":
                self._shared_cleanup_identity = (
                    receipt.get("device_identity") if receipt.get("ok") is True else None
                )
        except (ValueError, TypeError):
            pass

    async def _work(self, kind, operation, *args, **kwargs):
        """Own the complete worker lifetime, not the caller's observation wait.

        Cancellation revokes a pipe/event, never the owner task. In particular a
        cancellation during spawn cannot lose the returned process, and repeated
        caller cancellation cannot orphan receipt consumption or reaping.
        """
        if self._closed or self._paused:
            raise AttachedFailure("worker_revoked")
        revoked = asyncio.Event()
        task = asyncio.create_task(operation(revoked, *args, **kwargs))
        self._jobs[task] = (kind, revoked)

        def finished(task):
            self._jobs.pop(task, None)
            self._workers.pop(revoked, None)
            if not task.cancelled():
                task.exception()

        task.add_done_callback(finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            self._revoke_job(kind, revoked)
            try:
                await asyncio.shield(task)
            except Exception:
                pass
            raise

    def _revoke_job(self, kind, revoked):
        revoked.set()
        child = self._workers.get(revoked)
        if child is not None:
            child.stdin.close()
            if kind == "capture" and child not in self._reapers:
                self._reapers[child] = asyncio.create_task(self._reap_owned(child))

    def _revoke_reader(self):
        # Idle between reads means no _jobs entry. Fence the pipe synchronously,
        # without waiting for the read lock, then settle via the usual reapers.
        child, self._read_child = self._read_child, None
        if child is not None:
            child.stdin.close()
            if child not in self._reapers:
                self._reapers[child] = asyncio.create_task(self._reap_owned(child))

    async def _read_worker_owned(
        self, revoked, operation, *, selected=None, crop=None, verify_scope=None
    ):
        request = {**self._config, "operation": operation, "input_enabled": self._input_enabled,
                   "read_id": uuid.uuid4().hex}
        if selected is not None:
            request["selected"] = selected
        if crop is not None:
            request["crop"] = crop
        if verify_scope is not None:
            request["verify_scope"] = verify_scope
        # One outstanding request per pipe. A cancelled waiter must not close
        # another job's pipe, or consume a reply left over from an earlier job.
        async with self._read_lock:
            # A worker that exited while idle has no outstanding read to
            # replay. Verify its exit before opening a replacement pipe.
            child = self._read_child
            if child is not None and child.returncode is not None:
                self._revoke_reader()
                await self._reap(child)
            if self._closed or self._paused or revoked.is_set():
                raise AttachedFailure("capture_revoked")
            if self._topology_error:
                raise ComputerError(self._topology_error)
            if self._reader_children - {self._read_child}:
                raise AttachedFailure("capture_worker_failed_or_revoked")
            return await self._read_exchange(revoked, request)

    async def _read_exchange(self, revoked, request):
        child = self._read_child
        keep = False
        try:
            line = json.dumps(request, separators=(",", ":")).encode() + b"\n"
            if len(line) > 32768:
                raise AttachedFailure("capture_request_limit")
            reused = child is not None
            if child is None:
                async with self._spawn_lock:
                    if self._closed or self._paused or revoked.is_set() or self._topology_error:
                        raise AttachedFailure("capture_revoked")
                    self._record_spawn()
                    start_ns = time.monotonic_ns()
                    child = await asyncio.create_subprocess_exec(
                        *self._worker_argv("x11_attached_worker.py"), "--persistent",
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        env=worker_environment(self._config["xauthority"]),
                        start_new_session=True,
                        limit=MAX_REPLY + 1,
                    )
                    # The shielded capture job owns the gated child until its
                    # identity is recorded. Premature EOF can destroy the only
                    # opportunity to verify the privileged descendant in proc.
                    try:
                        self._record_spawn(child, pending=self._runtime_sudo)
                        if self._runtime_sudo:
                            await self._worker_ready(child, "capture")
                    finally:
                        self._children.add(child)
                        self._reader_children.add(child)
                    self._workers[revoked] = child
                    self._read_child = child
            else:
                start_ns = time.monotonic_ns()
                self._workers[revoked] = child

            async def communicate_bounded():
                if self._closed or self._paused or revoked.is_set() or self._topology_error:
                    raise AttachedFailure("capture_revoked")
                assert child.stdin is not None and child.stdout is not None
                child.stdin.write(line)
                await child.stdin.drain()
                output = await child.stdout.readline()
                if len(output) > MAX_REPLY or not output.endswith(b"\n"):
                    raise AttachedFailure("capture_reply_limit")
                return output

            output = await asyncio.wait_for(communicate_bounded(), CAPTURE_TIMEOUT)
            if (self._closed or self._paused or revoked.is_set() or self._topology_error
                    or child.returncode is not None):
                raise AttachedFailure("capture_worker_failed_or_revoked")
            reply = json.loads(output)
            if type(reply) is not dict or reply.pop("read_id", None) != request["read_id"]:
                raise AttachedFailure("capture_unavailable")
            record_read(start_ns, reply, reused=reused)
            if reply.get("error") in {
                "display_asleep",
                "display_power_unavailable",
                "topology_changed",
                "stale_capture_topology",
                "topology_changed_during_capture",
                "topology_changed_during_render",
                "invalid_source_crop",
            }:
                raise ComputerError(reply["error"])
            if reply.get("ok") is not True:
                raise AttachedFailure("capture_unavailable")
            keep = True
            return reply
        except asyncio.CancelledError:
            raise
        except (AttachedFailure, ComputerError):
            raise
        except Exception:
            raise AttachedFailure("capture_unavailable") from None
        finally:
            # The _work done callback can run after the next read starts.
            # Drop this job's cancellation handle before releasing the lock.
            self._workers.pop(revoked, None)
            if not keep and child is not None:
                self._read_child = None
                child.stdin.close()
                await self._reap(child)

    async def _start_device_lifecycle(self):
        ready = asyncio.get_running_loop().create_future()
        self._session_lease_fd = os.memfd_create("odin-x11-lease", os.MFD_CLOEXEC)
        os.write(self._session_lease_fd, b"0")
        self._lifecycle_job = asyncio.create_task(self._own_device_lifecycle(ready))
        self._lifecycle_job.add_done_callback(
            lambda task: task.exception() if not task.cancelled() else None
        )
        result = await asyncio.wait_for(asyncio.shield(ready), CAPTURE_TIMEOUT)
        if result.get("session_input_devices") is False:
            await asyncio.wait_for(asyncio.shield(self._lifecycle_job), CAPTURE_TIMEOUT)
            if self._device_state != "not_created":
                raise AttachedFailure("shared_fallback_cleanup_unverified")
            assert self._session_lease_fd is not None
            os.close(self._session_lease_fd)
            self._session_lease_fd = None
        return result

    async def _own_device_lifecycle(self, ready):
        child = None
        try:
            assert self._session_lease_fd is not None
            async with self._spawn_lock:
                if self._closed or self._paused or self._lease_revoked:
                    raise AttachedFailure("input_revoked")
                self._record_spawn()
                child = await asyncio.create_subprocess_exec(
                    *self._worker_argv("x11_session_lifecycle.py"),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    pass_fds=(self._session_lease_fd,),
                    env=worker_environment(self._config["xauthority"]),
                    start_new_session=True,
                    limit=65536,
                )
                self._lifecycle = child
            assert child.stdin is not None and child.stdout is not None
            self._record_spawn(child, pending=self._runtime_sudo)
            if self._runtime_sudo:
                await self._worker_ready(child, "lifecycle")
            if self._closed or self._paused or self._lease_revoked:
                raise AttachedFailure("input_revoked")
            child.stdin.write(
                json.dumps(
                    {
                        **self._config,
                        "session_prefix": self._session_prefix,
                        "session_lease_fd": self._session_lease_fd,
                    }
                ).encode()
                + b"\n"
            )
            await child.stdin.drain()
            first = json.loads(await asyncio.wait_for(child.stdout.readline(), CAPTURE_TIMEOUT))
            shared = (
                first.get("session_input_devices") is False
                and first.get("persistent_input_devices") is False
                and first.get("owned_devices") == "not_created"
                and first.get("pointer") == "shared"
            )
            if first.get("ok") is not True or not (
                first.get("session_input_devices") is True or shared
            ):
                raise AttachedFailure("session_devices_unavailable")
            ready.set_result(first)
            while True:
                receipt = json.loads(await child.stdout.readline())
                self._restoration = receipt
                if (
                    receipt.get("owned_devices") == ("not_created" if shared else "removed")
                    and receipt.get("released") is True
                ):
                    break
                self._device_state = "session_release_unverified"
                self._paused = True
                self._revoke_reader()
                self.input_supported = False
            await child.wait()
            if child.returncode != 0 or (
                self._runtime_sudo and not await self._identities_gone(child)
            ):
                raise AttachedFailure("session_cleanup_unverified")
            self._restoration = receipt
            self._device_state = receipt.get("owned_devices", "unknown")
        except Exception as exc:
            self._device_state = "session_release_unverified"
            self._paused = True
            self._revoke_reader()
            self._frame = None
            self._revision += 1
            self.input_supported = False
            if self._session_lease_fd is not None:
                os.pwrite(self._session_lease_fd, b"0", 0)
            if not ready.done():
                ready.set_exception(exc)
        finally:
            if child is not None:
                if child.stdin is not None:
                    child.stdin.close()
                if child.returncode is None:
                    try:
                        await asyncio.wait_for(child.wait(), CLEANUP_TIMEOUT)
                    except TimeoutError:
                        self._release_failed = True
            if not ready.done():
                ready.set_exception(AttachedFailure("input_revoked"))

    async def start(self, session_id):
        if not self.enabled:
            raise AttachedFailure("capture_disabled")
        validate_session(session_id)
        if self._started or self._closed:
            raise AttachedFailure("backend_single_use")
        self._started = True
        try:
            reply = await self._read_worker("sources")
            monitors = reply["sources"]
            if (
                type(monitors) is not list
                or len(monitors) != len(self._config["monitor_names"])
                or any(
                    type(m) is not dict or m.get("name") not in self._config["monitor_names"]
                    for m in monitors
                )
            ):
                raise AttachedFailure("selected_sources_unavailable")
            for monitor in monitors:
                self._sources[uuid.uuid4().hex] = monitor
            await self._start_topology()
            self._selected = next(iter(self._sources))
            scope_ready = False
            if self._input_enabled:
                readiness = await self._read_worker("scope_readiness")
                from .x11_app_scope import SCOPE_REASONS

                rows = readiness.get("scope_readiness", [])
                if (
                    type(rows) is not list
                    or len(rows) != len(monitors)
                    or any(
                        type(row) is not dict or type(row.get("eligible")) is not bool
                        for row in rows
                    )
                    or {row.get("name") for row in rows}
                    != {monitor["name"] for monitor in monitors}
                ):
                    raise AttachedFailure("scope_readiness_unavailable")
                for identity, monitor in self._sources.items():
                    row = next(row for row in rows if row["name"] == monitor["name"])
                    if row["eligible"]:
                        self._selected = identity
                        scope_ready = True
                        break
                reasons = [row.get("reason") for row in rows]
                self.input_blocker = (
                    None
                    if scope_ready
                    else next(
                        (
                            reason
                            for reason in reasons
                            if isinstance(reason, str) and reason in SCOPE_REASONS
                        ),
                        "application_scope_unavailable",
                    )
                )
                self.input_readiness = "target_available" if scope_ready else "no_input_target"
            if self._input_enabled:
                # Shared-only until independent per-application detach is safe.
                # No created pair, lifecycle FD, or sudo closefrom permission.
                device = await self._read_worker("input_capabilities")
                self._accept_device_receipt(device)
                if device.get("keyboard_blocker") == "libxkbcommon_x11_missing":
                    self.input_limits.update(text="unavailable", key_chords="unavailable",
                                             keyboard_blocker="libxkbcommon_x11_missing")
                if (
                    device.get("released") is not True
                    or self._device_identity is None
                    or self.creates_devices
                    or self.capabilities.pointer_separation != "shared"
                ):
                    raise AttachedFailure("owned_release_unverified")
            self.input_supported = self._input_enabled and scope_ready
            return {
                "ok": True,
                "session_id": session_id,
                "capture_only": not self.input_supported,
                "input_supported": self.input_supported,
                "input_blocker": self.input_blocker,
                "input_readiness": self.input_readiness,
                "input_limits": dict(self.input_limits),
                "input_devices": dict(self._device_capabilities),
                "sources": self.sources(),
                "capabilities": self.capabilities.public(),
            }
        except BaseException:
            await asyncio.shield(self.detach())
            raise

    def sources(self):
        return [
            {
                "source_id": identity,
                "label": value["name"],
                "width": value["width"],
                "height": value["height"],
            }
            for identity, value in self._sources.items()
        ]

    def _incarnation_intact(self, epoch, scope, *, through=None):
        """No structure change after epoch, up to through, named this scope's windows.

        Another application's window opening or closing elsewhere on the desktop
        does not re-identify the target. A missing record, a record naming every
        window, or an unavailable stream fails closed.
        """
        from .x11_recovery import scope_windows

        current = self._incarnation_epoch if through is None else through
        if type(epoch) is not int or type(current) is not int:
            return False
        if epoch == current:
            return True
        identity = scope_windows(scope)
        if (not identity or self._incarnation_epoch is None
                or not epoch < current <= self._incarnation_epoch
                or current - epoch > INCARNATION_HISTORY):
            return False
        return all(
            (touched := self._incarnation_touched.get(serial)) is not None
            and not touched & identity
            for serial in range(epoch + 1, current + 1)
        )

    async def _incarnation_barrier(self):
        """Synchronize the retained native structure stream, not Python polling."""
        child = self._topology_child
        if (child is None or child.stdin is None or child.returncode is not None
                or self._incarnation_epoch is None or self._topology_error
                or self._closed or self._paused):
            return None
        token = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._incarnation_barriers[token] = future
        try:
            child.stdin.write(json.dumps({"incarnation_barrier": token}).encode() + b"\n")
            await child.stdin.drain()
            return await asyncio.wait_for(future, 2)
        finally:
            self._incarnation_barriers.pop(token, None)

    async def follow_focus(self):
        """Choose the granted monitor containing current focus, not startup focus.

        This read-only selection is for an explicit observation request only.
        Action revalidation and post-action capture must stay on their bound
        source. If a window spans monitors, keep the current source when eligible.
        """
        async with self._lock:
            if self._closed or self._paused or not self._started:
                raise AttachedFailure("capture_not_active")
            if not self._input_enabled:
                return
            reply = await self._read_worker("scope_readiness")
            rows = reply.get("scope_readiness")
            names = {monitor["name"] for monitor in self._sources.values()}
            if (
                type(rows) is not list
                or len(rows) != len(names)
                or any(
                    type(row) is not dict
                    or type(row.get("eligible")) is not bool
                    or type(row.get("name")) is not str
                    for row in rows
                )
                or {row["name"] for row in rows} != names
            ):
                raise AttachedFailure("scope_readiness_unavailable")
            eligible = {row["name"] for row in rows if row["eligible"]}
            if self._sources[self._selected]["name"] in eligible:
                return
            selected = next(
                (
                    identity
                    for identity, monitor in self._sources.items()
                    if monitor["name"] in eligible
                ),
                self._selected,
            )
            if selected != self._selected:
                self._select_source(selected)

    def _select_source(self, source_id):
        self._selected = source_id
        self._frame = None
        self.input_supported = False
        self.input_readiness = "observation_required"
        self.input_blocker = "fresh_observation_required"

    async def select_source(self, source_id):
        async with self._lock:
            if self._closed or self._paused or not self._started:
                raise ComputerError("capture_not_active")
            if source_id not in self._sources:
                raise ComputerError("capture_source_not_granted")
            self._select_source(source_id)
            return {"selected_source": source_id, "capture_only": not self._input_enabled}

    async def observe_sequence(self, crop=None):
        """Sequence checkpoints never hide a sampled human focus excursion."""
        return await self.observe(crop=crop, _settle_focus=False)

    async def take_post_release_frame(self, action, crop=None):
        """Consume this action's released raster once, or capture a new view.

        Private transport evidence, not a receipt field or input grant. Normal
        observation publication and controller image-delivery gates still apply.
        """
        return await self.observe(crop=crop, _post_release_action=action)

    def _post_release_state(self):
        return (self._selected, self._generation, self._topology_epoch,
                copy.deepcopy(self._sources.get(self._selected)),
                self._incarnation_epoch, self._revision)

    async def observe_with_map(self, crop=None):
        return await self.observe(crop=crop, _map=True)

    async def observe_detail(self, source, *, crop=None, window_binding=None):
        return await self.observe(crop=crop, _map=True, _detail_source=source,
                                  _detail_window=window_binding)

    @staticmethod
    def _focused_window_crop(scope, monitor):
        """Use the window intersection already proved by native AppScope."""
        from ..gui_actions import crop_arguments
        from .x11_recovery import recoverable_scope

        if not recoverable_scope(scope) or scope.get("focused") is not True:
            raise ComputerError("detail_focused_window_unavailable")
        rect, source = scope.get("rect"), scope.get("source_rect")
        if (type(rect) is not list or type(source) is not list
                or len(rect) != 4 or len(source) != 4
                or any(type(value) is not int for value in (*rect, *source))
                or source[2:] != [monitor["width"], monitor["height"]]
                or scope.get("source_origin") != source[:2]):
            raise ComputerError("detail_focused_window_unavailable")
        return crop_arguments(
            {"x": rect[0] - source[0], "y": rect[1] - source[1],
             "width": rect[2], "height": rect[3]},
            width=monitor["width"], height=monitor["height"],
        )

    def desktop_map(self):
        if self._frame is None or self._desktop is None:
            return None
        public = copy.deepcopy(self._desktop)
        if "open_apps" in public:
            public["open_apps"] = [app for app in public["open_apps"] if self._allows_open_app(app)]
        return public

    def _allows_open_app(self, desktop_id):
        return self._open_app_allowlist == ("*",) or desktop_id in self._open_app_allowlist

    def window_choice(self, choice):
        if self._frame is None or self._closed or self._paused or self._topology_error:
            return None
        return copy.deepcopy(self._window_choices.get(choice))

    async def observe(self, crop=None, *, _settle_focus=True, _post_release_action=None,
                      _map=False, _detail_source=None, _detail_window=None):
        async with self._lock:
            self._desktop, self._desktop_binding, self._window_choices = None, None, {}
            retained, self._post_release_frame = self._post_release_frame, None
            if not self._started or self._closed or self._paused or self._selected is None:
                raise AttachedFailure("capture_not_active")
            if self._topology_error:
                raise ComputerError(self._topology_error)
            if self._power_status == "display_asleep":
                raise ComputerError("display_asleep")
            topology_epoch = self._topology_epoch
            selected_id = self._selected
            from ..gui_actions import crop_arguments

            monitor = self._sources[selected_id]
            if crop is not None:
                crop = crop_arguments(crop, width=monitor["width"], height=monitor["height"])
            generation = self._generation
            # No incarnation evidence is published until both sides of raster
            # capture are covered by the enduring event subscription.
            incarnation_before = await self._incarnation_barrier()
            detail_scope = None
            if _detail_source is not None:
                if (self._frame is None or self._frame.source != _detail_source
                        or _detail_source.source_id != selected_id or self._release_failed):
                    raise ComputerError("stale_source_binding")
                detail_scope = self._scope
                if _detail_window is not None and (
                    incarnation_before is None or not self.recovery_matches(_detail_window)
                ):
                    raise ComputerError("stale_source_binding")
                if crop is None:
                    if _detail_window is None:
                        raise ComputerError("detail_focused_window_unavailable")
                    crop = self._focused_window_crop(detail_scope, monitor)
            miss = None
            if _post_release_action is None:
                miss = "not_requested"
            elif retained is None:
                miss = "no_retained_frame"
            elif retained["action"] != _post_release_action:
                miss = "action"
            elif retained["state"] != self._post_release_state():
                miss = "state"
            elif incarnation_before is None or self._release_failed:
                miss = "guard"
            elif retained["crop"] != crop:
                miss = "crop"
            elif not 0 <= time.monotonic() - retained["captured_at"] <= 5:
                miss = "age"
            else:
                try:
                    proof = await self._read_worker("scope", selected=monitor)
                    incarnation_after = await self._incarnation_barrier()
                    if ("input_scope" not in proof
                            or proof["input_scope"] != retained["reply"].get("input_scope")):
                        miss = "scope"
                    elif (proof.get("power_status") == "display_asleep"
                          or incarnation_before != incarnation_after
                          or retained["state"] != self._post_release_state()
                          or self._paused or self._closed or self._topology_error
                          or self._release_failed):
                        miss = "guard_changed"
                    elif not 0 <= time.monotonic() - retained["captured_at"] <= 5:
                        miss = "age"
                except Exception:
                    miss = "proof_failed"
            reuse = miss is None
            if _post_release_action is not None:
                record_reuse(miss)
            if self._closed or self._paused or generation != self._generation:
                raise AttachedFailure("capture_revoked")
            if self._topology_error:
                raise ComputerError(self._topology_error)
            if reuse:
                assert retained is not None
                reply, captured_at = retained["reply"], retained["captured_at"]
            else:
                captured_at = time.monotonic()
                operation = "capture_map" if _map and self._input_enabled else "capture"
                reply = await self._read_worker(operation, selected=monitor, crop=crop)
                incarnation_after = await self._incarnation_barrier()
            # Structure changes during the capture keep the proof only when none
            # of them named the captured target's windows.
            captured_scope = reply.get("input_scope") if self._input_enabled else None
            if self._paused or self._closed or generation != self._generation:
                raise AttachedFailure("capture_revoked")
            if topology_epoch != self._topology_epoch:
                raise ComputerError("topology_changed")
            binding = captured_scope
            if _detail_source is not None and (
                binding != detail_scope
                or (reply.get("source_width"), reply.get("source_height"))
                != (_detail_source.pixel_width, _detail_source.pixel_height)
                or (_detail_window is not None and (
                    incarnation_after is None or not self._incarnation_intact(
                        _detail_window.get("incarnation_epoch"), binding, through=incarnation_after
                    )
                ))
            ):
                raise ComputerError("stale_source_binding")
            self._frame_incarnation_epoch = (
                incarnation_after if incarnation_before is not None
                and incarnation_after is not None
                and (incarnation_before == incarnation_after
                     or self._incarnation_intact(incarnation_before, binding,
                                                 through=incarnation_after))
                else None)
            # Publish every sampled transition. The single recovery coordinator
            # owns human-quiet waiting, never this capture path.
            fingerprint = (
                selected_id,
                generation,
                topology_epoch,
                self._sources[selected_id],
                binding,
            )
            if fingerprint != self._fingerprint:
                self._revision += 1
                self._fingerprint = fingerprint
                self._modal_id = self._modal_token(binding)
            eligible = bool(
                binding
                and binding.get("focused") is True
                and binding.get("modal_kind") in {None, "safe_application"}
            )
            if self._input_enabled:
                from .x11_app_scope import SCOPE_REASONS

                reason = reply.get("input_scope_reason")
                self.input_supported = eligible
                self.input_readiness = "target_available" if eligible else "no_input_target"
                self.input_blocker = (
                    None
                    if eligible
                    else reason
                    if isinstance(reason, str) and reason in SCOPE_REASONS
                    else "application_scope_unavailable"
                )
            mapping = (
                {
                    "input_region_id": selected_id,
                    "input_width": reply["source_width"],
                    "input_height": reply["source_height"],
                    "pixel_to_input": AffineTransform(),
                }
                if eligible
                else {}
            )
            source = SourceGeometry(
                selected_id,
                self._revision,
                self._generation,
                reply["source_width"],
                reply["source_height"],
                **mapping,
            )
            scope = CaptureScope(
                self._generation,
                frozenset({selected_id}),
                frozenset({selected_id}) if eligible else frozenset(),
            )
            try:
                image = base64.b64decode(reply["image"], validate=True)
                expected_crop = [crop[k] for k in ("x", "y", "width", "height")] if crop else None
                if reply.get("crop") != expected_crop:
                    raise ValueError("crop mismatch")
                if len(image) > 2 * 1024 * 1024:
                    raise ValueError("image limit")
                transform = AffineTransform(
                    **{key: Fraction(*value) for key, value in reply["delivered_to_source"].items()}
                )
                frame = BackendObservation(
                    source,
                    scope,
                    reply["width"],
                    reply["height"],
                    transform,
                    image,
                    focused=eligible,
                    modal=self._modal_id,
                    modal_kind=(binding.get("modal_kind") if binding else None),
                    resize_scale=tuple(reply["resize_scale"]),
                    raster_version=reply.get("raster_version"),
                    crop=tuple(expected_crop) if expected_crop else None,
                    accessibility=tuple(reply.get("accessibility", [])),
                    captured_at=captured_at if reuse else None,
                )
                self._accessibility_private = reply.get("accessibility_private", {})
                field_available = any(
                    "replace_field" in n.get("capabilities", []) for n in frame.accessibility
                )
                self.input_limits["accessible_targets"] = (
                    "observation_native_handles" if frame.accessibility else "unavailable"
                )
                self.input_limits["replace_field"] = (
                    "native_atspi_same_node_readback" if field_available else "unavailable"
                )
                self.input_limits["field_targeting_path"] = (
                    "native_atspi_identity_or_explicit_pixels"
                    if field_available
                    else "explicit_pixels_only_no_accessible_identity"
                )
                self.input_limits["accessibility_evidence"] = (
                    "observed_editable_nodes"
                    if field_available
                    else "observed_nodes_without_editable_text"
                    if frame.accessibility
                    else "no_usable_nodes_observed_session_enabled_not_sufficient"
                )
                self.input_limits["effect_expectations"] = [
                    *type(self).input_limits["effect_expectations"],
                    *(["field_text_equals"] if field_available else []),
                ]
                self._frame, self._scope, self._captured_at = frame, binding, captured_at
                self._window_inventory = reply.get("window_inventory")
                self._focus_candidate_token = reply.get("focus_candidate_token")
                self._focus_source_origin = reply.get("focus_source_origin")
                if _map and self._input_enabled and reply.get("desktop"):
                    from .x11_windows import project

                    self._desktop, self._window_choices = project(
                        self, reply["desktop"], incarnation_before
                    )
                    desktop = reply["desktop"]
                    if (not desktop["blocker"] and frame.crop is None
                            and incarnation_before is not None and incarnation_after is not None):
                        self._desktop_binding = {
                            "prior_focus": desktop["focused"],
                            "keyboard_focus": desktop["keyboard_focus"],
                            "incarnation_epoch": incarnation_before,
                            "topology_epoch": topology_epoch, "generation": generation,
                        }
                return frame
            except Exception:
                raise AttachedFailure("invalid_capture_reply") from None

    def menu_visible_in_frame(self):
        """Only the latest twice-sampled, target-bound inventory, not a cached verdict."""
        inventory = self._window_inventory
        return bool(
            self._scope and inventory and inventory.get("complete") is True
            and inventory.get("target") == self._scope["window"]
            and inventory.get("process") == self._scope["process"]
            and (inventory.get("menus") or inventory.get("focused_menu_in_view") is True)
        )

    async def focus_candidate_token(self):
        """Return opaque eligible candidates from the latest full observation.

        This is private backend evidence, never a target identifier. It is only
        recorded after an input-enabled, uncropped observation of a safe window.
        """
        frame = self._frame
        if (
            not self._input_enabled or not self._started or self._closed or self._paused
            or self._release_failed or self._topology_error
            or frame is None or frame.crop is not None or frame.modal is not None
            or ((frame.focused or self._scope is not None) and not self._window_choices)
            or not 0 <= time.monotonic() - self._captured_at <= 5
        ):
            return None
        candidates = getattr(self, "_focus_candidate_token", None)
        if not isinstance(candidates, list) or not candidates:
            return None
        if any(
            type(row) is not dict or set(row) != {"token", "rect", "keyboard_focus"}
            or type(row["token"]) is not str or len(row["token"]) != 64
            or type(row["keyboard_focus"]) is not int
            or type(row["rect"]) is not list or len(row["rect"]) != 4
            or any(type(v) is not int for v in row["rect"])
            for row in candidates
        ):
            return None
        # This tuple is server-private evidence, never window IDs or a public
        # application chooser. The click anchor chooses one native candidate.
        return tuple((row["token"], tuple(row["rect"]), row["keyboard_focus"])
                     for row in candidates)

    def _modal_token(self, binding):
        """Keep a dialog's token only when the exact same dialog regains focus.

        Focus leaving and returning is not a new modal, so exact-target recovery
        can dispatch the action planned against it. Any other change, a
        structure change naming the dialog's windows, or no incarnation proof,
        mints a fresh token.
        """
        if not binding or not binding.get("modal"):
            return None
        from .x11_recovery import recoverable_scope, scope_material

        epoch = self._frame_incarnation_epoch
        material = (json.dumps(scope_material(binding), sort_keys=True), epoch)
        if (epoch is not None and recoverable_scope(binding)
                and self._modal_material is not None
                and material[0] == self._modal_material[0]
                and self._incarnation_intact(self._modal_material[1], binding, through=epoch)):
            self._modal_material = material
            return self._modal_material_id
        self._modal_material = material if epoch is not None else None
        self._modal_material_id = uuid.uuid4().hex
        return self._modal_material_id

    def recovery_binding(self):
        """Private exact-target proof, independent of published snapshot epochs."""
        from .x11_recovery import recoverable_scope

        if (self._frame is None or not self._frame.focused or not self._scope
                or (self._scope.get("modal") and not recoverable_scope(self._scope))
                or self._closed or self._paused
                or self._release_failed or self._topology_error
                or self._frame_incarnation_epoch is None
                or not self._incarnation_intact(self._frame_incarnation_epoch, self._scope)):
            return None
        return copy.deepcopy({"scope": self._scope, "generation": self._generation,
                              "source_id": self._selected,
                              "selected": self._sources[self._selected],
                              "topology_epoch": self._topology_epoch,
                              "incarnation_epoch": self._frame_incarnation_epoch})

    def recovery_matches(self, before, *, allow_translation=False):
        """Only epoch churn is recoverable here. Translation is not implemented.

        The target's own windows must be structurally unchanged since the proof.
        Other applications' windows may have opened or closed.
        """
        from .x11_recovery import same_scope

        current = self.recovery_binding()
        return bool(not allow_translation and type(before) is dict and current
                    and all(before.get(key) == current.get(key) for key in
                            ("generation", "source_id", "selected", "topology_epoch"))
                    and self._incarnation_intact(before.get("incarnation_epoch"),
                                                 before.get("scope"))
                    and same_scope(before.get("scope"), current.get("scope")))

    async def recover_target(self, binding):
        """Wait for human quiet, request exact WM activation, then require capture.

        Caller must prove the requested action is still undispatched. This
        method never dispatches/replays it and never clicks an application.
        """
        from .x11_recovery import recoverable_scope

        unavailable = {"status": "unavailable", "focus_requested": False,
                       "released": True, "attempts": 0}
        async with self._lock:
            if (type(binding) is not dict or self._closed or self._paused
                    or self._release_failed or self._topology_error or not self._input_enabled
                    or binding.get("generation") != self._generation
                    or binding.get("source_id") != self._selected
                    or binding.get("selected") != self._sources.get(self._selected)
                    or binding.get("topology_epoch") != self._topology_epoch
                    or not self._incarnation_intact(binding.get("incarnation_epoch"),
                                                    binding.get("scope"))
                    or not binding.get("scope")
                    or (binding["scope"].get("modal")
                        and not recoverable_scope(binding["scope"]))):
                return unavailable
            recent = 0 <= time.monotonic() - getattr(self, "_last_recovery_refocus", -100) < 5
            epoch = await self._incarnation_barrier()
            if epoch is None or not self._incarnation_intact(
                    binding.get("incarnation_epoch"), binding["scope"], through=epoch):
                return {**unavailable, "status": "target_changed"}
            request = {**self._config, "selected": binding["selected"],
                       "scope": binding["scope"], "recent_refocus": recent,
                       "incarnation_epoch": epoch,
                       "expected_device_identity": copy.deepcopy(self._device_identity)}
            self._frame = None
            try:
                reply = await self._work("recovery", self._recovery_worker_owned, request)
            except BaseException:
                # Interrupted WM requests do not prove focus stayed put.
                self._last_recovery_refocus = time.monotonic()
                raise
            if reply.get("focus_requested") is True:
                self._last_recovery_refocus = time.monotonic()
            if (self._closed or self._paused or binding["generation"] != self._generation
                    or binding["topology_epoch"] != self._topology_epoch
                    or not self._incarnation_intact(binding.get("incarnation_epoch"),
                                                    binding["scope"])):
                return {**reply, "status": "unavailable"}
            return reply

    def desktop_candidate(self, operation, target):
        """Private authority is observation-local, never the desktop ID or XID alone."""
        frame, binding = self._frame, self._desktop_binding
        if (not self._input_enabled or not self._started or self._closed or self._paused
                or self._release_failed or self._topology_error or self._device_identity is None
                or self._device_state != "not_created" or not binding or not self._desktop
                or frame is None or frame.crop is not None or frame.modal is not None
                or binding["generation"] != self._generation
                or binding["topology_epoch"] != self._topology_epoch):
            return None
        if operation == "activate_window":
            choice = self.window_choice(target)
            if not choice or any(choice[key] != binding[key] for key in (
                "incarnation_epoch", "topology_epoch", "generation", "prior_focus"
            )):
                return None
            return {**copy.deepcopy(binding), "scope": choice["scope"],
                    "selected": choice["selected"]}
        if (
            operation == "open_app"
            and self._allows_open_app(target)
            and target in self._desktop.get("open_apps", ())
        ):
            return {**copy.deepcopy(binding), "scope": None, "desktop_id": target,
                    "selected": copy.deepcopy(self._sources[self._selected])}
        return None

    async def desktop_transition(self, operation, target, candidate):
        """Consume one map choice. A successful dispatch is not a focus proof."""
        refused = {"attempted": False, "dispatched": False, "status": "target_changed"}
        async with self._lock:
            if not candidate or self.desktop_candidate(operation, target) != candidate:
                return refused
            request = {**self._config, **candidate, "operation": operation,
                       "expected_device_identity": copy.deepcopy(self._device_identity)}
            self._frame = self._post_release_frame = self._desktop_binding = None
            self._window_choices = {}
            reply = await self._work("desktop", self._recovery_worker_owned, request)
            located = reply.get("located")
            if not located:
                return reply
            epoch = await self._incarnation_barrier()
            source = next((sid for sid, src in self._sources.items()
                           if src == located["source"]), None)
            if (self._closed or self._paused or self._topology_error or not source
                    or epoch is None or self._generation != candidate["generation"]
                    or self._topology_epoch != candidate["topology_epoch"]):
                return {**reply, "located": None}
            if operation == "activate_window":
                if (not located["active"] or located["source"] != candidate["selected"]
                        or self._binding_token(located["scope"]) !=
                        self._binding_token(candidate["scope"])
                        or not self._incarnation_intact(candidate["incarnation_epoch"],
                                                        candidate["scope"], through=epoch)):
                    return {**reply, "located": None}
            self._select_source(source)
            return {**reply, "proof_epoch": epoch, "source_id": source}

    def desktop_matches(self, proof):
        """Compare the resulting native window to a *new* captured map and focus."""
        row = proof["located"]
        if (not self._desktop_binding or not self._frame or self._paused or self._closed
                or self._topology_error or self._selected != proof["source_id"]
                or not self._incarnation_intact(proof["proof_epoch"], row["scope"])):
            return False
        expected = self._binding_token(row["scope"])
        if row["active"]:
            return bool(self._scope and self._scope["focused"] and self._frame.focused
                        and self._frame.modal is None and self._frame_incarnation_epoch is not None
                        and self._binding_token(self._scope) == expected)
        return any(choice["source_id"] == self._selected
                   and self._binding_token(choice["scope"]) == expected
                   for choice in self._window_choices.values())

    async def _recovery_worker_owned(self, revoked, request):
        child = None
        # A structure change naming this target revokes the job. Before this
        # line runs, every change does.
        self._recovery_scopes[revoked] = request.get("scope")
        try:
            async with self._spawn_lock:
                if self._closed or self._paused or revoked.is_set():
                    raise AttachedFailure("recovery_revoked")
                self._record_spawn()
                child = await asyncio.create_subprocess_exec(
                    *self._worker_argv("x11_recovery.py"),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=worker_environment(self._config["xauthority"]),
                    start_new_session=True, limit=65536)
                self._children.add(child)
                self._workers[revoked] = child
            self._record_spawn(child, pending=self._runtime_sudo)
            if self._runtime_sudo:
                await self._worker_ready(child, "recovery")
            if self._closed or self._paused or revoked.is_set():
                raise AttachedFailure("recovery_revoked")
            assert child.stdin is not None and child.stdout is not None  # spawned with PIPE
            child.stdin.write(json.dumps(request).encode() + b"\n")
            await child.stdin.drain()
            # Keep the pipe OPEN: EOF revokes activation, it is not framing.
            line = await asyncio.wait_for(child.stdout.readline(), 3)
            if json.loads(line) == {"prepared": "recovery"}:
                # Worker subscription now overlaps the enduring watcher. Only
                # authorize after a synchronized old-stream proof.
                epoch = await self._incarnation_barrier()
                scopes = [] if request.get("operation") == "open_app" else [request.get("scope")]
                if request.get("prior_focus") is not None:
                    scopes.append(request["prior_focus"])
                if (epoch is None or self._topology_error
                        or any(not self._incarnation_intact(request.get("incarnation_epoch"),
                                                            scope, through=epoch)
                               for scope in scopes)
                        or request.get("topology_epoch", self._topology_epoch)
                        != self._topology_epoch
                        or self._closed or self._paused or revoked.is_set()):
                    raise AttachedFailure("recovery_revoked")
                child.stdin.write(b'{"proceed":true}\n')
                await child.stdin.drain()
                line = await asyncio.wait_for(child.stdout.readline(), 33)
            await asyncio.wait_for(child.wait(), 1)
            reply = json.loads(line)
            if request.get("operation") in {"activate_window", "open_app"}:
                if (child.returncode != 0 or type(reply) is not dict
                        or reply.get("ok") is not True or reply.get("released") is not True
                        or type(reply.get("attempted")) is not bool
                        or type(reply.get("dispatched")) is not bool
                        or reply["dispatched"] and not reply["attempted"]
                        or reply.get("located") is not None and not reply["dispatched"]
                        or self._closed or self._paused or revoked.is_set()):
                    raise AttachedFailure("invalid_desktop_reply")
                return reply
            if (child.returncode != 0 or type(reply) is not dict
                    or reply.get("ok") is not True or reply.get("released") is not True
                    or reply.get("status") not in {
                        "recovered", "user_active", "target_changed", "unavailable"}
                    or type(reply.get("focus_requested")) is not bool
                    or type(reply.get("attempts")) is not int
                    or not 0 <= reply["attempts"] <= 2):
                raise AttachedFailure("invalid_recovery_reply")
            if self._closed or self._paused or revoked.is_set():
                raise AttachedFailure("recovery_revoked")
            return reply
        finally:
            self._recovery_scopes.pop(revoked, None)
            if child is not None:
                if child.stdin is not None:
                    child.stdin.close()
                await self._reap(child)

    @property
    def focus_confirmed_binding(self):
        """Opaque identity that controller may compare after a fresh capture."""
        return getattr(self, "_focus_confirmed_binding", None)

    def focused_target_matches(self, token):
        binding = self._scope
        if isinstance(token, tuple):
            token = self._focus_confirmed_binding if any(
                isinstance(row, tuple) and len(row) == 3
                and row[0] == self._focus_confirmed_binding
                for row in token
            ) else None
        return bool(
            isinstance(token, str)
            and binding
            and binding.get("focused") is True
            and token == self._focus_confirmed_binding
            and token == self._binding_token(binding)
        )

    @staticmethod
    def _binding_token(binding):
        material = {
            key: binding.get(key)
            for key in (
                "window", "process", "topology", "wm_class", "modal",
                "source_rect", "window_rect", "rect", "transient_chain",
                "transient_processes", "types", "metadata_digest",
            )
        }
        return hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    async def focus_acquire(self, payload, *, expected_candidate):
        """One guarded, unmodified activation click against an observed token."""
        if not self._input_enabled or not isinstance(expected_candidate, tuple):
            return {"focus_confirmed": False, "status": "unavailable",
                    "injected": False, "released": True}
        async with self._lock:
            frame = self._frame
            if (
                self._closed or self._paused or self._release_failed or frame is None
                or frame.crop is not None or frame.modal is not None or self._topology_error
                or ((frame.focused or self._scope is not None) and not self._window_choices)
                or not 0 <= time.monotonic() - self._captured_at <= 5
                or expected_candidate != await self.focus_candidate_token()
                or self._device_state == "session_idle"
                or type(payload) is not dict
            ):
                return {"focus_confirmed": False, "status": "unavailable",
                        "injected": False, "released": not self._release_failed}
            if set(payload) != {"type", "x", "y", "source_id", "source_revision",
                                "consent_generation", "expected"} or payload["type"] != "focus":
                return {"status": "unavailable", "injected": False, "released": True}
            if payload["expected"] != {"type": "visual_change"} or any(
                type(payload[key]) is not type(getattr(frame.source, key))
                or payload[key] != getattr(frame.source, key)
                for key in ("source_id", "source_revision", "consent_generation")
            ):
                return {"status": "unavailable", "injected": False, "released": True}
            if any(type(payload[key]) is not int or not 0 <= payload[key] < bound
                   for key, bound in (("x", frame.width), ("y", frame.height))):
                return {"status": "unavailable", "injected": False, "released": True}
            try:
                from fractions import Fraction

                x, y = frame.delivered_to_source.map_point(
                    Fraction(2 * payload["x"] + 1, 2),
                    Fraction(2 * payload["y"] + 1, 2),
                )
                origin = self._focus_source_origin
                if (type(origin) is not list or len(origin) != 2
                        or any(type(value) is not int for value in origin)):
                    raise ValueError("missing_native_source_origin")
                if not (0 <= x < frame.source.pixel_width
                        and 0 <= y < frame.source.pixel_height):
                    raise ValueError("focus_anchor_outside_source")
                # Candidates are topmost first. The guardian checks the actual
                # native pointer hit before button-down; an overlay still fails.
                x = int(x) + origin[0]
                y = int(y) + origin[1]
                hits = [
                    (token, keyboard_focus)
                    for token, (left, top, width, height), keyboard_focus in expected_candidate
                    if left <= x < left + width and top <= y < top + height
                ]
                if not hits:
                    return {"status": "unavailable", "injected": False, "released": True}
            except Exception:
                return {"status": "unavailable", "injected": False, "released": True}
            request = {
                **self._config,
                "operation": "focus_only",
                "selected": self._sources[self._selected],
                "expected_candidate": hits[0][0],
                "expected_keyboard_focus": hits[0][1],
                "action": {"type": "focus", "x": x, "y": y},
                "input_mode": "shared",
                "expected_device_identity": self._device_identity,
                "session_prefix": (
                    self._session_prefix if self._device_state == "session_idle" else None
                ),
                "session_lease_fd": self._session_lease_fd,
            }
            receipt = await self._input_worker(request)
            confirmed = (
                receipt.get("status") == "executed"
                and receipt.get("released") is True
                and receipt.get("focus_confirmed") is True
            )
            if not confirmed and receipt.get("released") is not True:
                self._release_failed = True
            self._focus_confirmed_binding = (
                receipt.get("focus_confirmed_binding") if confirmed else None
            )
            self._frame = None
            return {**receipt, "focus_confirmed": bool(confirmed)}

    capture = observe

    async def act(self, action):
        receipt, verify = await self.dispatch_action(action)
        return await verify() if verify is not None else receipt

    async def dispatch_action(self, action):
        """Return guardian facts and a separate, read-only verification operation."""
        if not self._input_enabled:
            raise AttachedFailure(INPUT_BLOCKER)
        async with self._lock:
            self._post_release_frame = None
            frame = self._frame
            if (
                self._closed
                or self._paused
                or self._release_failed
                or frame is None
                or not frame.focused
                or not self._scope
                or self._topology_error
                or not 0 <= time.monotonic() - self._captured_at <= 5
            ):
                raise AttachedFailure("fresh_app_scoped_observation_required")
            fields = {
                "click": {"x", "y"},
                "double_click": {"x", "y"},
                "right_click": {"x", "y"},
                "middle_click": {"x", "y"},
                "scroll": {"x", "y", "direction", "count"},
                "type": {"text"},
                "key": {"chord"},
                "replace_field": {"target", "text"},
                "replace_field_pixels": {"region", "text"},
                "polyline": {"points", "duration"},
            }
            required = {"type", "source_id", "source_revision", "consent_generation", "expected"}
            clicks = {"click", "double_click", "right_click", "middle_click"}
            optional = {"expected_modal"} | (
                {"count", "modifiers"}
                if type(action) is dict and action.get("type") in clicks
                else set()
            )
            if type(action) is dict and action.get("type") in {"scroll", "polyline"}:
                optional.add("modifiers")
                if action["type"] == "polyline" and action.get("ordinary_drag") is True:
                    optional.add("ordinary_drag")
            if (
                type(action) is not dict
                or type(action.get("type")) is not str
                or action["type"] not in fields
                or set(action) - optional != required | fields[action["type"]]
            ):
                raise AttachedFailure("unsupported_grounded_action")
            for key in ("source_id", "source_revision", "consent_generation"):
                if type(action[key]) is not type(getattr(frame.source, key)) or action[
                    key
                ] != getattr(frame.source, key):
                    raise AttachedFailure("stale_source_binding")
            if frame.modal is not None:
                if (
                    frame.modal_kind != "safe_application"
                    or action.get("expected_modal") != frame.modal
                ):
                    raise AttachedFailure("unexpected_modal")
            elif "expected_modal" in action:
                raise AttachedFailure("stale_modal_binding")
            pointer_expected = action["type"] == "click" and action["expected"] == {
                "type": "pointer_at",
                "x": action.get("x"),
                "y": action.get("y"),
            }
            from ..effects import expectation_arguments

            expectation_arguments(action["expected"])
            field_expected = action["type"] == "replace_field" and action["expected"] == {
                "type": "field_text_equals",
                "target": action.get("target"),
                "text": action.get("text"),
            }
            if action["type"] == "replace_field" and not field_expected:
                raise AttachedFailure("field_text_verification_required")
            pixel_field = action["type"] == "replace_field_pixels"
            if pixel_field and action["expected"]["type"] not in {
                "visual_change",
                "region_changed",
            }:
                raise AttachedFailure("unsupported_postcondition")
            if action["expected"]["type"] in {"pointer_at", "field_text_equals"} and not (
                pointer_expected or field_expected
            ):
                raise AttachedFailure("unsupported_postcondition")
            payload = {"type": action["type"]}
            if action.get("ordinary_drag") is True:
                payload["ordinary_drag"] = True
            if action["type"] in clicks:
                from ..policy import integer

                integer(action.get("count", 2 if action["type"] == "double_click" else 1), 1, 3)
            if action["type"] in clicks | {"scroll", "polyline"}:
                modifiers = action.get("modifiers", [])
                if (
                    type(modifiers) is not list
                    or len(modifiers) > 4
                    or any(
                        type(m) is not str or m not in {"ctrl", "alt", "shift", "super"}
                        for m in modifiers
                    )
                    or len(set(modifiers)) != len(modifiers)
                ):
                    raise AttachedFailure("invalid_modifiers")
                for key in ("count", "modifiers"):
                    if key in action:
                        payload[key] = action[key]
            if action["type"] in {"type", "replace_field", "replace_field_pixels"}:
                text = action["text"]
                if (
                    type(text) is not str
                    or not (0 if field_expected or pixel_field else 1) <= len(text) <= 512
                    or any(
                        (ord(c) < 32 and c not in "\n\t")
                        or 127 <= ord(c) <= 159
                        or 0xD800 <= ord(c) <= 0xDFFF
                        for c in text
                    )
                ):
                    raise ComputerError("invalid_text")
                if pixel_field and any(ord(c) < 32 for c in text):
                    raise ComputerError("invalid_text")
            elif action["type"] == "key":
                from .primitives import parse_key_chord

                try:
                    parse_key_chord(action["chord"])
                except ValueError:
                    raise AttachedFailure("unsupported_key") from None
            elif action["type"] == "scroll":
                if (
                    action["direction"] not in ("up", "down", "left", "right")
                    or type(action["count"]) is not int
                    or not 1 <= action["count"] <= 20
                ):
                    raise AttachedFailure("invalid_scroll")
            elif action["type"] == "polyline":
                duration = action["duration"]
                if type(duration) not in (int, float) or not 0 <= duration <= 1:
                    raise AttachedFailure("invalid_polyline_duration")
            monitor = self._sources[self._selected]
            # Native origins are never accepted from model/public transport.
            origin = self._scope["source_origin"]

            def point(p):
                if type(p) is not list or len(p) != 2 or any(type(v) is not int for v in p):
                    raise AttachedFailure("invalid_point")
                local = frame.source.input_point(
                    frame.delivered_to_source, *p, frame.width, frame.height
                )
                return [int(local[0]) + origin[0], int(local[1]) + origin[1]]

            if action["type"] in {"click", "double_click", "right_click", "middle_click", "scroll"}:
                payload["x"], payload["y"] = point([action["x"], action["y"]])
                if action["type"] == "scroll":
                    payload.update(direction=action["direction"], count=action["count"])
            elif pixel_field:
                from ..gui_actions import crop_arguments

                region = crop_arguments(action["region"], frame.width, frame.height)
                left, top = point([region["x"], region["y"]])
                right, bottom = point(
                    [region["x"] + region["width"] - 1, region["y"] + region["height"] - 1]
                )
                if right < left or bottom < top:
                    raise AttachedFailure("invalid_point")
                payload.update(
                    region={
                        "x": left,
                        "y": top,
                        "width": right - left + 1,
                        "height": bottom - top + 1,
                    },
                    text=action["text"],
                )
            elif action["type"] == "polyline":
                if type(action["points"]) is not list or not 2 <= len(action["points"]) <= 256:
                    raise AttachedFailure("invalid_polyline")
                payload.update(
                    points=[point(p) for p in action["points"]], duration=action["duration"]
                )
            elif field_expected:
                target = action["target"]
                if type(target) is not str or target not in self._accessibility_private:
                    raise AttachedFailure("accessible_target_unavailable")
                saved = self._accessibility_private[target]
                if "replace_field" not in saved.get("metadata", {}).get("capabilities", []):
                    raise AttachedFailure("accessible_target_unavailable")
                payload.update(
                    target=target, text=action["text"], observation_id=saved["observation_id"]
                )
            else:
                key = "text" if action["type"] == "type" else "chord"
                payload[key] = action[key]
            request = {**self._config, "selected": monitor, "scope": self._scope, "action": payload}
            if field_expected:
                request["accessible_reference"] = copy.deepcopy(saved)
            if pointer_expected:
                request["verify_pointer"] = True
            request["input_mode"] = self.capabilities.pointer_separation
            request["expected_device_identity"] = copy.deepcopy(self._device_identity)
            if self.creates_devices:
                request["session_prefix"] = self._session_prefix
                request["session_lease_fd"] = self._session_lease_fd
            dispatch_state = self._post_release_state()
            self._frame = None  # Consume before dispatch; lost replies are not retryable.
            self._accessibility_private = {}
            receipt = await self._input_worker(request)
            if action["type"] in {"type", "replace_field_pixels"}:
                receipt = await self._resume_text(request, receipt)
            receipt["targeting_path"] = (
                "native_atspi_identity"
                if field_expected
                else "explicit_pixel_region"
                if pixel_field
                else "native_window_focus"
                if action["type"] in {"key", "type"}
                else "observed_pixel_coordinates"
            )
            if receipt.get("released") is not True:
                self._release_failed = True
                self._paused = True
                self._revoke_reader()
            receipt["postcondition"] = {
                "type": (
                    "field_text_equals"
                    if field_expected
                    else "pointer_at"
                    if pointer_expected
                    else "visual_change"
                ),
                "status": "unavailable",
                "source_id": frame.source.source_id,
                "source_revision": frame.source.source_revision,
                "consent_generation": frame.source.consent_generation,
            }
            if field_expected:
                measured = receipt.pop("field_observation", None)
                if (
                    receipt.get("released") is True
                    and receipt.get("status") == "executed"
                    and type(measured) is dict
                    and measured.get("text_complete") is True
                    and type(measured.get("text")) is str
                    and measured.get("target") == action["target"]
                ):
                    receipt["postcondition"].update(
                        status="observed",
                        method="accessibility_text_after_release",
                        target=action["target"],
                        target_application_matches=True,
                        actual={"text": measured["text"], "text_complete": True},
                    )
                return receipt, None
            if pointer_expected:
                measured = receipt.pop("pointer_observation", None)
                if (
                    receipt.get("released") is True
                    and receipt.get("status") == "executed"
                    and type(measured) is dict
                    and type(measured.get("x")) is int
                    and type(measured.get("y")) is int
                    and type(measured.get("target_window_matches")) is bool
                ):
                    x, y = measured["x"] - origin[0], measured["y"] - origin[1]
                    if 0 <= x < frame.source.input_width and 0 <= y < frame.source.input_height:
                        receipt["postcondition"].update(
                            status="observed",
                            method="pointer_query_after_release",
                            actual={"x": x, "y": y},
                            target_window_matches=measured["target_window_matches"],
                        )
                return receipt, None
            if (receipt.get("released") is not True or receipt.get("status") != "executed"
                    or self._closed or self._paused):
                return receipt, None

            async def verify():
                # A cancelled read can still be draining. Never let it mutate
                # the controller's release receipt or publish a stale checkpoint.
                measured = {**receipt, "postcondition": dict(receipt["postcondition"])}
                async with self._lock:
                    try:
                        await self._verify_post_release(
                            action, measured, frame, monitor, dispatch_state
                        )
                    except BaseException:
                        self._post_release_frame = None
                        raise
                return measured

            return receipt, verify

    def _post_release_active(self):
        return not (self._closed or self._paused or self._release_failed or self._topology_error
                    or self._power_status == "display_asleep")

    async def _verify_post_release(self, action, receipt, frame, monitor, dispatch_state):
        from ..effects import delivered_region_changed
        from .x11_appearance import (
            appearance_transition,
            dialog_return_transition,
            same_application_appearance,
        )

        crop = (
            dict(zip(("x", "y", "width", "height"), frame.crop, strict=True))
            if frame.crop
            else None
        )
        before_digest = hashlib.sha256(frame.image_bytes).hexdigest()
        expected = action["expected"]
        kind = expected["type"]
        native_close = kind == "window_gone"
        evidence = receipt["postcondition"]
        scope = self._scope

        def state_at_source(state):
            # Exact source/consent/topology/revision; the window epoch has its
            # own per-target proof and can move for unrelated windows.
            return state[:4] + state[5:]

        async def sample(check_reply=None):
            epoch = await self._incarnation_barrier()
            state = self._post_release_state()
            if not self._post_release_active():
                raise AttachedFailure("capture_revoked")
            captured_at = time.monotonic()
            reply = await self._read_worker(
                "capture", selected=monitor, crop=crop, verify_scope=scope
            )
            after_scope = reply.get("input_scope")
            if after_scope != scope:
                receipt["sampled_target_changed"] = True
            if check_reply is not None and not check_reply(reply):
                raise AttachedFailure("dialog_settle_target_changed")
            end_epoch = await self._incarnation_barrier()
            end_state = self._post_release_state()
            if reply.get("crop") != (list(frame.crop) if frame.crop else None):
                raise AttachedFailure("postcondition_crop_mismatch")
            if reply.get("raster_version") != frame.raster_version:
                raise AttachedFailure("postcondition_raster_mismatch")
            data = base64.b64decode(reply["image"], validate=True)
            native_state = reply.get("prior_target_state")
            # The X11 worker calls IsViewable 'present'; the effect contract
            # calls the same measurement 'viewable'.
            if native_state == "present":
                native_state = "viewable"
            inventory = reply.get("window_inventory")
            returned = dialog_return_transition(
                self._window_inventory, inventory, scope, after_scope, native_state
            )
            transition = returned or appearance_transition(
                self._window_inventory, inventory, scope, after_scope
            )
            same_app = (returned is not None or same_application_scope(scope, after_scope)
                        or same_application_appearance(scope, after_scope, transition))
            measured = {
                "status": "observed",
                "method": "raster_digest_after_release",
                "target_application_matches": same_app,
                "actual": {
                    "before_sha256": before_digest,
                    "after_sha256": hashlib.sha256(data).hexdigest(),
                },
            }
            if same_app and transition is not None:
                measured["transition"] = transition
            if native_state in {"destroyed", "unmapped", "viewable", "unviewable"}:
                measured.update(target_state=native_state,
                                target_state_method="native_window_state_after_release")
            if native_state in {"destroyed", "unmapped"}:
                measured["target_disappeared"] = True
            checkpoint = {"reply": reply, "captured_at": captured_at, "crop": crop,
                          "state": end_state}
            return measured, checkpoint, data, native_state, epoch, end_epoch, state

        def retain(checkpoint, start_state, epoch, end_epoch, measured):
            if (epoch is not None and epoch == end_epoch
                    and start_state == checkpoint["state"] == self._post_release_state()
                    and self._post_release_active()):
                self._post_release_frame = {**checkpoint, "action": copy.deepcopy(action)}
                transition = measured.get("transition", {})
                after_scope = checkpoint["reply"].get("input_scope")
                if (transition.get("returned_to_transient_parent") is True
                        and self._incarnation_intact(self._frame_incarnation_epoch, after_scope,
                                                     through=end_epoch)):
                    receipt["dialog_return_checkpoint"] = {
                        "incarnation_epoch": end_epoch,
                        "fingerprint": after_scope["fingerprint"],
                    }

        def same_raster_geometry(reply):
            return (reply.get("power_status") != "display_asleep"
                    and (reply.get("source_width"), reply.get("source_height"))
                    == (frame.source.pixel_width, frame.source.pixel_height)
                    and (reply.get("width"), reply.get("height")) == (frame.width, frame.height)
                    and reply.get("delivered_to_source") == frame.delivered_to_source.public())

        def stable_reply(reply):
            return (reply.get("input_scope") == scope and not reply.get("input_scope_reason")
                    and same_raster_geometry(reply))

        def changed(measured, data):
            if measured["actual"]["after_sha256"] == before_digest:
                return False
            return kind != "region_changed" or delivered_region_changed(
                expected, frame.image_bytes, data
            )

        def transition_observed(measured):
            transition = measured.get("transition", {})
            return any(transition.get(flag) is True for flag in (
                "appeared", "returned_to_transient_parent", "menu_visible"
            ))

        def stop_at_change():
            receipt["sampled_target_changed"] = True
            receipt["post_release_settle_interrupted"] = True
            self._post_release_frame = None

        def target_still_mapped(state):
            # A stable exact scope also proves viewability. An unavailable
            # target query is not disappearance and can be sampled again.
            return state in {None, "viewable", "unavailable"}

        def close_pending(state):
            # The WM can transfer focus and hide its frame before the client
            # unmaps. Never infer a close from that handoff or follow a replacement.
            return target_still_mapped(state) or state == "unviewable"

        def dialog_identity(binding):
            if type(binding) is not dict:
                return None
            # The native fingerprint includes the animated geometry. Ignore
            # only those fields here; reuse and input require the exact scope.
            return {
                key: value for key, value in binding.items()
                if key not in {"rect", "window_rect", "fingerprint"}
            }

        def safe_dialog_reply(reply):
            inventory = reply.get("window_inventory")
            return (
                not reply.get("input_scope_reason")
                and same_raster_geometry(reply)
                and reply.get("power_status") == first_reply.get("power_status")
                and reply.get("prior_target_state") in {None, "present", "viewable", "unavailable"}
                and dialog_identity(reply.get("input_scope")) == opened_identity
                and type(inventory) is dict and inventory.get("complete") is True
                and not inventory.get("menus", [])
            )

        try:
            receipt["sampled_target_changed"] = False
            first, checkpoint, data, state, epoch, first_end, initial_state = await sample()
            first_reply = checkpoint["reply"]
            same_source = (
                state_at_source(dispatch_state)
                == state_at_source(initial_state)
                == state_at_source(checkpoint["state"])
            )
            if native_close and (
                not same_source or not same_raster_geometry(first_reply)
                or not self._post_release_active()
                or (state == "unmapped" and self._frame_incarnation_epoch is not None
                    and (first_end is None or not self._incarnation_intact(
                        self._frame_incarnation_epoch, scope, through=first_end)))
            ):
                stop_at_change()
                return
            evidence.update(first)
            retain(checkpoint, initial_state, epoch, first_end, first)
            if native_close:
                # Only the original verify_scope's native state decides this
                # expectation. A different (or absent) input scope is normal.
                if (not close_pending(state) or receipt.get("injected") is not True
                        or epoch is None or first_end is None):
                    return
                self._post_release_frame = None
            elif (
                not same_source or not self._incarnation_intact(epoch, scope, through=first_end)
                or not self._incarnation_intact(self._frame_incarnation_epoch, scope,
                                                through=first_end)
            ):
                return
            opened = first_reply.get("input_scope") or {}
            opened_identity = dialog_identity(opened)
            transition = first.get("transition", {})
            settling_dialog = (
                kind in {"visual_change", "dialog_appeared"}
                and receipt.get("injected") is True
                and transition.get("kind") == "dialog" and transition.get("appeared") is True
                and opened.get("focused") is True and opened.get("modal") is True
                and opened.get("modal_kind") == "safe_application"
                and self._post_release_frame is not None
                and safe_dialog_reply(first_reply)
            )
            if not native_close and not settling_dialog and (
                kind not in {"visual_change", "region_changed"}
                or not first["target_application_matches"]
                or transition_observed(first) or changed(first, data)
                or not target_still_mapped(state) or not stable_reply(first_reply)
            ):
                return
        except Exception:
            return  # Input/release evidence does not depend on capture.

        loop = asyncio.get_running_loop()
        settle_seconds = (
            POST_RELEASE_DIALOG_SETTLE_SECONDS if settling_dialog else POST_RELEASE_SETTLE_SECONDS
        )
        deadline = loop.time() + settle_seconds
        closing = native_close or (kind == "visual_change" and frame.modal is not None)
        source_state = state_at_source(initial_state)
        previous_scope = opened
        previous_digest = first["actual"]["after_sha256"]
        if settling_dialog:
            # An opening raster is not a settled checkpoint. If the budget
            # expires, let normal observation take fresh pixels for review.
            self._post_release_frame = None

        def targets_intact(*, through=None):
            return (self._incarnation_intact(first_end, scope, through=through)
                    and (not settling_dialog or self._incarnation_intact(
                        first_end, opened, through=through)))

        for _ in range(POST_RELEASE_RESAMPLES):
            await asyncio.sleep(min(POST_RELEASE_SETTLE_INTERVAL, max(0, deadline - loop.time())))
            if (not self._post_release_active()
                    or source_state != state_at_source(self._post_release_state())):
                stop_at_change()
                return
            if loop.time() >= deadline:
                return
            # An explicit close may displace the original window; don't use a
            # replaced target for raster settling. The next capture can prove
            # native disappearance or a valid dialog return, never rebind input.
            if not targets_intact() and (settling_dialog or not closing):
                stop_at_change()
                return
            read = asyncio.create_task(sample(safe_dialog_reply if settling_dialog else None))
            try:
                # Do not make a known input receipt wait on worker teardown.
                # The read's _work owner still fences and reaps a cancelled pipe.
                done, _ = await asyncio.wait({read}, timeout=max(0, deadline - loop.time()))
                if not done:
                    if ((not settling_dialog and receipt["sampled_target_changed"])
                            or not targets_intact() or not self._post_release_active()
                            or source_state != state_at_source(self._post_release_state())):
                        stop_at_change()
                    return
                later, checkpoint, data, state, epoch, end_epoch, start_state = read.result()
                if (not self._post_release_active() or end_epoch is None
                        or source_state != state_at_source(start_state)
                        or source_state != state_at_source(checkpoint["state"])
                        or checkpoint["state"] != self._post_release_state()
                        or start_state[4] != epoch or checkpoint["state"][4] != end_epoch):
                    stop_at_change()
                    return
                if settling_dialog:
                    if (not targets_intact(through=end_epoch)
                            or later.get("transition") != transition):
                        stop_at_change()
                        return
                    current_scope = checkpoint["reply"].get("input_scope")
                    digest = later["actual"]["after_sha256"]
                    if current_scope == previous_scope and digest == previous_digest:
                        # Publish the settled pixels only. The first transition,
                        # raster and focus evidence still belong to the action.
                        retain(checkpoint, checkpoint["state"], end_epoch, end_epoch, later)
                        return
                    previous_scope, previous_digest = current_scope, digest
                    continue
                returned = later.get("transition", {}).get("returned_to_transient_parent") is True
                parent_intact = returned and self._incarnation_intact(
                    self._frame_incarnation_epoch, checkpoint["reply"].get("input_scope"),
                    through=end_epoch,
                )
                intact = self._incarnation_intact(
                    self._frame_incarnation_epoch if native_close else first_end,
                    scope, through=end_epoch,
                )
                # Unmapping does not change the watched incarnation. If an XID
                # was also recreated or reparented, don't accept its map state.
                disappeared = state == "destroyed" or (state == "unmapped" and intact)
                proved_close = native_close and disappeared
                measured_return = (
                    kind == "visual_change"
                    and disappeared
                    and parent_intact
                    and changed(later, data)
                )
                if same_raster_geometry(checkpoint["reply"]) and (proved_close or measured_return):
                    # Bind the close and any parent return to this exact sample.
                    receipt["sampled_target_changed"] = True
                    evidence.update(later)
                    if "transition" not in later:
                        evidence.pop("transition", None)
                    self._post_release_frame = None
                    retain(checkpoint, checkpoint["state"], end_epoch, end_epoch, later)
                    return
                if native_close:
                    if not same_raster_geometry(checkpoint["reply"]) or not close_pending(state):
                        stop_at_change()
                        return
                    # Keep polling the original client, never the new focus.
                    # No provisional raster can authorize a subsequent input.
                    if intact and state in {"viewable", "unviewable"}:
                        evidence.update(target_state=state,
                                        target_state_method=later["target_state_method"])
                    continue
                if (not intact or not stable_reply(checkpoint["reply"])
                        or not target_still_mapped(state) or transition_observed(later)):
                    stop_at_change()
                    return
                # Preserve the first sample's target/application/transition
                # facts. Only update its raster when the binding stayed exact.
                evidence["actual"] = later["actual"]
                retain(checkpoint, checkpoint["state"], end_epoch, end_epoch, later)
                if changed(later, data):
                    return
            except (AttachedFailure, ComputerError):
                stop_at_change()
                return
            except Exception:
                if receipt["sampled_target_changed"] or not targets_intact():
                    stop_at_change()
                return
            finally:
                if not read.done():
                    read.cancel()
                read.add_done_callback(
                    lambda task: task.exception() if not task.cancelled() else None
                )

    async def _resume_text(self, request, receipt):
        """Type the rest of a long entry in fresh leases, as one action.

        The guardian ends a text lease only between whole characters, with every
        key released. Each later lease revalidates the same target from scratch.
        Every lease types at least one character, so there are at most as many
        leases as characters.
        """
        text = request["action"].get("text") or ""
        receipts, total = [receipt], len(text)
        while (receipt.get("text_lease_yielded") is True
               and receipt.get("status") == "executed" and receipt.get("released") is True
               and not (self._closed or self._paused or self._release_failed)
               and type(done := receipt.get("text_chords_completed")) is int
               and 0 < done < len(text) and len(receipts) < total):
            text = text[done:]
            action = {**request["action"], "text": text}
            if action["type"] == "replace_field_pixels":
                action["continuation"] = True
            receipt = await self._input_worker({**request, "action": action})
            receipts.append(receipt)
        return merge_text_receipts(receipts)

    async def _input_worker(self, request):
        return await self._work("input", self._input_worker_owned, request)

    async def _input_worker_owned(self, revoked, request):
        async with self._spawn_lock:
            if self._closed or self._paused or revoked.is_set():
                raise AttachedFailure("input_revoked")
            self._record_spawn()
            child = await asyncio.create_subprocess_exec(
                *self._worker_argv("x11_guardian.py"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=worker_environment(self._config["xauthority"]),
                pass_fds=((self._session_lease_fd,) if self._session_lease_fd is not None else ()),
                start_new_session=True,
                limit=65536,
            )
            self._guardians.add(child)
            self._workers[revoked] = child
        assert child.stdin is not None and child.stdout is not None
        received = False
        sent = False
        line = None
        previous_device_state = self._device_state
        preflight_refusal = False
        try:
            self._record_spawn(child, pending=self._runtime_sudo)
            guardian_identity = None
            if self._runtime_sudo:
                guardian_identity = await self._worker_ready(child, "guardian", pending=True)
            if self._closed or self._paused or revoked.is_set():
                raise AttachedFailure("input_revoked")
            sent = True  # Any partial write may authorize work; never infer a retry.
            self._device_state = (
                "session_release_unverified"
                if self.creates_devices
                else "persistent_release_unverified"
            )
            child.stdin.write(json.dumps(request).encode() + b"\n")
            await child.stdin.drain()
            if self._runtime_sudo:
                assert guardian_identity is not None
                # Preflight can finish before an injector exists. Preserve that
                # terminal evidence instead of consuming it as a failed ready
                # message and subsequently trying to parse EOF as the receipt.
                line = await asyncio.wait_for(child.stdout.readline(), 2)
                message = json.loads(line)
                details = message.get("diagnostics") if type(message) is dict else None
                preflight_refusal = (
                    type(message) is dict
                    and message.get("status") == "unavailable"
                    and message.get("injected") is False
                    and type(message.get("released")) is bool
                    and type(details) is dict
                    and details.get("phase") == "preflight"
                    and details.get("steps_completed") == 0
                )
                if not preflight_refusal:
                    identity = await self._worker_ready(
                        child, "injector", parent=guardian_identity["pid"], line=line
                    )
                    line = None
                    if self._closed or self._paused or revoked.is_set():
                        raise AttachedFailure("input_revoked")
                    child.stdin.write(json.dumps({"ack": identity}).encode() + b"\n")
                    await child.stdin.drain()
            # Do not close stdin: controller EOF is revocation, not framing.
            if line is None:
                line = await asyncio.wait_for(child.stdout.readline(), 4)
            await asyncio.wait_for(child.wait(), 1)
            if self._runtime_sudo and not await self._identities_gone(child):
                raise AttachedFailure("privileged_worker_remaining")
            receipt = json.loads(line)
            if child.returncode != 0 or type(receipt) is not dict:
                raise AttachedFailure("input_outcome_unknown")
            # Direct workers also refuse before opening native input. Preserve
            # that bounded proof without manufacturing a device identity.
            details = receipt.get("diagnostics")
            preflight_refusal = (
                receipt.get("status") == "unavailable"
                and receipt.get("injected") is False
                and type(receipt.get("released")) is bool
                and type(details) is dict
                and details.get("phase") == "preflight"
                and type(details.get("steps_completed")) is int
                and details["steps_completed"] == 0
            )
            if receipt.get("released") is not True:
                self._release_failed = True
            if (
                preflight_refusal
                and receipt.get("released") is True
                and receipt.get("device_identity") is None
                and receipt.get("input_opened") is False
            ):
                # Guardian exited before opening native input. Preserve the
                # previous device evidence; do not manufacture new identity.
                self._device_state = previous_device_state
            else:
                self._accept_device_receipt(receipt)
            received = True
            return receipt
        except asyncio.CancelledError:
            raise
        except Exception:
            raise AttachedFailure("input_outcome_unknown") from None
        finally:
            child.stdin.close()

            async def revoke():
                assert child.stdout is not None
                try:
                    await asyncio.wait_for(child.wait(), 3)
                    if not received and sent:
                        # A receipt read before a wait/identity failure is still
                        # the only receipt. Never replace it by an EOF re-read.
                        reply = (
                            line
                            if line is not None
                            else await asyncio.wait_for(child.stdout.readline(), 1)
                        )
                        receipt = json.loads(reply)
                        if (
                            child.returncode != 0
                            or type(receipt) is not dict
                            or receipt.get("released") is not True
                        ):
                            self._release_failed = True
                        else:
                            self._accept_device_receipt(receipt)
                    if self._runtime_sudo and not await self._identities_gone(child):
                        self._release_failed = True
                except Exception:
                    self._release_failed = True
                # Never kill the release supervisor to manufacture a clean stop.
                if child.returncode is not None:
                    self._guardians.discard(child)

            # This lifetime task is already shielded by _work. Keep receipt
            # settlement in that owner, not an untracked nested shield task.
            await revoke()

    async def export(self, name):
        raise ComputerError("existing_session_export_not_granted")

    async def pause(self):
        if self._pause_job is None or self._pause_job.done():
            self._pause_job = asyncio.create_task(self._pause_owned())
        return await asyncio.shield(self._pause_job)

    async def _pause_owned(self):
        self._paused = True
        self._revoke_reader()
        self._frame = None
        # Emergency pause restores physical attachments too. A removed seat is
        # terminal for this backend: fresh consent must create a fresh session.
        if self.creates_devices or self._device_state == "session_release_unverified":
            self._lease_revoked = True
            self.input_supported = False
            if self._session_lease_fd is not None:
                os.pwrite(self._session_lease_fd, b"0", 0)
            if self._lifecycle is not None:
                self._lifecycle.stdin.close()
        async with self._stop_lock:
            settled = await self._cleanup_workers()
            if self._lease_revoked and self._lifecycle_job is not None:
                if self._lifecycle is not None:
                    self._lifecycle.stdin.close()
                _done, pending = await asyncio.wait({self._lifecycle_job}, timeout=CLEANUP_TIMEOUT)
                settled = settled and not pending
            restored = self._restoration_verified()
            if self._lease_revoked and restored:
                self._device_state = "removed"
        return {
            "paused": True,
            "input_revoked": True,
            "capture_revoked": True,
            "released": settled
            and (
                restored
                if self._lease_revoked
                else (
                    not self._release_failed
                    and self._device_state
                    not in {"persistent_release_unverified", "session_release_unverified"}
                )
            ),
            "owned_devices": self._device_state,
            "resume_requires_new_session": self._lease_revoked,
        }

    async def resume(self, *, consent_generation):
        if self._closed or not self._paused:
            raise AttachedFailure("capture_not_paused")
        if type(consent_generation) is not int or consent_generation <= self._generation:
            raise AttachedFailure("renewed_capture_consent_required")
        if self._lease_revoked or (
            self.creates_devices
            and (self._session_lease_fd is None or os.pread(self._session_lease_fd, 1, 0) != b"1")
        ):
            raise AttachedFailure("session_devices_revoked_new_session_required")
        if (
            self._release_failed
            or self._device_state in {"persistent_release_unverified", "session_release_unverified"}
            or self._jobs
            or self._children
            or self._guardians
            or any(not task.done() for task in self._reapers.values())
        ):
            raise AttachedFailure("owned_release_unverified")
        self._generation = consent_generation
        self._paused = False
        try:
            await self._start_topology()
        except BaseException:
            await asyncio.shield(self.pause())
            raise
        return {"resumed": True, "capture_only": not self._input_enabled}

    async def _cleanup_workers(self):
        # No raster, RandR, focus, action lock or application operation belongs
        # here. Fence authority first, settle the exact owned worker jobs only.
        for kind, revoked in tuple(self._jobs.values()):
            self._revoke_job(kind, revoked)
        for child in tuple(self._guardians):
            child.stdin.close()
        for child in tuple(self._children):
            owner = self._reapers.get(child)
            if owner is None or (
                owner.done() and child in self._reader_children
                and self._runtime_sudo and self._worker_identities.get(child)
            ):
                self._reapers[child] = asyncio.create_task(self._reap_owned(child))
        tasks = set(self._jobs) | {t for t in self._reapers.values() if not t.done()}
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=CLEANUP_TIMEOUT)
            if pending:
                # A wait deadline is not a negative release receipt. Keep the
                # owner alive and distinguish unsettled from proven failure;
                # a later Stop can accept its independently verified result.
                return False
        return not self._children and not self._guardians

    async def _reconciliation_census(self):
        """Exact same-boot process/group absence, never a reboot shortcut."""
        from .recovery import _processes_gone, boot_id, validate_descriptor

        descriptor = copy.deepcopy(self._runtime_descriptor)
        if descriptor is None:
            return False
        try:
            validate_descriptor(descriptor, descriptor.get("session_id"))
            if (descriptor["kind"] != "processes" or descriptor["launch_pending"]
                    or descriptor["boot_id"] != await asyncio.to_thread(boot_id)):
                return False
            inspection = {**descriptor, "kind": "isolated"}
            return await asyncio.to_thread(_processes_gone, inspection) is None
        except Exception:
            return False

    async def _query_shared_all_up(self, expected):
        """Tracked read-only worker, usable after terminal pause/close only."""
        child = None
        try:
            async with self._spawn_lock:
                self._record_spawn()
                child = await asyncio.create_subprocess_exec(
                    *self._worker_argv("x11_attached_worker.py"),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=worker_environment(self._config["xauthority"]),
                    start_new_session=True, limit=MAX_REPLY + 1,
                )
                self._children.add(child)
                self._record_spawn(child, pending=self._runtime_sudo)
                if self._runtime_sudo:
                    await self._worker_ready(child, "capture")
            request = {**self._config, "operation": "reconcile_shared_all_up",
                       "expected_device_identity": expected}

            async def read():
                assert child.stdin is not None and child.stdout is not None  # spawned with PIPE
                child.stdin.write(json.dumps(request).encode() + b"\n")
                await child.stdin.drain()
                child.stdin.close()
                output = await child.stdout.readline()
                if len(output) > MAX_REPLY or not output.endswith(b"\n"):
                    raise AttachedFailure("reconciliation_reply_invalid")
                await child.wait()
                if child.returncode != 0:
                    raise AttachedFailure("reconciliation_worker_failed")
                return json.loads(output)

            return await asyncio.wait_for(read(), CAPTURE_TIMEOUT)
        finally:
            if child is not None:
                await self._reap(child)

    async def reconcile_owned_cleanup(self):
        """Terminal proof, not physical release. Preserve historical failure.

        Active/unknown injectors refuse without touching pipes: guardian EOF
        itself can inject release events. Only known read-only workers settle.
        """
        result = {"reconciled": False, "reason": "owned_x11_cleanup_unverified",
                  "proof_scope": "recorded_synthetic_devices_only",
                  "physical_release_proven": False}
        async with self._stop_lock:
            self._shared_reconciliation = None
            self._paused = self._closed = True
            reader = self._read_child
            self._revoke_reader()
            self.input_supported = False
            self._frame = None
            # Drain any spawn already admitted before the terminal fence. New
            # jobs fail the closed/paused check; an in-flight one must become
            # visible before classifying its ownership and injection capability.
            async with self._spawn_lock:
                pass
            descriptor = self._runtime_descriptor
            if (self.creates_devices or self._persistent_devices
                    or self._device_state not in {"not_created", "persistent_release_unverified"}
                    or self._device_identity is None or self._lifecycle is not None
                    or self._session_lease_fd is not None
                    or type(descriptor) is not dict
                    or descriptor.get("launch_pending") is not False):
                return {**result, "reason": "shared_reconciliation_identity_unavailable"}
            safe_children = {self._workers.get(revoked)
                             for kind, revoked in self._jobs.values()
                             if kind in {"capture", "topology"}}
            safe_children.update(child for child in self._reader_children
                                 if self._runtime_sudo and self._worker_identities.get(child))
            if reader is not None:
                safe_children.add(reader)
            if (self._guardians
                    or any(kind not in {"capture", "topology"}
                           for kind, _ in self._jobs.values())
                    or self._children - safe_children):
                return {**result, "reason": "owned_workers_unsettled"}
            if not await self._cleanup_workers() or not await self._reconciliation_census():
                return {**result, "reason": "owned_process_absence_unproven"}
            expected = json.loads(json.dumps(self._device_identity))
            try:
                proof = await self._query_shared_all_up(expected)
                valid = (type(proof) is dict and proof.get("ok") is True
                         and proof.get("all_up") is True
                         and proof.get("device_identity") == expected
                         and proof.get("proof_scope") == result["proof_scope"]
                         and proof.get("physical_release_proven") is False)
                if (not valid or self._children or self._guardians or self._jobs
                        or any(not task.done() for task in self._reapers.values())
                        or not await self._reconciliation_census()):
                    return {**result, "reason": "synthetic_all_up_unproven"}
            except Exception:
                return {**result, "reason": "synthetic_query_unavailable"}
            self._shared_reconciliation = {
                "device_identity": copy.deepcopy(self._device_identity),
                "descriptor": copy.deepcopy(self._runtime_descriptor),
            }
            # This is shared-device classification after proof, not an erasure
            # of the historical negative guardian receipt in _release_failed.
            self._device_state = "not_created"
            return {**result, "reconciled": True, "reason": "synthetic_all_up_workers_gone"}

    async def detach(self):
        if self._detach_job is None or self._detach_job.done():
            self._detach_job = asyncio.create_task(self._detach_owned())
            self._detach_job.add_done_callback(
                lambda task: task.exception() if not task.cancelled() else None
            )
        return await asyncio.shield(self._detach_job)

    async def _detach_owned(self):
        cleanup_deadline = time.monotonic() + 18
        self._closed = True
        self._paused = True
        self._revoke_reader()
        self._frame = None
        if self._session_lease_fd is not None:
            os.pwrite(self._session_lease_fd, b"0", 0)
        if self._lifecycle is not None:
            self._lifecycle.stdin.close()
        async with self._stop_lock:
            settled = await self._cleanup_workers()
            if self._lifecycle_job is not None:
                if self._lifecycle is not None:
                    self._lifecycle.stdin.close()
                _done, pending = await asyncio.wait(
                    {self._lifecycle_job}, timeout=max(0, cleanup_deadline - time.monotonic())
                )
                settled = settled and not pending
            restored = self._restoration_verified()
            if restored:
                self._device_state = "removed"
            clean = settled and (
                restored
                or (
                    not self._release_failed
                    and self._device_state == "not_created"
                    and not self.creates_devices
                )
            )
            if clean and not self.creates_devices and self._device_identity is not None:
                clean = self._shared_cleanup_identity == self._device_identity
            certificate = getattr(self, "_shared_reconciliation", None)
            reconciled = bool(
                settled and not self.creates_devices and self._device_state == "not_created"
                and certificate
                and certificate["device_identity"] == self._device_identity
                and certificate["descriptor"] == self._runtime_descriptor
                and not self._jobs and not self._children and not self._guardians
                and not any(not task.done() for task in self._reapers.values())
            )
            clean = clean or reconciled
            if settled and self._session_lease_fd is not None:
                os.close(self._session_lease_fd)
                self._session_lease_fd = None
            shared = not self.creates_devices and self._device_state == "not_created"
            # Restoration certificates describe created XI2 seats only. Missing
            # certificate fields are not negative measurements of shared input.
            # Worker settlement proves no remaining owned dispatch, NOT that
            # the server released held input after abrupt sole-guardian loss.
            # `released` additionally requires acknowledged release evidence;
            # a failed/missing guardian receipt keeps cleanup unverified. There
            # is no safe global-grab probe on another client's shared devices.
            evidence = (
                {
                    "physical_slaves_restored": None,
                    "no_inflight_input": settled,
                    "no_active_grabs": None,
                    "owned_masters_removed": None,
                    "cleanup_checks": {
                        "physical_slaves_restored": "not_applicable_no_owned_masters",
                        "no_inflight_input": "measured_owned_worker_fence",
                        "no_active_grabs": "unsupported_shared_server_probe",
                        "owned_masters_removed": "not_applicable_no_owned_masters",
                    },
                }
                if shared
                else {
                    key: self._restoration.get(key) is True
                    for key in (
                        "physical_slaves_restored",
                        "no_inflight_input",
                        "no_active_grabs",
                        "owned_masters_removed",
                    )
                }
            )
            return {
                "stopped": clean,
                "released": clean,
                "release_proof_scope": (
                    "recorded_synthetic_devices_only" if reconciled else None
                ),
                "physical_release_proven": False if shared else None,
                **evidence,
                # XI2 state cannot prove arbitrary clients consumed their
                # device events. GDK can issue stale XIBarrierReleasePointer
                # requests after removal and abort on XI_BadDevice.
                "applications_preserved": not self.creates_devices,
                "input_revoked": True,
                "capture_revoked": True,
                "owned_devices": self._device_state,
                "input_was_enabled": self._input_enabled,
                "state": "closed" if clean and not self.creates_devices else "quarantined",
                "recovery": (
                    "application_preservation_unverified"
                    if clean and self.creates_devices
                    else None
                    if clean
                    else "owned_x11_cleanup_unverified"
                ),
            }

    def _restoration_verified(self):
        return self._restoration.get("owned_devices") == "removed" and all(
            self._restoration.get(key) is True
            for key in (
                "released",
                "physical_slaves_restored",
                "no_inflight_input",
                "no_active_grabs",
                "owned_masters_removed",
            )
        )

    stop = detach
    close = detach
