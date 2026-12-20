"""Server-owned offline authority with durable no-replay input and independent stop."""

import asyncio
import hashlib
import inspect
import logging
import time
import uuid
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime

from .app_profiles import application_profile
from .effects import (
    confirm_dialog_return,
    effect_receipt,
    execution_receipt,
    human_yield_attempt,
    human_yield_retryable,
    measured_appearance,
    measured_disappearance,
    reconcile_menu_view,
    region_effect,
    stroke_effect,
)
from .geometry import GeometryError, delivered_crop_to_source
from .gui_actions import action_arguments, action_payload, crop_arguments
from .models import (
    BackendCapabilities,
    BackendObservation,
    ComputerError,
    LiveSession,
    Observation,
    RequestContext,
)
from .policy import (
    ATTACHED_STOP_TIMEOUT_SECONDS,
    DELIVERED_GROUNDING_SECONDS,
    FRAME_FRESH_SECONDS,
    IDLE_TASK_SECONDS,
    MAX_ACTION_RPC_SECONDS,
    MAX_ACTIONS,
    MAX_TASK_SECONDS,
    SELECTION_BINDING_SECONDS,
    STOP_TIMEOUT_SECONDS,
    WAYLAND_START_TIMEOUT_SECONDS,
    action_rpc_seconds,
    exact_keys,
    foreground,
    input_eligible,
    observation_input,
    owned,
)
from .runtime.hyprland_scope import HyprlandScopeFailure
from .store import FRAME_MAX_PIXELS, ComputerStore, canonical_hash
from .task_context import TaskContext, context_arguments
from .timings import measure, publish, timed_capture


def _text(value, maximum=4096) -> str:
    if not isinstance(value, str) or len(value) > maximum:
        raise ComputerError("invalid_text")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise ComputerError("invalid_text") from exc
    if any(ord(c) < 32 and c not in "\n\t" for c in value):
        raise ComputerError("invalid_text")
    return value


_TASK_LOG = logging.getLogger(__name__)
_OWNED_TASKS: set[asyncio.Future] = set()
_CANCELLATION_CHECKS: dict[asyncio.Future, asyncio.TimerHandle] = {}
_CANCEL_SETTLE_SECONDS = 0.1
_HYPRLAND_RECOVERY_ATTEMPTS = 3
_HYPRLAND_RECOVERY_BACKOFF_SECONDS = 0.15
# Yield after a person's input refused a dispatch with nothing sent: the same
# quiet span the X11 recovery coordinator requires before refocusing.
HUMAN_YIELD_SECONDS = 1.0
# Pointer actions whose payload holds no capture-local handle. Field actions
# (replace_field, replace_field_pixels) are never retried after a yield.
HUMAN_YIELD_POINTER_OPERATIONS = frozenset(
    {"click", "double_click", "right_click", "middle_click", "scroll", "drag",
     "polyline"}
)


class _YieldSkipped:
    """A yield candidate that keeps its refusal: falsy, naming the gate for receipts."""

    __slots__ = ("reason",)

    def __init__(self, reason):
        self.reason = reason

    def __bool__(self):
        return False


_ACTION_TIMINGS: ContextVar[dict | None] = ContextVar("computer_action_timings", default=None)


def _timing(phase, started):
    timings = _ACTION_TIMINGS.get()
    if timings is not None:
        timings[phase] = timings.get(phase, 0.0) + (time.perf_counter() - started) * 1000


def _own_task(task):
    # asyncio's task inventory is weak. A done callback on a task is not an
    # external owner of that task (nor of its otherwise-unreferenced waiter).
    if task not in _OWNED_TASKS:
        _OWNED_TASKS.add(task)
        task.add_done_callback(_consume)
    return task


def _cancellation_pending(task):
    _CANCELLATION_CHECKS.pop(task, None)
    if not task.done():
        operation = task.get_coro() if isinstance(task, asyncio.Task) else task
        _TASK_LOG.warning(
            "Computer task cancellation did not settle within %.3fs; "
            "retaining ownership until completion (operation=%s, owned_tasks=%d)",
            _CANCEL_SETTLE_SECONDS,
            getattr(operation, "__qualname__", type(operation).__name__),
            len(_OWNED_TASKS),
        )


def _cancel_owned(task):
    _own_task(task)
    if not task.done():
        task.cancel()
        if task not in _CANCELLATION_CHECKS:
            _CANCELLATION_CHECKS[task] = task.get_loop().call_later(
                _CANCEL_SETTLE_SECONDS, _cancellation_pending, task
            )


async def _settle_owned(task):
    """Drain cooperative cancellation, never wait indefinitely for resistance."""
    _own_task(task)
    await asyncio.wait({task}, timeout=_CANCEL_SETTLE_SECONDS)


async def _bounded(awaitable, timeout: float):
    """Meet the deadline; retain unfinished cancellation until actual settlement."""
    task = _own_task(asyncio.ensure_future(awaitable))
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if task not in done:
            _cancel_owned(task)
            raise TimeoutError
        return task.result()
    except asyncio.CancelledError:
        _cancel_owned(task)
        raise


def _consume(task):
    _OWNED_TASKS.discard(task)
    check = _CANCELLATION_CHECKS.pop(task, None)
    if check is not None:
        check.cancel()
    if not task.cancelled():
        task.exception()


class ComputerController:
    def __init__(
        self,
        store: ComputerStore,
        backend_factory,
        authorize,
        *,
        enabled=False,
        monotonic=time.monotonic,
    ):
        self.store, self.backend_factory, self.authorize = store, backend_factory, authorize
        self.enabled, self.monotonic = bool(enabled), monotonic
        self._live: dict[str, LiveSession] = {}
        self._actions = asyncio.Lock()
        self._watchdogs: dict[str, asyncio.Task] = {}
        self._delivered_observations: dict[str, str] = {}
        self._stop_locks: dict[str, asyncio.Lock] = {}
        self._stops: dict[str, asyncio.Task] = {}
        self._recoveries: dict[str, asyncio.Task] = {}
        self._hyprland_recovery_epochs: dict[str, int] = {}
        self._hyprland_preparations: dict[str, tuple] = {}
        self._hyprland_bindings: dict[str, dict] = {}
        self._hyprland_contexts: dict[str, RequestContext] = {}
        self._selection_bindings: dict[str, dict] = {}
        # Observation-local, native-private X11 focus candidate. A later capture
        # must never silently replace the target the owner actually inspected.
        self._x11_focus_candidates: dict[str, tuple[str, object]] = {}
        # Only clean transport turn pauses may resume implicitly. Explicit pause,
        # controller loss and unknown release never acquire this marker.
        self._turn_pauses: dict[str, tuple[int, str]] = {}
        self.store.recover()

    def _prune_caches(self):
        """Retire expired selection proof and settled terminal-session metadata."""
        now = self.monotonic()
        for epoch, binding in tuple(self._selection_bindings.items()):
            if binding["expires_at"] <= now:
                self._selection_bindings.pop(epoch, None)
        caches = (self._stop_locks, self._hyprland_contexts, self._hyprland_bindings,
                  self._hyprland_recovery_epochs, self._delivered_observations,
                  self._x11_focus_candidates, self._turn_pauses)
        for sid in set().union(*(cache.keys() for cache in caches)):
            if (sid in self._live or sid in self._stops or sid in self._recoveries
                    or sid in self._hyprland_preparations or sid in self._watchdogs):
                continue
            lock = self._stop_locks.get(sid)
            # Queued waiters still own the exact lock. Never create a second
            # lock for a later request until every user has settled.
            if lock is not None and (lock.locked() or getattr(lock, "_waiters", None)):
                continue
            try:
                terminal = self.store.get_session(sid).state in {"closed", "cancelled"}
            except Exception:
                # Cache retirement is best effort, never a new failure in the
                # completed cleanup callback if storage itself is unavailable.
                terminal = False
            if terminal:
                for cache in caches:
                    cache.pop(sid, None)

    async def _close_inventory_backend(self, backend):
        close = getattr(backend, "close", None)
        if callable(close):
            result = close()
            if inspect.isawaitable(result):
                await result

    def _selection_binding(self, context, selected, *, with_proof=False):
        binding = self._selection_bindings.get(selected["candidate_epoch"])
        if binding is None or binding["expires_at"] <= self.monotonic():
            self._selection_bindings.pop(selected["candidate_epoch"], None)
            raise ComputerError("target_selection_stale")
        if (
            binding["owner_id"] != context.owner_id
            or binding["host_id"] != context.host_id
            or binding["turn_id"] != context.turn_id
            or binding["channel_id"] != context.channel_id
            or binding["surface"] != context.surface
        ):
            raise ComputerError("target_selection_forbidden")
        target = binding["targets"].get(selected["target_id"])
        if target is None:
            raise ComputerError("target_selection_forbidden")
        output_id = selected.get("output_id", target["output_id"])
        if output_id != target["output_id"]:
            raise ComputerError("target_selection_invalid")
        self._selection_bindings.pop(selected["candidate_epoch"], None)
        native = {
            "target_id": target["native_target_id"],
            "output_id": output_id,
            "candidate_epoch": binding["native_epoch"],
        }
        return (native, target.get("selection_proof")) if with_proof else native

    def _prepare_runtime(self, grant, backend):
        def recovery_preparing(live, current):
            preparation = self._hyprland_preparations.get(grant.session_id)
            return (
                preparation is not None
                and preparation[0] is live
                and preparation[1] is backend
                and preparation[2:] == (
                    current.generation,
                    self._hyprland_recovery_epochs.get(grant.session_id, 0),
                )
                and self._recoveries.get(grant.session_id) is asyncio.current_task()
                and self.enabled
                and self.monotonic() < live.deadline
                and self.store.clock() < current.expires_at
            )

        capabilities = getattr(backend, "capabilities", None)
        if capabilities is not None and capabilities.backend == "hyprland":
            def persist_owner(descriptor):
                live = self._live.get(grant.session_id)
                current = self.store.get_session(grant.session_id)
                if (live is None or live.backend is not backend
                        or live.revoked and not recovery_preparing(live, current)):
                    raise ComputerError("grant_revoked")
                self.store.record_hyprland_owner(current, descriptor)

            backend.recovery_identity_callback = persist_owner
        prepare = getattr(backend, "startup_descriptor", None)
        if prepare is None:
            return  # Legacy test adapters remain explicitly unrecoverable.
        self.store.record_runtime(grant, prepare(grant.session_id))
        launch_grant = grant
        launch_preparation = None
        reader_launch = None
        reader_owner = getattr(backend, "reader_launch_owner", None)

        def persist(descriptor):
            nonlocal launch_grant, launch_preparation, reader_launch
            live = self._live.get(grant.session_id)
            current = self.store.get_session(grant.session_id)
            reader, privileged = reader_owner() if callable(reader_owner) else (None, False)
            if reader is not None and reader_launch is not None and reader_launch[0] is reader:
                _, admitted, previous, pending = reader_launch
                if live is None or live.backend is not backend:
                    raise ComputerError("grant_revoked")
                if live.revoked or current.generation != admitted.generation:
                    # Completion is bookkeeping only, even if detach has not
                    # yet reached this job. Never send the first read.
                    reader.set()
                self.store.complete_reader_identity(
                    admitted, current, previous, descriptor, pending=pending
                )
                reader_launch = (reader, admitted, deepcopy(descriptor), False) if pending else None
                return
            if (live is None or live.backend is not backend
                    or live.revoked and not recovery_preparing(live, current)):
                raise ComputerError("grant_revoked")
            if descriptor.get("launch_pending") is True:
                # A new spawn after an authorized resume may use its new grant;
                # completion of an old spawn may never inherit that generation.
                launch_grant = current
                launch_preparation = self._hyprland_preparations.get(grant.session_id)
            elif live.revoked and (
                launch_grant.generation != current.generation
                or launch_preparation is not self._hyprland_preparations.get(grant.session_id)
            ):
                raise ComputerError("grant_revoked")
            self.store.record_runtime(launch_grant, descriptor)
            if reader is not None and descriptor.get("launch_pending") is True:
                reader_launch = (reader, current, deepcopy(descriptor), privileged)

        backend.runtime_identity_callback = persist

    def _record_hyprland_start_grant(self, grant, live):
        """Persist native target/output identity before this session reaches input."""
        if (
            live.capabilities is None
            or live.capabilities.platform != "wayland"
            or live.capabilities.environment != "existing_session"
            or live.capabilities.backend != "hyprland"
        ):
            return None
        binding = getattr(live.backend, "hyprland_handoff_binding", None)
        if not isinstance(binding, dict) or set(binding) - {
            "plugin_epoch", "window_id", "compositor_digest"
        } != {
            "output_name", "source_id", "application_identity"
        }:
            raise ComputerError("hyprland_handoff_binding_unavailable")
        if not isinstance(binding["source_id"], str) or not binding["source_id"]:
            raise ComputerError("hyprland_handoff_binding_unavailable")
        recorded = self.store.record_hyprland_output_grant(
            grant,
            output_name=binding["output_name"],
            source_id=binding["source_id"],
            application_identity=binding["application_identity"],
        )
        self._hyprland_bindings[grant.session_id] = deepcopy(binding)
        return recorded

    async def reconcile_recovery(self, context, session_id, generation):
        """Operator-only absence verification, never an input or cleanup actuator."""
        await self._auth(context, emergency=True)
        if context.surface != "webui":
            raise ComputerError("operator_surface_required")
        grant = self.store.get_session(session_id)
        if grant.owner_id != context.owner_id and context.turn_id != "web-operator":
            raise ComputerError("not_found")
        if grant.host_id != context.host_id:
            raise ComputerError("not_found")
        if type(generation) is not int or grant.generation != generation:
            raise ComputerError("stale_generation")
        if session_id in self._live:
            return await self._operator_reconcile_live(context, grant)
        async with self._stop_locks.setdefault(session_id, asyncio.Lock()):
            if grant.state == "closed" and session_id not in self._live:
                grant = self.store.resolve_closed_local_recovery(grant)
                return self._public_session(grant)
            if session_id in self._live or grant.state != "quarantined":
                raise ComputerError("recovery_unavailable")
            descriptor = self.store.runtime_descriptor(session_id)
            if descriptor is None:
                result = {
                    "status": "operator_cleanup_required",
                    "reason": "legacy_runtime_identity_missing",
                }
            else:
                from .runtime.recovery import verify_absence

                try:
                    result = await _bounded(verify_absence(descriptor), 3.0)
                except TimeoutError:
                    result = {"status": "unknown", "reason": "inspection_timeout"}
            await self._auth(context, emergency=True)
            grant = self.store.finish_recovery(grant, result)
            return self._public_session(grant)

    async def _operator_reconcile_live(self, context, grant):
        """Terminal exact-owned proof only. No admission, input or replay grant."""
        if context.surface != "webui" or context.turn_id != "web-operator":
            raise ComputerError("operator_surface_required")
        sid = grant.session_id
        async with self._stop_locks.setdefault(sid, asyncio.Lock()):
            await self._auth(context, emergency=True)
            if self.store.get_session(sid) != grant:
                raise ComputerError("stale_generation")
            live = self._live.get(sid)
            recovery = getattr(getattr(live, "backend", None), "reconcile_owned_cleanup", None)
            if (grant.state != "quarantined" or grant.environment != "existing_session"
                    or not callable(recovery)):
                raise ComputerError("recovery_unavailable")
            assert live is not None  # a callable reconcile came from a live backend
            self._fence(sid)
            fenced = self.store.set_state(sid, "quarantined", revoke=True)
            from ..web.computer_binding import operator_authority_check

            authority_current = operator_authority_check(context)
            original_callback = getattr(live.backend, "runtime_identity_callback", None)
            worker = None

            def persist_cleanup_runtime(descriptor):
                if (worker is not asyncio.current_task() or self._live.get(sid) is not live
                        or self.store.get_session(sid) != fenced or not live.revoked
                        or authority_current is not None and authority_current() is not True):
                    raise ComputerError("grant_revoked")
                self.store.record_reconciliation_runtime(fenced, descriptor)

            async def probe():
                nonlocal worker
                worker = asyncio.current_task()
                live.backend.runtime_identity_callback = persist_cleanup_runtime
                try:
                    return await recovery()
                finally:
                    live.backend.runtime_identity_callback = original_callback

            result = await _bounded(probe(), ATTACHED_STOP_TIMEOUT_SECONDS)
            await self._auth(context, emergency=True)
            if self.store.get_session(sid) != fenced or self._live.get(sid) is not live:
                raise ComputerError("stale_generation")
            if not (isinstance(result, dict) and result.get("reconciled") is True
                    and result.get("proof_scope") == "recorded_synthetic_devices_only"
                    and result.get("physical_release_proven") is False):
                return self._public_session(fenced)
        await self._stop(sid, "closed")
        await self._auth(context, emergency=True)
        return self._public_session(self.store.get_session(sid))

    async def reconcile_hyprland_owner(self, context, session_id, generation):
        """Current authorized owner may reconcile a dead daemon's ledger, never its consent."""
        from .runtime.hyprland_recovery import HyprlandRecoveryResult

        await self._auth(context)
        grant = self._grant(context, {"session_id": session_id, "generation": generation},
                             same_turn=False)
        if grant.state == "closed" and session_id not in self._live:
            async with self._stop_locks.setdefault(session_id, asyncio.Lock()):
                await self._auth(context)
                grant = self.store.resolve_closed_local_recovery(grant)
                return self._public_session(grant)
        if grant.state != "quarantined" or session_id in self._live:
            raise ComputerError("hyprland_reconciliation_required")
        async with self._actions:
            if session_id in self._recoveries:
                raise ComputerError("hyprland_recovery_pending")
            await self._auth(context)
            if self.store.get_session(session_id) != grant or session_id in self._live:
                raise ComputerError("grant_revoked")
            backend = self.backend_factory(None)
            if inspect.isawaitable(backend):
                backend = await backend
            capabilities = getattr(backend, "capabilities", None)
            if (type(capabilities) is not BackendCapabilities
                    or capabilities.backend != "hyprland"
                    or not callable(getattr(backend, "reconcile_durable_owner", None))):
                await self._close_inventory_backend(backend)
                raise ComputerError("hyprland_durable_owner_required")
            await self._auth(context)
            if self.store.get_session(session_id) != grant or session_id in self._live:
                raise ComputerError("grant_revoked")
            record, query_only = self.store.prepare_hyprland_reconnect(grant)

            async def checkpoint():
                await self._auth(context)
                if (self.store.get_session(session_id) != grant
                        or session_id in self._live
                        or self._recoveries.get(session_id) is not asyncio.current_task()):
                    raise ComputerError("grant_revoked")

            def persist(descriptor):
                self.store.persist_hyprland_reconnected_owner(
                    grant, record["command_id"], descriptor)

            def prepare_phase(phase):
                return self.store.prepare_hyprland_reconnect_phase(
                    grant, record["command_id"], phase)

            task = _own_task(asyncio.create_task(backend.reconcile_durable_owner(
                record["owner"], command_id=record["command_id"], query_only=query_only,
                persist=persist, checkpoint=checkpoint, prepare_phase=prepare_phase)))
            self._recoveries[session_id] = task
            try:
                result = await _bounded(task, 22)
                await self._auth(context)
                if self.store.get_session(session_id) != grant or session_id in self._live:
                    raise ComputerError("grant_revoked")
                if type(result) is not HyprlandRecoveryResult:
                    raise ComputerError("hyprland_recovery_evidence_invalid")
                cleanup = result.cleanup
                released = (cleanup.get("released") is True
                            and cleanup.get("release_ack") is True
                            and cleanup.get("unknown_release") is False)
                retired = cleanup.get("resources_retired") is True
                self.store.record_hyprland_recovery_assessment(
                    grant, state="fresh_target_required" if released and retired
                    else "operator_release_required", released=released,
                    resources_retired=retired)
                return self._public_session(grant)
            finally:
                backend.abort_native_recovery()
                if self._recoveries.get(session_id) is task:
                    self._recoveries.pop(session_id, None)

    async def acknowledge_legacy_recovery(self, context, session_id, generation, acknowledgment):
        """Explicit human attestation archives legacy uncertainty, not a clean claim."""
        await self._auth(context, emergency=True)
        if context.surface != "webui":
            raise ComputerError("operator_surface_required")
        grant = self.store.get_session(session_id)
        if ((grant.owner_id != context.owner_id and context.turn_id != "web-operator")
                or grant.host_id != context.host_id):
            raise ComputerError("not_found")
        if type(generation) is not int or grant.generation != generation:
            raise ComputerError("stale_generation")
        if acknowledgment != f"ACKNOWLEDGE UNVERIFIED CLEANUP {session_id}":
            raise ComputerError("explicit_acknowledgment_required")
        async with self._stop_locks.setdefault(session_id, asyncio.Lock()):
            if (
                session_id in self._live
                or self.store.runtime_descriptor(session_id) is not None
                or grant.state != "quarantined"
            ):
                raise ComputerError("legacy_acknowledgment_unavailable")
            await self._auth(context, emergency=True)
            grant = self.store.finish_recovery(
                grant,
                {
                    "status": "operator_acknowledged_unverified",
                    "reason": "legacy_runtime_identity_missing",
                },
                acknowledged=True,
            )
            return self._public_session(grant)

    async def operator_reconcile(self, context, session_id, generation, acknowledgment):
        """Explicit admin attestation frees admission, not a clean-release claim.

        This host-scoped emergency route can reconcile a stranded singleton after
        its owner has gone away. Production authorization binds an authenticated
        admin to this exact host. It cannot stop a live adapter or active session.
        """
        await self._auth(context, emergency=True)
        if context.surface != "webui" or context.turn_id != "web-operator":
            raise ComputerError("operator_surface_required")
        if acknowledgment != f"ACKNOWLEDGE UNVERIFIED CLEANUP {session_id}":
            raise ComputerError("explicit_acknowledgment_required")
        grant = self.store.get_session(session_id)
        if grant.host_id != context.host_id:
            raise ComputerError("not_found")
        if type(generation) is not int or grant.generation != generation:
            raise ComputerError("stale_generation")
        if session_id in self._live:
            return await self._operator_reconcile_live(context, grant)
        async with self._stop_locks.setdefault(session_id, asyncio.Lock()):
            grant = self.store.get_session(session_id)
            if grant.host_id != context.host_id:
                raise ComputerError("not_found")
            if type(generation) is not int or grant.generation != generation:
                raise ComputerError("stale_generation")
            if grant.state == "closed" and session_id not in self._live:
                grant = self.store.resolve_closed_local_recovery(grant)
                return self._public_session(grant)
            if (
                session_id in self._live
                or grant.state != "quarantined"
                or grant.environment != "existing_session"
            ):
                raise ComputerError("recovery_unavailable")
            descriptor = self.store.runtime_descriptor(session_id)
            if descriptor is None:
                raise ComputerError("runtime_identity_required")
            from .runtime.recovery import verify_reconciliation_prerequisites

            try:
                result = await _bounded(verify_reconciliation_prerequisites(descriptor), 3.0)
            except TimeoutError:
                result = {"status": "unknown", "reason": "inspection_timeout"}
            await self._auth(context, emergency=True)
            if result.get("status") == "attestation_eligible":
                result = {
                    "status": "operator_acknowledged_unverified",
                    "reason": "operator_verified_external_cleanup",
                    "operator_id": context.owner_id,
                    "recorded_processes_absent": True,
                    "prior_launch_pending": descriptor["launch_pending"],
                    "acknowledgment": acknowledgment,
                    "acknowledged_at": self.store.clock(),
                }
                grant = self.store.finish_recovery(grant, result, acknowledged=True)
            else:
                # Unexpected machine results cannot manufacture verified cleanup.
                grant = self.store.finish_recovery(
                    grant,
                    {"status": "unknown", "reason": result.get("reason", "inspection_unavailable")},
                )
            return self._public_session(grant)

    async def _auth(self, context, *, emergency=False):
        foreground(context)
        result = self.authorize(context)
        if inspect.isawaitable(result):
            result = await result
        if result is not True:
            raise ComputerError("not_found")
        if not self.enabled and not emergency:
            raise ComputerError("disabled")

    def _grant(self, context, inp, *, same_turn=True, generation=True, refresh_idle=True):
        sid = inp.get("session_id")
        grant = (
            self.store.get_session(sid)
            if isinstance(sid, str)
            else (self.store.find_session(context))
        )
        if grant is None:
            raise ComputerError("not_found")
        owned(context, grant, same_turn=same_turn)
        if generation and (
            type(inp.get("generation")) is not int or inp["generation"] != grant.generation
        ):
            raise ComputerError("stale_generation")
        # Only an authorized owner request with a validated generation refreshes
        # activity. Internal captures/auth probes and duplicate receipt reads do
        # not keep a task alive. Expired monotonic authority cannot be revived.
        live = self._live.get(grant.session_id)
        if refresh_idle and generation and grant.state in {"active", "paused"} and live is not None:
            if live.revoked:
                raise ComputerError("grant_revoked")
            if self.monotonic() >= live.deadline:
                raise ComputerError("task_expired")
            grant = self.store.refresh_idle(grant)
            if live.absolute_deadline is None:
                # Legacy/test live objects retain their original lifetime cap.
                live.absolute_deadline = live.deadline
            live.deadline = min(
                live.absolute_deadline, self.monotonic() + IDLE_TASK_SECONDS,
                self.monotonic() + max(0, grant.expires_at - self.store.clock()),
            )
        return grant

    def _active(self, grant):
        live = self._live.get(grant.session_id)
        if live is None or live.revoked:
            raise ComputerError("grant_revoked")
        current = self.store.get_session(grant.session_id)
        if not self.enabled or current.generation != grant.generation or current.state != "active":
            raise ComputerError("grant_revoked")
        if (self.monotonic() >= live.deadline
                or self.store.clock() >= current.expires_at
                or self.store.clock() >= current.created_at + MAX_TASK_SECONDS):
            raise ComputerError("task_expired")
        return live

    async def _deadline(self, sid, seconds):
        # No _actions lock: the independent stop/release path stays responsive.
        # Renewal does not cancel a watchdog that might already own cleanup.
        while True:
            live = self._live.get(sid)
            if live is None or live.revoked:
                return
            grant = self.store.get_session(sid)
            remaining = min(live.deadline - self.monotonic(),
                            grant.expires_at - self.store.clock(),
                            grant.created_at + MAX_TASK_SECONDS - self.store.clock())
            if remaining <= 0:
                break
            await asyncio.sleep(min(seconds, remaining))
        # A firing watchdog must not be cancelled/drained by the stop worker it
        # is about to await. Otherwise stop and timer join each other.
        if self._watchdogs.get(sid) is asyncio.current_task():
            self._watchdogs.pop(sid)
        await self._stop(sid, "cancelled")

    def _fence(self, sid):
        """Revoke live input/capture before any persistence or awaited cleanup."""
        self._turn_pauses.pop(sid, None)
        self._cancel_focus_recovery(sid)
        self._delivered_observations.pop(sid, None)
        live = self._live.get(sid)
        if live is not None:
            live.revoked = True
            live.observations.clear()

    def _cancel_focus_recovery(self, sid):
        live = self._live.get(sid)
        if live is not None and live.capabilities is not None \
                and live.capabilities.backend == "hyprland":
            self._hyprland_recovery_epochs[sid] = self._hyprland_recovery_epochs.get(sid, 0) + 1
            abort = getattr(live.backend, "abort_native_recovery", None)
            if callable(abort):
                abort()
        task = self._recoveries.get(sid)
        if task is not None and not task.done():
            _cancel_owned(task)

    @staticmethod
    def _hyprland_continuity_failure(live, error):
        """Only affirmative identity loss should enter native recovery."""
        from .runtime.hyprland_errors import HyprlandFailureCause, HyprlandFailureStage

        # Transport, parsing, settling and optional receiver proof failures
        # refuse the operation, but do not attest a restart. Unknown release
        # remains independently fenced by action and cleanup paths.
        if live.capabilities is None or live.capabilities.backend != "hyprland":
            return False
        code = error.code if isinstance(error, ComputerError) else (
            error.args[0] if isinstance(error, HyprlandScopeFailure) and error.args else None
        )
        if code in {
            "hyprland_provider_owner_changed", "hyprland_explicit_output_changed",
            "hyprland_process_changed", "hyprland_peer_mismatch",
            "hyprland_original_application_changed", "hyprland_compositor_exited",
            "hyprland_original_target_changed", "hyprland_scope_plugin_incarnation_changed",
        }:
            return True
        stage = getattr(error, "stage", None)
        cause = getattr(error, "cause", None)
        return (
            stage == HyprlandFailureStage.PROCESS
            and cause in {HyprlandFailureCause.MISSING, HyprlandFailureCause.CHANGED}
            or stage in {HyprlandFailureStage.SOCKET, HyprlandFailureStage.PEER}
            and cause in {HyprlandFailureCause.CHANGED, HyprlandFailureCause.MISMATCH}
        )

    async def _quarantine_hyprland(self, grant, live, *, phase):
        """Durably preserve task intent, never native authority or replay rights."""
        if callable(getattr(live.backend, "recover_native_authority", None)):
            return await self._recover_hyprland_native(grant, live, phase=phase)
        self._fence(grant.session_id)
        self._selection_bindings.clear()
        if live.task_context is not None:
            live.task_context.invalidate(phase)
        # Surface handles, output ids, observations and application identity
        # cannot cross this boundary. Descriptive hints are not attestations.
        snapshot = {
            "generation": grant.generation,
            "consent_generation": grant.consent_generation,
            "task_hints": (dict(live.task_context.hints) if live.task_context else {}),
            "authorizes_input": False,
        }
        try:
            pending = self.store.get_recovery_pending(grant.session_id)
            if pending is None or pending.phase not in {
                "unknown_release", "native_continuity_lost"
            }:
                self.store.begin_hyprland_reconciliation(
                    grant, phase=phase, reason=phase, old_grant=snapshot,
                )
        finally:
            # Failed persistence still requires native revocation. Cleanup
            # cannot promote unknown release into permission for another task.
            await self._stop(grant.session_id, "quarantined")

    async def _recover_hyprland_native(self, grant, live: LiveSession, *, phase):
        """One durable native recovery transaction, never an interrupted input replay."""
        from .runtime.hyprland_recovery import HyprlandRecoveryResult

        sid = grant.session_id
        self._fence(sid)
        epoch = self._hyprland_recovery_epochs.get(sid, 0)
        self._selection_bindings.clear()
        if live.task_context is not None:
            live.task_context.invalidate(phase)
        hints = dict(live.task_context.hints) if live.task_context else {}
        command_id = uuid.uuid4().hex
        snapshot = {"generation": grant.generation,
                    "consent_generation": grant.consent_generation,
                    "task_hints": hints, "authorizes_input": False,
                    "recovery_command_id": command_id}
        outputs = self.store.hyprland_output_grants(sid, limit=1)
        original = self._hyprland_bindings.get(sid)
        handoff = bool(phase != "unknown_release" and outputs
                       and grant.state in {"active", "paused"}
                       and self._no_input_pending(sid))
        # No native reconciliation call before the command identifier is durable.
        try:
            if handoff:
                fenced = self.store.begin_hyprland_handoff(
                    grant, old_grant_id=outputs[0].grant_id,
                    recovery_generation=grant.generation + 1, stop_epoch=grant.generation,
                    recovery_command_id=command_id, task_hints=hints)
            else:
                fenced = self.store.begin_hyprland_reconciliation(
                    grant, phase=phase, reason=phase, old_grant=snapshot)
        except BaseException:
            await self._stop(sid, "quarantined")
            raise
        task = _own_task(asyncio.create_task(live.backend.recover_native_authority(
            consent_generation=fenced.consent_generation, command_id=command_id)))
        self._recoveries[sid] = task
        self._hyprland_preparations[sid] = (live, live.backend, fenced.generation, epoch)
        result = None
        try:
            result = await _bounded(task, 22)
            context = self._hyprland_contexts.get(sid)
            if context is None:
                raise ComputerError("hyprland_recovery_authority_unavailable")
            await self._auth(context)
            current = self.store.get_session(sid)
            if (current != fenced or self._live.get(sid) is not live or not self.enabled
                    or self._hyprland_recovery_epochs.get(sid, 0) != epoch):
                raise ComputerError("grant_revoked")
            if self.monotonic() >= live.deadline or self.store.clock() >= fenced.expires_at:
                raise ComputerError("task_expired")
            if type(result) is not HyprlandRecoveryResult:
                raise ComputerError("hyprland_recovery_evidence_invalid")
            cleanup = result.cleanup
            qualified = result.runtime_qualified is True
            if (type(result.runtime_qualified) is not bool or type(cleanup) is not dict
                    or (qualified and (
                        result.state != "fresh_target_required" or result.binding is not None
                        or result.receiver_release_verified is not False
                        or result.original_outcome != "outcome_unknown"
                        or cleanup.get("resources_retired") is not True
                        or cleanup.get("guardian_process_reaped") is not True
                        or cleanup.get("scope_connection_closed") is not True
                        or cleanup.get("local_resources_closed") is not True
                        or cleanup.get("released") is not False
                        or cleanup.get("release_ack") is not False
                        or cleanup.get("unknown_release") is not True
                        or cleanup.get("receiver_release_verified") is not False
                        or cleanup.get("retirement_basis") != "native_resource_absence"
                        or type(cleanup.get("retirement_evidence")) is not dict))
                    or (not qualified and (
                        "retirement_evidence" in cleanup
                        or cleanup.get("retirement_basis") == "native_resource_absence"))):
                raise ComputerError("hyprland_recovery_evidence_invalid")
            released = (type(cleanup) is dict and cleanup.get("released") is True
                        and cleanup.get("release_ack") is True
                        and cleanup.get("unknown_release") is False)
            retired = (type(cleanup) is dict and cleanup.get("resources_retired") is True
                       and cleanup.get("guardian_process_reaped") is True
                       and cleanup.get("scope_connection_closed") is True)
            identity_keys = {"plugin_epoch", "window_id", "compositor_digest"}
            exact_target = (
                type(original) is dict and type(result.binding) is dict
                and all(type(original.get(k)) is str and original[k]
                        and result.binding.get(k) == original[k] for k in identity_keys)
                and original.get("application_identity")
                == result.binding.get("application_identity")
            )
            if (handoff and result.state == "ready_for_replan" and released and retired
                    and exact_target and self._no_input_pending(sid)):
                certificate = {
                    "stopped": True, "released": True, "applications_preserved": True,
                    "input_revoked": True, "capture_revoked": True,
                    "owned_devices": "hyprland_owned_connections_closed",
                    "hyprland_owned_connections_closed": True, "receiver_release_verified": False,
                }
                self.store.record_cleanup(sid, certificate, clean=True)
                binding = result.binding
                assert binding is not None
                self.store.advance_hyprland_output_grant(
                    fenced, old_grant_id=outputs[0].grant_id,
                    output_name=binding["output_name"], source_id=binding["source_id"],
                    application_identity=binding["application_identity"], activate=True,
                    commit_native=lambda: live.backend.commit_native_recovery(
                        consent_generation=fenced.consent_generation))
                # No await between durable CAS, final native fence and activation.
                self._hyprland_bindings[sid] = deepcopy(binding)
                live.capabilities = live.backend.capabilities
                live.revoked = False
                return
            if handoff:
                snapshot.update(generation=fenced.generation,
                                consent_generation=fenced.consent_generation)
                fenced = self.store.begin_hyprland_reconciliation(
                    fenced, phase=phase, reason=phase, old_grant=snapshot)
            if result.state == "ready_for_replan":
                # The old-owner certificate says nothing about the suspended
                # replacement guardian allocated during a rejected preparation.
                released = retired = False
            self.store.record_hyprland_recovery_assessment(
                fenced, state=("fresh_target_required" if qualified or released and retired
                               else "operator_release_required"),
                released=released, resources_retired=retired,
                runtime_qualified=qualified, recovery_generation=fenced.generation,
                retirement_evidence=cleanup.get("retirement_evidence"))
            if (qualified or retired or cleanup.get("local_resources_closed") is True) \
                    and result.state != "ready_for_replan":
                self._live.pop(sid, None)
                timer = self._watchdogs.pop(sid, None)
                if timer is not None:
                    _cancel_owned(timer)
        finally:
            self._hyprland_preparations.pop(sid, None)
            if self._recoveries.get(sid) is task:
                self._recoveries.pop(sid, None)
            # A cancelled/failed prepare never leaves a resumable paused grant.
            if live.revoked:
                abort = getattr(live.backend, "abort_native_recovery", None)
                if callable(abort):
                    abort()
            current = self.store.get_session(sid)
            if (live.revoked and current.generation == fenced.generation
                    and current.state in {"paused", "active"}):
                snapshot.update(generation=current.generation,
                                consent_generation=current.consent_generation)
                self.store.begin_hyprland_reconciliation(
                    current, phase=phase, reason=phase, old_grant=snapshot)

    def _pending_reconciliation(self, grant):
        pending = self.store.get_recovery_pending(grant.session_id)
        if pending is None or pending.phase not in {"unknown_release", "native_continuity_lost"}:
            return None
        return {
            "phase": pending.phase,
            "reason": pending.reason,
            "required": grant.state not in {"closed", "cancelled"},
            "task_hints": deepcopy(pending.old_grant.get("task_hints", {})),
            "authorizes_input": False,
            "replay_allowed": False,
            "next_action": (
                "inventory_then_start_with_recovery_session_id_and_fresh_target"
                if (self.store.recovery_status(grant.session_id) or {}).get("status")
                == "fresh_target_required"
                else "operator_reconcile_then_fresh_target_and_new_session"
            ),
            "receiver_release_verified": False,
        }

    @staticmethod
    def _recovery_enabled(live):
        """A narrow Hyprland seam, never a generic callback binder."""
        backend = live.backend
        return (
            live.capabilities is not None
            and live.capabilities.backend == "hyprland"
            and live.capabilities.platform == "wayland"
            and getattr(backend, "recovery_supported", False) is True
            and callable(getattr(backend, "recover_focus", None))
        )

    def _no_input_pending(self, session_id, *, reserved_only=frozenset()):
        with self.store.lock:
            rows = self.store.db.execute(
                "SELECT action_id FROM receipts WHERE session_id=? AND status='pending'",
                (session_id,),
            ).fetchall()
        # Only a serialized in-memory sequence may exempt its reserved envelope
        # and never-attempted suffix. Unknown/attempted work is never exempted.
        return all(row[0] in reserved_only for row in rows)

    async def _recover_focus(self, context, grant, live, expected_application):
        """Refocus the selected Hyprland target before dispatch, never replay input.

        The caller owns ``_actions`` for this entire method. That makes each
        no-pending-receipt check a controller-action serialization point, not a
        promise across the native await below; recovery work can still appear
        while the backend is awaiting, so it is checked again before a recovered
        binding can be used.
        """
        if not self._recovery_enabled(live) or not self._no_input_pending(grant.session_id):
            return False
        live.observations.clear()
        self._delivered_observations.pop(grant.session_id, None)
        for attempt in range(_HYPRLAND_RECOVERY_ATTEMPTS):
            # This is deliberately a known-no-input path. A pending durable
            # receipt has an unknown outcome until its normal cleanup path says
            # otherwise; focus retries must not turn it into a harmless wait.
            if not self._no_input_pending(grant.session_id):
                return False
            await self._auth(context)
            self._active(grant)

            async def recover():
                return await live.backend.recover_focus(expected_application, context=context)

            task = _own_task(asyncio.create_task(recover()))
            self._recoveries[grant.session_id] = task
            try:
                recovered = await _bounded(task, FRAME_FRESH_SECONDS)
            finally:
                if self._recoveries.get(grant.session_id) is task:
                    self._recoveries.pop(grant.session_id, None)
            if recovered is True:
                await self._auth(context)
                self._active(grant)
                # A pending receipt is never a reason to create a fresh binding
                # or to continue toward input. The pre-await check cannot prove
                # that fact after the native focus operation yielded.
                return self._no_input_pending(grant.session_id)
            if attempt + 1 < _HYPRLAND_RECOVERY_ATTEMPTS:
                # Keep the quiet/backoff wait cancellable through the same
                # recovery fence. Otherwise pause/stop could only be noticed
                # after this timer, leaving a needless self-resume window.
                backoff = _own_task(
                    asyncio.create_task(
                        asyncio.sleep(_HYPRLAND_RECOVERY_BACKOFF_SECONDS * (attempt + 1))
                    )
                )
                self._recoveries[grant.session_id] = backoff
                try:
                    await backoff
                finally:
                    if self._recoveries.get(grant.session_id) is backoff:
                        self._recoveries.pop(grant.session_id, None)
                # Pause/stop/cancel revoke the grant and make this raise rather
                # than silently rearming recovery.
                await self._auth(context)
                self._active(grant)
        return False

    def _observation_response(self, live, grant, obs, image, hints=None):
        desktop = getattr(live.backend, "desktop_map", None)
        windows = desktop() if callable(desktop) else None
        result = {
            **obs.public(),
            **({"window_map": windows} if windows is not None else {}),
            "image_bytes": image,
            **self._input_status(live, grant),
            "focus_available": self._focus_available(live, grant, obs),
            "task_context": self._task_context(live, hints),
            "sources": (
                live.backend.sources() if callable(getattr(live.backend, "sources", None)) else []
            ),
            "backend_capabilities": (
                live.capabilities.public() if live.capabilities is not None else None
            ),
        }
        if (grant.platform == "x11" and grant.environment == "existing_session"
                and obs.frame_metadata is not None and obs.frame_metadata.crop is not None):
            result["return_to_overview"] = {
                "session_id": grant.session_id,
                "generation": grant.generation,
                "source_id": obs.source.source_id,
            }
        return result

    async def _stop(self, sid, state):
        self._fence(sid)
        # Transport/turn cancellation must not cancel cleanup or its durable
        # receipt. A distinct request still gets its serialized retry after an
        # earlier failure; joining the same failed receipt would regress Close.
        task = self._stops.get(sid)
        if task is not None and not task.done():
            try:
                await asyncio.shield(task)
            except Exception:
                # A distinct explicit request still owns a cleanup retry after
                # the previous worker's failure. Caller cancellation propagates.
                pass
        task = _own_task(asyncio.create_task(self._stop_serialized(sid, state)))
        self._stops[sid] = task

        def forget(completed):
            if self._stops.get(sid) is completed:
                self._stops.pop(sid)
            self._prune_caches()

        task.add_done_callback(forget)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Cleanup keeps its strong owner even if this caller is cancelled
            # again, or the worker cannot finish inside the settlement budget.
            await _settle_owned(task)
            raise

    async def _stop_serialized(self, sid, state):
        async with self._stop_locks.setdefault(sid, asyncio.Lock()):
            try:
                current = self.store.get_session(sid)
            except Exception:
                if sid in self._live:
                    return await self._stop_owned(sid, state)
                raise ComputerError("cleanup_persistence_failed") from None
            if current.state in {"closed", "cancelled"} and sid not in self._live:
                return self._public_session(current)
            return await self._stop_owned(sid, state)

    async def _stop_owned(self, sid, state):
        self._fence(sid)
        persistence_failed = False
        try:
            if state in {"closed", "cancelled"}:
                self.store.cancel_hyprland_continuation(sid)
            pending = self.store.get_recovery_pending(sid)
            if pending is not None:
                # Unknown/future phases cannot opt out of reconciliation by
                # failing an allowlist test. Only an explicit operator resolves.
                state = "quarantined"
            grant = self.store.set_state(sid, "quarantined", revoke=True)
        except Exception:
            # Disk/SQLite failure is not permission to leave native authority
            # attached. Keep the fenced adapter for a later explicit cleanup retry.
            persistence_failed = True
            grant = None
        timer = self._watchdogs.pop(sid, None)
        if timer and timer is not asyncio.current_task():
            _cancel_owned(timer)
            await _settle_owned(timer)
        live = self._live.get(sid)
        if live is None:
            if persistence_failed:
                raise ComputerError("cleanup_persistence_failed") from None
            return self._public_session(grant)
        result = None
        try:
            # Attached adapters revoke their own devices only, never stop session apps.
            if live.capabilities is None:
                raise ComputerError("backend_capabilities_unknown")
            operation = (
                live.backend.detach
                if live.capabilities.environment == "existing_session"
                else live.backend.stop
            )
            timeout = (
                ATTACHED_STOP_TIMEOUT_SECONDS
                if live.capabilities.environment == "existing_session"
                else STOP_TIMEOUT_SECONDS
            )
            if (
                live.capabilities.environment == "existing_session"
                and live.capabilities.platform == "x11"
            ):
                timeout = max(timeout, 20)
            result = await _bounded(operation(), timeout)
            clean = isinstance(result, dict) and result.get("stopped") is True
            if clean and live.capabilities.environment == "existing_session":
                device_state = result.get("owned_devices")
                no_devices = (
                    device_state == "not_created"
                    and getattr(live.backend, "creates_devices", None) is False
                )
                portal_devices = (
                    live.capabilities.platform == "wayland"
                    and device_state == "portal_owned_connections_closed"
                    and result.get("portal_session_closed") is True
                    and result.get("ei_connection_closed") is True
                )
                hyprland_devices = (
                    live.capabilities.platform == "wayland"
                    and live.capabilities.backend == "hyprland"
                    and device_state == "hyprland_owned_connections_closed"
                    and result.get("hyprland_owned_connections_closed") is True
                    and result.get("receiver_release_verified") is False
                )
                clean = (
                    result.get("released") is True
                    and result.get("applications_preserved") is True
                    and result.get("input_revoked") is True
                    and result.get("capture_revoked") is True
                    and (
                        (
                            device_state == "removed"
                            and all(
                                result.get(key) is True
                                for key in (
                                    "physical_slaves_restored",
                                    "no_inflight_input",
                                    "no_active_grabs",
                                    "owned_masters_removed",
                                )
                            )
                        )
                        or no_devices
                        or portal_devices
                        or hyprland_devices
                    )
                )
        except (Exception, asyncio.CancelledError):
            clean = False
        # Commit the cleanup evidence BEFORE dropping the live adapter. Inactive
        # retained devices must not become indistinguishable from actual removal.
        try:
            self.store.record_cleanup(sid, result, clean=clean)
            certificate = self.store.cleanup(sid)
            clean = clean and certificate is not None and certificate["complete"] is True
            if clean and not persistence_failed:
                grant = self.store.set_state(sid, state)
                self._live.pop(sid, None)
        except Exception:
            persistence_failed = True
        if persistence_failed:
            # No fabricated durable state/cleanup success. Live authority stays
            # fenced even when the stored row still says active or paused.
            raise ComputerError("cleanup_persistence_failed") from None
        return self._public_session(grant)

    async def set_enabled(self, enabled: bool):
        self.enabled = bool(enabled)
        if not self.enabled:
            await asyncio.gather(*(self._stop(sid, "cancelled") for sid in tuple(self._live)))

    async def close(self):
        await self.set_enabled(False)
        self._selection_bindings.clear()
        self._prune_caches()

    async def finish_turn(self, context: RequestContext, *, completed: bool = True):
        """Release this turn's owned desktop, never a later turn's session."""
        # Revoked input permission cannot prevent trusted transport-owned cleanup.
        # This method never creates authority and is not a model tool operation.
        foreground(context)
        grant = self.store.find_session(context)
        if (
            grant is not None
            and grant.turn_id == context.turn_id
            and grant.state in {"starting", "active", "paused", "quarantined"}
        ):
            owned(context, grant)
            if not completed:
                return await self._stop(grant.session_id, "cancelled")
            live = self._live.get(grant.session_id)
            x11 = (grant.platform == "x11" and grant.environment == "existing_session"
                   and live is not None and callable(getattr(live.backend, "resume", None)))
            if (
                live is not None and not live.revoked
                and live.capabilities is not None
                and (live.capabilities.backend == "hyprland" or x11)
                and grant.state in {"active", "paused"}
                and self.monotonic() < live.deadline
                and self.store.clock() < grant.expires_at
                and self.store.get_recovery_pending(grant.session_id) is None
                and self._no_input_pending(grant.session_id)
            ):
                # A Discord completion boundary is not compositor death or
                # cancellation. Release owned input, retain only paused task
                # identity. Never turn an explicit pause into automatic consent.
                if x11 and grant.state == "paused":
                    return self._public_session(grant)
                if (grant.state == "paused"
                        and getattr(live.backend, "normal_resume_retryable", False) is True):
                    return self._public_session(grant)
                result = await self._pause(grant.session_id)
                current = self.store.get_session(grant.session_id)
                if (x11 and current.state == "paused" and current.turn_id == context.turn_id
                        and current.generation == grant.generation + 1
                        and self._live.get(grant.session_id) is live and not live.revoked
                        and self._no_input_pending(grant.session_id)
                        and self.store.get_recovery_pending(grant.session_id) is None):
                    self._turn_pauses[grant.session_id] = (current.generation, context.surface)
                    result = self._public_session(current)
                return result
            return await self._stop(grant.session_id, "cancelled")
        return None

    async def resume_turn(self, context: RequestContext, *, session_id=None):
        """Renew a clean X11 turn pause and return pixels, never dispatch a plan.

        Only an authenticated visual computer invocation calls this. Ordinary
        conversation/status never rearms capture. Old coordinates and action IDs
        are deliberately not passed through this boundary.
        """
        foreground(context)
        grant = self.store.find_session(context)
        if grant is None or (session_id is not None and session_id != grant.session_id):
            return None
        owned(context, grant, same_turn=False)
        live = self._live.get(grant.session_id)
        if (grant.turn_id == context.turn_id or grant.state != "paused"
                or grant.platform != "x11" or grant.environment != "existing_session"
                or self._turn_pauses.get(grant.session_id) != (grant.generation, context.surface)
                or live is None or live.revoked
                or self.store.get_recovery_pending(grant.session_id) is not None
                or not self._no_input_pending(grant.session_id)):
            return None
        await self._auth(context)
        result = await self.session(context, {
            "operation": "resume", "session_id": grant.session_id, "generation": grant.generation,
        })
        result.update(turn_resumed=True, requested_action_dispatched=False,
                      next_action="inspect_returned_view_and_replan", replay_permitted=False)
        return result

    def _public_session(self, grant):
        live = self._live.get(grant.session_id)
        capabilities = live.capabilities if live is not None else None
        result = {
            **grant.public(),
            "backend_capabilities": (capabilities.public() if capabilities is not None else None),
            "cleanup": self.store.cleanup(grant.session_id),
            "recovery": self.store.recovery_status(grant.session_id),
        }
        if (grant.state == "paused" and grant.session_id in self._turn_pauses
                and self._turn_pauses[grant.session_id][0] == grant.generation):
            result["continuity"] = {
                "reason": "turn_end_pause",
                "next_action": "same_owner_channel_visual_request_resumes_with_fresh_view",
                "replay_permitted": False,
            }
        profile = (
            application_profile(grant.app, platform=grant.platform, environment=grant.environment)
            if grant.environment == "isolated"
            else None
        )
        if profile is not None:
            result["application_profile"] = profile
        pending = self._pending_reconciliation(grant)
        if pending is not None:
            result["native_reconciliation"] = pending
            result.update(input_supported=False, input_readiness="inactive",
                          input_blocker="fresh_target_and_renewed_consent_required")
        if live is not None:
            from .admission import InputAdmission

            provenance = getattr(live.backend, "application_provenance", None)
            if isinstance(provenance, dict):
                result["application_provenance"] = deepcopy(provenance)
            admission = getattr(live.backend, "input_admission", None)
            if type(admission) is InputAdmission:
                result["input_admission"] = admission.public()
            sources = getattr(live.backend, "sources", None)
            if callable(sources):
                result["sources"] = sources()
            supported = getattr(live.backend, "input_supported", None)
            if type(supported) is bool:
                result["input_supported"] = supported
            result.update(self._input_status(live, grant))
            limits = getattr(live.backend, "input_limits", None)
            if isinstance(limits, dict):
                result["input_limits"] = deepcopy(limits)
        return result

    @staticmethod
    def _model_observation_seconds(live, default=DELIVERED_GROUNDING_SECONDS):
        """Model reasoning budget only, never capture freshness or native leases."""
        if live.capabilities is not None and live.capabilities.backend == "hyprland":
            value = getattr(live.backend, "observation_valid_seconds", None)
            # Trusted backend policy, bounded defensively; bool/NaN/inf are invalid.
            if (type(value) is int or type(value) is float) and 0 < value <= 300:
                return value
        return default

    def _input_status(self, live, grant):
        limits = getattr(live.backend, "input_limits", {})
        if live.revoked:
            return {
                "input_supported": False,
                "input_readiness": "inactive",
                "input_blocker": "grant_revoked",
                "input_limits": deepcopy(limits),
            }
        readiness = getattr(live.backend, "input_readiness", None)
        if not isinstance(readiness, str):
            return {"input_limits": deepcopy(limits)}
        supported = getattr(live.backend, "input_supported", False) is True
        blocker = getattr(live.backend, "input_blocker", None)
        if grant.state != "active":
            supported, readiness, blocker = False, "inactive", "session_not_active"
        elif (
            not live.observations
            or not 0
            <= self.monotonic() - next(reversed(live.observations.values())).captured_at
            <= self._model_observation_seconds(live, FRAME_FRESH_SECONDS)
        ):
            supported, readiness, blocker = (
                False,
                "observation_required",
                "fresh_observation_required",
            )
        return {
            "input_supported": supported,
            "input_readiness": readiness,
            "input_blocker": blocker,
            "input_limits": deepcopy(limits),
        }

    @timed_capture
    async def session(self, context: RequestContext, inp: dict) -> dict:
        """Attach non-dispatch evidence only before lifecycle, cleanup or input steps."""
        from .error_guidance import InputBoundaryError

        boundary: dict[str, bool | str] = {"dispatched": False, "state": "unstarted"}
        try:
            return await self._session(context, inp, boundary)
        except ComputerError as exc:
            if boundary["dispatched"] or isinstance(exc, InputBoundaryError):
                raise
            raise InputBoundaryError(
                exc.code, execution={"injected": False, "sent": False},
                state=str(boundary["state"]),
            ) from exc

    async def _session(self, context: RequestContext, inp: dict, boundary) -> dict:
        exact_keys(
            inp,
            {
                "operation",
                "session_id",
                "generation",
                "app",
                "name",
                "target_id",
                "output_id",
                "candidate_epoch",
                "recovery_session_id",
                "recovery_generation",
            },
            {"operation"},
        )
        operation = inp["operation"]
        await self._auth(context, emergency=operation in {"stop", "cancel", "close", "status"})
        self._prune_caches()
        if operation == "inventory_targets":
            exact_keys(inp, {"operation"}, {"operation"})
            backend = self.backend_factory(None)
            if inspect.isawaitable(backend):
                backend = await backend
            capabilities = getattr(backend, "capabilities", None)
            inventory = getattr(backend, "inventory_targets", None)
            if (
                type(capabilities) is not BackendCapabilities
                or capabilities.backend != "hyprland"
                or not callable(inventory)
            ):
                await self._close_inventory_backend(backend)
                # Inventory is a Hyprland-only selection operation. On X11 (and
                # other backends without this operation), this is a capability
                # mismatch, not an input/release incident: no dispatch occurred.
                # Keep the response structured so the caller can select the
                # ordinary session-start/observe path without terminal guidance.
                backend_name = (
                    capabilities.backend or capabilities.platform
                    if isinstance(capabilities, BackendCapabilities)
                    else "unknown"
                )
                return {
                    "status": "unsupported_operation",
                    "backend": backend_name,
                    "operation": "inventory_targets",
                    "dispatch": "none",
                    "supported_next_step": "start",
                }
            try:
                from .runtime.hyprland_discovery import HyprlandDiscoveryError

                try:
                    result = await inventory()
                except HyprlandDiscoveryError as exc:
                    # Discovery rejected a request, not a session or input transition.
                    raise ComputerError(exc.code) from None
                await self._auth(context)
                if (
                    type(result) is not dict
                    or type(result.get("candidate_epoch")) is not int
                    or result["candidate_epoch"] < 1
                    or type(result.get("candidates")) is not list
                ):
                    raise ComputerError("target_inventory_unavailable")
                epoch = "e1-" + uuid.uuid4().hex
                targets = {}
                public = []
                for candidate in result["candidates"]:
                    if (
                        type(candidate) is not dict
                        or type(candidate.get("id")) is not str
                        or type(candidate.get("label")) is not str
                        or type(candidate.get("output_id")) is not str
                    ):
                        raise ComputerError("target_inventory_unavailable")
                    target_id = "t1-" + uuid.uuid4().hex
                    targets[target_id] = {
                        "native_target_id": candidate["id"],
                        "output_id": candidate["output_id"],
                    }
                    # Hyprland-only private evidence survives disposal of this
                    # observational backend. Never serialize it in public rows.
                    export_proof = getattr(backend, "export_selection_proof", None)
                    if callable(export_proof):
                        targets[target_id]["selection_proof"] = export_proof(candidate["id"])
                    public.append(
                        {
                            "target_id": target_id,
                            "label": candidate["label"],
                            "output_id": candidate["output_id"],
                            **({"output_name": candidate["output_name"]}
                               if isinstance(candidate.get("output_name"), str) else {}),
                        }
                    )
                self._selection_bindings[epoch] = {
                    "owner_id": context.owner_id,
                    "host_id": context.host_id,
                    "turn_id": context.turn_id,
                    "channel_id": context.channel_id,
                    "surface": context.surface,
                    "expires_at": self.monotonic() + SELECTION_BINDING_SECONDS,
                    "native_epoch": result["candidate_epoch"],
                    "targets": targets,
                }
                return {"candidate_epoch": epoch, "candidates": public}
            finally:
                await self._close_inventory_backend(backend)
        if operation == "start":
            exact_keys(
                inp,
                {"operation", "app", "target_id", "output_id", "candidate_epoch",
                 "recovery_session_id", "recovery_generation"},
                {"operation"},
            )
            # Some model/tool transports materialize omitted optional schema
            # fields as null or blank strings. Treat only those unambiguous
            # absence sentinels as omitted. Zero, false, nonblank strings and
            # every other supplied value still reach strict validation below.
            # This must not turn a partial recovery pair or malformed target
            # selection into an ordinary start request.
            inp = {
                key: value
                for key, value in inp.items()
                if key not in {
                    "target_id", "output_id", "candidate_epoch",
                    "recovery_session_id", "recovery_generation",
                }
                or not (value is None or (isinstance(value, str) and not value.strip()))
            }
            app = inp.get("app")
            if app is not None and (not isinstance(app, str) or not 1 <= len(app) <= 96):
                raise ComputerError("unsupported_app")
            backend = self.backend_factory(app)
            if inspect.isawaitable(backend):
                backend = await backend
            capabilities = getattr(backend, "capabilities", None)
            if type(capabilities) is not BackendCapabilities:
                raise ComputerError("backend_capabilities_unknown")
            if capabilities.environment == "isolated" and app is None:
                raise ComputerError("isolated_app_required")
            if capabilities.environment == "existing_session":
                if app is not None:
                    raise ComputerError(
                        "isolated_request_conflicts_with_existing_session: app requests an "
                        "isolated launch; select the isolated environment, or omit app "
                        "to explicitly attach"
                    )
                supported = getattr(backend, "input_supported", None)
                if type(supported) is not bool:
                    raise ComputerError("attachment_unavailable")
                if supported:
                    input_eligible(capabilities)
            selected = {
                key: inp[key] for key in ("target_id", "output_id", "candidate_epoch") if key in inp
            }
            if selected and capabilities.backend != "hyprland":
                raise ComputerError("target_selection_unsupported")
            recovery_id = inp.get("recovery_session_id")
            if "recovery_session_id" in inp or "recovery_generation" in inp:
                if (type(recovery_id) is not str or not recovery_id
                        or type(inp.get("recovery_generation")) is not int
                        or not selected or capabilities.backend != "hyprland"
                        or capabilities.environment != "existing_session"):
                    raise ComputerError("hyprland_fresh_target_required")
                if recovery_id in self._live:
                    raise ComputerError("hyprland_reconciliation_required")
            if selected and set(selected) not in (
                {"target_id", "candidate_epoch"},
                {"target_id", "output_id", "candidate_epoch"},
            ):
                raise ComputerError("target_selection_invalid")
            if selected:
                if any(
                    type(value) is not str or not 1 <= len(value) <= 128
                    for value in selected.values()
                ):
                    raise ComputerError("target_selection_invalid")
                selected, selection_proof = self._selection_binding(
                    context, selected, with_proof=True
                )
            boundary["dispatched"] = True
            grant = self.store.create_session(
                context,
                app,
                platform=capabilities.platform,
                environment=capabilities.environment,
                backend=capabilities.backend or "",
                **({"recovery_session_id": recovery_id,
                    "recovery_generation": inp["recovery_generation"]} if recovery_id else {}),
            )
            start_phase = "prepare_runtime"
            try:
                self._live[grant.session_id] = LiveSession(
                    backend, self.monotonic() + IDLE_TASK_SECONDS, capabilities=capabilities,
                    absolute_deadline=self.monotonic() + MAX_TASK_SECONDS,
                )
                if capabilities.backend == "hyprland":
                    self._hyprland_contexts[grant.session_id] = context
                if recovery_id:
                    lineage = self.store.hyprland_task_lineage(grant.session_id)
                    assert lineage is not None
                    self._live[grant.session_id].task_context = TaskContext(
                        hints=dict(lineage["task_hints"]), state="unverified",
                        reason="explicit_fresh_target")
                self._prepare_runtime(grant, backend)
                # Wayland portal consent is interactive. Only this fixed backend
                # family gets a longer startup window; input leases stay two seconds.
                timeout = (
                    WAYLAND_START_TIMEOUT_SECONDS if capabilities.platform == "wayland" else 20
                )
                start_phase = "backend_start"
                await _bounded(
                    backend.start(
                        grant.session_id, selection=selected, selection_proof=selection_proof
                    )
                    if selected
                    else backend.start(grant.session_id),
                    timeout,
                )
                start_phase = "validate_attachment"
                measured = getattr(backend, "capabilities", None)
                if type(measured) is not BackendCapabilities or (
                    measured.platform,
                    measured.environment,
                ) != (capabilities.platform, capabilities.environment):
                    raise ComputerError("backend_capabilities_changed")
                if getattr(backend, "input_supported", False) is True:
                    input_eligible(measured)
                live = self._live.get(grant.session_id)
                if live is None or live.revoked:
                    raise ComputerError("grant_revoked")
                live.capabilities = measured
                await self._auth(context)
                current = self.store.get_session(grant.session_id)
                if (
                    current.generation != grant.generation
                    or current.state != "starting"
                    or live.revoked
                ):
                    raise ComputerError("grant_revoked")
                start_phase = "persist_handoff"
                self._record_hyprland_start_grant(grant, live)
                grant = self.store.set_state(grant.session_id, "active")
                self._watchdogs[grant.session_id] = _own_task(
                    asyncio.create_task(self._deadline(grant.session_id, IDLE_TASK_SECONDS))
                )
                start_phase = "initial_capture"
                async with self._actions:
                    initial_obs, initial_image = await self._capture(grant, window_map=True)
            except (Exception, asyncio.CancelledError) as exc:
                # Native errors can contain owner secrets: log no messages,
                # traceback source lines, values, or locals.
                frames: list[str] = []
                tb = exc.__traceback__
                while tb is not None and len(frames) < 12:
                    frames.append(tb.tb_frame.f_code.co_name[:64])
                    tb = tb.tb_next
                from .error_guidance import exception_reason
                reason = exception_reason(exc)
                _TASK_LOG.warning("computer start failed phase=%s reason=%s type=%s frames=%s",
                                  start_phase, reason, type(exc).__name__[:64], frames)
                retryable_capture = reason in {
                    "hyprland_fresh_observation_required",
                    "hyprland_capture_settle_budget_exhausted",
                    "hyprland_snapshot_capacity", "hyprland_observation_changed",
                    "hyprland_observation_expired", "stale_observation",
                    "geometry_changed", "hyprland_focus_changed",
                    "hyprland_focus_outside_source",
                    "hyprland_capture_scope_changed",
                    "hyprland_scope_unknown_locked_or_stale",
                    "hyprland_native_focus_not_confirmed", "human_focus_changed",
                    "input_focus_unavailable",
                }
                live = self._live.get(grant.session_id)
                if (start_phase == "initial_capture" and retryable_capture
                        and capabilities.backend == "hyprland"
                        and live is not None and not live.revoked
                        and not self._hyprland_continuity_failure(live, exc)):
                    current = self.store.get_session(grant.session_id)
                    if (current.state == "active"
                            and current.generation == grant.generation
                            and current.consent_generation == grant.consent_generation
                            and self._no_input_pending(grant.session_id)
                            and self.store.get_recovery_pending(grant.session_id) is None):
                        # Start returns no pixels. Keep the coherent attachment,
                        # but require explicit observe; never retain usable input.
                        live.observations.clear()
                        self._delivered_observations.pop(grant.session_id, None)
                        if live.task_context is not None:
                            live.task_context.invalidate("initial_capture")
                        result = self._public_session(current)
                        result.update({"reason": reason, "start_phase": start_phase,
                                       "observation_required": True,
                                       "next_action": "observe_fresh",
                                       "replay_permitted": False})
                        return result
                await self._stop(grant.session_id, "cancelled")
                if isinstance(exc, asyncio.CancelledError):
                    raise
                from .admission import InputAdmissionError

                if type(exc) is InputAdmissionError:
                    raise exc from None
                if capabilities.backend == "hyprland" and isinstance(
                        exc, (ComputerError, HyprlandScopeFailure)):
                    raise ComputerError(f"{reason}: start_phase={start_phase}") from None
                raise ComputerError("start_unavailable") from None
            result = self._public_session(self.store.get_session(grant.session_id))
            if grant.platform == "x11" and grant.environment == "existing_session":
                result.update(self._observation_response(live, grant, initial_obs, initial_image))
            return result
        if operation not in {
            "status",
            "stop",
            "cancel",
            "close",
            "pause",
            "resume",
            "export",
            "reconcile",
        }:
            raise ComputerError("unsupported_operation")
        exact_keys(
            inp,
            {"operation", "session_id", "generation"}
            | ({"name"} if operation == "export" else set()),
        )
        grant = self._grant(
            context, inp, same_turn=False, generation=operation in {"resume", "export", "reconcile"}
        )
        boundary["state"] = grant.state
        if operation == "status":
            return self._public_session(grant)
        if operation in {"stop", "cancel", "close"}:
            if grant.state in {"cancelled", "closed"} and grant.session_id not in self._live:
                return self._public_session(grant)
            boundary["dispatched"] = True
            return await self._stop(
                grant.session_id, "closed" if operation == "close" else "cancelled"
            )
        if operation == "pause":
            boundary["dispatched"] = True
            return await self._pause(grant.session_id)
        if operation == "resume":
            if grant.state != "paused" or grant.session_id not in self._live:
                raise ComputerError("resume_unavailable")
            if (self.store.get_recovery_pending(grant.session_id) is not None
                    or not self._no_input_pending(grant.session_id)):
                raise ComputerError("input_outcome_unknown")
            live = self._live[grant.session_id]
            if live.revoked:
                raise ComputerError("resume_unavailable")
            if self.monotonic() >= live.deadline or self.store.clock() >= grant.expires_at:
                raise ComputerError("task_expired")
            async with self._actions:
                await self._auth(context)
                current = self.store.get_session(grant.session_id)
                if (
                    current.generation != grant.generation
                    or current.state != "paused"
                    or live.revoked
                ):
                    raise ComputerError("grant_revoked")
                if self.monotonic() >= live.deadline or self.store.clock() >= current.expires_at:
                    raise ComputerError("task_expired")
                grant = self.store.set_state(
                    grant.session_id, "paused", revoke=True, turn_id=context.turn_id
                )
                self._turn_pauses.pop(grant.session_id, None)
                if live.capabilities is not None and live.capabilities.backend == "hyprland":
                    # Publish the authorized turn together with its durable
                    # rebind, before any capture can trigger native recovery.
                    self._hyprland_contexts[grant.session_id] = context
                live.observations.clear()
                self._delivered_observations.pop(grant.session_id, None)
                self._x11_focus_candidates.pop(grant.session_id, None)
                resume = getattr(live.backend, "resume", None)
                if resume is None:
                    raise ComputerError("resume_unavailable")
                timeout = (
                    WAYLAND_START_TIMEOUT_SECONDS
                    if grant.platform == "wayland"
                    else ATTACHED_STOP_TIMEOUT_SECONDS
                    if grant.environment == "existing_session"
                    else STOP_TIMEOUT_SECONDS
                )
                # Re-arming input has its own rollback/stop path below.
                boundary["dispatched"] = True
                try:
                    await _bounded(resume(consent_generation=grant.consent_generation), timeout)
                    measured = getattr(live.backend, "capabilities", None)
                    if type(measured) is not BackendCapabilities or (
                        measured.platform,
                        measured.environment,
                    ) != (grant.platform, grant.environment):
                        raise ComputerError("backend_capabilities_changed")
                    if getattr(live.backend, "input_supported", False) is True:
                        input_eligible(measured)
                    live.capabilities = measured
                    await self._auth(context)
                    current = self.store.get_session(grant.session_id)
                    if (
                        current.generation != grant.generation
                        or current.state != "paused"
                        or live.revoked
                    ):
                        raise ComputerError("grant_revoked")
                    grant = self.store.set_state(grant.session_id, "active")
                    obs, image = await self._capture(grant, acknowledge_modal=True, window_map=True)
                    live.modal_identity = obs.modal
                except (Exception, asyncio.CancelledError) as exc:
                    if self._hyprland_continuity_failure(live, exc):
                        self._hyprland_contexts[grant.session_id] = context
                        await self._quarantine_hyprland(
                            grant, live, phase="native_continuity_lost")
                        raise ComputerError("hyprland_fresh_observation_required") from None
                    if (
                        not isinstance(exc, asyncio.CancelledError)
                        and live.capabilities is not None
                        and live.capabilities.backend == "hyprland"
                        and self.store.get_session(grant.session_id) == grant
                        and grant.state == "active"
                        and not live.revoked
                    ):
                        # Rearm succeeded, but its first observation did not.
                        # No user action was sent here. Explicitly pause and
                        # require the backend's clean release receipt rather
                        # than cancelling an otherwise continuous drawing.
                        await self._pause(grant.session_id)
                        grant = self.store.get_session(grant.session_id)
                    if (
                        not isinstance(exc, asyncio.CancelledError)
                        and live.capabilities is not None
                        and live.capabilities.backend == "hyprland"
                        and getattr(live.backend, "normal_resume_retryable", False) is True
                        and self.store.get_session(grant.session_id) == grant
                        and grant.state == "paused"
                        and not live.revoked
                    ):
                        # Rollback proved owned input released and helpers closed.
                        # Keep the NEW paused grant, never replay the failed resume.
                        live.observations.clear()
                        self._delivered_observations.pop(grant.session_id, None)
                        from .error_guidance import InputBoundaryError

                        raise InputBoundaryError(
                            "hyprland_resume_retryable",
                            execution={"injected": False, "sent": False, "released": True,
                                       "release_basis": "confirmed_resume_rollback"},
                            state=grant.state,
                        ) from None
                    await self._stop(grant.session_id, "cancelled")
                    raise
                result = self._public_session(self.store.get_session(grant.session_id))
                if grant.platform == "x11" and grant.environment == "existing_session":
                    result.update(self._observation_response(live, grant, obs, image))
                return result
        if operation == "reconcile":
            # Owner reconciliation can release input; observe owns its own boundary.
            boundary["dispatched"] = True
            if grant.state in {"quarantined", "closed"} and grant.session_id not in self._live:
                return await self.reconcile_hyprland_owner(
                    context, grant.session_id, grant.generation)
            return await self.observe(
                context, {"session_id": grant.session_id, "generation": grant.generation}
            )
        name = inp.get("name")
        if not isinstance(name, str):
            raise ComputerError("invalid_export_name")
        name = self.store.validate_name(name)
        async with self._actions:
            live = self._active(grant)
            content = await _bounded(live.backend.export(name), 5)
            self._active(grant)
            await self._auth(context)
            artifact = self.store.put_evidence(grant.session_id, content, kind="export", name=name)
        _, metadata = self.store.read_evidence(context, artifact)
        return {"artifact_id": artifact, "name": name, "expires_at": metadata["expires_at"]}

    async def _pause(self, sid):
        self._turn_pauses.pop(sid, None)
        current = self.store.get_session(sid)
        if current.state not in {"active", "starting", "paused"}:
            raise ComputerError("grant_revoked")
        try:
            self.store.set_state(sid, "paused", revoke=True)
        except Exception:
            # Pause is revocation too. A failed durable pause must still release
            # native authority rather than leave the old active grant usable.
            await self._stop(sid, "cancelled")
            raise ComputerError("cleanup_persistence_failed") from None
        live = self._live.get(sid)
        if live is None:
            return self._public_session(self.store.set_state(sid, "quarantined"))
        live.observations.clear()
        self._delivered_observations.pop(sid, None)
        self._x11_focus_candidates.pop(sid, None)
        if live.task_context is not None:
            live.task_context.invalidate("session_paused")
        pause = getattr(live.backend, "pause", None)
        if pause is None:
            return await self._stop(sid, "cancelled")
        try:
            # Recovery may be between native focus calls. Cancel before the
            # first pause backend await; durable pause revocation above remains
            # in force if cancellation cleanup cannot prove its final send.
            self._cancel_focus_recovery(sid)
            timeout = (
                ATTACHED_STOP_TIMEOUT_SECONDS
                if live.capabilities is not None
                and live.capabilities.environment == "existing_session"
                else STOP_TIMEOUT_SECONDS
            )
            result = await _bounded(pause(), timeout)
            if not isinstance(result, dict) or result.get("released") is not True:
                return await self._stop(sid, "cancelled")
        except (Exception, asyncio.CancelledError):
            return await self._stop(sid, "cancelled")
        return self._public_session(self.store.get_session(sid))

    async def _capture(self, grant, **kwargs):
        started = time.perf_counter()
        try:
            return await self._capture_impl(grant, **kwargs)
        finally:
            _timing("capture", started)

    async def _capture_impl(self, grant, *, acknowledge_modal=False, crop=None, window_map=False,
                            strict_binding=False, boundary=None, post_release_action=None,
                            detail_base=None):
        from .vision import FrameCrop, FrameMetadata, _validate_png

        live = self._active(grant)
        # The private adapter captures synchronously for each request. This is
        # a conservative lower bound, not a fabricated source/arrival timestamp.
        captured = self.monotonic()
        request = {"crop": crop} if crop is not None else {}
        try:
            capture = (
                getattr(live.backend, "observe_sequence", live.backend.observe)
                if strict_binding
                else live.backend.observe
            )
            take_frame = getattr(live.backend, "take_post_release_frame", None)
            if window_map and grant.platform == "x11" and grant.environment == "existing_session":
                capture = getattr(live.backend, "observe_with_map", capture)
            if post_release_action is not None and callable(take_frame):
                capture = take_frame
                request["action"] = post_release_action
            if detail_base is not None:
                capture = live.backend.observe_detail
                request.update(
                    source=detail_base.source, window_binding=detail_base.recovery_binding
                )
            raw = await _bounded(capture(**request), 5)
        except (ComputerError, TimeoutError, ConnectionError, HyprlandScopeFailure) as exc:
            # Failed capture never authorizes reuse of an older frame.
            live.observations.clear()
            self._delivered_observations.pop(grant.session_id, None)
            if self._hyprland_continuity_failure(live, exc):
                if boundary is not None:
                    # Quarantine cleanup may release input.
                    boundary["dispatched"] = True
                await self._quarantine_hyprland(grant, live, phase="native_continuity_lost")
                if self.store.get_session(grant.session_id).state == "active":
                    raise ComputerError("hyprland_recovered_fresh_observation_required") from None
                raise ComputerError("hyprland_fresh_target_required") from None
            if not isinstance(exc, ComputerError):
                if live.capabilities is not None and live.capabilities.backend == "hyprland":
                    raise ComputerError("hyprland_fresh_observation_required") from None
                raise
            if exc.code in {
                "display_asleep",
                "topology_changed",
                "stale_source_binding",
                "capture_revoked",
                "portal_closed",
            }:
                live.observations.clear()
                self._delivered_observations.pop(grant.session_id, None)
                if live.task_context is not None:
                    live.task_context.invalidate(exc.code)
            raise
        self._active(grant)
        if type(raw) is not BackendObservation:
            raise ComputerError("neutral_observation_required")
        if raw.captured_at is not None:
            # Reuse must preserve capture provenance, not mint a fresh timestamp.
            captured = raw.captured_at
        if not 0 <= self.monotonic() - captured <= FRAME_FRESH_SECONDS:
            raise ComputerError("stale_observation")
        if crop is not None and raw.crop != tuple(
            crop[key] for key in ("x", "y", "width", "height")
        ):
            raise ComputerError("capture_crop_mismatch")
        if detail_base is not None and (raw.crop is None or raw.source != detail_base.source):
            raise ComputerError("stale_source_binding")
        if raw.scope.consent_generation != grant.consent_generation:
            raise ComputerError("stale_capture_consent")
        if raw.width * raw.height > FRAME_MAX_PIXELS:
            raise ComputerError("delivered_image_too_large")
        oid = uuid.uuid4().hex
        metadata = FrameMetadata(
            observation_id=oid,
            session_id=grant.session_id,
            generation=grant.generation,
            captured_monotonic_ns=max(1, int(captured * 1_000_000_000)),
            source_id=raw.source.source_id,
            source_revision=raw.source.source_revision,
            consent_generation=raw.scope.consent_generation,
            source_width=raw.source.pixel_width,
            source_height=raw.source.pixel_height,
            width=raw.width,
            height=raw.height,
            kind="crop" if raw.crop is not None else "full",
            crop=FrameCrop(*raw.crop) if raw.crop is not None else None,
            rotation=raw.rotation,
            resize_scale=raw.resize_scale,
            resize_rounding=raw.resize_rounding,
            raster_version=raw.raster_version,
        )
        if metadata.delivered_to_source != raw.delivered_to_source:
            raise ComputerError("capture_render_mapping_mismatch")
        _validate_png(raw.image_bytes, metadata)
        with measure("evidence_write"):
            evidence = self.store.put_evidence(grant.session_id, raw.image_bytes, kind="frame")
        binding = getattr(live.backend, "recovery_binding", None)
        recovery_binding = (
            deepcopy(binding()) if grant.platform == "x11"
            and grant.environment == "existing_session" and callable(binding) else None
        )
        obs = Observation(
            oid,
            grant.session_id,
            grant.generation,
            captured,
            raw.width,
            raw.height,
            raw.source,
            raw.scope,
            raw.delivered_to_source,
            raw.focused,
            raw.modal,
            evidence,
            hashlib.sha256(raw.image_bytes).hexdigest(),
            metadata,
            raw.modal_kind,
            raw.accessibility,
            recovery_binding,
        )
        live.observations.clear()
        live.observations[obs.observation_id] = obs
        focus_candidate = getattr(live.backend, "focus_candidate_token", None)
        candidate = focus_candidate() if callable(focus_candidate) else None
        if inspect.isawaitable(candidate):
            candidate = await candidate
        if (grant.environment == "existing_session" and grant.platform == "x11"
                and obs.modal is None and candidate is not None):
            self._x11_focus_candidates[grant.session_id] = (obs.observation_id, candidate)
        else:
            self._x11_focus_candidates.pop(grant.session_id, None)
        if live.task_context is None:
            live.task_context = TaskContext()
        if live.task_context.last_view_id is not None and not raw.focused:
            live.task_context.invalidate("human_focus_changed")
        live.task_context.captured(obs)
        provenance = getattr(live.backend, "application_provenance", None)
        if isinstance(provenance, dict):
            # Already canonical, path-free identity. Titles are deliberately not
            # persisted in this descriptive context or used to choose a target.
            live.task_context.identify({
                key: provenance[key]
                for key in ("pid", "start_ticks", "exe_basename")
                if key in provenance
            })
        if acknowledge_modal:
            live.modal_identity = obs.modal
        return obs, raw.image_bytes

    @timed_capture
    async def observe(self, context, inp):
        """Attach non-dispatch evidence only before recovery or cleanup can act."""
        from .error_guidance import InputBoundaryError

        boundary: dict[str, bool | str] = {"dispatched": False, "state": "unstarted"}
        try:
            return await self._observe(context, inp, boundary)
        except ComputerError as exc:
            if boundary["dispatched"] or isinstance(exc, InputBoundaryError):
                raise
            raise InputBoundaryError(
                exc.code, execution={"injected": False, "sent": False},
                state=str(boundary["state"]),
            ) from exc

    async def _observe(self, context, inp, boundary):
        exact_keys(
            inp,
            {"session_id", "generation", "source_id", "crop", "detail", "task_context",
             "image_detail"},
            {"session_id", "generation"},
        )
        image_detail = inp.get("image_detail", "auto")
        if type(image_detail) is not str or image_detail not in ("auto", "high"):
            raise ComputerError("invalid_arguments")
        hints = context_arguments(inp["task_context"]) if "task_context" in inp else None
        crop = inp.get("crop")
        if "crop" in inp:
            crop = crop_arguments(crop)
        detail = None
        if "detail" in inp:
            detail = inp["detail"]
            exact_keys(detail, {"observation_id", "region", "preset"}, {"observation_id"})
            if (("region" in detail) == ("preset" in detail) or {"crop", "source_id"} & inp.keys()
                    or ("preset" in detail and detail["preset"] != "focused_window")
                    or type(detail["observation_id"]) is not str
                    or not 1 <= len(detail["observation_id"]) <= 96):
                raise ComputerError("invalid_arguments")
        await self._auth(context)
        grant = self._grant(context, inp)
        boundary["state"] = grant.state
        async with self._actions:
            live = self._active(grant)
            if (hints is not None and live.capabilities is not None
                    and live.capabilities.backend == "hyprland"):
                self._task_context(live, hints)
                self.store.persist_hyprland_task(grant, dict(live.task_context.hints))
            detail_base = None
            if detail is not None:
                detail_base, crop = self._detail_request(live, grant, detail)
                self._delivered_observations.pop(grant.session_id, None)
            elif "source_id" in inp:
                source_id = inp["source_id"]
                if not isinstance(source_id, str) or not 1 <= len(source_id) <= 128:
                    raise ComputerError("invalid_source_selection")
                live = self._active(grant)
                select = getattr(live.backend, "select_source", None)
                if not callable(select):
                    raise ComputerError("source_selection_unavailable")
                self._delivered_observations.pop(grant.session_id, None)
                live.observations.clear()
                await _bounded(select(source_id), FRAME_FRESH_SECONDS)
                self._active(grant)
                await self._auth(context)
            else:
                live = self._active(grant)
                follow = getattr(live.backend, "follow_focus", None)
                if callable(follow):
                    self._delivered_observations.pop(grant.session_id, None)
                    live.observations.clear()
                    await _bounded(follow(), FRAME_FRESH_SECONDS)
                    self._active(grant)
                    await self._auth(context)
            try:
                obs, image = await self._capture(
                    grant, crop=crop, boundary=boundary, window_map=True, detail_base=detail_base
                )
            except ComputerError as exc:
                # A requested observation can be the first proof that a human
                # changed focus or the scoped native geometry. With no action
                # pending, Hyprland may revalidate its existing selected
                # candidate and produce entirely fresh pixels. It never adopts
                # a different output/application or resumes input.
                live = self._live.get(grant.session_id)
                recover = (
                    detail is None
                    and grant.environment == "existing_session"
                    and live is not None
                    and exc.code in {"stale_source_binding", "input_focus_unavailable"}
                    and self._no_input_pending(grant.session_id)
                )
                if recover and live is not None and self._recovery_enabled(live):
                    # Native focus recovery may send input; do not claim otherwise.
                    boundary["dispatched"] = True
                if recover and live is not None and await self._recover_focus(
                    context,
                    grant,
                    live,
                    getattr(live.backend, "application_provenance", None),
                ):
                    await self._auth(context)
                    self._active(grant)
                    obs, image = await self._capture(grant, crop=crop, boundary=boundary)
                else:
                    raise
            await self._auth(context)
            self._active(grant)
            if not 0 <= self.monotonic() - obs.captured_at <= FRAME_FRESH_SECONDS:
                raise ComputerError("stale_observation")
        live = self._active(grant)
        response = self._observation_response(live, grant, obs, image, hints)
        if image_detail == "high":
            response["image_detail"] = "high"
        return response

    def _detail_request(self, live, grant, detail):
        if (grant.platform != "x11" or grant.environment != "existing_session"
                or not callable(getattr(live.backend, "observe_detail", None))):
            raise ComputerError("unsupported_operation")
        oid = detail["observation_id"]
        base = live.observations.get(oid)
        if (base is None or self._delivered_observations.get(grant.session_id) != oid
                or not 0 <= self.monotonic() - base.captured_at
                <= self._model_observation_seconds(live)):
            raise ComputerError("stale_observation")
        if "preset" in detail:
            if base.recovery_binding is None:
                raise ComputerError("detail_focused_window_unavailable")
            return base, None
        region = crop_arguments(detail["region"], width=base.width, height=base.height)
        keys = ("x", "y", "width", "height")
        try:
            rect = delivered_crop_to_source(
                tuple(region[key] for key in keys), base.delivered_to_source,
                (base.width, base.height), (base.source.pixel_width, base.source.pixel_height),
            )
        except GeometryError as exc:
            raise ComputerError("invalid_bounds") from exc
        return base, dict(zip(keys, rect, strict=True))

    async def validate_observation_delivery(self, context, metadata, digest):
        """Recheck live ownership, generation, freshness and exact pixels at delivery."""
        await self._auth(context)
        grant = self._grant(
            context, {"session_id": metadata.session_id, "generation": metadata.generation},
            refresh_idle=False,
        )
        live = self._active(grant)
        obs = live.observations.get(metadata.observation_id)
        if (
            obs is None
            or obs.frame_metadata != metadata
            or obs.image_sha256 != digest
            or not 0 <= self.monotonic() - obs.captured_at <= FRAME_FRESH_SECONDS
            or self._delivered_observations.get(grant.session_id) == obs.observation_id
        ):
            raise ComputerError("stale_observation")
        self._delivered_observations[grant.session_id] = obs.observation_id
        if live.task_context is not None:
            live.task_context.delivered(obs.observation_id)

    async def _dispatch_action(self, live, payload, budget):
        """Bound native dispatch first. Optional reads get only the unspent budget."""
        started = time.perf_counter()
        deadline = min(live.deadline, self.monotonic() + budget)
        dispatch = getattr(live.backend, "dispatch_action", None)
        try:
            if callable(dispatch):
                raw, verify = await _bounded(dispatch(payload), budget)
            else:
                raw, verify = await _bounded(live.backend.act(payload), budget), None
        finally:
            _timing("backend_dispatch_release_verify", started)
        self._note_input(live, raw)
        return raw, verify, deadline

    async def _verify_action(self, verify, deadline):
        remaining = deadline - self.monotonic()
        if remaining <= 0:
            raise TimeoutError
        started = time.perf_counter()
        try:
            return await _bounded(verify(), remaining)
        finally:
            _timing("backend_dispatch_release_verify", started)

    @staticmethod
    def _note_input(live, raw):
        """Input that may have reached the target owns the next capture's changes."""
        if live.task_context is not None and not (
            type(raw) is dict and raw.get("injected") is False
        ):
            live.task_context.acted()

    @staticmethod
    def _note_interruption(live, result):
        """An interrupted or unknown outcome may have changed the UI under the notes."""
        if live.task_context is None or result.get("status") not in {"interrupted", "unknown"}:
            return
        diagnostics = result.get("diagnostics")
        reason = diagnostics.get("reason") if type(diagnostics) is dict else None
        live.task_context.invalidate(reason or result.get("reason") or "action_interrupted")

    @staticmethod
    def _task_context(live, hints=None):
        if live.task_context is None:
            live.task_context = TaskContext()
        if hints is not None:
            live.task_context.describe(hints, delivered_observation_id=None)
        return live.task_context.public()

    async def validate_action_binding(self, grant, observation_id):
        return await self._validate_action_binding(grant, observation_id)

    def _focus_available(self, live, grant, obs):
        return bool(
            grant.state == "active"
            and grant.environment == "existing_session"
            and grant.platform == "x11"
            and obs.modal is None
            and callable(getattr(live.backend, "focus_acquire", None))
            and self._x11_focus_candidates.get(grant.session_id, (None,))[0]
            == obs.observation_id
            and 0 <= self.monotonic() - obs.captured_at
            <= self._model_observation_seconds(live)
        )

    def _finish_action(self, capabilities, session_id, action_id, result):
        """Keep backend-qualified release facts in durable ordinary-turn receipts.

        Derive disclosure from the trusted selected backend, never native prose.
        Other backends retain their existing receipt contract byte-for-byte.
        """
        # The admitted action owns this immutable snapshot. Concurrent cleanup
        # can remove _live before settlement, but must not erase its provenance.
        if capabilities is not None and capabilities.backend == "hyprland":
            execution = result.get("execution", {})
            release_basis = result.pop("release_basis", None)
            result["input_safety"] = {
                "backend": "hyprland",
                "guarantee": "best_effort",
                "release_basis": (
                    "not_required_no_input_sent"
                    if execution.get("injected") is False and execution.get("released") is True
                    else "guardian_ledger_drained"
                    if execution.get("released") is True
                    and release_basis == "guardian_ledger_drained"
                    else "cooperative_native_ack"
                    if execution.get("released") is True
                    else "unconfirmed"
                ),
                "receiver_release_verified": False,
                "limitations": capabilities.public()["limitations"],
                "recovery": (
                    "start_fresh_session_and_reconcile_no_replay"
                    if result.get("verification", {}).get("next_action")
                    == "start_fresh_session_and_reconcile"
                    else
                    "fresh_observation_and_replan_no_replay"
                    if execution.get("released") is True
                    else "operator_release_all_then_close_and_start_new_session"
                ),
            }
        timings = _ACTION_TIMINGS.get()
        if timings is not None:
            result.setdefault("verification", {})["phase_timings_ms"] = {
                key: round(max(0.0, value), 3) for key, value in timings.items()
                if key != "started"
            }
            result["verification"]["phase_timings_ms"]["total"] = round(
                (time.perf_counter() - timings["started"]) * 1000, 3
            )
            publish(result["verification"])
        return self.store.finish_action(session_id, action_id, result)

    def _operator_grant(self, context, *, lifecycle=False, session_id=None, generation=None):
        if context.surface != "webui" or (lifecycle and context.turn_id != "web-operator"):
            raise ComputerError("operator_surface_required")
        with self.store.lock:
            # Any host administrator sees and controls every session on this host,
            # whoever started it (Aaron, 2026-11-01).
            if context.turn_id == "web-operator":
                row = self.store.db.execute(
                    "SELECT session_id FROM sessions WHERE host_id=? "
                    + ("AND session_id=? " if session_id is not None else "")
                    + "ORDER BY CASE WHEN state IN ('starting','active','paused','quarantined') "
                    "THEN 0 ELSE 1 END, created_at DESC LIMIT 1",
                    (context.host_id, session_id) if session_id is not None
                    else (context.host_id,),
                ).fetchone()
            else:
                row = self.store.db.execute(
                    "SELECT session_id FROM sessions WHERE owner_id=? AND host_id=? "
                    "ORDER BY created_at DESC LIMIT 1",
                    (context.owner_id, context.host_id),
                ).fetchone()
        if row is None:
            raise ComputerError("not_found")
        grant = self.store.get_session(row[0])
        if session_id is not None and grant.session_id != session_id:
            raise ComputerError("not_found")
        if generation is not None and (
                type(generation) is not int or grant.generation != generation):
            raise ComputerError("stale_generation")
        return grant

    @staticmethod
    def _operator_session_summary(grant):
        summary = {
            "session_id": grant.session_id, "owner_id": grant.owner_id,
            "state": grant.state, "session_generation": grant.generation,
        }
        try:
            summary["started_at"] = datetime.fromtimestamp(grant.created_at, UTC).isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            # Optional metadata must not block access to lifecycle controls.
            pass
        profile = application_profile(grant.app, platform=grant.platform,
                                      environment=grant.environment)
        if profile is not None:
            summary["app"] = profile["id"]
        return summary

    async def operator_session(self, context, operation, *, session_id=None, generation=None):
        if operation not in {"status", "pause", "stop", "cancel", "close"}:
            raise ComputerError("unsupported_operation")
        await self._auth(context, emergency=operation != "pause")
        if context.surface != "webui":
            raise ComputerError("operator_surface_required")
        grant = self._operator_grant(context, lifecycle=operation in {"status", "stop"},
                                     session_id=session_id, generation=generation)
        if operation == "status":
            result = self._public_session(grant)
            summary = self._operator_session_summary(grant)
            if "started_at" in summary:
                result["started_at"] = summary["started_at"]
            # Reuse the existing grant snapshot. No topology query or capture.
            # A pending Hyprland output can appear as a zero-dimension placeholder.
            sources = result.get("sources")
            if (grant.state in {"active", "paused"} and isinstance(sources, list) and sources
                    and all(isinstance(source, dict) and all(
                        type(source.get(key)) is int and source[key] > 0
                        for key in ("width", "height")) for source in sources)):
                result["monitor_count"] = len(sources)
            with self.store.lock:
                rows = self.store.db.execute(
                    "SELECT session_id FROM sessions WHERE host_id=? "
                    "ORDER BY CASE WHEN state IN ('starting','active','paused','quarantined') "
                    "THEN 0 ELSE 1 END, created_at DESC LIMIT 100", (context.host_id,),
                ).fetchall()
            return {**result, "owner_id": grant.owner_id, "sessions": [
                self._operator_session_summary(self.store.get_session(row[0])) for row in rows]}
        if operation == "pause":
            return await self._pause(grant.session_id)
        result = await self._stop(
            grant.session_id, "closed" if operation == "close" else "cancelled")
        await self._auth(context, emergency=True)
        return result

    async def operator_release_owned_input(self, context, session_id, generation):
        """Emergency Hyprland release, never an action or generic tool operation."""
        await self._auth(context, emergency=True)
        grant = self._operator_grant(context)
        if grant.session_id != session_id:
            raise ComputerError("not_found")
        if grant.generation != generation:
            raise ComputerError("stale_generation")
        live = self._live.get(session_id)
        if (
            live is None
            or live.capabilities is None
            or live.capabilities.backend != "hyprland"
            or live.capabilities.platform != "wayland"
        ):
            raise ComputerError("hyprland_recovery_unavailable")
        recovery = getattr(live.backend, "recover_owned_input", None)
        if not callable(recovery):
            raise ComputerError("hyprland_recovery_unavailable")
        # Revoke before awaiting recovery, even with an action in flight. Never
        # acquire the action lock first: the native recovery closes input.
        self._fence(session_id)
        try:
            pending = self.store.get_recovery_pending(session_id)
            # Keep the durable incident fence while native release is in flight.
            # A successful ledger release may resolve unknown_release below,
            # but cannot resolve a wrong-target/native-continuity incident.
            state = (
                "quarantined" if pending is not None or grant.state == "quarantined" else "paused"
            )
            fenced_grant = self.store.set_state(session_id, state, revoke=True)
        except BaseException:
            await self._stop(session_id, "cancelled")
            raise
        live.observations.clear()
        self._delivered_observations.pop(session_id, None)
        if live.task_context is not None:
            live.task_context.invalidate("operator_release_owned_input")
        try:
            receipt = await _bounded(recovery(), ATTACHED_STOP_TIMEOUT_SECONDS)
            if (
                not isinstance(receipt, dict)
                or receipt.get("input_revoked") is not True
                or receipt.get("capture_revoked") is not True
            ):
                raise ComputerError("hyprland_recovery_unavailable")
        except BaseException:
            await self._stop(session_id, "cancelled")
            raise
        await self._auth(context, emergency=True)
        if (
            receipt.get("released") is True
            and pending is not None
            and pending.phase == "unknown_release"
        ):
            self.store.finish_emergency_ledger_release(fenced_grant, pending)
        elif receipt.get("released") is not True:
            self.store.set_state(session_id, "quarantined")
        return {
            **self._public_session(self.store.get_session(session_id)),
            "owned_input_recovery": {
                "released": receipt.get("released") is True,
                "receiver_release_verified": False,
                "input_revoked": True,
                "capture_revoked": True,
                "renewed_consent_required": True,
            },
        }

    async def operator_observe(self, context, *, session_id=None, generation=None):
        """The selected session exactly, as Pause/Stop; a closed one is refused, never replaced."""
        await self._auth(context)
        grant = self._operator_grant(context, session_id=session_id, generation=generation)
        async with self._actions:
            obs, image = await self._capture(grant)
            await self._auth(context)
            self._active(grant)
            if not 0 <= self.monotonic() - obs.captured_at <= FRAME_FRESH_SECONDS:
                raise ComputerError("stale_observation")
        return {**obs.public(), "image_bytes": image}

    async def read_evidence(self, context, evidence_id):
        await self._auth(context)
        if context.surface != "webui":
            raise ComputerError("operator_surface_required")
        operator = context.turn_id == "web-operator"  # any owner's session, as in _operator_grant
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT s.* FROM sessions s JOIN evidence e USING(session_id) "
                "WHERE evidence_id=? AND host_id=?" + ("" if operator else " AND owner_id=?"),
                (evidence_id, context.host_id) + (() if operator else (context.owner_id,)),
            ).fetchone()
        if row is None:
            raise ComputerError("evidence_unavailable")
        storage_context = RequestContext(
            row["owner_id"], row["channel_id"], context.turn_id, context.host_id, surface="webui"
        )
        content, metadata = self.store.read_evidence(storage_context, evidence_id)
        await self._auth(context)
        return content, metadata

    async def operator_export(self, context, name, *, session_id=None, generation=None):
        await self._auth(context)
        grant = self._operator_grant(context, session_id=session_id, generation=generation)
        name = self.store.validate_name(name)
        async with self._actions:
            live = self._active(grant)
            content = await _bounded(live.backend.export(name), 5)
            self._active(grant)
            await self._auth(context)
            artifact = self.store.put_evidence(grant.session_id, content, kind="export", name=name)
        _, metadata = await self.read_evidence(context, artifact)
        return {"artifact_id": artifact, "name": name, "expires_at": metadata["expires_at"]}

    async def _validate_action_binding(self, grant, observation_id):
        """No input: compare full source geometry/consent/focus against fresh capture."""
        live = self._active(grant)
        obs = live.observations.get(observation_id)
        if (
            obs is None
            or not 0 <= self.monotonic() - obs.captured_at <= self._model_observation_seconds(live)
        ):
            raise ComputerError("stale_observation")
        observation_input(grant, live, obs)
        crop = (
            asdict(obs.frame_metadata.crop)
            if obs.frame_metadata is not None and obs.frame_metadata.crop is not None
            else None
        )
        current, _ = await self._capture(grant, crop=crop)
        now = self.monotonic()
        if (
            not 0 <= now - obs.captured_at <= self._model_observation_seconds(live)
            or not 0 <= now - current.captured_at <= FRAME_FRESH_SECONDS
        ):
            raise ComputerError("stale_observation")
        if (current.geometry != obs.geometry
                or self._x11_recovery_available(grant, live, obs)
                and not live.backend.recovery_matches(obs.recovery_binding)
                # The observed dialog lost focus to a non-dialog: route to exact
                # recovery. A new dialog keeps its existing modal refusal.
                or obs.modal is not None and current.modal is None
                and self._x11_recovery_available(grant, live, obs, modal=True)):
            raise ComputerError("stale_source_binding")
        observation_input(grant, live, current)
        return current

    @staticmethod
    def _x11_recovery_available(grant, live, original, *, modal=False):
        """modal=True admits the backend's exact same-process dialog binding.

        Only focus-loss recovery passes it. Staleness checks between observe
        and act keep their non-modal scope, so dialogs gain no new refusals.
        """
        return bool(
            grant.platform == "x11" and grant.environment == "existing_session"
            and original.recovery_binding is not None
            and (modal or original.modal is None)
            and callable(getattr(live.backend, "recover_target", None))
            and callable(getattr(live.backend, "recovery_matches", None))
        )

    async def _prepare_x11_recovery(self, context, grant, original, *, reserved_only=frozenset(),
                                    max_wait=40.0):
        """One cancellable pre-input recovery. Never retries an attempted action.

        Snapshot epochs can change while enduring native identity does not. Only
        exact geometry is admitted here; movement/resize and new dialogs return a view.
        """
        live = self._active(grant)
        if not self._x11_recovery_available(grant, live, original, modal=True):
            raise ComputerError("x11_recovery_unavailable")
        if not self._no_input_pending(grant.session_id, reserved_only=reserved_only):
            raise ComputerError("input_outcome_unknown")
        started = time.perf_counter()
        info: dict = {"status": "recovered", "focus_requested": False, "attempts": 0}
        try:
            await self._auth(context)
            self._active(grant)
            task = _own_task(asyncio.create_task(
                live.backend.recover_target(original.recovery_binding)
            ))
            self._recoveries[grant.session_id] = task
            try:
                info = await _bounded(task, min(max_wait, live.deadline - self.monotonic()))
            except (TimeoutError, asyncio.CancelledError):
                # A timed-out WM worker may still own an activation request.
                # Fence and drain the adapter before another action can run.
                await self._stop(grant.session_id, "cancelled")
                raise
            except Exception:
                # The worker has settled, but no recovery proof was returned.
                # No requested input ran; deliver fresh evidence, never continue.
                info = {"status": "unavailable", "focus_requested": None, "attempts": None}
            finally:
                if self._recoveries.get(grant.session_id) is task:
                    self._recoveries.pop(grant.session_id, None)
            await self._auth(context)
            self._active(grant)
            if not self._no_input_pending(grant.session_id, reserved_only=reserved_only):
                raise ComputerError("input_outcome_unknown")
            # A crop can become invalid on resize. Deliver the whole source in
            # that case rather than granting coordinates against a changed crop.
            crop = (asdict(original.frame_metadata.crop)
                    if original.frame_metadata and original.frame_metadata.crop else None)
            try:
                current, image = await self._capture(grant, crop=crop, strict_binding=True)
            except ComputerError as exc:
                if crop is None or exc.code not in {
                    "invalid_bounds", "invalid_source_crop", "invalid_observation_crop"
                }:
                    raise
                current, image = await self._capture(grant, strict_binding=True)
            await self._auth(context)
            self._active(grant)
            safe_info = {
                "status": info.get("status") if type(info) is dict else "unavailable",
                "focus_requested": info.get("focus_requested")
                if type(info) is dict and type(info.get("focus_requested")) is bool else None,
                "attempts": min(2, max(0, info.get("attempts", 0)))
                if type(info) is dict and type(info.get("attempts", 0)) is int else None,
            }
            if safe_info["status"] not in {"recovered", "user_active", "target_changed"}:
                safe_info["status"] = "unavailable"
            native_timings = info.get("phase_timings_ms") if type(info) is dict else None
            if type(native_timings) is dict:
                safe_info["phase_timings_ms"] = {
                    key: round(value, 3) for key, value in native_timings.items()
                    if key in {"quiet_ms", "activation_ms", "proof_ms", "total_ms"}
                    and type(value) in {int, float} and 0 <= value <= 40_000
                }
            # Explicitly retain the old source, consent and full mapping; only
            # the monotonic snapshot revision may differ. Native evidence is a
            # second independent requirement, not an epoch rollback.
            rebound = replace(original, source=replace(
                original.source, source_revision=current.source.source_revision
            ))
            ready = (
                safe_info["status"] == "recovered"
                and rebound.geometry == current.geometry
                and live.backend.recovery_matches(original.recovery_binding)
                and 0 <= self.monotonic() - original.captured_at
                <= self._model_observation_seconds(live)
            )
            if ready:
                observation_input(grant, live, current)
            return (current, image, rebound if ready else None, safe_info)
        finally:
            _timing("recovery", started)

    async def _post_release_x11_recovery(self, context, grant, original, after, *,
                                         execution, reserved_only=frozenset(), max_wait=40.0):
        """Recover a lost exact target after known release, never replay input.

        New dialogs and same-target geometry changes need model inspection, not
        focus theft. A different focused application is not the original target.
        """
        live = self._active(grant)
        if (execution.get("released") is not True
                or type(execution.get("injected")) is not bool
                or not self._x11_recovery_available(grant, live, original, modal=True)
                or after.modal is not None
                or original.source.source_id != after.source.source_id
                or original.scope.consent_generation != after.scope.consent_generation
                or original.scope.capture_sources != after.scope.capture_sources
                or original.source.pixel_width != after.source.pixel_width
                or original.source.pixel_height != after.source.pixel_height
                or original.delivered_to_source != after.delivered_to_source):
            return None
        before_scope = original.recovery_binding.get("scope", {})
        after_scope = (after.recovery_binding or {}).get("scope", {})
        foreign = bool(after_scope and (
            before_scope.get("process") != after_scope.get("process")
            or before_scope.get("window") != after_scope.get("window")))
        if after.focused and not foreign:
            return None
        if (original.modal is not None and after.focused
                and before_scope.get("process") == after_scope.get("process")):
            # A dialog closing, or its app focusing another of its own windows,
            # is the action's effect. Only focus taken by another app recovers.
            return None
        return await self._prepare_x11_recovery(
            context, grant, original, reserved_only=reserved_only, max_wait=max_wait)

    async def _human_yield_ready(self, context, grant, live, original, current, inp, payload,
                                 raw, *, attached_keyboard, reference=None, budget=None):
        """Whether ONE retry may follow a person's input that stopped the guardian.

        Never dispatches: the caller settles the first attempt before awaiting
        this and owns the second dispatch. Returns the fresh capture's image
        (the second dispatch's preimage) when ready, else False.

        Nothing, or only pointer motion, was sent, so a retry is not a replay.
        It still requires the exact enduring native target (incarnation
        binding), the same delivered binding, and the same anchor pixels in the
        reference view (the model's view plus this plan's accepted ink). Only
        keyboard actions with natively trusted focus skip the raster check.
        Field actions carry capture-local handles and are never retried.
        """
        if not (grant.platform == "x11" and grant.environment == "existing_session"
                and human_yield_retryable(raw)):
            return False

        def skip(reason):
            # A genuine candidate that stays a refusal: name the gate for diagnosis.
            _TASK_LOG.info("computer human-yield retry skipped: %s", reason)
            return _YieldSkipped(reason)

        operation = inp["operation"]
        keyboard = operation in {"type", "key"}
        if not keyboard and operation not in HUMAN_YIELD_POINTER_OPERATIONS:
            return skip("operation")
        remaining = live.deadline - self.monotonic() if budget is None else budget()
        if remaining < HUMAN_YIELD_SECONDS + action_rpc_seconds(payload) + 2:
            return skip("budget")
        await asyncio.sleep(HUMAN_YIELD_SECONDS)
        crop = (asdict(current.frame_metadata.crop)
                if current.frame_metadata is not None and current.frame_metadata.crop is not None
                else None)
        try:
            fresh, fresh_image = await self._capture(grant, crop=crop)
        except ComputerError as exc:
            return skip(f"capture:{exc.code}")
        await self._auth(context)
        self._active(grant)
        binding = getattr(current, "recovery_binding", None)
        matches = getattr(live.backend, "recovery_matches", None)
        for reason, unchanged in (
            ("geometry", fresh.geometry == current.geometry),
            ("focus", fresh.focused),
            ("modal", fresh.modal == current.modal),
            ("source_revision", fresh.source.source_revision == payload.get("source_revision")),
            # Enduring identity: a replacement window can keep pixels/revision.
            ("incarnation", binding is not None and callable(matches) and matches(binding)),
        ):
            if not unchanged:
                return skip(reason)
        if keyboard and attached_keyboard is True:
            return fresh_image
        before = (reference if reference is not None
                  else self.store.read_evidence(context, original.evidence_id)[0])
        if keyboard:
            if hashlib.sha256(before).hexdigest() != fresh.image_sha256:
                return skip("keyboard_target_unproven")
            return fresh_image
        from .grounding import pointer_anchor, pointer_target_stable

        if not pointer_target_stable(before, fresh_image, *pointer_anchor(inp)):
            return skip("anchor_pixels")
        return fresh_image

    def _x11_recovery_refusal(self, context, grant, live, inp, payload_hash,
                              current, image, info):
        reason = "user_active" if info["status"] == "user_active" else "x11_recovery_view_required"
        existing = self.store.begin_action(grant, inp["action_id"], payload_hash, MAX_ACTIONS)
        if existing is not None:
            return existing
        receipt = self._finish_action(live.capabilities, grant.session_id, inp["action_id"], {
            "status": "unavailable", "reason": reason,
            "execution": {"injected": False, "sent": False, "released": True},
            "verification": {
                "status": "unavailable", "recoverable": True, "recovery": info,
                "next_action": "inspect_returned_view_and_replan",
                "evidence_id": current.evidence_id,
            },
        })
        return {**receipt, "next_observation": self._observation_response(
            live, grant, current, image
        )}

    async def _desktop_result(self, live, grant, inp, candidate):
        """Settle an already reserved WM/launch action, not a key or button injection."""
        operation = inp["operation"]
        opening = operation == "open_app"
        raw = await _bounded(
            live.backend.desktop_transition(
                operation, inp["desktop_id" if opening else "window_choice"], candidate
            ),
            min(14 if opening else MAX_ACTION_RPC_SECONDS, live.deadline - self.monotonic()),
        )
        sent = raw["attempted"]
        execution = {"injected": False, "sent": sent, "released": True,
                     "operation": operation}
        if not sent:
            self.store.refund_no_dispatch(grant.session_id, inp["action_id"], {
                "status": "unavailable", **execution,
            })
            reason = ("user_active" if raw["status"] == "user_active" else
                      "open_app_preflight_refused" if opening else "focus_preflight_refused")
            return {"status": "unavailable", "reason": reason, "execution": execution,
                    "verification": {"status": "unavailable", "blocker": raw["status"]}}, None
        if live.task_context is not None:
            live.task_context.acted()
        if not raw["dispatched"]:
            return {"status": "interrupted", "reason": "effect_unknown_reconcile_no_replay",
                    "execution": {**execution, "sent": None},
                    "verification": {"status": "unavailable"}}, None
        evidence = {"status": "unavailable", "window_located": False,
                    "focus_confirmed": False, "next_action": "observe_fresh_target"}
        if opening:
            evidence.update(launch_started=True, relaunch_permitted=False)
        result = {"status": "not_satisfied", "execution": execution,
                  "reason": "app_started_window_not_located" if opening else "focus_not_obtained",
                  "verification": evidence}
        if raw["status"] == "user_active":
            result["reason"] = "user_active"
            evidence["next_action"] = "wait_for_human"
        if not raw.get("located"):
            return result, None
        try:
            fresh, image = await self._capture(grant, window_map=True)
            focused = raw["located"]["active"] is True
            if (not live.backend.desktop_matches(raw) or fresh.modal is not None
                    or not opening and not focused or focused and not fresh.focused):
                return result, None
            view = self._observation_response(live, grant, fresh, image)
        except Exception:
            # A failed or stale post-dispatch capture never warrants another exec.
            return result, None
        evidence.update(status="observed", window_located=True, focus_confirmed=focused,
                        next_action="inspect_new_observation" if focused else
                        "inspect_window_map_and_activate_before_typing")
        result.update(status="executed", reason="focus_requires_new_observation" if focused
                      else "app_window_unfocused")
        return result, view

    async def _acquire_x11_focus(self, context, inp, boundary=None):
        """One desktop transition, independently charged and never part of a plan."""
        from .error_guidance import InputBoundaryError

        def preflight(code, state):
            return InputBoundaryError(
                code, execution={"injected": False, "sent": False}, state=state
            )

        try:
            action_arguments(inp)
        except ComputerError as exc:
            raise preflight(exc.code, "unstarted") from None
        inp = deepcopy(inp)
        digest = canonical_hash(inp)
        async with self._actions:
            await self._auth(context)
            grant = self._grant(context, inp, generation=False)
            existing = self.store.receipt(grant.session_id, inp["action_id"], digest)
            if existing is not None:
                return existing
            grant = self._grant(context, inp)
            live = self._active(grant)
            desktop = inp["operation"] in {"activate_window", "open_app"}
            acquire = getattr(live.backend, "desktop_transition" if desktop else
                              "focus_acquire", None)
            if boundary is not None:
                boundary["state"] = grant.state
            if (grant.environment != "existing_session" or grant.platform != "x11"
                    or live.capabilities is None or not callable(acquire)):
                raise preflight("focus_transition_unavailable", grant.state)
            try:
                input_eligible(live.capabilities)
            except ComputerError as exc:
                raise preflight(exc.code, grant.state) from None
            if self._delivered_observations.get(grant.session_id) != inp["observation_id"]:
                raise preflight("observation_not_delivered", grant.state)
            original = live.observations.get(inp["observation_id"])
            if desktop:
                choose = getattr(live.backend, "desktop_candidate", None)
                target = inp.get("desktop_id", inp.get("window_choice"))
                candidate = choose(inp["operation"], target) if callable(choose) else None
            else:
                candidate = self._x11_focus_candidates.get(grant.session_id)
            if (original is None or original.modal is not None or candidate is None
                    or not desktop and (candidate[0] != original.observation_id
                                        or not self._focus_available(live, grant, original))):
                raise preflight("focus_candidate_unavailable", grant.state)
            if original.frame_metadata is None or original.frame_metadata.crop is not None:
                raise preflight("focus_full_observation_required", grant.state)
            if (inp["source_id"] != original.source.source_id
                    or inp["source_revision"] != original.source.source_revision
                    or inp["consent_generation"] != original.source.consent_generation
                    or inp["generation"] != original.generation):
                raise preflight("stale_source_binding", grant.state)
            if not 0 <= self.monotonic() - original.captured_at <= self._model_observation_seconds(
                live
            ):
                raise preflight("stale_observation", grant.state)
            if not desktop:
                for key, bound in (("x", original.width), ("y", original.height)):
                    if inp[key] >= bound:
                        raise preflight("invalid_target", grant.state)
                current, _ = await self._capture(grant, window_map=True)
                if (current.geometry != original.geometry or current.modal is not None
                        or self._x11_focus_candidates.get(grant.session_id) !=
                        (current.observation_id, candidate[1])
                        or not 0 <= self.monotonic() - current.captured_at <= FRAME_FRESH_SECONDS):
                    raise preflight("focus_candidate_changed", grant.state)
                # Only the click fallback has a pixel anchor. The non-pointer
                # worker instead re-proves the map and prior focus at dispatch.
                if current.image_sha256 != original.image_sha256:
                    from .grounding import pointer_target_stable

                    before, _ = self.store.read_evidence(context, original.evidence_id)
                    after, _ = self.store.read_evidence(context, current.evidence_id)
                    if not pointer_target_stable(before, after, inp["x"], inp["y"]):
                        raise preflight("focus_visual_target_changed", grant.state)
                payload = {"type": "focus", "x": inp["x"], "y": inp["y"],
                           "source_id": current.source.source_id,
                           "source_revision": current.source.source_revision,
                           "consent_generation": current.source.consent_generation,
                           "expected": {"type": "visual_change"}}
            await self._auth(context)
            self._active(grant)
            existing = self.store.begin_action(grant, inp["action_id"], digest, MAX_ACTIONS)
            if existing is not None:
                return existing
            try:
                self.store.charge_dispatch(grant, inp["action_id"], MAX_ACTIONS)
            except ComputerError:
                self._finish_action(live.capabilities, grant.session_id, inp["action_id"], {
                    "status": "unavailable", "reason": "grant_revoked_or_limit",
                    "execution": {"injected": False, "sent": False, "released": True},
                    "verification": {"status": "unavailable"},
                })
                raise
            self._delivered_observations.pop(grant.session_id, None)
            live.observations.clear()
            self._x11_focus_candidates.pop(grant.session_id, None)
            released = desktop  # Neither WM activation nor launch holds a key/button.
            injected = None
            try:
                if boundary is not None:
                    boundary["dispatched"] = True
                if desktop:
                    result, view = await self._desktop_result(live, grant, inp, candidate)
                    self._note_interruption(live, result)
                    await self._auth(context)
                    self._active(grant)
                    receipt = self._finish_action(
                        live.capabilities, grant.session_id, inp["action_id"], result
                    )
                    return {**receipt, "next_observation": view} if view is not None else receipt
                raw = await _bounded(acquire(payload, expected_candidate=candidate[1]),
                                     min(MAX_ACTION_RPC_SECONDS, live.deadline - self.monotonic()))
                self._note_input(live, raw)
                self.store.refund_no_dispatch(grant.session_id, inp["action_id"], raw)
                released = type(raw) is dict and raw.get("released") is True
                injected = type(raw) is dict and raw.get("injected")
                if not released or type(injected) is not bool:
                    result = {"status": "unknown", "reason": "input_release_unknown",
                              "execution": {"injected": None, "sent": None, "released": False},
                              "verification": {"status": "unavailable"}}
                elif injected is False and raw.get("status") == "unavailable":
                    result = {"status": "unavailable", "reason": "focus_preflight_refused",
                              "execution": {"injected": False, "sent": False, "released": True},
                              "verification": {"status": "unavailable",
                                               "next_action": "observe_fresh_target"}}
                elif raw.get("status") == "executed" and injected is True:
                    # Dispatch alone never grants permission to type. Require a
                    # backend post-release focus proof and new eligible capture.
                    result = {"status": "not_satisfied", "reason": "focus_not_obtained",
                              "execution": {"injected": True, "sent": True, "released": True},
                              "verification": {"status": "unavailable",
                                               "next_action": "observe_fresh_target"}}
                    if raw.get("focus_confirmed") is True:
                        try:
                            fresh, image = await self._capture(grant)
                            matches = getattr(live.backend, "focused_target_matches", None)
                            if (fresh.focused and fresh.modal is None
                                    and callable(matches) and matches(candidate[1])):
                                result["status"] = "executed"
                                result["reason"] = "focus_requires_new_observation"
                                result["verification"] = {"status": "observed",
                                                          "focus_confirmed": True,
                                                          "next_action": "inspect_new_observation"}
                                next_observation = self._observation_response(
                                    live, grant, fresh, image
                                )
                        except Exception:
                            pass
                else:
                    result = {
                        "status": "interrupted", "reason": "effect_unknown_reconcile_no_replay",
                        "execution": {"injected": injected, "sent": injected, "released": True},
                        "verification": {"status": "unavailable"},
                    }
                self._note_interruption(live, result)
                await self._auth(context)
                self._active(grant)
                receipt = self._finish_action(
                    live.capabilities, grant.session_id, inp["action_id"], result
                )
                if result["status"] == "unknown":
                    await self._stop(grant.session_id, "cancelled")
                verification = result["verification"]
                if isinstance(verification, dict) and verification.get("focus_confirmed"):
                    return {**receipt, "next_observation": next_observation}
                return receipt
            except BaseException as exc:
                if live.task_context is not None:
                    live.task_context.invalidate("action_outcome_unverified")
                try:
                    self._finish_action(
                        live.capabilities, grant.session_id, inp["action_id"],
                        {"status": "interrupted" if released else "unknown",
                         "reason": ("effect_unknown_reconcile_no_replay" if released
                                    else "input_release_unknown"),
                         "execution": {"injected": None, "sent": None, "released": released},
                         "verification": {"status": "unavailable"}},
                    )
                finally:
                    # Receipt storage must never prevent native revocation after
                    # an unknown release, including a second persistence failure.
                    if not released:
                        await self._stop(grant.session_id, "cancelled")
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return self.store.receipt(grant.session_id, inp["action_id"], digest)

    @timed_capture
    async def act(self, context, inp):
        """Attach non-dispatch evidence only before the backend action boundary."""
        from .error_guidance import InputBoundaryError

        boundary: dict[str, bool | str] = {"dispatched": False, "state": "unstarted"}
        timing_token = _ACTION_TIMINGS.set({"started": time.perf_counter()})
        try:
            if type(inp) is dict and inp.get("operation") in (
                "focus", "activate_window", "open_app"
            ):
                return await self._acquire_x11_focus(context, inp, boundary)
            if (
                type(inp) is dict
                and type(inp.get("operation")) is str
                and inp["operation"] in {"sequence", "strokes"}
            ):
                from .sequences import execute_sequence

                return await execute_sequence(self, context, inp)
            return await self._act_single(context, inp, boundary)
        except ComputerError as exc:
            if type(inp) is dict and inp.get("operation") in {"sequence", "strokes"}:
                # The sequence controller owns its per-step dispatch boundary.
                raise
            if boundary["dispatched"] or isinstance(exc, InputBoundaryError):
                raise
            raise InputBoundaryError(
                exc.code, execution={"injected": False, "sent": False},
                state=str(boundary["state"]),
            ) from exc
        finally:
            _ACTION_TIMINGS.reset(timing_token)
            # Only this call's own dispatch can own the transition mark; the
            # sequence controller settles its own in execute_sequence.
            if boundary["dispatched"]:
                live = self._live.get(inp["session_id"])
                if live is not None and live.task_context is not None:
                    live.task_context.action_finished()

    async def _act_single(self, context, inp, boundary):
        await self._auth(context)
        # Retain the historical empty probe's refusal, not an unconditional gate.
        if type(inp) is dict and not inp:
            raise ComputerError("grounded_actions_unavailable")
        action_arguments(inp)
        inp = deepcopy(inp)
        payload_hash = canonical_hash(inp)
        async with self._actions:
            await self._auth(context)
            # Receipts survive revocation/expiry. Identity and turn ownership do not.
            grant = self._grant(context, inp, generation=False)
            existing = self.store.receipt(grant.session_id, inp["action_id"], payload_hash)
            if existing is not None:
                return existing
            grant = self._grant(context, inp)
            boundary["state"] = grant.state
            live = self._active(grant)
            if live.capabilities is None or live.capabilities.environment != grant.environment:
                raise ComputerError("attachment_unavailable")
            input_eligible(live.capabilities)
            supported_effects = getattr(live.backend, "input_limits", {}).get("effect_expectations")
            if supported_effects is not None and inp["expect"]["type"] not in supported_effects:
                raise ComputerError("unsupported_postcondition")
            if self._delivered_observations.get(grant.session_id) != inp["observation_id"]:
                raise ComputerError("observation_not_delivered")
            original = live.observations.get(inp["observation_id"])
            if original is None:
                raise ComputerError("stale_observation")
            # A human-yield retry compares against this view after captures that
            # can roll old evidence out; hold its bytes before any of them.
            try:
                original_image = self.store.read_evidence(context, original.evidence_id)[0]
            except ComputerError:
                original_image = None
            # A modal never becomes implicit input consent. On Hyprland a
            # missing/stale modal acknowledgement is a pre-input binding error,
            # not lost native continuity. Keep the clean session usable for a
            # fresh observation instead of invoking restart recovery.
            try:
                action_payload(inp, original)
            except ComputerError as exc:
                if exc.code == "invalid_target":
                    from .error_guidance import InputBoundaryError

                    raise InputBoundaryError(
                        exc.code, execution={"injected": False, "sent": False},
                        state=grant.state,
                    ) from None
                if exc.code == "unexpected_modal":
                    if live.capabilities.backend == "hyprland":
                        from .error_guidance import InputBoundaryError

                        raise InputBoundaryError(
                            "hyprland_fresh_modal_binding_required",
                            execution={"injected": False, "sent": False,
                                       "release_basis": "not_required_no_input_sent"},
                            state=grant.state,
                        ) from None
                    await self._pause(grant.session_id)
                raise
            group_before = deepcopy(getattr(live.backend, "application_window_group", None))
            recovery_info, recovery_image = None, None
            dispatch_binding = inp
            try:
                try:
                    current = await self.validate_action_binding(grant, inp["observation_id"])
                except ComputerError as exc:
                    if (exc.code not in {"stale_source_binding", "input_focus_unavailable"}
                            or grant.platform != "x11"
                            or grant.environment != "existing_session"):
                        raise
                    if not self._x11_recovery_available(grant, live, original, modal=True):
                        # Incarnation monitoring can be unavailable. Keep the
                        # original refusal, but deliver the measured current
                        # view rather than spending another observe round trip.
                        fresh = next(iter(live.observations.values()), None)
                        if fresh is None or fresh.observation_id == original.observation_id:
                            fresh, image = await self._capture(grant, strict_binding=True)
                        else:
                            image, _ = self.store.read_evidence(context, fresh.evidence_id)
                        await self._auth(context)
                        self._active(grant)
                        return self._x11_recovery_refusal(
                            context, grant, live, inp, payload_hash, fresh, image,
                            {"status": "unavailable", "focus_requested": False, "attempts": 0},
                        )
                    current, recovery_image, rebound, recovery_info = (
                        await self._prepare_x11_recovery(context, grant, original)
                    )
                    if rebound is None:
                        return self._x11_recovery_refusal(
                            context, grant, live, inp, payload_hash,
                            current, recovery_image, recovery_info,
                        )
                    original = rebound
                    dispatch_binding = {**inp, "source_revision": current.source.source_revision}
            except ComputerError as exc:
                fresh = next(iter(live.observations.values()), None)
                if (
                    live.capabilities.backend == "hyprland"
                    and exc.code == "stale_source_binding"
                    and group_before is not None
                    and group_before == getattr(live.backend, "application_window_group", None)
                    and fresh is not None
                    and fresh.observation_id != original.observation_id
                    and fresh.focused
                    and fresh.source.source_id == original.source.source_id
                    and fresh.scope == original.scope
                    and 0 <= self.monotonic() - fresh.captured_at <= FRAME_FRESH_SECONDS
                ):
                    # Observation captured another exact member of the SAME
                    # authenticated application group. Nothing was dispatched.
                    # Deliver that binding; never refocus the original window,
                    # replay this action, or enter restart-continuity recovery.
                    await self._auth(context)
                    self._active(grant)
                    existing = self.store.begin_action(
                        grant, inp["action_id"], payload_hash, MAX_ACTIONS
                    )
                    if existing is not None:
                        return existing
                    receipt = self._finish_action(
                        live.capabilities, grant.session_id, inp["action_id"], {
                            "status": "unavailable",
                            "reason": "hyprland_application_group_target_changed",
                            "execution": {"injected": False, "sent": False, "released": True},
                            "verification": {
                                "status": "unavailable",
                                "reason": "hyprland_application_group_target_changed",
                                "target_application_matches": True,
                                "evidence_id": fresh.evidence_id,
                            },
                        },
                    )
                    image, _ = self.store.read_evidence(context, fresh.evidence_id)
                    return {
                        **receipt,
                        "next_observation": self._observation_response(live, grant, fresh, image),
                    }
                if any(
                    obs.modal is not None
                    and (
                        live.capabilities.backend != "hyprland"
                        or obs.modal != original.modal
                        or inp.get("expected_modal") != obs.modal
                    )
                    for obs in live.observations.values()
                ):
                    await self._pause(grant.session_id)
                elif grant.environment == "existing_session" and exc.code in {
                    "stale_source_binding", "input_focus_unavailable"
                }:
                    # No backend input has been dispatched. A focus/geometry
                    # change is a recoverable refusal, not permission to rebase
                    # coordinates or steal focus. The capture that detected it
                    # is evidence only; explicitly observe the intended app again.
                    fresh = next(iter(live.observations.values()), None)
                    live.observations.clear()
                    self._delivered_observations.pop(grant.session_id, None)
                    # Recovery may itself dispatch a focus transition. Even
                    # though the requested action has not run, a failure from
                    # that point cannot prove *no* desktop input was sent.
                    boundary["dispatched"] = True
                    recovered = await self._recover_focus(
                        context,
                        grant,
                        live,
                        getattr(live.backend, "application_provenance", None),
                    )
                    await self._auth(context)
                    self._active(grant)
                    existing = self.store.begin_action(
                        grant, inp["action_id"], payload_hash, MAX_ACTIONS
                    )
                    if existing is not None:
                        return existing
                    verification = {
                        "status": "unavailable",
                        "reason": exc.code,
                        # Existing attached/X11 refusal semantics stay intact:
                        # no input was sent and a new observation remains safe.
                        "recoverable": True,
                        "focus_recovered": recovered,
                        "source_id": original.source.source_id,
                        "next_action": (
                            "observe_fresh_recovered_binding"
                            if recovered
                            else "wait_for_intended_application_then_observe_without_crop"
                        ),
                        "instruction": (
                            "No input was sent. Call computer_observe without crop and verify "
                            "the application and target from new pixels before planning a new "
                            "action with a new action_id. Do not replay this action, reuse its "
                            "coordinates, or act in another application."
                            if recovered else
                            "No input was sent. Let the user return focus to the intended "
                            "application, then call computer_observe without crop. Verify the "
                            "application and target from the new pixels before planning a new "
                            "action with a new action_id. Do not steal focus, replay this action, "
                            "reuse its coordinates, or act in another application."
                        ),
                    }
                    if fresh is not None and fresh.observation_id != original.observation_id:
                        verification["evidence_id"] = fresh.evidence_id
                    receipt = self._finish_action(
                        live.capabilities,
                        grant.session_id,
                        inp["action_id"],
                        {
                            "status": "unavailable",
                            "reason": exc.code,
                            "execution": {"injected": False, "released": True},
                            "verification": verification,
                        },
                    )
                    if not recovered:
                        return receipt
                    # Refocus has no action semantics. Capture and register a
                    # fresh ordinary binding, then require normal delivery.
                    try:
                        after, image = await self._capture(grant)
                        await self._auth(context)
                        self._active(grant)
                    except ComputerError:
                        return receipt
                    return {
                        **receipt,
                        "next_observation": self._observation_response(live, grant, after, image),
                    }
                raise
            # R6: attached keyboard targets the freshly verified native app/focus
            # binding, not pixels that may change with a blinking caret. Geometry
            # (including source revision/native scope) was compared above. This
            # retains R2's shared-widget-focus limitation, not an exclusivity claim.
            # Attached pointer targets use a bounded neighbourhood, not unrelated
            # clocks/carets elsewhere in the screenshot. Source/focus still match
            # exactly above; native pointer-hit checks remain before injection.
            from .grounding import native_keyboard_focus_trusted

            attached_keyboard = inp["operation"] in {"type", "key"} and (
                native_keyboard_focus_trusted(
                    grant, live, original, current, now=self.monotonic()
                )
            )
            from .gui_actions import reconcile_accessible_action

            dispatch_inp = reconcile_accessible_action(dispatch_binding, original, current)
            if (
                not attached_keyboard
                and inp["operation"] != "replace_field"
                and current.image_sha256 != original.image_sha256
            ):
                from .grounding import POINTER_OPERATIONS, pointer_anchor, pointer_target_stable

                stable = False
                if (
                    grant.environment == "existing_session"
                    and inp["operation"] in POINTER_OPERATIONS
                ):
                    before = (original_image if original_image is not None
                              else self.store.read_evidence(context, original.evidence_id)[0])
                    after, _ = self.store.read_evidence(context, current.evidence_id)
                    # For strokes this is only the START anchor, before dispatch.
                    # Post-press raster changes are the action's effects, not a
                    # stale-target failure. Native lifecycle checks remain live.
                    stable = pointer_target_stable(before, after, *pointer_anchor(inp))
                if not stable:
                    if recovery_info is not None:
                        return self._x11_recovery_refusal(
                            context, grant, live, inp, payload_hash, current, recovery_image,
                            {**recovery_info, "status": "target_changed"},
                        )
                    raise ComputerError("visual_target_changed")
            payload, target = action_payload(
                dispatch_inp, current,
                x11=grant.platform == "x11",
            )
            before_image = (
                self.store.read_evidence(context, current.evidence_id)[0]
                if (inp["expect"]["type"] == "region_changed" or payload["type"] == "polyline")
                else None
            )
            await self._auth(context)
            self._active(grant)
            if (
                not 0 <= self.monotonic() - original.captured_at
                <= self._model_observation_seconds(live)
                or not 0 <= self.monotonic() - current.captured_at <= FRAME_FRESH_SECONDS
            ):
                raise ComputerError("stale_observation")
            if not callable(getattr(live.backend, "act", None)):
                raise ComputerError("grounded_actions_unavailable")
            provenance = getattr(live.backend, "application_provenance", None)
            existing = self.store.begin_action(
                grant, inp["action_id"], payload_hash, MAX_ACTIONS, provenance=provenance
            )
            if existing is not None:
                return existing
            # Pending is now durable, before even constructing the input coroutine.
            self._active(grant)
            try:
                self.store.charge_dispatch(grant, inp["action_id"], MAX_ACTIONS)
            except ComputerError:
                self._finish_action(live.capabilities, grant.session_id, inp["action_id"], {
                    "status": "unavailable", "reason": "grant_revoked_or_limit",
                    "execution": {"injected": False, "sent": False, "released": True},
                    "verification": {"status": "unavailable"},
                })
                raise
            self._delivered_observations.pop(grant.session_id, None)
            live.observations.clear()
            next_observation = None
            settled_result = None
            try:
                boundary["dispatched"] = True
                raw, verify, action_deadline = await self._dispatch_action(
                    live, payload,
                    min(action_rpc_seconds(payload), live.deadline - self.monotonic()),
                )
                human_yield = False
                yield_evidence = None
                if human_yield_retryable(raw):
                    # Settle the first attempt's known release BEFORE any retry
                    # await: a setup failure must not become unknown release.
                    settled_result = effect_receipt(raw, current, dispatch_inp["expect"], target)
                    first_attempt = human_yield_attempt(raw)
                    ready = await self._human_yield_ready(
                        context, grant, live, original, current, dispatch_inp, payload, raw,
                        attached_keyboard=attached_keyboard, reference=original_image,
                    )
                    if ready:
                        settled_result = None  # the second dispatch crosses the boundary
                        raw, verify, action_deadline = await self._dispatch_action(
                            live, payload,
                            min(action_rpc_seconds(payload), live.deadline - self.monotonic()),
                        )
                        human_yield = True
                        yield_evidence = {"human_yield_first_attempt": first_attempt}
                    elif isinstance(ready, _YieldSkipped):
                        yield_evidence = {"human_yield_skipped": ready.reason}
                self.store.refund_no_dispatch(grant.session_id, inp["action_id"], raw)
                # Settle release before any later capture/auth/metadata failure.
                settled_result = execution_receipt(raw, {"status": "unknown"})
                settled_result = effect_receipt(raw, current, dispatch_inp["expect"], target)
                if verify is not None:
                    raw = await self._verify_action(verify, action_deadline)
                    settled_result = effect_receipt(raw, current, dispatch_inp["expect"], target)
                if human_yield:
                    settled_result.setdefault("verification", {})["human_yield_retried"] = True
                if yield_evidence is not None:
                    settled_result.setdefault("verification", {}).update(yield_evidence)
                if recovery_info is not None:
                    settled_result.setdefault("verification", {})["recovery"] = recovery_info
                if (
                    live.capabilities is not None and live.capabilities.backend == "hyprland"
                    and type(raw) is dict
                    and raw.get("release_basis") in {
                        "guardian_ledger_drained", "cooperative_native_ack",
                        "not_required_no_input_sent",
                    }
                ):
                    settled_result["release_basis"] = raw["release_basis"]
                stroke_effect(
                    settled_result, dispatch_inp, before_image, None, binding_matches=False
                )
                self._active(grant)
                await self._auth(context)
                self._active(grant)
                visual = inp["expect"]["type"] != "pointer_at"
                result = settled_result
                self._note_interruption(live, result)
                if (
                    live.capabilities.backend == "hyprland"
                    and result["status"] == "unavailable"
                    and result.get("reason") == "hyprland_application_group_target_changed"
                    and result["execution"].get("injected") is False
                    and result["execution"].get("released") is True
                    and group_before is not None
                    and group_before == getattr(live.backend, "application_window_group", None)
                ):
                    # Native preparation focused an already captured sibling,
                    # but sent none of the requested action. New pixels are the
                    # only way to authorize its next action. Never resume this
                    # pending click/stroke against the newly selected member.
                    receipt = self._finish_action(
                        live.capabilities, grant.session_id, inp["action_id"], result)
                    try:
                        after, image = await self._capture(grant)
                        await self._auth(context)
                        self._active(grant)
                    except ComputerError:
                        return receipt
                    return {
                        **receipt,
                        "next_observation": self._observation_response(live, grant, after, image),
                    }
                if (live.capabilities.backend == "hyprland"
                        and raw.get("fresh_session_required") is True
                        and result["execution"]["released"] is True):
                    # A drained, retired guardian is safe to detach, not ready
                    # for another observation/action. Never replay unknown input.
                    await self._stop(grant.session_id, "closed")
                    closed = self.store.get_session(grant.session_id).state == "closed"
                    result["verification"].update(
                        status="unavailable",
                        next_action=("start_fresh_session_and_reconcile" if closed
                                     else "operator_release_required"),
                    )
                    result["diagnostics"].update(replay_allowed=False)
                    # Preserve bounded terminal facts after effects normalization.
                    # These explain partial dispatch, never prove UI completion.
                    from .runtime.hyprland_guardian import native_failure
                    diagnostics = raw.get("diagnostics")
                    native = (diagnostics.get("native_failure")
                              if type(diagnostics) is dict else None)
                    if type(native) is dict:
                        failure = native_failure({**native, "native_failure": native})
                        if failure is not None:
                            result["diagnostics"]["native_failure"] = failure
                    return self._finish_action(
                        live.capabilities, grant.session_id, inp["action_id"], result
                    )
                if result["status"] not in {"unknown", "unavailable"}:
                    crop = (
                        asdict(current.frame_metadata.crop)
                        if current.frame_metadata is not None
                        and current.frame_metadata.crop is not None
                        else None
                    )
                    try:
                        after, after_image = await self._capture(
                            grant, crop=crop, post_release_action=payload)
                    except ComputerError as exc:
                        if grant.environment != "existing_session" or exc.code not in {
                            "invalid_bounds",
                            "invalid_source_crop",
                            "invalid_observation_crop",
                            "display_asleep",
                            "topology_changed",
                            "input_focus_unavailable",
                            "stale_source_binding",
                            "wayland_capture_dimensions_changed",
                            "wayland_capture_source_changed",
                        }:
                            raise
                        # Input and release were acknowledged. Failure to obtain
                        # verification pixels cannot undo that evidence. Retire
                        # the old crop/binding and require explicit observation.
                        await self._auth(context)
                        self._active(grant)
                        live.observations.clear()
                        if result["status"] != "interrupted":
                            result["status"] = "executed"
                        result["verification"].update(
                            status="unavailable",
                            reason=exc.code,
                            next_action="observe_again_without_crop",
                        )
                        return self._finish_action(
                            live.capabilities, grant.session_id, inp["action_id"], result
                        )
                    await self._auth(context)
                    self._active(grant)
                    # Focus must move when the requested target goes away. Do
                    # not try to refocus it or turn that effect into a refusal.
                    # The new view still goes through the normal binding gates.
                    disappeared = (
                        grant.environment == "existing_session" and measured_disappearance(result)
                    )
                    dialog_returned = confirm_dialog_return(result, raw, current, after)
                    post_recovery = None
                    if not (disappeared or dialog_returned):
                        post_recovery = await self._post_release_x11_recovery(
                            context, grant, current, after, execution=result["execution"],
                            reserved_only=frozenset({inp["action_id"]}))
                    post_recovered = False
                    if post_recovery is not None:
                        after, after_image, rebound, info = post_recovery
                        post_recovered = rebound is not None
                        if result["status"] != "interrupted":
                            result["status"] = "executed"
                        result["verification"].update(
                            status="unavailable", recoverable=True,
                            recovered_target_matches=post_recovered,
                            post_release_recovery={**info, "recovered_binding": post_recovered},
                            reason=("post_release_focus_recovered" if post_recovered
                                    else "user_active" if info["status"] == "user_active"
                                    else "post_release_focus_view_required"),
                            next_action="inspect_returned_view_without_replaying_action",
                        )
                        if post_recovered:
                            # Only compare equivalent mappings after fresh exact
                            # identity proof. Refocus is not effect-success proof.
                            current = rebound
                    age = self.monotonic() - after.captured_at
                    binding_matches = after.geometry == current.geometry
                    if (
                        disappeared
                        or (
                            visual
                            and result["verification"].get("target_application_matches") is True
                        )
                        or (
                            not visual
                            and grant.environment == "existing_session"
                            and result["verification"].get("target_binding_matches") is True
                        )
                    ):
                        # A confirmed same-app title/modal transition still invalidates
                        # the old observation. It never permits retargeting another source.
                        binding_matches = (
                            after.source.source_id == current.source.source_id
                            and after.scope.consent_generation == current.scope.consent_generation
                            and after.scope.capture_sources == current.scope.capture_sources
                            and after.source.pixel_width == current.source.pixel_width
                            and after.source.pixel_height == current.source.pixel_height
                            and after.width == current.width
                            and after.height == current.height
                            and after.delivered_to_source == current.delivered_to_source
                            and (
                                disappeared
                                or (
                                    after.scope == current.scope
                                    and after.source.pixel_to_input == current.source.pixel_to_input
                                    and after.source.input_region_id
                                    == current.source.input_region_id
                                    and after.focused
                                )
                            )
                        )
                    if not 0 <= age <= FRAME_FRESH_SECONDS:
                        raise ComputerError("postcondition_binding_changed")
                    expected_transition = inp["expect"]["type"] in {
                        "visual_change",
                        "dialog_appeared",
                        "menu_appeared",
                    } and measured_appearance(result)
                    member_transition = result["verification"].get(
                        "application_group_transition", {})
                    group_transition = (
                        live.capabilities.backend == "hyprland"
                        and inp["expect"]["type"] == "visual_change"
                        and group_before is not None
                        and group_before == getattr(live.backend, "application_window_group", None)
                        and member_transition.get("method")
                        == "native_application_group_member_transition"
                        and member_transition.get("changed") is True
                        and result["execution"].get("released") is True
                    )
                    expected_transition = expected_transition or group_transition
                    if (
                        expected_transition
                        and result["verification"].get("target_application_matches") is True
                        and provenance is not None
                        and (
                            group_transition
                            or getattr(live.backend, "application_provenance", None) == provenance
                        )
                    ):
                        binding_matches = (
                            after.source.source_id == current.source.source_id
                            and after.scope.consent_generation == current.scope.consent_generation
                            and after.scope.capture_sources == current.scope.capture_sources
                            and after.focused
                        )
                    if not binding_matches and post_recovery is None:
                        # A document/menu transition is not an unknown input
                        # outcome after acknowledged injection and release.
                        # Require NEW observation delivery before any further
                        # input; never reuse authority for the changed target.
                        if result["status"] != "interrupted":
                            result["status"] = "not_satisfied"
                        result["verification"].update(
                            status="not_satisfied",
                            target_application_matches=False,
                            reason="target_changed_observe_again",
                        )
                    if (
                        after.modal != current.modal
                        and post_recovery is None
                        and not expected_transition
                        and not dialog_returned
                        and inp["expect"]["type"] != "window_gone"
                    ):
                        if result["status"] != "interrupted":
                            result["status"] = "not_satisfied"
                        result["verification"].update(
                            status="not_satisfied", reason="unexpected_dialog_transition"
                        )
                    if (before_image is not None and result["status"] != "interrupted"
                            and post_recovery is None):
                        region_effect(
                            result,
                            inp["expect"],
                            before_image,
                            after_image,
                            binding_matches=after.geometry == current.geometry,
                        )
                    stroke_effect(
                        result,
                        dispatch_inp,
                        before_image,
                        after_image,
                        binding_matches=(after.geometry == current.geometry
                                         and post_recovery is None),
                    )
                    result["observation_id"] = after.observation_id
                    reconcile_menu_view(
                        result, live.backend,
                        binding_matches=binding_matches and post_recovery is None,
                    )
                    result["verification"]["evidence_id"] = after.evidence_id
                    # Reuse the verification capture, not a second screenshot.
                    # This is transport-only: persisted/replayed receipts contain
                    # neither pixels nor new delivery authority. The ordinary
                    # foreground native-image delivery gate must admit this frame
                    # before its observation can authorize another action.
                    next_observation = self._observation_response(live, grant, after, after_image)
                receipt = self._finish_action(
                    live.capabilities, grant.session_id, inp["action_id"], result
                )
            except (Exception, asyncio.CancelledError) as exc:
                if live.task_context is not None:
                    live.task_context.invalidate("action_outcome_unverified")
                known_release = (
                    settled_result is not None and settled_result["execution"]["released"]
                )
                if known_release:
                    assert settled_result is not None
                    failed = settled_result
                    if live.capabilities.backend == "hyprland":
                        # The backend's earlier raster evidence cannot certify a
                        # checkpoint whose scope/capture failed in the normal
                        # controller path. Retain execution, not false success.
                        if failed["status"] in {"verified", "not_satisfied"}:
                            failed["status"] = "executed"
                        failed["verification"].update(
                            status="unavailable", reason="post_action_capture_unavailable"
                        )
                    failed.setdefault("verification", {}).update(
                        next_action="observe_and_reconcile", delivery="unavailable"
                    )
                    failed["diagnostics"].update(phase="verification", replay_allowed=False)
                    live.observations.clear()
                    self._delivered_observations.pop(grant.session_id, None)
                else:
                    failed = execution_receipt(
                        None, {"status": "unknown", "reason": "input_outcome_unknown"}
                    )
                    if live.capabilities.backend == "hyprland":
                        from .runtime.hyprland_guardian import native_failure

                        # Label native facts separately. Execution/quarantine
                        # policy remains conservative and unchanged.
                        details = getattr(exc, "details", None)
                        detail = details.get("native_failure") if type(details) is dict else None
                        if type(detail) is dict:
                            native = native_failure({**detail, "native_failure": detail})
                            if native is not None:
                                failed["native_failure"] = native
                try:
                    self._finish_action(
                        live.capabilities, grant.session_id, inp["action_id"], failed
                    )
                finally:
                    # Receipt-storage failure must not skip required cleanup or
                    # turn a pending reservation into permission to replay.
                    if not known_release or isinstance(exc, asyncio.CancelledError):
                        if not known_release and live.capabilities.backend == "hyprland":
                            await self._quarantine_hyprland(grant, live, phase="unknown_release")
                        else:
                            await self._stop(grant.session_id, "cancelled")
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return self.store.receipt(grant.session_id, inp["action_id"], payload_hash)
            if receipt["status"] == "unknown":
                if live.capabilities.backend == "hyprland":
                    await self._quarantine_hyprland(grant, live, phase="unknown_release")
                else:
                    await self._stop(grant.session_id, "cancelled")
            elif next_observation is not None:
                return {**receipt, "next_observation": next_observation}
            return receipt
