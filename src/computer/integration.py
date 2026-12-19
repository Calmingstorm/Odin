"""Lazy foreground authority facade; no desktop imports until session start."""
# ruff: noqa: E501

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from ..tools.output_authorization import tool_scope_allows
from ..tools.result_validator import ToolResult
from .error_guidance import (
    FAILED_RECEIPT_STATUSES,
    action_next_step,
    audit_outcome_code,
    audit_reason_code,
    exception_reason,
    failure_guidance,
    guidance,
    input_outcome,
    safety_terminal,
)
from .models import RequestContext

logger = logging.getLogger(__name__)

COMPUTER_TOOLS = frozenset({"computer_session", "computer_observe", "computer_act"})
NONVISUAL_OPERATIONS = frozenset({"stop", "cancel", "close", "status", "pause"})


@dataclass(frozen=True)
class ForegroundGrant:
    context: RequestContext
    conversation: str
    call_id: str
    tool_name: str
    task: object
    nonvisual_operation: str | None = None
    images: list[dict] = field(default_factory=list, compare=False)


_grant: contextvars.ContextVar[ForegroundGrant | None] = contextvars.ContextVar(
    "computer_foreground_grant", default=None
)


def require_vision(serving) -> None:
    from .capabilities import native_transport_evidence

    try:
        native_transport_evidence(serving)
    except PermissionError:
        raise PermissionError("Computer use requires verified native vision transport.") from None


class ComputerIntegration:
    def __init__(self, bot, *, controller=None, settings=None):
        self.bot = bot
        # Config reload replaces the live object. Persistent paths and backend
        # attachment settings belong to this runtime generation, not the next one.
        self.settings = deepcopy(settings if settings is not None else bot.config.computer)
        self._owns_store = controller is None
        self._closed = False
        if controller is None:
            from .controller import ComputerController
            from .store import ComputerStore

            root = Path(self.settings.storage_dir).expanduser().absolute()
            store = ComputerStore(root / "state.sqlite3", root / "evidence")
            try:
                controller = ComputerController(store, self._backend, self._authorize, enabled=True)
            except BaseException:
                store.close()
                raise
        self.controller = controller

    @property
    def enabled(self):
        return not self._closed and bool(self.bot.config.computer.enabled)

    def reserves_tool(self, name):
        return self.enabled and name in COMPUTER_TOOLS

    def _backend(self, app=None):
        from .app_profiles import validate_profile
        from .models import ComputerError

        if (
            getattr(self.settings, "environment", "isolated") == "existing_session"
            and app is not None
        ):
            raise ComputerError(
                "isolated_request_conflicts_with_existing_session: app requests an isolated "
                "launch; select the isolated environment, or omit app to explicitly attach"
            )
        if getattr(self.settings, "environment", "isolated") == "isolated":
            validate_profile(
                app, platform=getattr(self.settings, "platform", "x11"), environment="isolated"
            )
        if getattr(self.settings, "platform", "x11") == "wayland":
            if getattr(self.settings, "wayland_backend", "portal") == "hyprland":
                from .runtime.hyprland_backend import HyprlandRuntimeBackend, HyprlandSessionConfig
                from .runtime.hyprland_identity import ExecutableTrust

                s = self.settings
                auto = getattr(s, "hyprland_discovery_mode", "auto") == "auto"
                runtime_dir = s.hyprland_runtime_dir or f"/run/user/{s.wayland_uid}"
                return HyprlandRuntimeBackend(
                    enabled=self.enabled, environment=s.environment,
                    config=HyprlandSessionConfig(
                        expected_uid=s.wayland_uid,
                        runtime_dir=runtime_dir,
                        wayland_display="" if auto else s.hyprland_wayland_display,
                        instance_signature="" if auto else s.hyprland_instance_signature,
                        output_name=s.hyprland_output_name,
                        compositor_pid=None if auto else s.hyprland_compositor_pid,
                        compositor_trust=ExecutableTrust(
                            path=s.hyprland_compositor_executable,
                            sha256=s.hyprland_compositor_sha256,
                            version=s.hyprland_compositor_version,
                            commit=s.hyprland_compositor_commit,
                            owner_uid=s.hyprland_compositor_owner_uid,
                        ),
                        guardian_binary=s.hyprland_guardian_binary,
                        capture_binary=s.hyprland_capture_binary,
                        scope_socket=s.hyprland_scope_socket or (runtime_dir + "/odin-hyprland-scope.sock"),
                        discovery_mode="auto" if auto else "pinned",
                        managed_activation=s.hyprland_managed_activation,
                        plugin_manifest_path=s.hyprland_plugin_manifest or None,
                    ),
                )
            from .runtime.wayland_backend import WaylandRuntimeBackend, WaylandSessionConfig
            from .runtime.wayland_probe import SameStackQualifier

            return WaylandRuntimeBackend(
                enabled=self.enabled,
                environment=self.settings.environment,
                config=WaylandSessionConfig(
                    bus_address=self.settings.wayland_bus_address,
                    expected_uid=self.settings.wayland_uid,
                    guardian_binary=self.settings.wayland_guardian_binary,
                ),
                qualify=SameStackQualifier(),
            )
        if getattr(self.settings, "environment", "isolated") == "existing_session":
            from .runtime.x11_attached import X11AttachedBackend

            return X11AttachedBackend(
                enabled=self.enabled,
                display_name=self.settings.display,
                xauthority=self.settings.xauthority,
                monitor_names=self.settings.monitor_names,
                input_enabled=True,
                runtime_sudo=bool(self.settings.runtime_sudo),
                open_app_allowlist=self.settings.open_app_allowlist,
            )
        from .runtime.backend import LinuxDesktopBackend

        return LinuxDesktopBackend(
            enabled=self.enabled, app_profile=app, runtime_sudo=bool(self.settings.runtime_sudo)
        )

    def _authorize(self, context):
        if context.turn_id == "web-operator":
            from ..web.computer_binding import operator_context_authorized

            if not operator_context_authorized(context):
                return False
        manager = getattr(self.bot, "host_access_manager", None)
        if manager is None or not manager.is_host_allowed(context.owner_id, "localhost"):
            return False
        authorize_context = getattr(self.bot, "computer_authorize_context", None)
        if callable(authorize_context) and authorize_context(context) is not True:
            return False
        return all(
            not self.bot.tool_executor.check_permission(name, context.owner_id)
            for name in COMPUTER_TOOLS
        )

    def _context(self, st):
        from .models import RequestContext

        owner = str(st.message.author.id)
        if owner != str(st.user_id) or not st._req_id:
            raise PermissionError("Missing authenticated foreground identity")
        if getattr(st.policy, "trajectory_source", None) != "discord":
            raise PermissionError("Background computer use is not authorized")
        surface, channel = "discord", str(st.message.channel.id)
        if getattr(st.message, "_odin_source", None) == "web":
            binding = getattr(st.message, "_computer_web_session_id", None)
            if not isinstance(binding, str) or not binding:
                raise PermissionError("Missing authenticated web session binding")
            surface, channel = "webui", self.web_binding(binding)
        return RequestContext(owner, channel, str(st._req_id), "localhost", surface=surface)

    @staticmethod
    def web_binding(binding):
        return "web:" + hashlib.sha256(binding.encode("utf-8")).hexdigest()

    @contextmanager
    def foreground(self, st, block):
        context = self._context(st)
        values = getattr(block, "input", None)
        operation = values.get("operation") if isinstance(values, dict) else None
        nonvisual = (
            block.name == "computer_session"
            and isinstance(operation, str)
            and operation in NONVISUAL_OPERATIONS
        )
        if not nonvisual:
            require_vision(getattr(st, "_computer_serving", None))
        grant = ForegroundGrant(
            context,
            str(st.message.channel.id),
            str(block.id),
            block.name,
            asyncio.current_task(),
            operation if nonvisual else None,
        )
        token = _grant.set(grant)
        try:
            yield
        finally:
            _grant.reset(token)

    def grant_allows(self, name, owner, channel):
        grant = _grant.get()
        return bool(
            grant is not None
            and grant.task is asyncio.current_task()
            and grant.tool_name == name
            and grant.context.owner_id == str(owner)
            and grant.conversation == str(channel)
            and tool_scope_allows(name)
            and self.enabled
            and self._authorize(grant.context)
        )

    async def _tool(self, name, values):
        grant = _grant.get()
        if grant is None or not self.grant_allows(name, grant.context.owner_id, grant.conversation):
            return ToolResult(
                json.dumps({"status": "rejected", "reason": "permission_denied", **guidance("permission_denied")}),
                ok=False,
                error="permission_denied",
                tool_name=name,
            )
        if grant.nonvisual_operation is not None and (
            not isinstance(values, dict) or values.get("operation") != grant.nonvisual_operation
        ):
            return ToolResult(
                json.dumps({"status": "rejected", "reason": "permission_denied", **guidance("permission_denied")}),
                ok=False,
                error="permission_denied",
                tool_name=name,
            )
        method = {
            "computer_session": self.controller.session,
            "computer_observe": self.controller.observe,
            "computer_act": self.controller.act,
        }[name]
        try:
            # Resume only inside a foreground visual computer request, never a
            # status/cleanup call or unrelated message. Do not send its old plan.
            resume_turn = getattr(self.controller, "resume_turn", None)
            resume_eligible = isinstance(values, dict) and (
                name == "computer_act"
                or (name == "computer_observe" and values.get("image_detail", "auto")
                    in ("auto", "high"))
                or (name == "computer_session" and values.get("operation") == "start"
                    and not set(values) - {"operation"})
            )
            result = (
                await resume_turn(grant.context, session_id=values.get("session_id"))
                if resume_eligible and callable(resume_turn) else None
            )
            if result is None:
                result = await method(grant.context, values)
            elif name == "computer_observe" and values.get("image_detail") == "high":
                # An implicit resume returns a new overview instead of executing
                # a stale crop request. The transport preference still applies.
                result = {**result, "image_detail": "high"}
            needs_guidance = isinstance(result, dict) and (
                result.get("status") in FAILED_RECEIPT_STATUSES
                or safety_terminal(result)
                or (result.get("status") == "executed"
                    and result.get("reason") == "focus_requires_new_observation")
                or result.get("uncertain_outcome") is True
                or (isinstance(result.get("cleanup"), dict) and result["cleanup"].get("complete") is not True)
            )
            raw_result = result
            if needs_guidance:
                result = failure_guidance(result)
            clean_interruption = (
                isinstance(result, dict)
                and result.get("status") == "interrupted"
                and result.get("recoverable") is True
                and result.get("terminal") is False
            )
            if (
                name == "computer_act"
                and isinstance(result, dict)
                and isinstance(result.get("next_observation"), dict)
            ):
                # Only the controller's newly captured frame enters this path.
                # A stored receipt replay has no next_observation and cannot
                # reissue pixels or authorize a subsequent action.
                observation = raw_result["next_observation"]
                receipt = {k: v for k, v in result.items() if k != "next_observation"}
                if clean_interruption:
                    # Image delivery treats interrupted as unknown. Publish a
                    # settled failure there, retaining the native evidence.
                    receipt.update(status="not_satisfied", native_status="interrupted")
                try:
                    image = self.output_image(observation)
                except (ValueError, TypeError, KeyError):
                    # Injection already settled. A transport formatting failure
                    # must not rewrite it as unknown or invite an action replay.
                    result = receipt
                else:
                    # The outer delivery gate may still reject the frame. Keep
                    # the no-view receipt separate from view-specific advice.
                    image["__computer_action_receipt_without_view__"] = receipt
                    if needs_guidance:
                        receipt = failure_guidance(
                            {k: v for k, v in raw_result.items() if k != "next_observation"},
                            view_returned=True,
                        )
                        if clean_interruption:
                            receipt.update(status="not_satisfied", native_status="interrupted")
                    image["__computer_action_receipt__"] = receipt
                    image["__computer_audit_metadata__"] = {
                        "computer_call_id": grant.call_id,
                        "computer_turn_id": grant.context.turn_id,
                        "computer_reason_code": audit_outcome_code(
                            receipt,
                            succeeded=receipt.get("status") not in FAILED_RECEIPT_STATUSES,
                        ),
                        "computer_input_outcome": input_outcome(receipt),
                    }
                    image["__prompt__"] += (
                        "\nNext step: " + action_next_step(receipt, observation)
                        + "\nAction receipt (effect status is independent of image delivery): "
                        + json.dumps(receipt, ensure_ascii=True, separators=(",", ":"))
                    )
                    grant.images.append(image)
                    return image
            if isinstance(result, dict) and "image_bytes" in result:
                from .models import ComputerError

                try:
                    image = self.output_image(result)
                except (ValueError, TypeError, KeyError):
                    if (result.get("state") == "active" and (
                            result.get("turn_resumed") is True
                            or name == "computer_session"
                            and values.get("operation") in {"start", "resume"})):
                        # The attachment succeeded. Image formatting failure
                        # cannot undo it or authorize another start/replayed input.
                        public = {key: result[key] for key in (
                            "session_id", "generation", "state", "consent_generation",
                            "platform", "environment", "expires_at",
                            "turn_resumed", "requested_action_dispatched", "replay_permitted",
                        ) if key in result}
                        public.update(observation_required=True, next_action="observe_fresh",
                                      reason="initial_frame_delivery_unavailable")
                        return ToolResult(json.dumps(public), ok=True, tool_name=name)
                    raise ComputerError("invalid_observation_response") from None
                grant.images.append(image)
                return image
            unknown = isinstance(result, dict) and safety_terminal(result)
            capability_refusal = isinstance(result, dict) and not safety_terminal(result) and (
                result.get("status") == "unsupported_operation"
            )
            rejected = clean_interruption or isinstance(result, dict) and result.get("status") in {
                "unavailable",
                "not_satisfied",
                "rejected",
                "failed",
            }
            rejected = rejected and not capability_refusal
            safe_reason = audit_outcome_code(result, succeeded=not (unknown or rejected))
            if name == "computer_act" and isinstance(result, dict):
                result = {**result, "next_step": action_next_step(result)}
            return ToolResult(
                json.dumps(result, ensure_ascii=True, separators=(",", ":")),
                ok=not (unknown or rejected),
                error=(
                    "outcome_unknown" if unknown else "computer_not_satisfied" if rejected else None
                ),
                uncertain_outcome=unknown,
                tool_name=name,
                audit_metadata={
                    "computer_call_id": grant.call_id,
                    "computer_turn_id": grant.context.turn_id,
                    "computer_reason_code": safe_reason,
                    "computer_input_outcome": input_outcome(result),
                },
            )
        except asyncio.CancelledError:
            await self.stop_context(grant.context)
            raise
        except Exception as exc:
            from .models import ComputerError
            from .runtime.hyprland_scope import HyprlandScopeFailure

            if isinstance(exc, (ComputerError, PermissionError, HyprlandScopeFailure)):
                from .admission import InputAdmissionError

                reason = exception_reason(exc)
                from .error_guidance import InputBoundaryError

                rejection: dict = {"status": "rejected", "reason": reason}
                if isinstance(exc, InputBoundaryError):
                    rejection.update(execution=exc.execution, state=exc.state)
                rejection = failure_guidance(rejection)
                if name == "computer_act":
                    rejection["next_step"] = action_next_step(rejection)
                if isinstance(exc, InputAdmissionError):
                    rejection["input_admission"] = exc.admission.public()
                return ToolResult(
                    json.dumps(rejection, ensure_ascii=True),
                    ok=False,
                    error="computer_rejected",
                    tool_name=name,
                    audit_metadata={
                        "computer_call_id": grant.call_id,
                        "computer_turn_id": grant.context.turn_id,
                        "computer_reason_code": audit_reason_code(reason),
                        "computer_input_outcome": rejection["input_outcome"],
                    },
                )
            # Never log exception text/traceback: native errors can contain secrets.
            logger.error("Unexpected computer tool failure; stopping context (details suppressed)")
            try:
                await self.stop_context(grant.context)
            except Exception:
                logger.error("Computer failure cleanup failed; operator release required (details suppressed)")
            return ToolResult(
                json.dumps({"status": "unknown", "reason": "outcome_unknown", **guidance("outcome_unknown", terminal=True)}),
                ok=False,
                error="outcome_unknown",
                uncertain_outcome=True,
                tool_name=name,
            )

    async def _handle_computer_session(self, values):
        return await self._tool("computer_session", values)

    async def _handle_computer_observe(self, values):
        return await self._tool("computer_observe", values)

    async def _handle_computer_act(self, values):
        return await self._tool("computer_act", values)

    async def validate_delivery(self, st, block, image):
        """Consume only this invocation's native image, never transcript evidence."""
        from .vision import VisionError, _validate_native_frame

        grant = _grant.get()
        if (
            grant is None
            or grant.nonvisual_operation is not None
            or grant.call_id != str(block.id)
            or grant.context != self._context(st)
            or not self.grant_allows(block.name, st.user_id, str(st.message.channel.id))
            or not any(image is issued for issued in grant.images)
        ):
            raise VisionError("Computer observation delivery is not authorized")
        grant.images.clear()
        native = image.get("__image_block__")
        if (
            not isinstance(native, dict)
            or native.get("type") != "image"
            or "__computer_frame__" not in native
            or not isinstance(image.get("__prompt__"), str)
            or image.get("__computer_frame__") != native["__computer_frame__"]
        ):
            raise VisionError("Invalid computer observation response")
        metadata = _validate_native_frame(native)
        await self.controller.validate_observation_delivery(
            grant.context, metadata, native["__computer_frame__"]["sha256"]
        )

    @staticmethod
    def output_image(result):
        from .vision import FrameCrop, FrameMetadata, VisionError, observation_image

        # Render provenance comes from the capture adapter, never from comparing
        # frame/source dimensions (an overview may be downsampled, not cropped).
        values = dict(result["frame_metadata"])
        transform = values.pop("delivered_to_source")
        if values.get("crop") is not None:
            values["crop"] = FrameCrop(**values["crop"])
        values["resize_scale"] = tuple(values["resize_scale"])
        metadata = FrameMetadata(**values)
        source = result["source"]
        if (
            transform != metadata.delivered_to_source.public()
            or transform != result["delivered_to_source"]
            or any(
                getattr(metadata, key) != result[key]
                for key in (
                    "observation_id",
                    "session_id",
                    "generation",
                    "captured_monotonic_ns",
                    "consent_generation",
                    "width",
                    "height",
                )
            )
            or any(
                getattr(metadata, key) != source[key]
                for key in ("source_id", "source_revision", "consent_generation")
            )
            or (metadata.source_width, metadata.source_height)
            != (source["pixel_width"], source["pixel_height"])
        ):
            raise VisionError("Observation render binding mismatch")
        image = observation_image(result["image_bytes"], metadata)
        if result.get("image_detail") == "high":
            # Keep this on the one in-memory image, outside the immutable native
            # geometry, evidence digest and return-to-overview arguments.
            image["__image_block__"]["__computer_image_detail__"] = "high"
        if "return_to_overview" in result:
            image["__prompt__"] += (
                "\nUse this crop's NEW observation binding and delivered-image coordinates. "
                "For a fresh overview of this monitor, call computer_observe with the "
                "return_to_overview arguments below."
            )
        public = {k: v for k, v in result.items() if k != "image_bytes"}
        image["__prompt__"] += "\n" + json.dumps(public, ensure_ascii=True, separators=(",", ":"))
        return image

    async def stop_context(self, context):
        await self.controller.session(context, {"operation": "stop"})

    async def finish_turn(self, st, *, completed: bool = True):
        # Raw /api/execute turns deliberately have no browser-session binding
        # and therefore cannot own foreground desktop state. Their generic
        # turn-finalizer still reaches this facade; there is nothing to clean
        # up, and routing them through _context() would turn that expected lack
        # of authority into a spurious cleanup error. Bound web turns and
        # Discord turns retain the normal ownership-checked cleanup path.
        if getattr(st.message, "_odin_source", None) == "web":
            binding = getattr(st.message, "_computer_web_session_id", None)
            if not isinstance(binding, str) or not binding:
                return None
        if completed:
            return await self.controller.finish_turn(self._context(st))
        return await self.controller.finish_turn(self._context(st), completed=False)

    async def stop_channel(self, owner_id, channel_id):
        from .models import RequestContext

        await self.stop_context(
            RequestContext(str(owner_id), str(channel_id), "operator-stop", "localhost")
        )

    async def set_enabled(self, enabled):
        await self.controller.set_enabled(bool(enabled))

    async def close(self):
        if self._closed:
            return
        await self.controller.close()
        # Keep a failed cleanup's controller/evidence usable for emergency retry.
        # A manager must not replace it and lose the only owner of a live backend.
        if getattr(self.controller, "_live", None):
            raise RuntimeError("Computer cleanup incomplete; runtime retained")
        if self._owns_store:
            self.controller.store.close()
        self._closed = True

    def _operator_context(self, owner_id, web_session_id, *, emergency=False):
        from .models import RequestContext

        if (
            (not self.bot.config.computer.enabled and not emergency)
            or not owner_id
            or not web_session_id
        ):
            raise PermissionError("Computer unavailable")
        context = RequestContext(
            str(owner_id),
            self.web_binding(web_session_id),
            "web-operator",
            "localhost",
            surface="webui",
        )
        if not self._authorize(context):
            raise PermissionError("Computer unavailable")
        return context

    async def _operator_session(self, operation, *, owner_id, web_session_id,
                                session_id=None, generation=None):
        context = self._operator_context(
            owner_id, web_session_id, emergency=operation in {"status", "stop"}
        )
        selection = ({"session_id": session_id, "generation": generation}
                     if session_id is not None or generation is not None else {})
        result = await self.controller.operator_session(context, operation, **selection)
        return {**result, "available": True, "operator_id": owner_id}

    async def operator_status(self, **identity):
        return await self._operator_session("status", **identity)

    async def operator_stop(self, **identity):
        return await self._operator_session("stop", **identity)

    async def operator_pause(self, **identity):
        return await self._operator_session("pause", **identity)

    async def operator_observe(self, *, owner_id, web_session_id, session_id=None,
                               generation=None):
        # Operator capture needs a dedicated read-only controller API, never
        # fake an active foreground turn to bypass its generation/turn fence.
        context = self._operator_context(owner_id, web_session_id)
        return await self.controller.operator_observe(
            context, session_id=session_id, generation=generation)

    async def operator_evidence(self, *, owner_id, web_session_id, evidence_id):
        return await self.controller.read_evidence(
            self._operator_context(owner_id, web_session_id), evidence_id
        )

    async def operator_export(self, *, owner_id, web_session_id, name, session_id=None,
                              generation=None):
        context = self._operator_context(owner_id, web_session_id)
        return await self.controller.operator_export(
            context, name, session_id=session_id, generation=generation)

    async def operator_download(self, *, owner_id, web_session_id, artifact_id):
        return await self.operator_evidence(
            owner_id=owner_id, web_session_id=web_session_id, evidence_id=artifact_id
        )

    async def operator_recover(self, *, owner_id, web_session_id, session_id, generation):
        context = self._operator_context(owner_id, web_session_id, emergency=True)
        return await self.controller.reconcile_recovery(context, session_id, generation)

    async def operator_release_owned_input(
        self, *, owner_id, web_session_id, session_id, generation
    ):
        context = self._operator_context(owner_id, web_session_id, emergency=True)
        return await self.controller.operator_release_owned_input(context, session_id, generation)

    async def operator_reconcile(
        self, *, owner_id, web_session_id, session_id, generation, acknowledgment
    ):
        context = self._operator_context(owner_id, web_session_id, emergency=True)
        return await self.controller.operator_reconcile(
            context, session_id, generation, acknowledgment
        )

    async def operator_acknowledge_legacy(
        self, *, owner_id, web_session_id, session_id, generation, acknowledgment
    ):
        context = self._operator_context(owner_id, web_session_id, emergency=True)
        return await self.controller.acknowledge_legacy_recovery(
            context, session_id, generation, acknowledgment
        )
