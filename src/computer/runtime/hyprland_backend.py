"""Explicit-output Hyprland runtime, without portals or receiver-proof claims."""
# ruff: noqa: E501

from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import os
import re
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any, cast

from ..admission import CompositorIdentity, InputAdmission, InputAdmissionError
from ..geometry import AffineTransform, SourceGeometry
from ..models import BackendCapabilities, BackendObservation, CaptureScope, ComputerError
from ..provenance import canonical_application_provenance
from ..render import render_frame, source_allocation_bytes
from ..vision import FrameCrop
from .hyprland_capture import ExplicitOutput, NativeFrame, ScopeProof, capture_explicit_output
from .hyprland_errors import (
    HyprlandDiagnosticError,
    HyprlandFailureCause,
    HyprlandFailureStage,
)
from .hyprland_guardian import HyprlandGuardian, native_failure
from .hyprland_identity import (
    _STATIC_DIAGNOSTICS,
    ExecutableTrust,
    HyprlandIdentity,
    connect_peer,
    pin_connections,
    revalidate,
)
from .hyprland_recovery import (
    CompositorIncarnation,
    HyprlandCrossIncarnationRecovery,
    HyprlandRecoveryResult,
    ledger_evidence,
)
from .hyprland_scope import (
    _NATIVE_REFUSALS,
    HyprlandGeometryUnsettled,
    HyprlandScopeFailure,
    HyprlandScopeProvider,
    HyprlandSelectionProof,
    selection_application_matches,
    selection_output,
)
from .profile import validate_session
from .wayland_backend import WaylandRuntimeBackend, _digest, _scope_binding
from .wayland_guardian import trusted_binary

# Module-owned evidence clock; tests may control it without changing asyncio's
# shared stdlib monotonic clock.
_monotonic_ns = time.monotonic_ns

RESIDUALS = (
    "Hyprland input is best-effort: a hard guardian kill may leave owned input held.",
    "Releasing Odin's button may clobber a simultaneous physical same-button hold.",
    "Cooperative release acknowledgements are not native receiver qualification.",
    "Not arbitrary-app qualification: only scoped native Wayland top-levels; "
    "Same-process native dialogs require fresh observations; XWayland and foreign parents "
    "are not supported.",
)


# Reuse native refusal/identity vocabularies. A code-shaped message alone is not
# safe: these supplements are the static Python preparation/discovery reasons.
_INVENTORY_SAFE_REASONS = frozenset(_STATIC_DIAGNOSTICS) | frozenset(
    "hyprland_" + reason.replace("-", "_") for reason in _NATIVE_REFUSALS
) | frozenset({
    "target_inventory_unavailable", "target_selection_invalid",
    "hyprland_explicit_build_trust_required", "hyprland_identity_unavailable",
    "hyprland_identity_transport_failed", "hyprland_identity_invalid_budget",
    "hyprland_scope_unavailable", "hyprland_scope_reply_invalid",
    "hyprland_scope_unknown_locked_or_stale", "hyprland_focus_outside_source",
    "hyprland_parent_chain_unverified", "hyprland_explicit_session_required",
    "hyprland_scope_instance_status_invalid", "hyprland_scope_selection_invalid",
    "hyprland_application_group_invalid", "hyprland_owner_descriptor_invalid",
    "hyprland_provider_owner_changed", "hyprland_owner_identity_invalid",
    "hyprland_owner_protocol_unavailable", "hyprland_owner_reply_invalid",
    "hyprland_owner_retirement_reply_invalid", "hyprland_owner_reconnect_unavailable",
    "hyprland_owner_capture_late_or_retired", "hyprland_owner_adoption_reply_invalid",
    "hyprland_retirement_protocol_unavailable", "hyprland_cross_compositor_retirement_unavailable",
    "hyprland_scope_closed", "hyprland_application_identity_unavailable",
    "hyprland_application_group_changed", "hyprland_explicit_output_required",
    "hyprland_scope_plugin_incarnation_changed", "hyprland_scope_window_continuity_unavailable",
    "window-geometry-unsettled",
    "hyprland_discovery_deadline", "hyprland_discovery_runtime_untrusted",
    "hyprland_discovery_policy_invalid", "hyprland_discovery_runtime_unavailable",
    "hyprland_discovery_candidate_limit", "hyprland_discovery_hint_invalid",
    "hyprland_discovery_not_found", "hyprland_discovery_ambiguous", "hyprland_discovery_unavailable",
    "hyprland_plugin_manifest_required", "hyprland_plugin_manifest_untrusted",
    "hyprland_plugin_manifest_invalid", "hyprland_plugin_identity_required",
    "hyprland_plugin_reply_invalid", "hyprland_plugin_ipc_unavailable",
    "hyprland_plugin_command_refused", "hyprland_plugin_load_unconfirmed",
    "hyprland_plugin_instance_status_invalid", "hyprland_plugin_approved_tuple_required",
    "hyprland_plugin_artifact_untrusted", "hyprland_plugin_mapped_image_unavailable",
    "hyprland_plugin_root_required",
    "hyprland_plugin_mapped_image_unverified", "hyprland_plugin_compositor_pin_mismatch",
    "hyprland_plugin_task_authorization_required", "hyprland_plugin_runtime_unqualified",
    "hyprland_plugin_companion_identity_mismatch", "hyprland_plugin_unready",
})


def _inventory_failure(error: BaseException, phase: str) -> BaseException:
    """Log static metadata and sanitize the public inventory boundary.

    Unexpected exceptions deliberately do not propagate raw messages: resolver
    and transport errors can contain credentials or private paths. Preserve
    their phase/type/frame diagnostics, while cancellation/control exceptions
    retain their original semantics. Cleanup never replaces a primary error.
    """
    from .hyprland_discovery import HyprlandDiscoveryError

    reason = "target_inventory_unavailable"
    candidate: object
    if isinstance(error, (ComputerError, HyprlandDiscoveryError)):
        candidate = error.code
    elif isinstance(error, HyprlandScopeFailure):
        candidate = error.args[0] if len(error.args) == 1 else None
    else:
        candidate = None
    if type(candidate) is str and candidate in _INVENTORY_SAFE_REASONS:
        reason = candidate
    stage = cause = "unavailable"
    if isinstance(error, (HyprlandDiagnosticError, HyprlandScopeFailure)):
        if type(error.stage) is HyprlandFailureStage:
            stage = error.stage.value
        if type(error.cause) is HyprlandFailureCause:
            cause = error.cause.value
    name = type(error).__name__
    safe_type = name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", name) else "Exception"
    frames = []
    if not isinstance(error, (ComputerError, HyprlandScopeFailure,
                              HyprlandDiscoveryError, asyncio.CancelledError)):
        # Walk code metadata only, not source lines, exception text, or locals.
        for frame, lineno in traceback.walk_tb(error.__traceback__):
            filename = os.path.basename(frame.f_code.co_filename)
            function = frame.f_code.co_name
            frames.append((
                filename if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", filename) else "unknown",
                lineno,
                function if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", function) else "unknown",
            ))
            frames = frames[-8:]
    logging.getLogger(__name__).warning(
        "Hyprland target inventory failed: phase=%s reason=%s type=%s stage=%s cause=%s frames=%s",
        phase, "cancelled" if isinstance(error, asyncio.CancelledError) else reason,
        safe_type, stage, cause, frames,
    )
    if not isinstance(error, Exception):
        return error  # Cancellation and process-control exceptions retain their semantics.
    if isinstance(error, HyprlandDiscoveryError) and reason != "target_inventory_unavailable":
        return HyprlandDiscoveryError(reason)
    if isinstance(error, (HyprlandDiagnosticError, HyprlandScopeFailure)):
        return HyprlandDiagnosticError(
            reason,
            stage=error.stage if type(error.stage) is HyprlandFailureStage else HyprlandFailureStage.READ,
            cause=error.cause if type(error.cause) is HyprlandFailureCause else HyprlandFailureCause.UNAVAILABLE,
        )
    return ComputerError(reason)


@dataclass(frozen=True)
class HyprlandSessionConfig:
    expected_uid: int
    runtime_dir: str
    wayland_display: str
    instance_signature: str
    output_name: str
    compositor_pid: int | None
    compositor_trust: ExecutableTrust
    guardian_binary: str = "/usr/local/libexec/odin-hyprland-input"
    capture_binary: str = "/usr/local/libexec/odin-hyprland-capture"
    scope_socket: str | None = None
    discovery_mode: str = "pinned"
    plugin_manifest: Any | None = None
    plugin_path: str | None = None
    managed_activation: bool = False
    plugin_manifest_path: str | None = None

    def __post_init__(self):
        paths: tuple[str, ...] = (self.runtime_dir, self.guardian_binary, self.capture_binary)
        if self.scope_socket is not None:
            paths += (self.scope_socket,)
        if (
            type(self.expected_uid) is not int
            or not 0 <= self.expected_uid < 2**32
            or self.discovery_mode not in {"pinned", "auto"}
            or type(self.managed_activation) is not bool
            or (self.plugin_manifest_path is not None and (
                type(self.plugin_manifest_path) is not str
                or not self.plugin_manifest_path.startswith("/")
            ))
            or (self.plugin_manifest is None) != (self.plugin_path is None)
            or (
                self.plugin_manifest is not None
                and (type(self.plugin_manifest).__name__ != "_TrustedPluginManifest"
                     or type(self.plugin_path) is not str
                     or self.plugin_manifest.path != self.plugin_path)
            )
            or (
                self.discovery_mode == "pinned"
                and (type(self.compositor_pid) is not int or self.compositor_pid <= 1)
            )
            or (self.discovery_mode == "auto" and self.compositor_pid is not None)
            or type(self.compositor_trust) is not ExecutableTrust
            or any(
                type(p) is not str
                or not p.startswith("/")
                or any(ord(c) < 32 for c in p)
                or ".." in p.split("/")
                for p in paths
            )
            or type(self.output_name) is not str
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", self.output_name)
            or self.output_name in {".", ".."}
            or (
                self.discovery_mode == "pinned"
                and any(
                    type(p) is not str
                    or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", p)
                    or p in {".", ".."}
                    for p in (self.wayland_display, self.instance_signature)
                )
            )
        ):
            raise ComputerError("hyprland_explicit_session_configuration_required")
        if self.scope_socket is None:
            object.__setattr__(self, "scope_socket", self.runtime_dir + "/odin-hyprland-scope.sock")
        sockets = (
            (cast(str, self.scope_socket),)
            if self.discovery_mode == "auto"
            else (self.wayland_path, self.ipc_path, cast(str, self.scope_socket))
        )
        if any(len(os.fsencode(p)) > 107 for p in sockets):
            raise ComputerError("hyprland_explicit_socket_required")

    @property
    def wayland_path(self) -> str:
        return self.runtime_dir + "/" + self.wayland_display

    @property
    def ipc_path(self) -> str:
        return self.runtime_dir + "/hypr/" + self.instance_signature + "/.socket.sock"


def _binding(scope):
    # Tokens change each snapshot; monotonic serial catches lock/focus/output ABA.
    return (_scope_binding(scope), scope.get("native_scope_serial"), scope.get("output"),
            scope.get("application_group"))


def _render_native(frame, crop):
    """Orient raw pixels once, then map oriented output-local coordinates by scale."""
    from PIL import Image

    output = frame.output
    source_allocation_bytes(output.width, output.height, "RGB")
    if len(frame.pixels) != output.width * output.height * 4:
        raise ComputerError("hyprland_capture_raster_invalid")
    with Image.frombytes("RGB", (output.width, output.height), frame.pixels, "raw", "BGRX") as raw:
        image = raw.copy()
    try:
        transforms = []
        if output.transform & 4:
            transforms.append(Image.Transpose.FLIP_LEFT_RIGHT)
        rotation = output.transform & 3
        if rotation:
            transforms.append(
                {
                    1: Image.Transpose.ROTATE_90,
                    2: Image.Transpose.ROTATE_180,
                    3: Image.Transpose.ROTATE_270,
                }[rotation]
            )
        for transform in transforms:
            changed = image.transpose(transform)
            image.close()
            image = changed
        width, height = image.size
        rectangle = None
        if crop is not None:
            from ..gui_actions import crop_arguments

            rectangle = FrameCrop(**crop_arguments(crop, width, height))
        return render_frame(
            image.tobytes(),
            SourceGeometry("capture", 1, 1, width, height),
            mode="RGB",
            observation_id="capture",
            session_id="capture",
            generation=1,
            captured_monotonic_ns=time.monotonic_ns(),
            crop=rectangle,
        )
    finally:
        image.close()


class _GroundedCommandEncoder(WaylandRuntimeBackend):
    """Reuse only the synchronous encoder with its sole dependency supplied.

    This object is never started and owns no portal or runtime lifecycle.
    """

    def __init__(self, guardian: HyprlandGuardian | None):
        self._guardian = guardian


class HyprlandRuntimeBackend:
    startup_timeout_seconds = 30
    # Model deliberation is not a native-input lease. Every dispatch still
    # recaptures pixels and revalidates exact scope under the 250 ms lease.
    observation_valid_seconds = 300
    recovery_supported = False
    input_supported = False
    input_blocker: str | None = "hyprland_session_not_ready"
    input_limits = {
        **WaylandRuntimeBackend.input_limits,
        "text": "owned_virtual_us_keymap_representable_characters_only",
        "key_chords": "owned_virtual_us_keymap",
        "accessibility": "unavailable_pixel_targeting_only",
        "scope": "authenticated_hyprland_explicit_output_app",
        "release": "hyprland_best_effort_ack_or_drained_guardian_ledger",
        "receiver_release_verified": False,
        "residuals": list(RESIDUALS),
        "application_scope": "original_native_process_same_output_fresh_observed_own_dialogs",
        "recovery": "exact_owner_reconcile_then_exact_native_target_fresh_observation_no_replay",
    }

    # Transport-neutral helpers: no portal access or compositor qualification.
    def _command(self, action, frame, scope):
        return _GroundedCommandEncoder(self._guardian)._command(action, frame, scope)

    def __init__(
        self,
        *,
        config: HyprlandSessionConfig,
        enabled=False,
        environment="existing_session",
        app_profile=None,
    ):
        if (
            type(config) is not HyprlandSessionConfig
            or type(enabled) is not bool
            or environment != "existing_session"
        ):
            raise ComputerError("hyprland_explicit_session_configuration_required")
        self.config, self.enabled = config, enabled
        self._selection_proofs: dict[str, HyprlandSelectionProof] = {}
        # Backend family is immutable provenance, not input eligibility. Publish
        # it before startup so partial-start cleanup and emergency RELEASE-ALL
        # retain the right route even when native admission never completes.
        self.capabilities = BackendCapabilities("wayland", environment, backend="hyprland")
        self.input_admission = InputAdmission(
            "pending",
            cast(str, self.input_blocker),
            "Native session safety evidence is unmeasured.",
            "Explicitly configure the pinned Hyprland build and provisioned native companion.",
        )
        self._generation, self._revision = 1, 0
        self._started = self._closed = self._paused = False
        self._frame: BackendObservation | None = None
        self._scope: dict[str, Any] | None = None
        self._fingerprint: str | None = None
        self._crop: dict[str, int] | None = None
        self._captured_at = 0.0
        self._guardian: HyprlandGuardian | None = None
        self._scope_provider: HyprlandScopeProvider | None = None
        self._identity: HyprlandIdentity | None = None
        self._output: ExplicitOutput | None = None
        # Preserve original authority over pause/resume and frame invalidation.
        self._application_pin: dict[str, Any] | None = None
        self._application_group_proof = None
        self._output_pin: ExplicitOutput | None = None
        self._descriptor: dict[str, Any] | None = None
        self.runtime_identity_callback: Callable[[dict[str, Any]], None] | None = None
        # Legacy explicit-output startup does not select a native candidate.
        # Its configured output name remains the valid source identity.
        self._selected = config.output_name
        self._selected_binding: dict[str, Any] | None = None
        self._lock, self._stop_lock = asyncio.Lock(), asyncio.Lock()
        self._scope_jobs: set[asyncio.Task[dict[str, Any]]] = set()
        self._jobs: set[asyncio.Task[None]] = set()
        self._capture_jobs: set[asyncio.Task[NativeFrame]] = set()
        self._release_failed = False
        self._cleanup_task: asyncio.Task[bool] | None = None
        self._clean_pause_epoch: int | None = None
        self._observe_rearm: tuple[int, int] | None = None
        self._observe_rearming = False
        self._cleanup_evidence: dict[str, bool | list[str]] = {}
        self.lifecycle_reason: str | None = None
        self._owner_handle: Any | None = None
        # Original containment and live-opened pidfds survive provider cleanup.
        # Never reconstruct this authority from stored process descriptors.
        self._resource_witness: Any | None = None
        self._containment_build_id: str | None = None
        self._containment_plugin_sha256: str | None = None
        self._containment_compositor_sha256: str | None = None
        self._incarnation: CompositorIncarnation | None = None
        self._recovery_epoch = 0
        self._prepared_recovery: tuple[int, int] | None = None
        self._recovery_command_id: str | None = None
        self._recovery_result: HyprlandRecoveryResult | None = None
        self._recovery_running = False
        self._discovery_config = config
        self.recovery_identity_callback: Callable[[dict[str, Any]], None] | None = None
        self._cross_incarnation = HyprlandCrossIncarnationRecovery()

    def startup_descriptor(self, session_id):
        from .recovery import boot_id

        validate_session(session_id)
        if self._descriptor is None:
            self._descriptor = {
                "version": 1,
                "kind": "processes",
                "session_id": session_id,
                "boot_id": boot_id(),
                "no_persistent_devices": True,
                "input_was_enabled": True,
                "launch_pending": True,
                "processes": [],
            }
        if self._descriptor["session_id"] != session_id:
            raise ComputerError("wayland_session_identity_changed")
        descriptor = copy.deepcopy(self._descriptor)
        # The companion may retain pending input after guardian death.
        self._descriptor["no_persistent_devices"] = False
        descriptor["no_persistent_devices"] = False
        return descriptor

    def _record_spawn(self, identity):
        if self._descriptor is None:
            raise ComputerError("wayland_runtime_identity_missing")
        descriptor = copy.deepcopy(self._descriptor)
        if identity is not None:
            if len(descriptor["processes"]) >= 2048:
                raise ComputerError("wayland_runtime_process_limit")
            descriptor["processes"].append({k: identity[k] for k in ("pid", "start_ticks")})
        descriptor["launch_pending"] = identity is None
        if self.runtime_identity_callback:
            self.runtime_identity_callback(copy.deepcopy(descriptor))
        self._descriptor = descriptor

    async def _action_scope(self, metadata, *, deadline_ns=None):
        """Transport-neutral bounded acquisition, owned by this backend."""
        if self._scope_provider is None:
            raise ComputerError("wayland_session_revoked")
        started = _monotonic_ns()
        expires = started + 250_000_000
        deadline = min(expires, deadline_ns) if deadline_ns is not None else expires
        if deadline <= started:
            raise ComputerError("wayland_scope_evidence_expired")
        pending = asyncio.create_task(self._scope_provider.snapshot(metadata))
        self._scope_jobs.add(pending)

        def finished(task):
            self._scope_jobs.discard(task)
            if not task.cancelled():
                task.exception()

        pending.add_done_callback(finished)
        try:
            done, _ = await asyncio.wait({pending}, timeout=(deadline - started) / 1e9)
            now = _monotonic_ns()
            if not done or now >= deadline:
                raise ComputerError("wayland_scope_evidence_expired")
            scope = pending.result()
            observed = scope.get("observed_monotonic_ns")
            if type(observed) is not int or not started <= observed <= now:
                raise ComputerError("wayland_scope_evidence_stale")
            return scope, expires
        finally:
            if not pending.done():
                pending.cancel()

    def _new_provider(self):
        from .hyprland_scope import HyprlandScopeProvider

        return HyprlandScopeProvider(
            socket_path=self.config.scope_socket,
            expected_uid=self.config.expected_uid,
            expected_compositor_pid=self.config.compositor_pid,
        )

    async def inventory_targets(self):
        """Prepare the pinned companion, then enumerate pre-grant native targets.

        Inventory is an owner-authorized task, not a passive status request.  A
        managed companion consequently has to be ready before its scope endpoint
        can be used to enumerate a first selectable target.  This path still
        does not create a guardian, focus a candidate, or grant input authority.
        """
        # Even admission or discovery failure must revoke old selection evidence.
        self._selection_proofs.clear()
        if (
            not self.enabled
            or self._started
            or self._closed
            or self.config.discovery_mode != "auto"
        ):
            raise ComputerError("target_inventory_unavailable")
        from .hyprland_discovery import HyprlandDiscoveryPolicy, HyprlandDiscoveryResolver

        connection = provider = None
        failed = False
        primary_cancelled = False
        phase = "resolve"
        try:
            # Known discovery refusals retain their distinct public exception
            # semantics, but now share sanitized phase diagnostics.
            resolved = await HyprlandDiscoveryResolver(
                HyprlandDiscoveryPolicy(
                    self.config.expected_uid, self.config.runtime_dir, self.config.compositor_trust
                )
            ).resolve()
            phase = "pin_connections"
            ipc_path = (
                resolved.runtime_dir
                + "/hypr/"
                + resolved.instance_signature
                + "/.socket.sock"
            )
            identity, connection = await pin_connections(
                wayland_path=resolved.runtime_dir + "/" + resolved.wayland_display,
                ipc_path=ipc_path,
                expected_pid=resolved.pid,
                expected_uid=self.config.expected_uid,
                trust=self.config.compositor_trust,
            )
            phase = "prepare_plugin"
            await self._prepare_plugin(identity, ipc_path=ipc_path)
            phase = "open_provider"
            provider = await HyprlandScopeProvider.from_identity(
                identity=identity, runtime_dir=resolved.runtime_dir
            )
            phase = "inventory_targets"
            result = await provider.inventory_targets()
            phase = "export_selection_proofs"
            proofs = {
                candidate["id"]: provider.export_selection_proof(candidate["id"])
                for candidate in result["candidates"]
            }
        except BaseException as error:
            failed = True
            primary_cancelled = isinstance(error, asyncio.CancelledError)
            raise _inventory_failure(error, phase) from None
        finally:
            cleanup_error = None
            if provider is not None:
                try:
                    await provider.close()
                except BaseException as error:
                    cleanup_error = _inventory_failure(error, "close_provider")
            if connection is not None:
                try:
                    connection.close()
                except BaseException as error:
                    connection_error = _inventory_failure(error, "close_connection")
                    if cleanup_error is None or (
                        isinstance(connection_error, asyncio.CancelledError)
                        and not isinstance(cleanup_error, asyncio.CancelledError)
                    ):
                        cleanup_error = connection_error
            if failed or cleanup_error is not None:
                self._selection_proofs.clear()
            # Ordinary cleanup errors never mask the primary failure/cancellation.
            # A newly delivered cancellation still aborts the operation. Even a
            # cleanup-only failure invalidates this inventory transaction.
            if cleanup_error is not None and (
                not failed or (isinstance(cleanup_error, asyncio.CancelledError) and not primary_cancelled)
            ):
                raise cleanup_error from None
        self._selection_proofs = proofs
        return result

    async def _prepare_plugin(self, identity: HyprlandIdentity, *, ipc_path: str) -> None:
        """Make the approved plugin ready for one already pinned compositor.

        This deliberately accepts the identity returned by ``pin_connections``
        rather than discovering or reconnecting an ambient compositor.  Callers
        must do this before constructing a scope provider or any input path.
        """
        if not self.config.managed_activation:
            return
        from .hyprland_plugin import (
            HyprlandPluginError,
            HyprlandPluginIPC,
            ManagedHyprlandPlugin,
            ProcMappedPluginVerifier,
            read_trusted_plugin_manifest,
        )

        try:
            approval = read_trusted_plugin_manifest(
                self.config.plugin_manifest_path or ""
            ).approval
            plugin_state = await ManagedHyprlandPlugin(
                approval=approval,
                identity=identity,
                ipc=HyprlandPluginIPC(identity=identity, ipc_path=ipc_path),
                mapped_verifier=ProcMappedPluginVerifier(),
            ).activate(authorized_task=True)
            if plugin_state.ready is not True:
                raise HyprlandPluginError(plugin_state.code or "hyprland_plugin_unready")
            from .hyprland_absence import exact_retirement_build

            if exact_retirement_build(
                plugin_sha256=approval.sha256,
                companion_build_id=approval.companion_build_id,
                compositor_sha256=identity.trust.sha256,
            ) and identity.process.sha256 == identity.trust.sha256:
                self._containment_build_id = approval.companion_build_id
                self._containment_plugin_sha256 = approval.sha256
                self._containment_compositor_sha256 = identity.trust.sha256
            else:
                self._containment_build_id = None
                self._containment_plugin_sha256 = None
                self._containment_compositor_sha256 = None
        except HyprlandPluginError as error:
            raise ComputerError(str(error)) from None

    def export_selection_proof(self, candidate_id):
        proof = self._selection_proofs.get(candidate_id)
        if proof is None or self._closed:
            raise ComputerError("target_selection_invalid")
        return copy.deepcopy(proof)

    def _metadata(self):
        data: dict[str, str | list[int]] = {"mapping_id": self.config.output_name}
        if self._output:
            data["size"] = [self._output.logical_width, self._output.logical_height]
        return data

    async def start(self, session_id, *, selection=None, selection_proof=None):
        if not self.enabled or self._started or self._closed:
            raise ComputerError("hyprland_backend_not_startable")
        self.startup_descriptor(session_id)
        self._started = True
        try:
            if self.config.discovery_mode == "auto" and selection is None:
                raise ComputerError("target_selection_required")
            if selection is not None and (
                type(selection) is not dict
                or set(selection) != {"target_id", "output_id", "candidate_epoch"}
            ):
                raise ComputerError("target_selection_invalid")
            if (selection is None) != (selection_proof is None):
                raise ComputerError("target_selection_invalid")
            if selection is not None and (
                type(selection_proof) is not HyprlandSelectionProof
                or selection["target_id"] != selection_proof.candidate_id
                or selection["output_id"] != selection_proof.output_id
                or type(selection["candidate_epoch"]) is not int
                or selection["candidate_epoch"] != selection_proof.topology_epoch
            ):
                raise ComputerError("target_selection_invalid")
            await self._open(selection=selection, selection_proof=selection_proof)
            return {
                "ok": True,
                "session_id": session_id,
                "capture_only": False,
                "input_supported": True,
                "input_blocker": None,
                "input_admission": self.input_admission.public(),
                "capabilities": self.capabilities.public(),
                "sources": self.sources(),
            }
        except BaseException as exc:
            if not isinstance(exc, (ComputerError, HyprlandScopeFailure, asyncio.CancelledError)):
                logging.getLogger(__name__).error(
                    "Unexpected Hyprland native start failure: type=%s frames=%s",
                    type(exc).__name__,
                    [(os.path.basename(frame.filename), frame.lineno, frame.name)
                     for frame in traceback.extract_tb(exc.__traceback__)],
                )
            await self.stop()
            if isinstance(exc, asyncio.CancelledError):
                raise
            code = (exc.code if isinstance(exc, ComputerError) else
                    str(exc) if isinstance(exc, HyprlandScopeFailure) else
                    "hyprland_native_start_failed")
            raise InputAdmissionError(
                InputAdmission(
                    "refused",
                    code,
                    "The explicitly configured native Hyprland path was not ready.",
                    "Check the pinned compositor, explicit output and native companion setup.",
                )
            ) from None

    async def _open(self, *, selection=None, selection_proof=None):
        from .hyprland_guardian import HyprlandGuardian

        trusted_binary(self.config.capture_binary)
        if self.config.discovery_mode == "auto":
            from .hyprland_discovery import HyprlandDiscoveryPolicy, HyprlandDiscoveryResolver

            resolved = await HyprlandDiscoveryResolver(
                HyprlandDiscoveryPolicy(
                    self.config.expected_uid, self.config.runtime_dir, self.config.compositor_trust
                )
            ).resolve()
            self.config = HyprlandSessionConfig(
                expected_uid=self.config.expected_uid,
                runtime_dir=resolved.runtime_dir,
                wayland_display=resolved.wayland_display,
                instance_signature=resolved.instance_signature,
                output_name=self.config.output_name,
                compositor_pid=resolved.pid,
                compositor_trust=self.config.compositor_trust,
                guardian_binary=self.config.guardian_binary,
                capture_binary=self.config.capture_binary,
                scope_socket=self.config.scope_socket,
                discovery_mode="pinned",
                plugin_manifest=self.config.plugin_manifest,
                plugin_path=self.config.plugin_path,
                managed_activation=self.config.managed_activation,
                plugin_manifest_path=self.config.plugin_manifest_path,
            )
        if self.config.compositor_pid is None:
            raise ComputerError("hyprland_explicit_session_configuration_required")
        connection = None
        try:
            self._identity, connection = await pin_connections(
                wayland_path=self.config.wayland_path,
                ipc_path=self.config.ipc_path,
                expected_pid=self.config.compositor_pid,
                expected_uid=self.config.expected_uid,
                trust=self.config.compositor_trust,
            )
            connection.close()
            # Exit retires the old endpoint, never proves receiver release.
            incarnation = CompositorIncarnation(self._identity.process.pid)
            try:
                await revalidate(self._identity, time.monotonic() + 3)
            except BaseException:
                incarnation.close()
                raise
            if self._incarnation is not None:
                self._incarnation.close()
            self._incarnation = incarnation
            if selection is not None and (
                type(selection_proof) is not HyprlandSelectionProof
                or self._identity != selection_proof.compositor
            ):
                raise ComputerError("target_selection_changed")
            await self._prepare_plugin(self._identity, ipc_path=self.config.ipc_path)
            selected = None
            if selection is not None:
                self._scope_provider = await HyprlandScopeProvider.from_identity(
                    identity=self._identity, runtime_dir=self.config.runtime_dir
                )
                self._scope_provider.import_selection_proof(selection_proof)
                self._frame, self._captured_at = None, 0.0
                selected = await self._scope_provider.focus_candidate(
                    candidate_id=selection["target_id"],
                    output_id=selection["output_id"],
                    topology_epoch=selection["candidate_epoch"],
                )
                self.config = HyprlandSessionConfig(
                    expected_uid=self.config.expected_uid,
                    runtime_dir=self.config.runtime_dir,
                    wayland_display=self.config.wayland_display,
                    instance_signature=self.config.instance_signature,
                    output_name=selected["output_name"],
                    compositor_pid=self.config.compositor_pid,
                    compositor_trust=self.config.compositor_trust,
                    guardian_binary=self.config.guardian_binary,
                    capture_binary=self.config.capture_binary,
                    scope_socket=self._scope_provider.socket_path,
                    discovery_mode="pinned",
                    plugin_manifest=self.config.plugin_manifest,
                    plugin_path=self.config.plugin_path,
                    managed_activation=self.config.managed_activation,
                    plugin_manifest_path=self.config.plugin_manifest_path,
                )
                # The display name is configuration identity; source grounding
                # must retain the opaque output id returned by this selection.
                self._selected = selected["output_id"]
                self._selected_binding = selected
            else:
                self._scope_provider = self._new_provider()
                await self._scope_provider.attest_identity(self._identity)
            scope = await self._scope_provider.refresh_application_group(self._metadata())
            self._application_group_proof = self._scope_provider.export_application_group()
            self._output = self._checked_output(scope)
            self._check_scope(scope)
            if selected is not None:
                self._check_selected_lifetime(scope, selected)
                application = scope.get("application")
                if (
                    not selection_application_matches(selected["identity"], application)
                    or self._output != selection_output(selected["output_name"], selected["output"])
                ):
                    raise ComputerError("target_selection_changed")
            self._guardian = HyprlandGuardian(
                self.config.guardian_binary, self.config.expected_uid, self._record_spawn
            )
            self._record_spawn(None)
            await self._guardian.start(
                self.config.wayland_path,
                self.config.output_name,
                self.config.scope_socket,
                self.config.compositor_pid,
                self._output.logical_width,
                self._output.logical_height,
            )
            self._authorize_resource_provider(self._scope_provider)
            self._owner_handle = await self._scope_provider.capture_owner(
                self._guardian.owner_identity
            )
            await self._capture_resource_witness(self._scope_provider)
            self._persist_owner()
            scope, _ = await self._action_scope(self._metadata())
            self._check_scope(scope)
            if selected is not None:
                self._check_selected_lifetime(scope, selected)
            await self._guardian.bind_scope(scope)
            self._check_ready(await self._guardian.select(self.config.output_name))
            await revalidate(self._identity, time.monotonic() + 3)
            assert self._descriptor is not None  # Established by startup_descriptor.
            descriptor = copy.deepcopy(self._descriptor)
            descriptor["launch_pending"] = False
            if self.runtime_identity_callback:
                self.runtime_identity_callback(copy.deepcopy(descriptor))
            self._descriptor = descriptor
            self.capabilities = BackendCapabilities(
                "wayland",
                "existing_session",
                "shared",
                "shared",
                "hyprland_best_effort",
                "verified",
                backend="hyprland",
            )
            self.input_supported, self.input_blocker = True, None
            self.recovery_supported = self._selected_binding is not None
            self.input_admission = InputAdmission(
                "eligible",
                "hyprland_best_effort_ready",
                " ".join(RESIDUALS),
                "Use supervised bounded actions. Successful release submission plus an empty "
                "guardian ledger and closed resources confirms local release even without a "
                "compositor ACK. It is OK to proceed from fresh observations; if the guardian "
                "closed, start a fresh session and inspect the current result without replay. "
                "Only held input, failed submission, or missing release evidence requires "
                "operator cleanup. Resource retirement alone is not release proof.",
                compositor=CompositorIdentity(
                    "Hyprland",
                    self.config.compositor_trust.version,
                    "native",
                    self.config.compositor_trust.sha256,
                ),
                probe_scope="active_session",
                checks=(
                    "compositor_executable_and_so_peercred_pinned",
                    "explicit_output_native_scope",
                    "native_guardian_connected",
                    "receiver_release_unmeasured",
                ),
            )
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _check_selected_lifetime(scope, selected):
        if (any(type(selected.get(key)) is not str or not selected[key]
                for key in ("window_id", "plugin_epoch"))
                or scope.get("surface_token") != selected["window_id"]
                or scope.get("plugin_epoch") != selected["plugin_epoch"]):
            raise ComputerError("target_selection_changed")

    def _checked_output(self, scope):
        try:
            output = ExplicitOutput(**scope["output"])
        except (KeyError, TypeError):
            raise ComputerError("hyprland_native_output_unavailable") from None
        if output.name != self.config.output_name:
            raise ComputerError("hyprland_explicit_output_changed")
        return output

    def _check_scope(self, scope):
        if self._checked_output(scope) != self._output:
            raise ComputerError("hyprland_explicit_output_changed")
        measured = scope.get("observed_monotonic_ns")
        if (
            scope.get("locked") is not False
            or type(measured) is not int
            or scope.get("authenticated") is not True
            or scope.get("native_wayland") is not True
            or scope.get("safe_focus") is not True
            or not 0 <= _monotonic_ns() - measured < 250_000_000
            or type(scope.get("native_scope_serial")) is not int
            or scope["native_scope_serial"] < 1
            or not scope.get("native_scope_token")
        ):
            raise ComputerError("hyprland_scope_unknown_locked_or_stale")
        application = scope.get("application")
        if (
            type(application) is not dict
            or any(type(application.get(k)) is not int for k in ("pid", "uid", "start_ticks"))
            or application["pid"] <= 1
            or application["start_ticks"] <= 0
            or application["uid"] != self.config.expected_uid
            or type(application.get("exe")) is not str
            or not application["exe"].startswith("/")
            or type(application.get("exe_identity")) is not list
            or len(application["exe_identity"]) != 2
            or any(type(n) is not int or n < 0 for n in application["exe_identity"])
        ):
            raise ComputerError("hyprland_application_identity_unavailable")
        if self._application_pin is None:
            self._application_pin = copy.deepcopy(application)
            self._output_pin = self._output
        elif application != self._application_pin:
            raise ComputerError("hyprland_original_application_changed")
        if self._output != self._output_pin:
            raise ComputerError("hyprland_explicit_output_changed")
        # Do not suppress native modal candidates using a remembered surface
        # address. Compositor allocations can reuse a destroyed dialog's address;
        # an initially floating canvas also remains a conservative candidate.

    def _check_ready(self, ready):
        assert self._guardian is not None and self._output is not None
        if (
            not self._guardian.alive
            or ready.get("width") != self._output.logical_width
            or ready.get("height") != self._output.logical_height
        ):
            raise ComputerError("hyprland_input_extent_mismatch")

    def _active(self):
        if (
            not self._started
            or self._closed
            or self._paused
            or self._identity is None
            or self._scope_provider is None
            or self._guardian is None
            or not self._guardian.alive
        ):
            raise ComputerError("hyprland_session_revoked")

    def sources(self):
        width, height = self._output.oriented_size if self._output else (0, 0)
        return [
            {
                "source_id": self._selected,
                "label": self._output.name if self._output else self.config.output_name,
                "width": width,
                "height": height,
            }
        ]

    @property
    def hyprland_handoff_binding(self):
        """Path-free native selection evidence, never input authority."""
        if self._application_pin is None or self._output is None:
            return None
        return {
            "output_name": self._output.name,
            "source_id": self._selected,
            "plugin_epoch": (self._selected_binding or {}).get("plugin_epoch", ""),
            "window_id": (self._selected_binding or {}).get("window_id", ""),
            "compositor_digest": self._identity.digest if self._identity else "",
            "application_identity": {
                key: copy.deepcopy(self._application_pin[key])
                for key in ("pid", "uid", "start_ticks", "exe", "exe_identity")
            },
        }

    @property
    def input_readiness(self):
        if self._closed or self._paused or not self.input_supported:
            return "inactive"
        if self._frame is None or not 0 <= time.monotonic() - self._captured_at <= self.observation_valid_seconds:
            return "observation_required"
        return "ready"

    async def select_source(self, source_id):
        async with self._lock:
            self._active()
            if source_id != self._selected:
                raise ComputerError("hyprland_capture_source_not_granted")
            self._frame = None
            return {"selected_source": source_id, "capture_only": False}

    async def recover_focus(self, expected_application, *, context) -> bool:
        """Refocus only the selected native identity and invalidate old pixels."""
        del context
        # Invalidate before even yielding for the lock. Cancellation/failure or
        # an unavailable recovery must never leave old pixels input-eligible.
        self._frame, self._captured_at = None, 0.0
        self._fingerprint = None
        async with self._lock:
            self._active()
            if self._application_group_proof is not None:
                # Never focus a remembered temporary dialog (or silently switch
                # the user back to the original main window). Native refresh
                # can validate the currently focused surviving group member.
                try:
                    await self._refresh_application_group()
                    scope, _ = await self._action_scope(self._metadata())
                    self._check_scope(scope)
                    if canonical_application_provenance(scope) != expected_application:
                        return False
                    self._scope = scope
                    return True
                except (ComputerError, HyprlandScopeFailure):
                    return False
            if (
                self._selected_binding is None
                or self._scope_provider is None
                or self._output is None
            ):
                return False
            # Recovery only revalidates the immutable selection made at grant
            # time. Current focus, a title, or a replacement output cannot
            # broaden that grant.
            selected = copy.deepcopy(self._selected_binding)
            if (
                type(selected.get("output_name")) is not str
                or type(selected.get("output")) is not dict
                or type(selected.get("identity")) is not dict
                or selected["output_name"] != self.config.output_name
            ):
                return False
            try:
                if selection_output(selected["output_name"], selected["output"]) != self._output:
                    return False
                if not selection_application_matches(selected["identity"], self._application_pin):
                    return False
                assert self._identity is not None
                await revalidate(self._identity, time.monotonic() + 3)
                focused = await self._scope_provider.focus_bound_candidate(selected)
                if (
                    focused["output_name"] != self.config.output_name
                    or focused["instance_id"] != selected["instance_id"]
                    or focused["output"] != selected["output"]
                    or focused["identity"] != selected["identity"]
                ):
                    return False
                scope, _ = await self._action_scope(self._metadata())
                self._check_scope(scope)
                if (
                    scope.get("application") != self._application_pin
                    or canonical_application_provenance(scope) != expected_application
                ):
                    return False
                assert self._guardian is not None
                await self._guardian.bind_scope(scope)
                self._scope, self._frame, self._captured_at = scope, None, 0.0
                await revalidate(self._identity, time.monotonic() + 3)
                return True
            except (ComputerError, HyprlandScopeFailure):
                self._frame = None
                return False

    @property
    def application_provenance(self):
        return canonical_application_provenance(self._scope)

    @property
    def application_window_group(self):
        """Stable sanitized group identity, independent of selected member/epoch."""
        proof = self._application_group_proof
        return _digest([proof[0]["token"], proof[1]]) if proof is not None else None

    async def _refresh_application_group(self):
        if self._application_group_proof is None:
            return  # Legacy injected test backends have no group authority.
        if (self._release_failed or self._jobs or self._guardian is None
                or not self._guardian.application_group_refresh_ready):
            raise ComputerError("hyprland_owned_cleanup_unverified")
        assert self._scope_provider is not None
        scope = await self._scope_provider.refresh_application_group(self._metadata())
        self._check_scope(scope)
        self._application_group_proof = self._scope_provider.export_application_group()

    async def _capture(self, crop=None):
        self._active()
        assert self._identity is not None and self._output is not None
        generation = self._generation
        last_scope = None

        async def proof():
            nonlocal last_scope
            self._active()
            assert self._identity is not None and self._output is not None
            if generation != self._generation:
                raise ComputerError("hyprland_generation_revoked")
            scope, _ = await self._action_scope(self._metadata())
            self._check_scope(scope)
            last_scope = scope
            return ScopeProof(
                self._identity.digest,
                self._output,
                scope["native_scope_serial"],
                generation,
                scope["observed_monotonic_ns"],
                scope["locked"],
                _digest(_binding(scope)),
            )

        trusted_binary(self.config.capture_binary)
        assert self.config.compositor_pid is not None
        connection = await connect_peer(
            self.config.wayland_path,
            self.config.compositor_pid,
            self.config.expected_uid,
            time.monotonic() + 3,
        )
        captured_at = time.monotonic()
        capturing = asyncio.create_task(
            capture_explicit_output(
                helper=self.config.capture_binary,
                wayland=connection,
                identity=self._identity,
                output=self._output,
                scope=proof,
                on_spawn=self._record_spawn,
            )
        )
        self._capture_jobs.add(capturing)
        try:
            native = await capturing
        finally:
            self._capture_jobs.discard(capturing)
        captured_binding = _binding(last_scope)
        rendered = await asyncio.to_thread(_render_native, native, crop)
        self._active()
        if generation != self._generation:
            raise ComputerError("hyprland_capture_generation_changed")
        await proof()
        if captured_binding != _binding(last_scope):
            raise ComputerError("hyprland_capture_scope_changed")
        return rendered, last_scope, captured_at

    async def _capture_observation(self, crop=None):
        """Capture-only settling; never renew input authority or retry injection."""
        self._active()
        generation = self._generation
        application = copy.deepcopy(self._application_pin)
        output = self._output_pin
        compositor = copy.deepcopy((self._scope or {}).get("compositor"))
        # One second controls whether to begin another settling attempt, not
        # whether a valid raster may finish. Normal capture includes a 3-second
        # native transfer plus rendering; keep its separate bounded allowance.
        retry_deadline = time.monotonic() + 1.0
        deadline = retry_deadline + 4.0
        # A failed capture must not leave an older frame usable for input.
        self._frame = None
        try:
            async with asyncio.timeout_at(deadline):
                for attempt in range(51):
                    self._active()
                    if generation != self._generation:
                        raise ComputerError("hyprland_generation_revoked")
                    try:
                        # Opening a dialog may animate during membership capture
                        # too. Settle the full read-only handshake, not just the
                        # raster following it. No action/lease is retried here.
                        await self._refresh_application_group()
                        return await self._capture(crop)
                    except HyprlandGeometryUnsettled as exc:
                        if application is None or output is None or compositor is None:
                            raise
                        if exc.application != application:
                            raise ComputerError("hyprland_original_application_changed") from None
                        if exc.compositor != compositor:
                            raise ComputerError("hyprland_provider_owner_changed") from None
                        if self._checked_output({"output": exc.output}) != output:
                            raise ComputerError("hyprland_explicit_output_changed") from None
                    except ComputerError as exc:
                        # This reason is emitted only after fresh before/after proofs.
                        if (
                            str(exc) != "hyprland_capture_scope_changed"
                            or application is None
                            or output is None
                        ):
                            raise
                    if attempt == 50 or time.monotonic() >= retry_deadline:
                        break
                    await asyncio.sleep(0.02)
        except TimeoutError:
            raise ComputerError("hyprland_capture_settle_budget_exhausted") from None
        raise ComputerError("hyprland_capture_settle_budget_exhausted")

    async def observe(self, crop=None):
        async with self._lock:
            if self._observe_rearm is not None:
                generation, epoch = self._observe_rearm
                self._observe_rearm = None
                if (self._closed or self._release_failed or generation != self._generation
                        or epoch != self._recovery_epoch):
                    raise ComputerError("hyprland_session_revoked")
                # A partial action is never replayed. Retire its confirmed-clean
                # owner, then use the existing same-incarnation/group handshake
                # to prepare capture under this still-authorized session. No
                # focus command, new target grant, or input is issued here.
                self._observe_rearming = True
                try:
                    cleanup = await self.pause()
                    if cleanup.get("released") is not True:
                        raise ComputerError("hyprland_owned_cleanup_unverified")
                    async with self._stop_lock:
                        if (self._closed or self._generation != generation
                                or self._recovery_epoch != epoch + 1):
                            raise ComputerError("hyprland_session_revoked")
                        await self._resume_clean_native(generation)
                finally:
                    self._observe_rearming = False
            try:
                rendered, scope, captured_at = await self._capture_observation(crop)
            except HyprlandScopeFailure as exc:
                # Transient observed focus/geometry is not loss of compositor
                # ownership. Surface the reason, never launch native recovery.
                if str(exc) in {
                    "hyprland_unknown_or_nonnative_focus",
                    "hyprland_fractional_or_unknown_geometry",
                    "hyprland_focus_not_contained_or_ambiguous",
                    "hyprland_snapshot_capacity",
                    "hyprland_lock_or_unknown_state",
                }:
                    raise ComputerError(str(exc)) from None
                raise
            except ComputerError as exc:
                # Observation acquisition reports recoverable focus loss; the
                # controller admits refocus only before input. Never remap lock/unknown evidence or
                # watchdog/mid-action failures into recoverable focus loss.
                if self._selected_binding is not None and exc.code == "hyprland_original_application_changed":
                    raise ComputerError("input_focus_unavailable") from None
                raise
            self._check_scope(scope)
            fingerprint = _digest([self._selected, self._generation, _binding(scope)])
            if fingerprint != self._fingerprint:
                self._revision += 1
                self._fingerprint = fingerprint
            assert self._output is not None
            width, height = self._output.oriented_size
            source = SourceGeometry(
                self._selected,
                self._revision,
                self._generation,
                width,
                height,
                input_region_id=self._selected,
                input_width=Fraction(self._output.logical_width),
                input_height=Fraction(self._output.logical_height),
                pixel_to_input=AffineTransform(
                    a=Fraction(self._output.logical_width, width),
                    e=Fraction(self._output.logical_height, height),
                ),
            )
            fm = rendered.metadata
            frame = BackendObservation(
                source,
                CaptureScope(
                    self._generation, frozenset({self._selected}), frozenset({self._selected})
                ),
                fm.width,
                fm.height,
                fm.delivered_to_source,
                rendered.png,
                focused=True,
                crop=(fm.crop.x, fm.crop.y, fm.crop.width, fm.crop.height) if fm.crop else None,
                resize_scale=fm.resize_scale,
                resize_rounding=fm.resize_rounding,
                raster_version=fm.raster_version,
                modal=scope.get("modal_title_digest") if scope.get("modal") else None,
                modal_kind=scope.get("modal_kind") if scope.get("modal") else None,
            )
            self._frame, self._scope, self._captured_at = frame, scope, captured_at
            self._crop = dict(crop) if crop else None
            return frame

    capture = observe

    async def _watch_action(self, original, generation, lease) -> None:
        assert self._guardian is not None
        try:
            while True:
                await asyncio.sleep(min(0.05, max(0, (lease[0] - _monotonic_ns()) / 1e9)))
                self._active()
                fresh, deadline = await self._action_scope(self._metadata(), deadline_ns=lease[0])
                if (self._application_group_proof is not None
                        and generation == self._generation and not self._paused and not self._closed
                        and self._guardian.application_group_refresh_ready):
                    return  # Terminal release completed while snapshot was in flight.
                self._check_scope(fresh)
                if generation != self._generation or _binding(fresh) != _binding(original):
                    raise ComputerError("hyprland_focus_changed")
                await self._guardian.bind_scope(fresh)
                await self._guardian.refresh_scope(deadline)
                lease[0] = deadline
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if (self._application_group_proof is not None
                    and generation == self._generation and not self._paused and not self._closed
                    and self._guardian.application_group_refresh_ready):
                return  # Post-release focus changes require fresh pixels, not held-input cleanup.
            from ..error_guidance import exception_reason

            logging.getLogger(__name__).warning(
                "Hyprland action watchdog stopped: %s", exception_reason(exc))
            self._paused = True
            self._frame = None
            self.input_supported = False
            result = await self._guardian.close()
            self._release_failed |= not self._release_ack(result)

    async def act(self, action):
        # The marker is invocation-local: only failures before dispatch can prove
        # this request sent no input. Never wash away a prior uncertain release.
        dispatch = [False]
        previously_uncertain = self._release_failed
        try:
            return await self._act(action, dispatch)
        except Exception as exc:
            if dispatch[0] or previously_uncertain or self._release_failed:
                raise
            self._frame = None
            from ..error_guidance import exception_reason

            code = exception_reason(exc)
            if not isinstance(code, str) or not code.startswith("hyprland_"):
                code = "hyprland_preflight_failed"
            logging.getLogger(__name__).warning("Hyprland preflight refused before input: %s", code)
            return {
                "status": "unavailable", "injected": False, "released": True,
                "reason": code,
                "release_basis": "not_required_no_input_sent",
                "diagnostics": {"phase": "preflight"},
            }

    async def _act(self, action, dispatch):
        async with self._lock:
            self._active()
            assert self._guardian is not None and self._identity is not None
            frame, scope = self._frame, self._scope
            if (
                not self.input_supported
                or self.input_admission.state != "eligible"
                or self._release_failed
                or frame is None
                or scope is None
                or not frame.focused
                or not 0 <= time.monotonic() - self._captured_at <= self.observation_valid_seconds
            ):
                raise ComputerError("hyprland_fresh_application_observation_required")
            if self._application_group_proof is not None and action["type"] not in {"key", "type"}:
                if not self._guardian.application_group_refresh_ready:
                    raise ComputerError("hyprland_owned_cleanup_unverified")
                region = action.get("region")
                point = ([(region["x"] + (region["width"] - 1) // 2),
                          (region["y"] + (region["height"] - 1) // 2)]
                         if region is not None else action["points"][0]
                         if action["type"] == "polyline" else [action["x"], action["y"]])
                if len(point) != 2 or any(type(v) is not int for v in point):
                    raise ComputerError("hyprland_invalid_point")
                x, y = frame.source.input_point(
                    frame.delivered_to_source, *point, frame.width, frame.height)
                current, _ = await self._action_scope(self._metadata())
                self._check_scope(current)
                if _binding(current) != _binding(scope):
                    raise ComputerError("hyprland_observation_changed")
                prepared = await self._scope_provider.prepare_group_target(
                    self._metadata(), current,
                    float(x + self._output.logical_x), float(y + self._output.logical_y))
                self._check_scope(prepared)
                if prepared["target_changed"]:
                    self._frame = None
                    raise ComputerError("hyprland_application_group_target_changed")
                if _binding(prepared) != _binding(current):
                    raise ComputerError("hyprland_observation_changed")
            command = self._command(action, frame, scope)
            rendered, fresh, _ = await self._capture(self._crop)
            # Keyboard input targets the authenticated native focus, not a
            # screenshot pixel. Caret/clock/repaint changes must not veto Tab or
            # typing. Exact binding (including ABA serial/output) and render
            # geometry are still checked below and again before dispatch.
            # Pointer operations retain their existing raster/anchor checks.
            stable = action["type"] in {"key", "type"} or rendered.png == frame.image_bytes
            if not stable and action["type"] in {
                "click",
                "double_click",
                "right_click",
                "middle_click",
                "scroll",
                "polyline",
                "replace_field_pixels",
            }:
                from ..grounding import pointer_target_stable

                region = action.get("region")
                anchor = (
                    (region["x"] + (region["width"] - 1) // 2,
                     region["y"] + (region["height"] - 1) // 2)
                    if action["type"] == "replace_field_pixels"
                    else
                    action["points"][0]
                    if action["type"] == "polyline"
                    else (action["x"], action["y"])
                )
                stable = pointer_target_stable(frame.image_bytes, rendered.png, *anchor)
            if (
                not stable
                or rendered.metadata.width != frame.width
                or rendered.metadata.height != frame.height
                or _binding(scope) != _binding(fresh)
            ):
                self._frame = None
                raise ComputerError("hyprland_observation_changed")
            await revalidate(self._identity, time.monotonic() + 3)
            self._check_ready(await self._guardian.select(self.config.output_name))
            fresh, deadline = await self._action_scope(self._metadata())
            self._check_scope(fresh)
            if _binding(fresh) != _binding(scope):
                self._frame = None
                raise ComputerError("hyprland_focus_changed_before_dispatch")
            await self._guardian.bind_scope(fresh)
            self._active()
            if not 0 <= time.monotonic() - self._captured_at <= self.observation_valid_seconds:
                raise ComputerError("hyprland_observation_expired")
            self._frame = None
            lease, generation = [deadline], self._generation
            action_epoch = self._recovery_epoch
            dispatch[0] = True
            watchdog = asyncio.create_task(self._watch_action(fresh, generation, lease))
            self._jobs.add(watchdog)

            async def pixel_guard():
                self._active()
                if generation != self._generation:
                    raise ComputerError("hyprland_generation_revoked")
                if self._release_failed or self.input_admission.state != "eligible":
                    raise ComputerError("hyprland_owned_cleanup_unverified")
                if _monotonic_ns() >= lease[0]:
                    raise ComputerError("hyprland_scope_evidence_expired")
                # Hyprland verifies same(bound) before EVERY native event,
                # including keys/buttons. Its watchdog still checks the full
                # Python binding and renews the bounded lease. A second snapshot
                # RPC per field-plan gate adds contention/deadline failures but
                # no native authority. This permit is liveness only: no raster
                # equality, target rebinding, or lease extension. Other Wayland
                # backends keep their own per-gate scope checks unchanged.

            try:
                if _monotonic_ns() >= lease[0]:
                    raise ComputerError("hyprland_scope_evidence_expired")
                kwargs = {"scope_deadline_ns": deadline}
                if action["type"] == "replace_field_pixels":
                    kwargs["pixel_guard"] = pixel_guard
                delivered = await self._guardian.act(command, **kwargs)
                if (
                    self._paused
                    or self._closed
                    or generation != self._generation
                    or _monotonic_ns() >= lease[0]
                    or delivered.get("event") != "action_done"
                    or not self._release_ack(delivered)
                ):
                    raise ComputerError("hyprland_action_revoked_outcome_unknown")
                if delivered.get("input_was_sent") is False:
                    return {
                        "status": "unavailable",
                        "injected": False,
                        "released": True,
                        "reason": "hyprland_native_no_input_sent",
                    }
                receipt = {
                    "status": "executed",
                    "injected": True,
                    "released": True,
                    "targeting_path": (
                        "explicit_pixel_region"
                        if action["type"] == "replace_field_pixels"
                        else "native_window_focus"
                        if action["type"] in {"type", "key"}
                        else "observed_pixel_coordinates"
                    ),
                    "release_basis": (
                        "cooperative_native_ack" if delivered.get("release_ack") is True
                        else "guardian_ledger_drained"
                    ),
                    "receiver_release_verified": False,
                    "residuals": list(RESIDUALS),
                    "application_provenance": canonical_application_provenance(scope),
                    "postcondition": {
                        "type": "visual_change",
                        "status": "unavailable",
                        "source_id": frame.source.source_id,
                        "source_revision": frame.source.source_revision,
                        "consent_generation": frame.source.consent_generation,
                    },
                }
                if "diagnostics" in delivered:
                    receipt["diagnostics"] = delivered["diagnostics"]
            except BaseException as exc:
                details = getattr(exc, "details", {})
                # Diagnostic metadata must not mask failures or skip cleanup.
                details = details if type(details) is dict else {}
                if (
                    details.get("event") == "action_rejected"
                    and details.get("input_was_sent") is False
                ):
                    return {
                        "status": "unavailable",
                        "injected": False,
                        "released": True,
                        "reason": details.get("reason", "hyprland_action_rejected"),
                    }
                self._paused = True
                self.input_supported = False
                cleanup = await self._guardian.close()
                self._release_failed |= not self._release_ack(cleanup)
                if not self._release_failed and isinstance(exc, Exception):
                    # Native exceptions may carry already-sanitized terminal facts
                    # inside native_failure. Revalidate them at this boundary;
                    # sent input is not proof the requested action completed.
                    terminal = details.get("native_failure", {})
                    terminal = terminal if type(terminal) is dict else {}
                    failure = native_failure({**terminal, **details})
                    sent = details.get("input_was_sent", terminal.get("input_was_sent"))
                    same_session = (
                        cleanup.get("process_reaped") is True
                        and self._application_group_proof is not None
                        and self._selected_binding is not None
                        and self._identity is not None and not self._closed
                        and generation == self._generation
                        and action_epoch == self._recovery_epoch
                    )
                    if same_session:
                        self._observe_rearm = (generation, self._recovery_epoch)
                    return {
                        "status": "interrupted",
                        "injected": sent if type(sent) is bool else None,
                        "released": True,
                        "fresh_session_required": not same_session,
                        "reason": "hyprland_dispatch_interrupted_after_release",
                        "release_basis": (
                            "cooperative_native_ack" if cleanup.get("release_ack") is True
                            else "guardian_ledger_drained"
                        ),
                        "receiver_release_verified": False,
                        "diagnostics": {
                            "phase": "dispatch", "replay_safe": False,
                            **({"native_failure": failure} if failure is not None else {}),
                        },
                    }
                raise
            finally:
                watchdog.cancel()
                await asyncio.gather(watchdog, return_exceptions=True)
                self._jobs.discard(watchdog)
            try:
                after, after_scope, _ = await self._capture_observation(self._crop)
                before_group = scope.get("application_group")
                after_group = after_scope.get("application_group")
                if (before_group is not None and after_group is not None
                        and before_group["token"] == after_group["token"]
                        and scope["application"] == after_scope["application"]
                        and scope["source_digest"] == after_scope["source_digest"]
                        and scope.get("surface_token") != after_scope.get("surface_token")):
                    receipt["postcondition"]["application_group_transition"] = {
                        "method": "native_application_group_member_transition",
                        "before": scope["surface_token"], "after": after_scope["surface_token"],
                    }
                receipt["postcondition"].update(
                    status="observed",
                    method="raster_digest_after_release",
                    target_application_matches=(
                        scope["application"] == after_scope["application"]
                        and scope["source_digest"] == after_scope["source_digest"]
                    ),
                    actual={
                        "before_sha256": hashlib.sha256(rendered.png).hexdigest(),
                        "after_sha256": hashlib.sha256(after.png).hexdigest(),
                    },
                )
                if (
                    scope.get("surface_token") != after_scope.get("surface_token")
                    and after_scope.get("modal_kind") == "safe_application"
                ):
                    # Not a complete map inventory: a focused dialog candidate
                    # may already have existed. Do not claim dialog_appeared.
                    receipt["postcondition"]["focused_dialog_transition"] = {
                        "method": "native_same_process_focused_dialog_transition",
                        "kind": "dialog_candidate",
                        "newly_mapped": "unmeasured",
                    }
            except Exception as exc:
                # Keep static protocol diagnostics, never arbitrary exception text.
                reason = str(exc)
                safe_reasons = {
                    "hyprland_capture_settle_budget_exhausted",
                    "hyprland_capture_scope_changed",
                    "hyprland_original_application_changed",
                    "hyprland_explicit_output_changed",
                    "hyprland_provider_owner_changed",
                    "hyprland_session_revoked",
                    "hyprland_generation_revoked",
                    "hyprland_scope_unavailable",
                    "hyprland_scope_reply_invalid",
                    "hyprland_scope_unknown_locked_or_stale",
                    "hyprland_application_identity_unavailable",
                    "hyprland_capture_helper_failed",
                    "hyprland_capture_transport_failed",
                    "hyprland_parent_chain_unverified",
                    "hyprland_focus_outside_source",
                    "window-geometry-unsettled",
                }
                receipt["postcondition"]["reason"] = (
                    reason if reason in safe_reasons else "hyprland_postcapture_unavailable"
                )
            # Controller delivers the next observation and checks region/stroke effects.
            return receipt

    @staticmethod
    def _release_ack(receipt):
        return (
            receipt.get("release_ack") is True
            or receipt.get("release_confirmed") is True
        ) and receipt.get("unknown_release") is not True

    def _invalidate(self):
        self._recovery_epoch += 1
        self._observe_rearm = None
        self._clean_pause_epoch = None
        self._prepared_recovery = None
        self._paused = True
        self.input_supported = False
        self._frame = self._scope = self._fingerprint = None
        self._revision += 1

    def _authorize_resource_provider(self, provider):
        if (self._containment_build_id is not None
                and self._containment_plugin_sha256 is not None
                and self._containment_compositor_sha256 is not None):
            provider.authorize_resource_containment(
                plugin_sha256=self._containment_plugin_sha256,
                companion_build_id=self._containment_build_id,
                compositor_sha256=self._containment_compositor_sha256)

    async def _capture_resource_witness(self, provider):
        self._authorize_resource_provider(provider)
        capture = getattr(provider, "capture_resource_witness", None)
        # Legacy adapters cannot produce cross-incarnation evidence. Native
        # capture failure prevents arming rather than silently dropping evidence.
        witness = await capture(self._owner_handle) if callable(capture) else None
        if isinstance(provider, HyprlandScopeProvider) and witness is not None:
            from .hyprland_absence import ResourceContainmentWitness
            from .hyprland_recovery import HyprlandRetirementCapability

            if type(witness) is not ResourceContainmentWitness:
                raise ComputerError("hyprland_resource_witness_invalid")
            # Exact mapped plugin/compositor admission and stable guardian hash
            # have both succeeded. Only this retained witness enables the gate.
            self._cross_incarnation.capability = HyprlandRetirementCapability(
                runtime_qualified=True)
        previous = self._resource_witness
        self._resource_witness = witness
        if previous is not None and previous is not witness:
            previous.close()

    def _close_resource_witness(self):
        witness, self._resource_witness = self._resource_witness, None
        if witness is not None:
            witness.close()

    def _persist_owner(self):
        """Publication failure prevents arming, including replacement owners."""
        from dataclasses import asdict

        from .hyprland_scope import HyprlandOwnerHandle

        if (type(self._owner_handle) is not HyprlandOwnerHandle
                or self.recovery_identity_callback is None or self._identity is None):
            raise ComputerError("hyprland_durable_owner_required")
        if getattr(self._owner_handle, "recovery_capability", ""):
            from .hyprland_scope import owner_handle_to_record

            self.recovery_identity_callback(owner_handle_to_record(self._owner_handle))
            return
        owner = asdict(self._owner_handle)
        owner.pop("compositor", None)
        owner.pop("recovery_capability", None)
        process = self._identity.process
        self.recovery_identity_callback({
            "version": 1, "owner": owner,
            "compositor": {
                "digest": self._identity.digest, "pid": process.pid,
                "uid": process.uid, "start_ticks": process.start_ticks,
                "boot_id": process.boot_id,
            },
        })

    async def reconcile_durable_owner(self, descriptor, *, command_id, query_only,
                                      persist, checkpoint, prepare_phase):
        """Rehydrate only the original release owner. Never start, focus or bind input."""
        from .hyprland_scope import owner_handle_from_record, owner_handle_to_record

        self._invalidate()
        if self._started or self._closed:
            raise ComputerError("hyprland_recovery_revoked")
        handle = owner_handle_from_record(descriptor)
        if (handle.compositor.trust != self.config.compositor_trust
                or handle.compositor.process.uid != self.config.expected_uid):
            raise ComputerError("hyprland_recovery_trust_changed")
        self._identity = handle.compositor
        self._owner_handle = handle
        epoch = self._recovery_epoch

        async def current():
            await checkpoint()
            self._recovery_current(epoch)

        provider = None
        cleanup = {"released": False, "release_ack": False, "unknown_release": True,
                   "resources_retired": False, "receiver_release_verified": False}
        try:
            await current()
            await revalidate(handle.compositor, time.monotonic() + 3)
            await current()
            provider = await HyprlandScopeProvider.from_identity(
                identity=handle.compositor, runtime_dir=self.config.runtime_dir)
            self._scope_provider = provider
            await current()
            try:
                adopted = await provider.reconnect_owner(
                    handle, command_id=command_id, query_only=query_only)
            except Exception:
                await current()
                if query_only:
                    raise
                adopted = await provider.reconnect_owner(
                    handle, command_id=command_id, query_only=True)
            await current()
            persist(owner_handle_to_record(adopted))
            self._owner_handle = adopted
            await current()
            release_query_only = prepare_phase("reconcile")
            try:
                if release_query_only:
                    row = await provider.owner_status(adopted, command_id=command_id + "-release")
                else:
                    row = await provider.reconcile_owner(adopted, command_id=command_id + "-release")
            except Exception:
                await current()
                row = await provider.owner_status(adopted, command_id=command_id + "-release")
            await current()
            evidence = ledger_evidence(row, adopted)
            retire_query_only = prepare_phase("retire")
            try:
                if retire_query_only:
                    retired_row = await provider.owner_status(
                        adopted, command_id=command_id + "-retire")
                else:
                    retired_row = await provider.retire_owner(
                        adopted, command_id=command_id + "-retire")
            except Exception:
                await current()
                retired_row = await provider.owner_status(adopted, command_id=command_id + "-retire")
            await current()
            retirement = ledger_evidence(retired_row, adopted)
            cleanup.update(evidence)
            cleanup.update(released=evidence["release_ack"],
                           resources_retired=retirement["native_owner_retired"])
            return HyprlandRecoveryResult(
                "fresh_target_required" if cleanup["released"] and cleanup["resources_retired"]
                else "operator_release_required", None, cleanup,
                "hyprland_durable_owner_reconciled_no_task_resurrection")
        finally:
            self._invalidate()
            if provider is not None:
                await provider.close()
            self._scope_provider = None
            self._closed = True

    def _recovery_current(self, epoch):
        if self._closed or epoch != self._recovery_epoch:
            raise ComputerError("hyprland_recovery_revoked")

    def abort_native_recovery(self):
        """Synchronous authority fence, including late persistence failures."""
        self._invalidate()

    async def discover_successor_identity(self):
        """Pin one compositor independently, without selecting or focusing a window."""
        if self._discovery_config.discovery_mode != "auto":
            return None
        from .hyprland_discovery import HyprlandDiscoveryPolicy, HyprlandDiscoveryResolver

        config = self._discovery_config
        resolved = await HyprlandDiscoveryResolver(HyprlandDiscoveryPolicy(
            config.expected_uid, config.runtime_dir, config.compositor_trust)).resolve()
        successor = resolved.identity
        if (self._identity is None or successor.digest == self._identity.digest
                or successor.process.boot_id != self._identity.process.boot_id):
            return None
        await revalidate(successor, time.monotonic() + 3)
        return successor

    async def discover_replacement_targets(self):
        """Inventory preserves intent, not old authority. Export no proofs."""
        if self._discovery_config.discovery_mode != "auto":
            return None
        backend = HyprlandRuntimeBackend(config=self._discovery_config, enabled=self.enabled)
        try:
            return await asyncio.wait_for(backend.inventory_targets(), 8)
        except Exception:
            return None
        finally:
            backend._selection_proofs.clear()
            backend._closed = True

    async def recover_native_authority(self, *, consent_generation, command_id):
        """Prepare suspended authority after durable controller fencing, no replay."""
        if (type(consent_generation) is not int or consent_generation <= self._generation
                or type(command_id) is not str
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", command_id)):
            raise ComputerError("hyprland_recovery_authority_invalid")
        if self._recovery_running or self._closed:
            raise ComputerError("hyprland_recovery_revoked")
        if self._recovery_command_id == command_id and self._recovery_result is not None:
            if (self._recovery_result.state == "ready_for_replan"
                    and self._prepared_recovery != (consent_generation, self._recovery_epoch)):
                raise ComputerError("hyprland_recovery_revoked")
            return copy.deepcopy(self._recovery_result)
        self._invalidate()
        epoch = self._recovery_epoch
        self._recovery_command_id = command_id
        self._recovery_result = None
        self._recovery_running = True
        cleanup: dict[str, Any] = {
            "released": False, "release_ack": False, "unknown_release": True,
            "resources_retired": False, "retirement_basis": "unproven",
            "receiver_release_verified": False,
        }
        try:
            async with asyncio.timeout(20), self._stop_lock:
                self._recovery_current(epoch)
                result = await self._prepare_native_recovery(
                    epoch, consent_generation, command_id, cleanup
                )
                self._recovery_current(epoch)
                self._recovery_result = result
                return copy.deepcopy(result)
        except asyncio.CancelledError:
            self._invalidate()
            # An interrupted preparation may own a reconnect provider or fresh
            # guardian. Retain the adapter; old cleanup cannot retire these.
            cleanup["resources_retired"] = False
            self._recovery_result = HyprlandRecoveryResult(
                "operator_release_required", None, cleanup, "hyprland_recovery_cancelled",
            )
            raise
        except Exception:
            self._invalidate()
            cleanup["resources_retired"] = False
            result = HyprlandRecoveryResult(
                "operator_release_required", None, cleanup, "hyprland_recovery_unverified",
            )
            self._recovery_result = result
            return copy.deepcopy(result)
        finally:
            self._recovery_running = False
            if (self._recovery_result is not None
                    and self._recovery_result.state != "ready_for_replan"):
                # A terminal assessment cannot retry original input. Disposing
                # retained kernel references does not certify resource retirement.
                self._close_resource_witness()
                if self._incarnation is not None:
                    self._incarnation.close()
                    self._incarnation = None

    async def _prepare_native_recovery(self, epoch, generation, command_id, cleanup):
        # Reaping is local closure evidence, never release evidence.
        await self._cleanup()
        self._recovery_current(epoch)
        cleanup.update(copy.deepcopy(self._cleanup_evidence))
        cleanup["guardian_close_release_ack"] = cleanup.get("release_ack") is True
        cleanup.update(released=False, release_ack=False, unknown_release=True)
        local_closed = (
            cleanup.get("guardian_process_reaped") is True
            and cleanup.get("scope_connection_closed") is True
        )
        old_identity, handle = self._identity, self._owner_handle
        provider = None
        evidence = ledger_evidence(None, handle)
        try:
            if old_identity is not None and handle is not None:
                await revalidate(old_identity, time.monotonic() + 3)
                provider = self._new_provider()
                self._scope_provider = provider
                await provider.attest_identity(old_identity)
                try:
                    row = await provider.reconcile_owner(handle, command_id=command_id)
                except Exception:
                    # Ambiguous request: reconnect query only, never resend a
                    # release mutation to recover a lost acknowledgement.
                    row = await provider.owner_status(handle, command_id=command_id)
                self._recovery_current(epoch)
                evidence = ledger_evidence(row, handle)
                if not evidence["release_ack"]:
                    row = await provider.retire_owner(handle, command_id=command_id)
                    self._recovery_current(epoch)
                    evidence = ledger_evidence(row, handle)
        except Exception:
            # No global RELEASE-ALL, replacement peer or death-as-release.
            pass
        self._recovery_current(epoch)
        dead_incarnation = self._incarnation is not None and self._incarnation.exited()
        released = local_closed and evidence["release_ack"]
        retired = local_closed and (
            evidence["native_owner_retired"] or evidence["release_ack"]
        )
        cleanup.update(
            evidence, released=released, release_ack=released,
            unknown_release=not released, resources_retired=retired,
            retirement_basis=("exact_native_owner_retired" if retired else "unproven"),
            original_compositor_exited=dead_incarnation,
            local_resources_closed=local_closed,
        )
        if not released or dead_incarnation:
            assessment = None
            if dead_incarnation and handle is not None:
                async def checkpoint():
                    self._recovery_current(epoch)

                successor = None
                if local_closed and self._resource_witness is not None:
                    try:
                        successor = await self.discover_successor_identity()
                    except Exception:
                        pass
                    self._recovery_current(epoch)
                assessment = await self._cross_incarnation.reconcile(
                    provider=self._resource_witness, handle=handle, successor=successor,
                    command_id=command_id, checkpoint=checkpoint,
                    local_closure_confirmed=local_closed)
                self._recovery_current(epoch)
                cleanup["cross_incarnation_reason"] = assessment.reason
                if assessment.runtime_qualified is True:
                    cleanup.update(assessment.cleanup)
                    retired = cleanup["resources_retired"] is True
            if provider is not None:
                await provider.close()
            if retired and self._incarnation is not None:
                self._incarnation.close()
                self._incarnation = None
            if retired:
                self._close_resource_witness()
            inventory = await self.discover_replacement_targets() if dead_incarnation else None
            self._recovery_current(epoch)
            return HyprlandRecoveryResult(
                "fresh_target_required" if dead_incarnation else "operator_release_required",
                None, cleanup, "hyprland_original_target_continuity_unproven"
                if dead_incarnation else "hyprland_operator_reconciliation_required", inventory,
                runtime_qualified=assessment is not None and assessment.runtime_qualified is True,
            )
        assert provider is not None and old_identity is not None
        self._scope_provider = provider
        selected = self._selected_binding
        if (type(selected) is not dict or not selected.get("window_id")
                or not selected.get("plugin_epoch")):
            await provider.close()
            if retired and self._incarnation is not None:
                self._incarnation.close()
                self._incarnation = None
            return HyprlandRecoveryResult(
                "fresh_target_required", None, cleanup,
                "hyprland_original_target_continuity_unproven",
            )
        await revalidate(old_identity, time.monotonic() + 3)
        focused = await provider.focus_bound_candidate(selected, allow_output_handoff=True)
        self._recovery_current(epoch)
        if (any(focused.get(k) != selected.get(k)
                for k in ("instance_id", "window_id", "plugin_epoch", "identity"))
                or not selection_application_matches(focused["identity"], self._application_pin)):
            raise ComputerError("hyprland_original_target_continuity_unproven")
        self._output = selection_output(focused["output_name"], focused["output"])
        self._output_pin = self._output
        self.config = replace(self.config, output_name=focused["output_name"])
        self._selected = focused["output_id"]
        self._selected_binding = copy.deepcopy(focused)
        # Old owner cleanup cannot certify resources allocated below.
        cleanup["original_owner_release_ack"] = cleanup["release_ack"]
        cleanup.update(released=False, release_ack=False, resources_retired=False,
                       unknown_release=True, guardian_process_reaped=False,
                       scope_connection_closed=False)
        self._owner_handle = None
        self._guardian = HyprlandGuardian(
            self.config.guardian_binary, self.config.expected_uid, self._record_spawn
        )
        self._record_spawn(None)
        await self._guardian.start(
            self.config.wayland_path, self.config.output_name, provider.socket_path,
            self.config.compositor_pid, self._output.logical_width, self._output.logical_height,
        )
        self._recovery_current(epoch)
        self._authorize_resource_provider(provider)
        self._owner_handle = await provider.capture_owner(self._guardian.owner_identity)
        await self._capture_resource_witness(provider)
        self._persist_owner()
        self._recovery_current(epoch)
        scope, _ = await self._action_scope(self._metadata())
        self._check_scope(scope)
        if (scope.get("surface_token") != focused["window_id"]
                or scope.get("plugin_epoch") != focused["plugin_epoch"]):
            raise ComputerError("hyprland_original_target_continuity_unproven")
        await self._guardian.bind_scope(scope)
        await revalidate(old_identity, time.monotonic() + 3)
        self._recovery_current(epoch)
        self._scope = scope
        self._frame, self._captured_at, self._fingerprint = None, 0.0, None
        self._prepared_recovery = (generation, epoch)
        cleanup.update(released=True, release_ack=True, unknown_release=False,
                       resources_retired=True, guardian_process_reaped=True,
                       scope_connection_closed=True, cleanup_scope="original_owner")
        return HyprlandRecoveryResult(
            "ready_for_replan", self.hyprland_handoff_binding, cleanup,
            "hyprland_fresh_observation_required",
        )

    def commit_native_recovery(self, *, consent_generation):
        """No await between controller durable CAS and runtime activation."""
        if (self._prepared_recovery != (consent_generation, self._recovery_epoch)
                or self._closed or self._guardian is None or not self._guardian.alive):
            raise ComputerError("hyprland_recovery_revoked")
        self._generation = consent_generation
        self._prepared_recovery = None
        self._release_failed = False
        self._cleanup_task = None
        self._paused = False
        self.input_supported = True
        self.input_blocker = None
        self._frame, self._captured_at = None, 0.0

    async def _cleanup_all(self) -> bool:
        captures = tuple(self._capture_jobs)
        for job in captures:
            job.cancel()
        if captures:
            await asyncio.gather(*captures, return_exceptions=True)
        scope_jobs = tuple(self._scope_jobs)
        for scope_job in scope_jobs:
            scope_job.cancel()
        # Scope RPC cancellation is cooperative.  Do not let a provider task
        # that ignores cancellation indefinitely block guardian/provider
        # retirement, but do not claim its connection closed until it settles.
        if scope_jobs:
            done, _ = await asyncio.wait(scope_jobs, timeout=0.5)
            for scope_job in done:
                if not scope_job.cancelled():
                    try:
                        scope_job.exception()
                    except asyncio.CancelledError:
                        pass
        scope_jobs_closed = all(scope_job.done() for scope_job in scope_jobs)
        jobs = tuple(self._jobs)
        for action_job in jobs:
            action_job.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        released = reaped = self._guardian is None
        native_ack = False
        if self._guardian:
            try:
                result = await asyncio.wait_for(self._guardian.close(), 4)
                released, reaped = self._release_ack(result), result.get("process_reaped") is True
                native_ack = result.get("release_ack") is True
            except (Exception, asyncio.CancelledError):
                released = reaped = False
        scope_closed = self._scope_provider is None and scope_jobs_closed
        if self._scope_provider:
            try:
                await asyncio.wait_for(self._scope_provider.close(), 0.5)
                scope_closed = scope_jobs_closed
            except (Exception, asyncio.CancelledError):
                scope_closed = False
        self._release_failed |= not released
        clean = released and reaped and scope_closed and not self._release_failed
        self._cleanup_evidence = {
            "guardian_process_reaped": reaped,
            "scope_connection_closed": scope_closed,
            "hyprland_owned_connections_closed": clean,
            "release_ack": native_ack,
            "release_confirmed": released,
            "receiver_release_verified": False,
            "residuals": list(RESIDUALS),
        }
        return clean

    async def _cleanup(self):
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup_all())
        return await asyncio.shield(self._cleanup_task)

    async def pause(self):
        if (self._paused and self._clean_pause_epoch == self._recovery_epoch
                and not self._release_failed and not self._observe_rearming):
            return {"paused": True, "input_revoked": True, "capture_revoked": True,
                    "released": True, **self._cleanup_evidence}
        self._invalidate()
        async with self._stop_lock:
            clean = await self._cleanup()
            if clean:
                self._clean_pause_epoch = self._recovery_epoch
        return {
            "paused": True,
            "input_revoked": True,
            "capture_revoked": True,
            "released": clean,
            **self._cleanup_evidence,
        }

    async def recover_owned_input(self):
        """Operator-only native recovery; never automatic resume or qualification."""
        self._invalidate()
        async with self._stop_lock:
            await self._cleanup()
            provider = self._new_provider()
            released = False
            try:
                if self._identity is None:
                    raise ComputerError("hyprland_recovery_identity_unavailable")
                await revalidate(self._identity, time.monotonic() + 3)
                result = await asyncio.wait_for(provider.release_all(), 3)
                released = (
                    self._release_ack(result)
                    and self._cleanup_evidence.get("guardian_process_reaped") is True
                )
                if released:
                    self._release_failed = False
                    self._guardian = None
            finally:
                await provider.close()
        return {
            "paused": True,
            "input_revoked": True,
            "capture_revoked": True,
            "released": released,
            "release_ack": released,
            "receiver_release_verified": False,
            "residuals": list(RESIDUALS),
        }

    async def resume(self, *, consent_generation):
        if (
            self._closed
            or not self._paused
            or self._release_failed
            or type(consent_generation) is not int
            or consent_generation <= self._generation
        ):
            raise ComputerError("hyprland_renewed_session_consent_required")
        async with self._stop_lock:
            if self._owner_handle is not None or self._selected_binding is not None:
                await self._resume_clean_native(consent_generation)
                return {"resumed": True, "capture_only": False,
                        "input_admission": self.input_admission.public()}
            if not await self._cleanup():
                raise ComputerError("hyprland_owned_cleanup_unverified")
            self._generation = consent_generation
            self._guardian = self._scope_provider = self._identity = self._output = None
            self._paused = False
            try:
                await self._open()
            except BaseException:
                self._invalidate()
                await self._cleanup()
                raise
        return {
            "resumed": True,
            "capture_only": False,
            "input_admission": self.input_admission.public(),
        }

    async def _resume_clean_native(self, generation):
        """Rearm acknowledged local teardown without replay or owner recovery."""
        if (self._clean_pause_epoch != self._recovery_epoch
                or self._release_failed
                or self._cleanup_evidence.get("hyprland_owned_connections_closed") is not True):
            raise ComputerError("hyprland_owned_cleanup_unverified")
        epoch = self._recovery_epoch
        identity, selected = self._identity, self._selected_binding
        if identity is None or not selected or not selected.get("window_id"):
            raise ComputerError("hyprland_original_target_continuity_unproven")
        if self._incarnation is not None and self._incarnation.exited():
            raise ComputerError("hyprland_compositor_exited")
        await revalidate(identity, time.monotonic() + 3)
        self._recovery_current(epoch)
        provider = self._new_provider()
        # Successful close of the old helper must not be queried twice.
        self._guardian = None
        self._scope_provider = provider
        self._clean_pause_epoch = None
        self._cleanup_task = None
        try:
            await provider.attest_identity(identity)
            if self._application_group_proof is not None:
                provider.import_application_group(self._application_group_proof)
                resumed_scope = await provider.refresh_application_group(self._metadata())
                self._check_scope(resumed_scope)
                self._application_group_proof = provider.export_application_group()
                # Native group lifetime survives the temporary selected dialog.
                # No focus command and no derivation of new authority from focus.
                focused = {**selected, "window_id": resumed_scope["surface_token"]}
            else:
                focused = await provider.focus_bound_candidate(selected)
            self._recovery_current(epoch)
            if (any(focused.get(k) != selected.get(k)
                    for k in (("instance_id", "plugin_epoch", "identity")
                              if self._application_group_proof is not None else
                              ("instance_id", "window_id", "plugin_epoch", "identity")))
                    or not selection_application_matches(focused["identity"], self._application_pin)):
                raise ComputerError("hyprland_original_target_changed")
            output = selection_output(focused["output_name"], focused["output"])
            if output != self._output_pin:
                raise ComputerError("hyprland_explicit_output_changed")
            self._selected_binding = copy.deepcopy(focused)
            self._selected = focused["output_id"]
            self._owner_handle = None
            guardian = HyprlandGuardian(
                self.config.guardian_binary, self.config.expected_uid, self._record_spawn)
            self._guardian = guardian
            self._record_spawn(None)
            await guardian.start(
                self.config.wayland_path, self.config.output_name, provider.socket_path,
                self.config.compositor_pid, output.logical_width, output.logical_height)
            self._recovery_current(epoch)
            self._authorize_resource_provider(provider)
            self._owner_handle = await provider.capture_owner(guardian.owner_identity)
            await self._capture_resource_witness(provider)
            self._persist_owner()
            self._recovery_current(epoch)
            scope, _ = await self._action_scope(self._metadata())
            self._check_scope(scope)
            # Same-process native dialogs are fresh scope, not destruction of
            # the root target just verified by focus_bound_candidate.
            root_matches = scope.get("surface_token") == focused["window_id"]
            child_matches = (
                scope.get("modal") is True
                and scope.get("parent_chain_verified") is True
                and focused["window_id"] in scope.get("parent_tokens", [])
            )
            if scope.get("plugin_epoch") != focused["plugin_epoch"]:
                raise ComputerError("hyprland_original_target_changed")
            if self._application_group_proof is not None:
                child_matches = False  # Second snapshot must retain the exact fresh member.
            if not (root_matches or child_matches):
                # Another focused window is not proof our selected root died.
                raise ComputerError("input_focus_unavailable")
            await guardian.bind_scope(scope)
            await revalidate(identity, time.monotonic() + 3)
            self._recovery_current(epoch)
            if self._incarnation is not None and self._incarnation.exited():
                raise ComputerError("hyprland_compositor_exited")
            self._generation = generation
            self._scope = scope
            self._frame, self._captured_at, self._fingerprint = None, 0.0, None
            self._paused = False
            self.input_supported = True
            self.input_blocker = None
        except BaseException:
            self._invalidate()
            clean = await self._cleanup()
            if clean:
                self._clean_pause_epoch = self._recovery_epoch
            raise

    @property
    def normal_resume_retryable(self):
        """Only acknowledged paused resources permit another consent attempt."""
        return (
            not self._closed and self._paused and not self.input_supported
            and not self._release_failed
            and self._clean_pause_epoch == self._recovery_epoch
            and self._cleanup_evidence.get("hyprland_owned_connections_closed") is True
        )

    async def detach(self):
        self._closed = True
        self._invalidate()
        async with self._stop_lock:
            clean = await self._cleanup()
        if self._incarnation is not None:
            self._incarnation.close()
            self._incarnation = None
        # Detach permanently closes this adapter, regardless of cleanup outcome.
        # Do not leak retained pidfds or confuse their disposal with release.
        self._close_resource_witness()
        return {
            "stopped": clean,
            "released": clean,
            "applications_preserved": True,
            "input_revoked": True,
            "capture_revoked": True,
            **self._cleanup_evidence,
            "owned_devices": "hyprland_owned_connections_closed" if clean else "unknown",
            "state": "closed" if clean else "quarantined",
            "recovery": None if clean else "hyprland_operator_release_all_required",
        }

    stop = detach
    close = detach

    async def export(self, name):
        raise ComputerError("existing_session_export_not_granted")
