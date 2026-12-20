"""Measured effect contracts, independent of dispatch and release acknowledgements."""

from io import BytesIO
from math import ceil, hypot, pi, sqrt
from typing import Any

from .models import ComputerError
from .policy import exact_keys, integer

EFFECT_TYPES = {
    "visual_change",
    "pointer_at",
    "region_changed",
    "dialog_appeared",
    "menu_appeared",
    "window_gone",
    "field_text_equals",
}
PHASES = {"preflight", "dispatch", "release", "verification", "complete"}
#: Target checks an X11 guardian makes after its pointer move and before the
#: press. Refused there, only motion was sent: nothing was pressed or typed.
_PRE_PRESS_REFUSALS = frozenset({
    "pointer_scope_changed",
    "application_scope_changed",
    "application_scope_unavailable",
    "shared_pointer_changed",
})


def _released_x11_guardian_interruption(raw: dict) -> bool:
    """Recognize an X11 guardian's clean, partial dispatch boundary."""
    diagnostics = raw.get("diagnostics")
    if type(diagnostics) is not dict:
        return False
    planned = diagnostics.get("steps_planned")
    completed = diagnostics.get("steps_completed")
    proof = raw.get("overlap_release_proof")
    key_overlap = (
        raw.get("reason") == "human_input_overlap"
        and raw.get("overlap_uncertain") is True
        and type(proof) is dict
        and set(proof) == {
            "kind", "helper_fenced", "ledger_empty", "synthetic_endpoints_all_up",
            "key_only_overlap",
        }
        and proof["kind"] == "shared_xtest_all_up_after_key_overlap"
        and all(proof[field] is True for field in proof if field != "kind")
    )
    # A pre-press target refusal after motion alone: on 2026-11-01 a Krita
    # dropdown item refused this way ended the whole session as terminal.
    pre_press = (
        raw.get("reason") in _PRE_PRESS_REFUSALS
        and raw.get("motion_only") is True
        and raw.get("overlap_uncertain") is False
    )
    return (
        raw.get("status") == "unknown"
        and (key_overlap or pre_press or (
            raw.get("reason") == "input_dispatch_expired"
            and raw.get("overlap_uncertain") is False
        ))
        and raw.get("injected") is True
        and raw.get("released") is True
        and raw.get("shared_pointer") is True
        and raw.get("shared_keyboard") is True
        and raw.get("pointer") == "shared"
        and raw.get("keyboard_focus") == "shared"
        and raw.get("persistent_input_devices") is False
        and raw.get("owned_devices") == "not_created"
        and diagnostics.get("phase") == "dispatch"
        and diagnostics.get("release") == "confirmed"
        and diagnostics.get("reason") == raw["reason"]
        and type(planned) is int
        and type(completed) is int
        and 0 <= completed <= planned <= 100_000
        and (completed < planned or key_overlap)
    )


def expectation_arguments(expected):
    exact_keys(expected, {"type", "x", "y", "width", "height", "target", "text"}, {"type"})
    kind = expected["type"]
    if type(kind) is not str or kind not in EFFECT_TYPES:
        raise ComputerError("unsupported_postcondition")
    fields = {
        "pointer_at": {"x", "y"},
        "region_changed": {"x", "y", "width", "height"},
        "field_text_equals": {"target", "text"},
    }.get(kind, set())
    exact_keys(expected, {"type"} | fields, {"type"} | fields)
    for key in fields & {"x", "y", "width", "height"}:
        integer(expected[key], 1 if key in {"width", "height"} else 0, 999_999)
    if kind == "field_text_equals":
        from .geometry import GeometryError, opaque_id

        try:
            opaque_id(expected["target"])
            text = expected["text"]
            if type(text) is not str or len(text) > 512 or "\x00" in text:
                raise ValueError
            text.encode("utf-8")
        except (ValueError, GeometryError):
            raise ComputerError("invalid_arguments") from None


def execution_receipt(raw, result):
    """Preserve release even on missing verification; never forward native prose."""
    from .error_guidance import _GROUP_PREFLIGHT, safety_terminal

    raw = raw if type(raw) is dict else {}
    released = raw.get("released") is True
    injected = raw.get("injected") if type(raw.get("injected")) is bool else None
    result["execution"] = {"injected": injected, "sent": injected, "released": released}
    result.setdefault("verification", {"status": "unavailable"})
    if not released:
        result.update(status="unknown", reason="input_release_unknown")
    elif result["status"] == "unknown":
        result.update(status="interrupted", reason="effect_unknown_reconcile_no_replay")
    if (released and raw.get("status") == "interrupted"
            and raw.get("reason") == "hyprland_dispatch_interrupted_after_release"):
        # Preserve this bounded native interruption reason through visual/pointer
        # normalization. It proves neither completion nor replay safety.
        result.update(status="interrupted", reason=raw["reason"])
        result["verification"] = {"status": "unavailable"}
        # Retain bounded safety facts INSIDE the persisted verification schema,
        # not new top-level fields rejected by Store.finish_action. Other
        # backends keep their existing receipt contract unchanged.
        safety = result["verification"]
        for key in ("terminal", "uncertain_outcome", "fresh_session_required", "held_input"):
            if raw.get(key) is True:
                safety[key] = True
        if raw.get("release_confirmed") is False:
            safety["release_confirmed"] = False
        if raw.get("state") in {"unknown", "quarantined", "closed", "cancelled"}:
            safety["state"] = raw["state"]
        if type(raw.get("cleanup")) is dict and raw["cleanup"].get("complete") is not True:
            safety["cleanup"] = {"complete": False}
    diagnostics = raw.get("diagnostics", {})
    diagnostics = diagnostics if type(diagnostics) is dict else {}
    planned, completed = (diagnostics.get(k) for k in ("steps_planned", "steps_completed"))
    incomplete = type(planned) is int and type(completed) is int and completed != planned
    failed_reason = any(
        type(reason) is str and reason not in {"complete", "completed"}
        for reason in (diagnostics.get("reason"), raw.get("reason"))
    )
    if (
        released
        and result["status"] in {"executed", "verified", "not_satisfied"}
        and (incomplete or failed_reason or diagnostics.get("release") == "unknown")
    ):
        # Pixel changes or a final pointer location cannot make a partial native
        # plan complete. Keep its actual release evidence, require reconciliation,
        # and never promote this receipt back to success in effect verification.
        result.update(status="interrupted", reason="effect_unknown_reconcile_no_replay")
        result["verification"] = {"status": "unavailable"}
    phase = diagnostics.get("phase")
    safe: dict[str, Any] = {
        "phase": phase
        if type(phase) is str and phase in PHASES
        else ("verification" if injected else "dispatch"),
        "release": "confirmed" if released else "unknown",
        "replay_allowed": False,
    }
    for key in ("steps_planned", "steps_completed"):
        value = diagnostics.get(key)
        if type(value) is int and 0 <= value <= 100_000:
            safe[key] = value
    reason = raw.get("reason")
    if type(reason) is str and reason in {
        "complete",
        "input_dispatch_expired",
        "input_lease_expired",
        "controller_closed",
        "application_scope_changed",
        "application_scope_unavailable",
        "pointer_scope_changed",
        "shared_pointer_changed",
        "keyboard_modifiers_busy",
        "human_input_overlap",
        "input_cancelled",
        "invalid_polyline",
        "unsupported_character",
        "unsupported_key",
        "native_input_failed",
        "input_scope_changed",
        "input_revoked",
    }:
        safe["reason"] = reason
    if result["status"] in {"interrupted", "unknown"}:
        safe["next_action"] = "stop" if not released else "observe_and_reconcile"
    result["diagnostics"] = safe
    # Preserve only bounded, known pre-input native refusal codes. Stripping
    # these into backend_refused makes a harmless stale frame look like an
    # unknown release to the caller. No raw native messages cross this boundary.
    if (raw.get("status") == "unavailable" and injected is False and released
            and phase == "preflight" and reason in _GROUP_PREFLIGHT | {
                "hyprland_observation_changed",
                "hyprland_observation_expired",
                "hyprland_fresh_application_observation_required",
                "hyprland_focus_changed_before_dispatch",
                "hyprland_focus_changed",
                "hyprland_scope_evidence_expired",
                "hyprland_capture_settle_budget_exhausted",
                "hyprland_capture_scope_changed",
                "hyprland_application_group_target_changed",
            }):
        result["reason"] = reason
        safe["reason"] = reason
    # Keep negative nested safety evidence for every reason, not a special-case
    # interruption allowlist. Do not forward raw native prose or large receipts.
    clean_x11_interruption = (
        _released_x11_guardian_interruption(raw)
        and not safety_terminal({**raw, "status": "interrupted"})
    )
    if safety_terminal(raw) and not clean_x11_interruption:
        result["verification"]["terminal"] = True
    path = raw.get("targeting_path")
    if type(path) is str and path in {
        "native_atspi_identity",
        "explicit_pixel_region",
        "observed_pixel_coordinates",
        "native_window_focus",
    }:
        result["targeting"] = {"path": path}
        if path == "explicit_pixel_region":
            result["targeting"].update(
                accessible_identity=False,
                text_readback=False,
                field_focus="visually_grounded_not_semantically_proven",
                contents_require_visual_inspection=True,
            )
    return result


def human_preflight_refusal(raw):
    """The guardian sent nothing because a person was typing, pointing or
    holding a modifier key (typing refuses while one is down).

    Only this exact shape may be retried after a yield: no injection, confirmed
    release, preflight phase, zero completed steps, human overlap or a held
    modifier as the cause. The retry's own preflight checks the keyboard again.
    """
    diagnostics = raw.get("diagnostics") if type(raw) is dict else None
    return bool(
        type(raw) is dict
        and raw.get("status") == "unavailable"
        and raw.get("injected") is False
        and raw.get("released") is True
        and type(diagnostics) is dict
        and diagnostics.get("phase") == "preflight"
        and diagnostics.get("steps_completed") == 0
        and (
            "human_input_overlap" in (raw.get("reason"), diagnostics.get("reason"))
            or raw.get("reason") == diagnostics.get("reason") == "keyboard_modifiers_busy"
        )
    )


def human_yield_attempt(raw):
    """The yielded first attempt as receipt evidence: what it sent before stopping."""
    diagnostics = raw.get("diagnostics") if type(raw.get("diagnostics")) is dict else {}
    return {
        "reason": diagnostics.get("reason") or raw.get("reason"),
        "phase": diagnostics.get("phase"),
        "steps_completed": diagnostics.get("steps_completed"),
        "injected": raw.get("injected") is True,
        "motion_only": raw.get("motion_only") is True,
    }


def human_yield_retryable(raw):
    """A person's input stopped the guardian before any button or key was sent.

    Either nothing was dispatched (preflight), or a clean, released partial
    dispatch handed only pointer moves to the injector, so no click, key or
    semantic effect can have reached the application.
    """
    if human_preflight_refusal(raw):
        return True
    return bool(
        type(raw) is dict
        and raw.get("reason") == "human_input_overlap"
        and raw.get("motion_only") is True
        and _released_x11_guardian_interruption(raw)
    )


def effect_receipt(raw, observation, expected, target=None):
    from .actions import click_receipt
    from .gui_actions import visual_receipt

    kind = expected["type"]
    if kind == "field_text_equals":
        if (
            type(raw) is dict
            and raw.get("status") == "unavailable"
            and raw.get("injected") is False
            and raw.get("released") is True
        ):
            result = {"status": "unavailable", "reason": "backend_refused"}
        else:
            result = {
                "status": "executed"
                if type(raw) is dict
                and raw.get("status") in {"executed", "verified", "not_satisfied"}
                else "unknown"
            }
    else:
        result = (
            click_receipt(raw, observation, target)
            if kind == "pointer_at"
            else visual_receipt(raw, observation)
        )
    result = execution_receipt(raw, result)
    if kind == "pointer_at":
        return result
    evidence = raw.get("postcondition", {}) if type(raw) is dict else {}
    evidence = evidence if type(evidence) is dict else {}
    same_app = result.get("verification", {}).get("target_application_matches") is True
    native_binding = all(
        type(evidence.get(key)) is type(getattr(observation.source, key))
        and evidence.get(key) == getattr(observation.source, key)
        for key in ("source_id", "source_revision", "consent_generation")
    )
    group_transition = evidence.get("application_group_transition")
    if (
        native_binding and same_app
        and result["execution"]["released"]
        and result["execution"]["injected"] is True
        and result["status"] not in {"unknown", "interrupted", "unavailable"}
        and type(group_transition) is dict
        and group_transition.get("method") == "native_application_group_member_transition"
        and all(type(group_transition.get(key)) is str
                and 1 <= len(group_transition[key]) <= 128 for key in ("before", "after"))
        and group_transition["before"] != group_transition["after"]
    ):
        # A focused member transition is not proof a dialog was newly mapped.
        # Expose only that distinction, never the private native member IDs.
        result["verification"]["application_group_transition"] = {
            "method": "native_application_group_member_transition",
            "changed": True,
            "newly_mapped": "unmeasured",
        }
    transition = evidence.get("transition")
    if (
        native_binding
        and same_app
        and type(transition) is dict
        and transition.get("method") == "native_complete_map_inventory_transition"
        and type(transition.get("appeared")) is bool
        and transition.get("kind") in {"dialog", "menu", "normal"}
    ):
        result["verification"]["native_transition"] = {
            key: transition[key] for key in ("method", "appeared", "kind")
        }
    if type(raw) is dict and raw.get("post_release_settle_interrupted") is True:
        # A later view can still be delivered for inspection, but it cannot
        # verify this effect across the sampled identity/safety boundary.
        if result["status"] not in {"unknown", "interrupted", "unavailable"}:
            result["status"] = "executed"
        if kind == "window_gone":
            # A raster comparison is not a native close measurement.
            result["verification"] = {}
        result["verification"].update(
            status="unavailable",
            type=kind,
            target_application_matches=False,
            reason="target_changed_observe_again",
        )
        return result
    if kind == "visual_change":
        if (
            result["status"] == "verified"
            and result["verification"].get("native_transition") == {
                "method": "native_complete_map_inventory_transition",
                "kind": "dialog",
                "appeared": False,
            }
            and type(transition) is dict
            and transition.get("returned_to_transient_parent") is True
        ):
            # The sampled raster changed, but the close is not yet verified
            # against the returned view. A capture failure must not persist it
            # as a successful effect.
            result["status"] = "executed"
            result["verification"]["status"] = "unavailable"
        return result
    if result.get("reason") == "hyprland_dispatch_interrupted_after_release":
        # Preserve the safety facts above for region/dialog/field expectations
        # too. An interrupted plan has no measured effect to promote below.
        result["verification"]["type"] = kind
        return result
    native_transition = result["verification"].get("native_transition")
    result["verification"] = {
        "status": "unavailable",
        "type": kind,
        "target_application_matches": same_app,
    }
    if native_transition is not None:
        result["verification"]["native_transition"] = native_transition
    if (
        not result["execution"]["released"]
        or result["execution"]["injected"] is not True
        or result["status"] == "interrupted"
    ):
        return result
    satisfied = None
    method = None
    if kind == "window_gone" and native_binding:
        if evidence.get(
            "target_state_method"
        ) == "native_window_state_after_release" and evidence.get("target_state") in {
            "destroyed",
            "unmapped",
            "viewable",
            "unviewable",
        }:
            satisfied = evidence["target_state"] in {"destroyed", "unmapped"}
            method = "native_window_state_after_release"
            result["verification"]["target_state"] = evidence["target_state"]
            result["verification"]["target_disappeared"] = satisfied
    elif kind in {"dialog_appeared", "menu_appeared"} and native_binding and same_app:
        transition = evidence.get("transition")
        if (
            type(transition) is dict
            and transition.get("method") == "native_complete_map_inventory_transition"
            and type(transition.get("appeared")) is bool
            and transition.get("kind") in {"dialog", "menu", "normal"}
        ):
            satisfied = transition["appeared"] and transition["kind"] == kind.removesuffix(
                "_appeared"
            )
            method = "native_complete_map_inventory_transition"
            if (kind == "menu_appeared" and not transition["appeared"]
                    and transition.get("menu_visible") is True):
                # Hover can open a submenu before the click. Observed presence
                # is useful evidence, not proof of appearance or permission to
                # continue a plan through it. The checkpoint supplies the view.
                result["status"] = "executed"
                result["verification"].update(
                    status="observed", method=method, menu_visible=True, newly_mapped=False,
                    visual_review_required=True,
                )
                return result
    elif kind == "field_text_equals" and native_binding:
        actual = evidence.get("actual")
        if (
            evidence.get("type") == kind
            and evidence.get("target") == expected["target"]
            and evidence.get("method") == "accessibility_text_after_release"
            and evidence.get("target_application_matches") is True
            and type(actual) is dict
            and actual.get("text_complete") is True
            and type(actual.get("text")) is str
            and len(actual["text"]) <= 512
        ):
            text_matches = actual["text"] == expected["text"]
            # EditableText can update a widget's buffer without emitting its
            # application's commit/change signal. Even exact same-node readback
            # does not prove adoption (for example a Qt colour-dialog hex field).
            # A mismatch disproves the request; a match leaves adoption unknown.
            satisfied = None if text_matches else False
            result["verification"].update(
                text_matches=text_matches,
                application_adoption="unproven",
            )
            same_app = True
            method = "accessibility_text_after_release"
    if result["status"] != "interrupted":
        result["status"] = (
            "executed" if satisfied is None else ("verified" if satisfied else "not_satisfied")
        )
    result["verification"].update(
        status=(
            "unavailable" if satisfied is None else ("satisfied" if satisfied else "not_satisfied")
        ),
        method=method,
        target_application_matches=same_app,
    )
    return result


def reconcile_menu_view(result, backend, *, binding_matches):
    """A fallback checkpoint may no longer show the popup sampled at release."""
    evidence = result.get("verification", {})
    if evidence.get("menu_visible") is not True:
        return False
    check = getattr(backend, "menu_visible_in_frame", None)
    if (binding_matches and result.get("status") == "executed"
            and callable(check) and check() is True):
        return True
    evidence.pop("menu_visible")
    evidence["menu_visible_at_release"] = True
    if evidence.get("status") == "observed":
        evidence["status"] = "unavailable"
    return False


def measured_disappearance(result):
    """A released, bound native close, never inferred from loss of focus."""
    verification = result.get("verification", {})
    return (
        result.get("status") == "verified"
        and verification.get("type") == "window_gone"
        and verification.get("method") == "native_window_state_after_release"
        and verification.get("target_disappeared") is True
    )


def measured_appearance(result):
    """Accept only newly mapped same-app native dialogs/menus, not pixel guesses.

    Only effect_receipt's bound native evidence may populate native_transition.
    This allows a visual dialog open without granting fresh input or excusing
    an unmeasured modal/focus change.
    """
    verification = result.get("verification", {})
    transition = verification.get("native_transition", {})
    return (
        result.get("status") == "verified"
        and verification.get("target_application_matches") is True
        and transition.get("method") == "native_complete_map_inventory_transition"
        and transition.get("appeared") is True
        and transition.get("kind") in {"dialog", "menu"}
    )


def measured_dialog_return(result, raw, before, after):
    """Bind the sampled close to the actual focused checkpoint, not a sibling view."""
    verification = result.get("verification", {})
    transition = verification.get("native_transition", {})
    execution = result.get("execution", {})
    binding = after.recovery_binding
    scope = binding.get("scope") if type(binding) is dict else None
    raw = raw if type(raw) is dict else {}
    evidence = raw.get("postcondition")
    sampled = evidence.get("transition") if type(evidence) is dict else None
    actual = evidence.get("actual") if type(evidence) is dict else None
    proof = raw.get("dialog_return_checkpoint")
    return (
        (
            measured_disappearance(result)
            or (
                result.get("status") == "executed"
                and verification.get("type") == "visual_change"
                and verification.get("method") == "raster_digest_after_release"
                and type(actual) is dict
                and verification.get("actual") == actual
                and actual.get("before_sha256") != actual.get("after_sha256")
            )
        )
        and verification.get("target_application_matches") is True
        and execution.get("injected") is True
        and execution.get("released") is True
        and transition.get("method") == "native_complete_map_inventory_transition"
        and transition.get("kind") == "dialog"
        and transition.get("appeared") is False
        and type(sampled) is dict
        and sampled.get("returned_to_transient_parent") is True
        and before.modal is not None
        and before.modal_kind == "safe_application"
        and after.focused is True
        and after.modal_kind in (None, "safe_application")
        and before.modal != after.modal
        and before.scope == after.scope
        and before.source.source_id == after.source.source_id
        and before.source.source_revision != after.source.source_revision
        and before.source.pixel_width == after.source.pixel_width
        and before.source.pixel_height == after.source.pixel_height
        and before.source.input_region_id == after.source.input_region_id
        and before.source.pixel_to_input == after.source.pixel_to_input
        and (before.width, before.height) == (after.width, after.height)
        and before.delivered_to_source == after.delivered_to_source
        and type(actual) is dict
        and after.image_sha256 == actual.get("after_sha256")
        and type(proof) is dict
        and type(scope) is dict
        and type(proof.get("incarnation_epoch")) is int
        and proof["incarnation_epoch"] == binding.get("incarnation_epoch")
        and type(proof.get("fingerprint")) is str
        and bool(proof["fingerprint"])
        and proof["fingerprint"] == scope.get("fingerprint")
    )


def confirm_dialog_return(result, raw, before, after):
    if not measured_dialog_return(result, raw, before, after):
        return False
    result["status"] = "verified"
    result["verification"]["status"] = "satisfied"
    result["verification"]["native_transition"]["returned_to_transient_parent"] = True
    return True


def stroke_effect(result, action, before, after, *, binding_matches,
                  recovered_binding_matches=False):
    """Report localized raster evidence without inventing semantic mark proof.

    Polylines also drag sliders, selections and windows. No canvas/tool/brush
    identity is part of this contract, so even perfect path coverage cannot
    prove a painted mark. For an explicit region check the path is supplemental:
    it neither proves nor disproves that the requested rectangle changed.
    """
    if action.get("type", action.get("operation")) not in {"polyline", "drag"}:
        return
    if result.get("status") in {"unknown", "interrupted", "unavailable"}:
        return
    verification = result.setdefault("verification", {})
    verification["semantic_mark_verified"] = False
    if recovered_binding_matches is True:
        # A coordinator can independently re-prove the exact pre-dispatch target
        # after a released focus excursion. Preserve the original native sample
        # (including a false target_application_matches) rather than rewriting it.
        verification["recovered_target_binding_matches"] = True
    evidence, reason = _stroke_path_evidence(
        action, before, after, binding_matches, result.get("execution", {}),
        verification.get("target_application_matches") is True or recovered_binding_matches is True,
    )
    if evidence is not None:
        verification["path_evidence"] = evidence
    # A drag requests a selection, slider or shape just as often as a line.
    # Its visual_change contract is the ordinary bound raster verdict, not
    # ink along a corridor. Never promote a failed or unmeasured comparison.
    if verification.get("type") == "region_changed" or (
        action.get("operation", action.get("type")) == "drag"
        and verification.get("type") == "visual_change"
    ):
        return
    result["status"] = "executed"
    verification.update(
        status="unavailable",
        method="delivered_path_pixels_after_release",
        scope="requested_path_raster_evidence_only",
        reason=reason,
    )


def _stroke_path_evidence(action, before, after, binding_matches, execution, target_matches):
    # Keep fixed reason assignments visible to the audit vocabulary scanner.
    if not binding_matches or before is None or after is None:
        reason = "stroke_evidence_binding_unavailable"
        return None, reason
    from PIL import Image, ImageChops, ImageDraw

    try:
        with Image.open(BytesIO(before)) as old, Image.open(BytesIO(after)) as new:
            points = action.get("points")
            if (
                old.size != new.size
                or type(points) is not list
                or not 2 <= len(points) <= 256
                or any(
                    type(p) not in {list, tuple}
                    or len(p) != 2
                    or any(type(v) is not int for v in p)
                    or not 0 <= p[0] < old.width
                    or not 0 <= p[1] < old.height
                    for p in points
                )
            ):
                reason = "stroke_evidence_geometry_unavailable"
                return None, reason
            # Fixed narrow delivered-pixel corridor is evidence, not a guessed
            # brush width. Count every RGB difference, including red-only edits.
            channels = ImageChops.difference(old.convert("RGB"), new.convert("RGB")).split()
            difference = ImageChops.lighter(
                ImageChops.lighter(channels[0], channels[1]), channels[2]
            ).point(lambda v: 255 if v else 0)
            mask = Image.new("L", old.size)
            ImageDraw.Draw(mask).line([tuple(p) for p in points], fill=255, width=5)
            changed = difference.histogram()[255]
            path_changed = ImageChops.multiply(difference, mask).histogram()[255]
            path_pixels = mask.histogram()[255]
            segments = [
                (a, b, hypot(b[0] - a[0], b[1] - a[1]))
                for a, b in zip(points, points[1:], strict=False)
            ]
            length = sum(segment[2] for segment in segments)
            hits = 0
            # Distributed interior samples reject a cursor repaint at either
            # endpoint. This is only continuation evidence for already-grounded
            # disconnected strokes, not proof of brush, color, or mark semantics.
            for sample in range(1, 9):
                remaining = length * sample / 9
                for a, b, segment_length in segments:
                    if segment_length and remaining <= segment_length:
                        ratio = remaining / segment_length
                        x = round(a[0] + ratio * (b[0] - a[0]))
                        y = round(a[1] + ratio * (b[1] - a[1]))
                        hits += (
                            difference.crop(
                                (
                                    max(0, x - 2),
                                    max(0, y - 2),
                                    min(old.width, x + 3),
                                    min(old.height, y + 3),
                                )
                            ).getbbox()
                            is not None
                        )
                        break
                    remaining -= segment_length
            span = hypot(
                max(p[0] for p in points) - min(p[0] for p in points),
                max(p[1] for p in points) - min(p[1] for p in points),
            )
            # Share of the change near the stroke, in a corridor sized from the
            # stroke's own measured ink (a round brush paints about L*w + pi*w*w/4
            # pixels). A wide brush, or ink over earlier ink, is not mistaken for
            # change elsewhere; a panel or scroll away from the path still is.
            from .grounding import OWN_STROKE_MARGIN, OWN_STROKE_MAX_RADIUS, OWN_STROKE_RADIUS

            width = (sqrt(length * length + pi * changed) - length) / (pi / 2)
            radius = min(OWN_STROKE_MAX_RADIUS,
                         max(OWN_STROKE_RADIUS, ceil(width / 2) + OWN_STROKE_MARGIN))
            near = Image.new("L", old.size)
            near_draw = ImageDraw.Draw(near)
            near_draw.line([tuple(p) for p in points], fill=255, width=2 * radius + 1)
            for px, py in points:
                near_draw.ellipse((px - radius, py - radius, px + radius, py + radius), fill=255)
            near_changed = ImageChops.multiply(difference, near).histogram()[255]
            # A short stroke (a dot, dash or nudge) cannot be told from a cursor
            # repaint, so its mark is left to the plan's final visual review
            # instead of ending the plan. Clean dispatch and bounded change
            # elsewhere are still required, and every next anchor is rechecked.
            short = span < 24
            continuation = (
                execution.get("injected") is True
                and execution.get("released") is True
                and target_matches
                and changed - path_changed <= old.width * old.height * 0.2
                and (short or (hits >= 6 and (path_changed >= changed * 0.1
                                              or near_changed >= changed * 0.6)))
            )
            evidence = {
                "changed_pixels": changed,
                "path_changed_pixels": path_changed,
                "path_pixels": path_pixels,
                "path_coverage": round(path_changed / path_pixels, 4) if path_pixels else 0,
                "outside_path_changed_pixels": changed - path_changed,
                "corridor_width_delivered_pixels": 5,
                "interior_samples_changed": hits,
                "interior_samples": 8,
                "continuation_supported": continuation,
                "short_stroke_unverified": short,
                "ink_radius_delivered_pixels": radius,
                "near_changed_pixels": near_changed,
            }
            reason = (
                "requested_mark_requires_visual_inspection" if path_changed
                else "no_requested_path_raster_change"
            )
            return evidence, reason
    except (OSError, ValueError):
        reason = "stroke_evidence_pixels_unavailable"
        return None, reason


def region_effect(result, expected, before, after, *, binding_matches):
    """Compare only the requested delivered-image region, never changed geometry."""
    if (
        expected["type"] != "region_changed"
        or not binding_matches
        or result.get("status") in {"interrupted", "unknown", "unavailable"}
        or result.get("execution", {}).get("injected") is not True
        or result.get("execution", {}).get("released") is not True
        or result.get("verification", {}).get("target_application_matches") is not True
    ):
        return
    changed = delivered_region_changed(expected, before, after)
    result["status"] = "verified" if changed else "not_satisfied"
    result["verification"].update(
        type="region_changed",
        status="satisfied" if changed else "not_satisfied",
        method="delivered_region_pixels_after_release",
        scope="region_raster_change_only",
    )


def delivered_region_changed(expected, before, after):
    """Shared delivered-pixel test for verification and optional repaint settling."""
    from PIL import Image, ImageChops

    x, y, width, height = (expected[k] for k in ("x", "y", "width", "height"))
    with Image.open(BytesIO(before)) as old, Image.open(BytesIO(after)) as new:
        if old.size != new.size or x + width > old.width or y + height > old.height:
            raise ComputerError("postcondition_region_changed_geometry")
        box = (x, y, x + width, y + height)
        return ImageChops.difference(
            old.crop(box).convert("RGB"), new.crop(box).convert("RGB")
        ).getbbox() is not None
