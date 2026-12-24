"""Presentation-only recovery guidance. Never grants input or retries actions."""

from __future__ import annotations

import re

from .admission import InputAdmissionError
from .models import ComputerError


class InputBoundaryError(ComputerError):
    """Controller refusal with explicit, server-owned input-boundary evidence.

    Only use where the controller has established non-dispatch or clean release.
    A reason string alone must never acquire these facts in the presentation layer.
    """

    def __init__(self, code: str, *, execution: dict, state: str):
        super().__init__(code)
        self.execution = dict(execution)
        self.state = state


_SELECTION = frozenset(
    {
        "target_selection_required",
        "target_selection_stale",
        "target_selection_changed",
        "invalid_source_selection",
        "source_selection_unavailable",
        "hyprland_explicit_output_changed",
        "hyprland_stale_topology_epoch",
        "hyprland_stale_or_ineligible_candidate",
    }
)
_OBSERVATION = frozenset(
    {
        "stale_observation",
        "stale_source_binding",
        "geometry_changed",
        "visual_target_changed",
        "sequence_visual_target_changed",
        "observation_expired",
        "wayland_scope_evidence_stale",
        "wayland_scope_evidence_expired",
        "hyprland_fresh_application_observation_required",
        "hyprland_observation_expired",
        "hyprland_observation_changed",
        "hyprland_capture_settle_budget_exhausted",
        "hyprland_scope_evidence_expired",
        "hyprland_capture_scope_changed",
        "hyprland_fractional_or_unknown_geometry",
        "hyprland_snapshot_capacity",
        "hyprland_fresh_observation_required",
        "hyprland_application_group_target_changed",
    }
)
_FOCUS = frozenset(
    {
        "input_focus_unavailable",
        "hyprland_focus_changed",
        "hyprland_focus_changed_before_dispatch",
        "hyprland_focus_outside_source",
        "human_focus_changed",
        "hyprland_native_focus_not_confirmed",
        "hyprland_unknown_or_nonnative_focus",
    }
)
_SESSION_STATE = frozenset(
    {
        "stale_generation",
        "resume_unavailable",
        "hyprland_resume_retryable",
    }
)
_GROUP_PREFLIGHT = frozenset(
    {
        "hyprland_stale_snapshot",
        "hyprland_application_group_target_epoch",
        "hyprland_application_group_member_refused",
        "hyprland_application_group_target_output",
        "hyprland_application_group_target_layer_surface",
        "hyprland_application_group_target_unknown",
        "hyprland_application_group_target_surface",
        "hyprland_application_group_target_ineligible",
        "hyprland_application_group_target_focus_unconfirmed",
    }
)
_PREFLIGHT_RETRY = frozenset(
    {
        "unsupported_operation",
        "target_inventory_unavailable",
        "inventory_targets_unsupported",
        "hyprland_discovery_deadline",
        "hyprland_discovery_runtime_untrusted",
        "hyprland_discovery_policy_invalid",
        "hyprland_discovery_runtime_unavailable",
        "hyprland_discovery_candidate_limit",
        "hyprland_discovery_hint_invalid",
        "hyprland_discovery_not_found",
        "hyprland_discovery_ambiguous",
        "hyprland_discovery_unavailable",
        "operation_unavailable",
        "focus_preflight_refused",
        "focus_candidate_unavailable",
        "focus_candidate_changed",
        "focus_full_observation_required",
        "focus_visual_target_changed",
        "focus_transition_unavailable",
        "focus_requires_new_observation",
    }
)
_INPUT_OUTCOMES = frozenset({"not_dispatched", "released_verified", "release_unknown"})
_KEYBOARD_INSTALL = (
    "X11 keyboard input needs libxkbcommon-x11.so.0. Ask the operator to install "
    "libxkbcommon-x11-0 on Debian or Ubuntu, or libxkbcommon-x11 elsewhere."
)

# Only stable, fixed reason codes enter durable audit metadata. Unknown values
# remain useful in the immediate response, but collapse to a generic audit code.
_AUDIT_REASON_CODES = frozenset(
    {
        "computer_rejected",
        "computer_succeeded",
        "user_active",
        "x11_recovery_view_required",
        "x11_recovery_unavailable",
        "verified",
        "executed",
        "capture_source_not_granted",
        "capture_not_active",
        "hyprland_discovery_deadline",
        "hyprland_discovery_runtime_untrusted",
        "hyprland_discovery_policy_invalid",
        "hyprland_discovery_runtime_unavailable",
        "hyprland_discovery_candidate_limit",
        "hyprland_discovery_hint_invalid",
        "hyprland_discovery_not_found",
        "hyprland_discovery_ambiguous",
        "hyprland_discovery_unavailable",
        "computer_not_satisfied",
        "outcome_unknown",
        "permission_denied",
        "unsupported_operation",
        "backend_refused",
        "libxkbcommon_x11_missing",
        "unsupported_character",
        "sequence_interrupted",
        "sequence_cancelled",
        "wayland_portal_start_failed",
        "hyprland_native_start_failed",
        "topology_monitor_unavailable",
        "hyprland_preflight_failed",
        "probe_behavior_failed",
        "probe_deadline_exceeded",
        "probe_unavailable",
        "wayland_kwin_mapping_unavailable",
        "wayland_mutter_mapping_unavailable",
        "hyprland_owner_adoption_reply_invalid",
        "hyprland_owner_retirement_reply_invalid",
        "hyprland_owner_reply_invalid",
        "hyprland_scope_selection_invalid",
        "hyprland_scope_reply_invalid",
        "hyprland_guardian_configuration_invalid",
        "hyprland_identity_transport_failed",
        "hyprland_capture_transport_failed",
        "hyprland_capture_header_invalid",
        "hyprland_capture_configuration_invalid",
        "hyprland_capture_peer_mismatch",
        "hyprland_capture_helper_failed",
        "hyprland_owner_identity_invalid",
        "hyprland_owner_descriptor_invalid",
        "hyprland_owner_reconnect_unavailable",
        "hyprland_owner_protocol_unavailable",
        "hyprland_retirement_protocol_unavailable",
        "hyprland_cross_compositor_retirement_unavailable",
        "hyprland_scope_window_continuity_unavailable",
        "hyprland_scope_instance_status_invalid",
        "hyprland_scope_plugin_incarnation_changed",
        "hyprland_scope_closed",
        "hyprland_focus_outside_source",
        "hyprland_parent_chain_unverified",
        "hyprland_identity_unavailable",
        "hyprland_identity_invalid_budget",
        "hyprland_identity_deadline",
        "hyprland_application_group_invalid",
        "hyprland_application_group_changed",
        "hyprland_executable_changed",
        "hyprland_executable_untrusted",
        "hyprland_explicit_build_trust_required",
        "hyprland_explicit_output_required",
        "hyprland_explicit_session_required",
        "hyprland_guardian_scope_unavailable",
        "hyprland_guardian_scope_invalid",
        "hyprland_guardian_scope_expired",
        "hyprland_guardian_mapping_changed",
        "hyprland_guardian_revoked",
        "hyprland_guardian_uid_unavailable",
        "hyprland_peer_unavailable",
        "hyprland_peer_mismatch",
        "hyprland_process_changed",
        "hyprland_version_reply_invalid",
        "hyprland_invalid_expected_peer",
        "hyprland_invalid_explicit_output",
        "hyprland_pixel_out_of_bounds",
        "hyprland_owner_capture_late_or_retired",
        "hyprland_remote_portal_unqualified",
        "hyprland_native_no_input_sent",
        "input_guardian_unavailable",
        "sequence_not_dispatched",
        "target_unavailable",
        "explicit_x11_capture_unavailable",
        "kwin_connect_to_eis_requires_6_1",
        "portal_remotedesktop_eis_unavailable",
        "wayland_application_changed",
        "wayland_bounds_unavailable",
        "wayland_compositor_backend_unavailable",
        "wayland_compositor_backend_unidentified",
        "wayland_compositor_executable_unqualified",
        "wayland_compositor_exited",
        "wayland_compositor_identity_unavailable",
        "wayland_compositor_name_mismatch",
        "wayland_compositor_start_changed",
        "wayland_compositor_uid_changed",
        "wayland_eis_compositor_peer_mismatch",
        "wayland_explicit_session_required",
        "wayland_focus_stale",
        "wayland_focus_unavailable",
        "wayland_guardian_binary_unavailable",
        "wayland_guardian_disconnected",
        "wayland_guardian_invalid_action",
        "wayland_guardian_not_active",
        "wayland_guardian_path_invalid",
        "wayland_guardian_path_untrusted",
        "wayland_guardian_revoked",
        "wayland_guardian_scope_lease_unavailable",
        "wayland_guardian_single_use",
        "wayland_guardian_uid_unavailable",
        "wayland_guardian_unexpected_receipt",
        "wayland_mapped_object_changed",
        "wayland_mapped_object_deleted",
        "wayland_mapped_object_untrusted_or_replaced",
        "wayland_mapping_identifier_invalid",
        "wayland_process_identity_unavailable",
        "wayland_process_identity_untrusted",
        "wayland_provider_owner_changed",
        "wayland_provider_untrusted",
        "wayland_source_geometry_unavailable",
        "wayland_source_unavailable",
        "target_inventory_unavailable",
        "inventory_targets_unsupported",
        "operation_unavailable",
        "input_not_granted",
        "capture_not_granted",
        "input_focus_unavailable",
        "focus_transition_unavailable",
        "target_selection_required",
        "target_selection_stale",
        "target_selection_changed",
        "invalid_source_selection",
        "source_selection_unavailable",
        "stale_observation",
        "stale_source_binding",
        "geometry_changed",
        "visual_target_changed",
        "sequence_visual_target_changed",
        "observation_expired",
        "human_focus_changed",
        "hyprland_focus_changed",
        "hyprland_focus_changed_before_dispatch",
        "hyprland_native_focus_not_confirmed",
        "hyprland_unknown_or_nonnative_focus",
        "hyprland_dispatch_interrupted_after_release",
        "effect_unknown_reconcile_no_replay",
        "input_release_unknown",
        "input_outcome_unknown",
        "unexpected_dialog_transition",
        "hyprland_fresh_modal_binding_required",
        "stale_generation",
        "resume_unavailable",
        "hyprland_resume_retryable",
        "hyprland_inventory_owned_recovery_pending",
        "hyprland_owned_recovery_pending",
        "hyprland_inventory_seat_button_held",
        "hyprland_inventory_scope_armed",
        "hyprland_inventory_environment_unavailable",
        "hyprland_inventory_device_input_held_or_unavailable",
        "hyprland_lock_or_input_held",
        "focus_preflight_refused",
        "focus_candidate_unavailable",
        "focus_candidate_changed",
        "focus_full_observation_required",
        "focus_visual_target_changed",
        "focus_transition_unavailable",
        "focus_not_obtained",
        "focus_requires_new_observation",
        "open_app_preflight_refused",
        "app_started_window_not_located",
        "app_window_unfocused",
        "detail_focused_window_unavailable",
        "hyprland_resource_absence_unproven",
        "hyprland_plugin_approved_tuple_required",
        "hyprland_plugin_artifact_untrusted",
        "hyprland_plugin_command_refused",
        "hyprland_plugin_companion_identity_mismatch",
        "hyprland_plugin_compositor_pin_mismatch",
        "hyprland_plugin_identity_required",
        "hyprland_plugin_instance_status_invalid",
        "hyprland_plugin_ipc_unavailable",
        "hyprland_plugin_load_unconfirmed",
        "hyprland_plugin_manifest_invalid",
        "hyprland_plugin_manifest_required",
        "hyprland_plugin_manifest_untrusted",
        "hyprland_plugin_mapped_image_unavailable",
        "hyprland_plugin_mapped_image_unverified",
        "hyprland_plugin_reply_invalid",
        "hyprland_plugin_root_required",
        "hyprland_plugin_runtime_unqualified",
        "hyprland_plugin_task_authorization_required",
        "hyprland_plugin_unready",
        "hyprland_focus_not_contained_or_ambiguous",
        "hyprland_unknown_or_nonnative_focus",
        "hyprland_fractional_or_unknown_geometry",
        "hyprland_snapshot_capacity",
        "hyprland_lock_or_unknown_state",
        "hyprland_lock_or_input_held",
        "hyprland_stale_topology_epoch",
        "hyprland_requested_identity_required",
        "hyprland_stale_or_ineligible_candidate",
        "hyprland_native_focus_not_confirmed",
        "hyprland_foreign_or_unknown_toplevel_provenance",
        "hyprland_native_process_lifetime_unavailable",
        "hyprland_native_process_image_unavailable",
        "hyprland_parent_lifetime_unavailable",
        "hyprland_owner_incarnation_refused",
        "hyprland_owner_identity_refused",
        "hyprland_owner_ledger_cap_or_late_capture",
        "hyprland_owner_lifetime_unavailable",
        "hyprland_owner_ledger_missing",
        "hyprland_owner_adoption_authority_refused",
        "hyprland_owner_adoption_unknown",
        "hyprland_owner_adoption_query_refused",
        "hyprland_owner_adoption_query_required",
        "hyprland_owner_adoption_original_refused",
        "hyprland_owner_recovery_still_live_or_unproven",
        "hyprland_owner_recovery_peer_refused",
        "hyprland_owner_command_unknown",
        "hyprland_owner_command_refused",
        "hyprland_owner_command_conflict",
        "hyprland_release_status_unknown",
        "hyprland_release_command_refused",
        "hyprland_diagnostic_token_refused",
        "hyprland_diagnostic_snapshot_refused",
        "hyprland_unknown_operation",
        "hyprland_absolute_scope_deadline_required",
        "hyprland_invalid_lease_or_cleanup_failed",
        "hyprland_renew_binding_refused",
        "hyprland_already_armed",
        "hyprland_owner_admission_retired",
        "hyprland_stale_snapshot",
        "hyprland_ambiguous_keyboard",
        "hyprland_missing_guardian_keyboard",
        "hyprland_ambiguous_pointer",
        "hyprland_missing_or_wrong_output_pointer",
        "hyprland_human_input_held",
        "hyprland_owner_device_incarnation_changed",
        "hyprland_owner_ledger_cap",
        "hyprland_invalid_json",
        "hyprland_application_group_identity_refused",
        "hyprland_application_group_refresh_not_released",
        "hyprland_application_group_capacity",
        "hyprland_application_group_unbounded",
        "hyprland_application_group_member_refused",
        "hyprland_application_group_refresh_type",
        "hyprland_application_group_target_not_released",
        "hyprland_application_group_target_fields",
        "hyprland_application_group_target_epoch",
        "hyprland_application_group_target_output",
        "hyprland_application_group_target_layer_surface",
        "hyprland_application_group_target_unknown",
        "hyprland_application_group_target_surface",
        "hyprland_application_group_target_ineligible",
        "hyprland_application_group_target_focus_unconfirmed",
        "hyprland_inventory_environment_unavailable",
        "hyprland_inventory_scope_armed",
        "hyprland_inventory_seat_button_held",
        "hyprland_inventory_device_input_held_or_unavailable",
        "hyprland_inventory_owned_recovery_pending",
        "hyprland_owned_recovery_pending",
        "hyprland_resource_containment_late",
        "hyprland_resource_containment_unavailable",
        # Fixed ComputerError/RenderError/ProvisioningError codes and fixed reason
        # values surfaced by the computer tool boundary. Keep in sync with the
        # AST drift test in test_computer_audit_reason_codes.py.
        "accessible_native_identity_unavailable",
        "accessible_target_changed",
        "accessible_target_unavailable",
        "action_id_conflict",
        "application_environment_unsupported",
        "arguments_too_large",
        "aspect_ratio_cannot_fit_delivered_bounds",
        "aspect_ratio_cannot_fit_png_budget",
        "assisted_input_lifecycle_unproven",
        "attachment_unavailable",
        "backend_capabilities_changed",
        "backend_capabilities_unknown",
        "capture_crop_mismatch",
        "capture_render_mapping_mismatch",
        "capture_transform_outside_source",
        "cleanup_persistence_failed",
        "computer_dependency_unavailable",
        "computer_target_incomplete",
        "controller_lost",
        "delivered_image_too_large",
        "disabled",
        "display_asleep",
        "evidence_changed",
        "evidence_quota",
        "evidence_too_large",
        "evidence_unavailable",
        "existing_session_export_not_granted",
        "explicit_acknowledgment_required",
        "explicit_fresh_target",
        "field_text_verification_required",
        "field_text_verification_requires_replace_field",
        "focus_visual_verification_required",
        "foreground_only",
        "grant_revoked",
        "grant_revoked_or_limit",
        "grounded_actions_unavailable",
        "hyprland_action_revoked_outcome_unknown",
        "hyprland_application_group_target_changed",
        "hyprland_application_identity_unavailable",
        "hyprland_backend_not_startable",
        "hyprland_capture_generation_changed",
        "hyprland_capture_raster_invalid",
        "hyprland_capture_scope_changed",
        "hyprland_capture_settle_budget_exhausted",
        "hyprland_capture_source_not_granted",
        "hyprland_compositor_exited",
        "hyprland_durable_owner_required",
        "hyprland_explicit_output_changed",
        "hyprland_explicit_session_configuration_required",
        "hyprland_explicit_socket_required",
        "hyprland_fresh_application_observation_required",
        "hyprland_fresh_observation_required",
        "hyprland_fresh_target_required",
        "hyprland_generation_revoked",
        "hyprland_handoff_binding_unavailable",
        "hyprland_handoff_not_safe",
        "hyprland_input_extent_mismatch",
        "hyprland_invalid_point",
        "hyprland_native_output_unavailable",
        "hyprland_observation_changed",
        "hyprland_observation_expired",
        "hyprland_original_application_changed",
        "hyprland_original_target_changed",
        "hyprland_original_target_continuity_unproven",
        "hyprland_owned_cleanup_unverified",
        "hyprland_plugin_manifest_required",
        "hyprland_provider_owner_changed",
        "hyprland_reconciliation_required",
        "hyprland_reconnect_outcome_unknown",
        "hyprland_recovered_fresh_observation_required",
        "hyprland_recovery_authority_invalid",
        "hyprland_recovery_authority_unavailable",
        "hyprland_recovery_evidence_invalid",
        "hyprland_recovery_identity_unavailable",
        "hyprland_recovery_pending",
        "hyprland_recovery_revoked",
        "hyprland_recovery_trust_changed",
        "hyprland_recovery_unavailable",
        "hyprland_renewed_session_consent_required",
        "hyprland_resource_witness_invalid",
        "hyprland_scope_evidence_expired",
        "hyprland_scope_unavailable",
        "hyprland_scope_unknown_locked_or_stale",
        "hyprland_session_revoked",
        "invalid_arguments",
        "invalid_target",
        "display_power_unavailable",
        "stale_capture_consent",
        "stale_capture_topology",
        "stale_modal_binding",
        "stale_observation_binding",
        "stale_recovery_pending",
        "wayland_focus_changed",
        "wayland_focus_changed_before_dispatch",
        "render_dependency_unavailable",
        "isolated_request_conflicts_with_existing_session",
        "input_mapping_unknown",
        "input_outside_capture_scope",
        "invalid_accessibility_metadata",
        "invalid_application_provenance",
        "invalid_backend_observation",
        "invalid_bounds",
        "invalid_consent_generation",
        "invalid_delivered_bounds",
        "invalid_evidence",
        "invalid_export_name",
        "invalid_hyprland_application_identity",
        "invalid_hyprland_output_grant",
        "invalid_input_lifecycle",
        "invalid_input_separation",
        "invalid_limit",
        "invalid_modal_classification",
        "invalid_modifiers",
        "invalid_observation_crop",
        "invalid_observation_response",
        "invalid_packed_raster",
        "invalid_provenance",
        "invalid_receipt",
        "invalid_recovery_pending",
        "invalid_render_rotation",
        "invalid_runtime_identity",
        "invalid_sequence",
        "invalid_sequence_length",
        "invalid_source_crop",
        "invalid_source_dimensions",
        "invalid_state",
        "invalid_task_context",
        "invalid_text",
        "isolated_app_required",
        "legacy_acknowledgment_unavailable",
        "modal_not_present",
        "neutral_observation_required",
        "not_found",
        "observation_not_delivered",
        "operator_surface_required",
        "pending_no_replay",
        "pixel_field_requires_single_action",
        "pixel_field_visual_verification_required",
        "png_budget_unachievable",
        "post_action_capture_unavailable",
        "postcondition_binding_changed",
        "postcondition_region_changed_geometry",
        "postcondition_target_mismatch",
        "raster_render_failed",
        "recovery_unavailable",
        "requested_mark_requires_visual_inspection",
        "runtime_identity_changed",
        "runtime_identity_required",
        "sequence_backend_limit",
        "sequence_budget_exceeded",
        "sequence_deadline",
        "sequence_sampled_target_changed",
        "sequence_step_not_verified",
        "sequence_target_changed",
        "session_busy",
        "source_allocation_limit",
        "source_geometry_required",
        "start_unavailable",
        "storage_not_private",
        "storage_schema_unsupported",
        "storage_selection_required",
        "storage_unavailable",
        "target_changed_observe_again",
        "target_selection_forbidden",
        "target_selection_invalid",
        "target_selection_unsupported",
        "task_expired",
        "topology_changed",
        "topology_changed_during_capture",
        "topology_changed_during_render",
        "unexpected_modal",
        "unsafe_storage_path",
        "unsupported_app",
        "unsupported_backend_contract",
        "unsupported_key",
        "unsupported_postcondition",
        "unsupported_raster_mode",
        "visual_target_unavailable",
        "wayland_action_revoked_outcome_unknown",
        "wayland_backend_not_startable",
        "wayland_capture_allocation_limit",
        "wayland_capture_clock_unverified",
        "wayland_capture_dimensions_changed",
        "wayland_capture_generation_changed",
        "wayland_capture_path_lost",
        "wayland_capture_source_changed",
        "wayland_capture_source_not_granted",
        "wayland_capture_sources_unavailable",
        "wayland_compositor_identity_changed",
        "wayland_existing_session_target_required",
        "wayland_explicit_session_configuration_required",
        "wayland_fresh_qualified_application_observation_required",
        "wayland_generation_revoked",
        "wayland_guardian_input_path_lost",
        "wayland_input_extent_mismatch",
        "wayland_invalid_configuration",
        "wayland_invalid_point",
        "wayland_invalid_polyline",
        "wayland_invalid_scroll",
        "wayland_invalid_unicode_text",
        "wayland_observation_changed",
        "wayland_observation_expired",
        "wayland_scope_unavailable",
        "application_identity_unavailable",
        "application_identity_changed",
        "application_process_unreadable",
        "application_scope_unavailable",
        "application_scope_changed",
        "application_uid_mismatch",
        "source_scope_unavailable",
        "no_focused_application",
        "focused_application_outside_source",
        "wayland_owned_cleanup_unverified",
        "wayland_pixel_fields_unavailable",
        "wayland_point_outside_authenticated_application",
        "wayland_pointer_modifiers_unavailable",
        "wayland_probe_evidence_invalid",
        "wayland_probe_identity_mismatch",
        "wayland_renewed_session_consent_required",
        "wayland_runtime_identity_missing",
        "wayland_runtime_process_limit",
        "wayland_scope_evidence_expired",
        "wayland_scope_evidence_stale",
        "wayland_session_identity_changed",
        "wayland_session_revoked",
        "wayland_source_mapping_unavailable",
        "wayland_stale_source_binding",
        "wayland_unsupported_grounded_action",
        "wayland_visual_postcondition_required",
    }
)


def exception_reason(error: BaseException) -> str:
    # ComputerError.code is the entire formatted message for admission errors.
    if isinstance(error, InputAdmissionError):
        return error.admission.code
    code = getattr(error, "code", None)
    if code is None:
        from .runtime.hyprland_scope import HyprlandScopeFailure

        if isinstance(error, HyprlandScopeFailure):
            code = str(error)
    if isinstance(code, str):
        code = code.split(":", 1)[0]
    if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,95}", code):
        return code
    return "permission_denied" if isinstance(error, PermissionError) else "computer_rejected"


def guidance(
    reason: str,
    *,
    terminal: bool = False,
    safe_receipt: bool = False,
    input_outcome: str | None = None,
    view_returned: bool = False,
) -> dict:
    # A reason selects useful guidance, never establishes dispatch/release facts.
    # Even familiar preflight codes can escape a later capture or batch step.
    # Only affirmative receipt evidence may classify a failure as recoverable.
    if input_outcome not in _INPUT_OUTCOMES:
        input_outcome = "released_verified" if safe_receipt else "release_unknown"
    terminal = terminal or (not safe_receipt and input_outcome == "release_unknown")
    inspect = (
        "Inspect the returned pixels and their binding"
        if view_returned else "Obtain and inspect a fresh observation and binding"
    )
    next_action = "operator_intervention_required" if terminal else "observe_fresh"
    instruction = (
        "Stop input. Have the operator inspect safety and release state. RELEASE-ALL "
        "is appropriate only when release is unverified or the input outcome is unknown; "
        "then close the fenced session and start anew with renewed consent and fresh observation."
        if terminal
        else f"The receipt establishes a safe input boundary. {inspect} before planning new input."
    )
    if not terminal and input_outcome == "not_dispatched" and reason in _PREFLIGHT_RETRY:
        next_action = "retry_with_supported_operation"
        instruction = (
            "Preflight rejected this operation before dispatch; no input was sent. It is safe "
            "to retry with a supported operation. No input-release intervention is needed."
        )
    if reason in {"hyprland_inventory_owned_recovery_pending", "hyprland_owned_recovery_pending"}:
        terminal = True
        next_action = "inspect_release_evidence"
        instruction = (
            "Attributed native recovery did not establish clean release. No new press "
            "or action replay was authorized. Pending injection evidence is retained. "
            "Inspect the native journal and physical-device availability/held state; "
            "when temporary input is clear, request fresh inventory to retry only the "
            "outstanding releases. Do not erase evidence or manufacture ownership."
        )
    elif reason == "hyprland_inventory_seat_button_held":
        instruction = (
            "Hyprland still records a pressed pointer button after native recovery "
            "preflight. Recovery may send only durably attributed outstanding releases "
            "when device state is clear; it never injects a new press or replays an action. "
            "An unrecorded hold cannot be attributed retroactively. Do not synthesize "
            "an unattributed release or erase the compositor ledger. Check the native "
            "release evidence and held/device-access state before further input. "
            "Plugin reload alone does not clear it."
        )
    elif reason in {
        "hyprland_inventory_scope_armed",
        "hyprland_inventory_environment_unavailable",
        "hyprland_inventory_device_input_held_or_unavailable",
        "hyprland_lock_or_input_held",
    }:
        instruction = (
            "No new action press was authorized. Check the native preflight blocker: "
            "active input scope, desktop lock/input constraint, or held/unavailable device "
            "state. Recovery releases only durably attributed outstanding inputs when "
            "device state is clear. Let human input finish or unlock normally, then request "
            "fresh inventory. Do not infer a quarantined session or require a compositor "
            "restart from this inventory refusal. Do not force-release another device."
        )
    elif not terminal and reason == "hyprland_dispatch_interrupted_after_release":
        next_action = "observe_fresh"
        instruction = (
            "When owned input release is confirmed, dispatch may still be interrupted and the UI "
            f"effect is not established. {inspect} before planning a different action. "
            "A confirmed-clean interruption does not require operator input-release intervention."
        )
    elif not terminal and reason == "effect_unknown_reconcile_no_replay":
        next_action = "inspect_session_and_reconcile_effect"
        instruction = (
            "A released action can still have an uncertain effect. "
            + (f"{inspect} to reconcile what happened." if view_returned else
               "Check session status before observing: resume if paused, or start fresh if closed.")
            + " Effect uncertainty alone does not require operator input-release intervention."
        )
    elif not terminal and reason in {
        "unexpected_dialog_transition",
        "hyprland_fresh_modal_binding_required",
    }:
        next_action = "inspect_returned_view_and_use_new_modal_binding"
        instruction = (
            f"The dialog requires a fresh explicit binding. {inspect}; use that NEW "
            "observation and its exact expected_modal only for an observed safe application modal."
        )
    elif not terminal and reason in {"user_active", "x11_recovery_view_required"}:
        next_action = "inspect_returned_view_and_replan"
        instruction = (
            "Recovery yielded to human activity. Wait for the user to finish before acting."
            if reason == "user_active" else
            f"Movement, resize or changed pixels were not rebased. {inspect} before replanning."
        )
    elif not terminal and reason == "libxkbcommon_x11_missing":
        next_action = "install_keyboard_library"
        instruction = _KEYBOARD_INSTALL
    elif not terminal and reason == "app_started_window_not_located":
        next_action = "observe_fresh_target"
        instruction = ("The launch was sent. Do not launch again. Observe an overview and "
                       "inspect the granted window map; never infer focus from startup.")
    elif not terminal and reason == "open_app_preflight_refused":
        next_action = "observe_fresh_target"
        instruction = ("Launch refused before dispatch. Check the blocker and the current "
                       "overview's offered desktop IDs. Do not supply an executable or arguments.")
    elif not terminal and reason in {"focus_not_obtained", "focus_requires_new_observation"}:
        next_action = "observe_fresh"
        instruction = (
            f"{inspect} and verify the intended application and focus before typing. "
            "The old binding grants no typing authority."
        )
    elif not terminal and reason in _SESSION_STATE:
        next_action = "inspect_session_status"
        instruction = (
            "Read current session status. If it is cleanly paused, resume using its current "
            "generation, then obtain and inspect a fresh observation. If it is active, use "
            "its current generation for a fresh observation. Closed/cancelled sessions need "
            "a fresh authorized start; quarantined or uncertain-release sessions still need "
            "safety reconciliation. A stale generation alone does not establish held input."
        )
    elif not terminal and reason in _SELECTION:
        next_action = "refresh_inventory_and_reselect_target"
        instruction = (
            "Refresh target inventory and reselect the intended application on its actual "
            "monitor. Never relocate the application or move it to another monitor. "
            "Obtain a fresh observation before planning new input."
        )
    elif not terminal and reason in _GROUP_PREFLIGHT:
        next_action = "observe_fresh"
        instruction = (
            "The previous application target is stale, occluded, or ineligible. "
            f"{inspect} before choosing a new action. Do not act through another application's "
            "window or a desktop panel."
        )
    elif not terminal and reason in _OBSERVATION:
        next_action = "observe_fresh"
        instruction = f"{inspect} before planning new input."
    elif not terminal and reason in _FOCUS:
        next_action = "observe_intended_application"
        instruction = (
            f"{inspect} and verify the intended application and target. Do not steal focus."
            if view_returned else
            "Let the user return focus to the intended application, then observe without "
            "crop and verify the application and target. Do not steal focus."
        )
    # A specialized inspection action does not clear a terminal release state.
    recoverable = not terminal
    if recoverable:
        instruction += (
            " CONTINUE only with new action ids."
        )
    return {
        "recoverable": recoverable,
        "terminal": terminal,
        "next_action": next_action,
        "instruction": (
            instruction + " Do not replay the previous action or reuse stale coordinates."
        ),
        "replay_permitted": False,
        "input_outcome": input_outcome,
    }


def _receipt_nodes(value, local_release=False):
    """Walk nested batch and cleanup receipts, excluding observation payloads."""
    if isinstance(value, dict):
        execution = value.get("execution")
        local_release = local_release or (
            value.get("released") is True
            or value.get("release_confirmed") is True
            or isinstance(execution, dict)
            and execution.get("released") is True
        )
        yield value, local_release
        for key, child in value.items():
            if key in {
                "execution",
                "verification",
                "cleanup",
                "diagnostics",
                "receipt",
                "receipts",
                "steps",
                "results",
                "release",
            }:
                yield from _receipt_nodes(child, local_release)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _receipt_nodes(child)


def safety_terminal(result: dict) -> bool:
    """Negative safety evidence wins, regardless of reason or sibling releases."""
    # Exact, controller-owned capability response: it describes a rejected
    # operation before any input session or dispatch existed. Keep the envelope
    # narrow so arbitrary caller data cannot claim non-dispatch.
    if (
        isinstance(result, dict)
        and result
        == {
            "status": "unsupported_operation",
            "backend": result.get("backend") if isinstance(result, dict) else None,
            "operation": "inventory_targets",
            "dispatch": "none",
            "supported_next_step": "start",
        }
        and result.get("backend") in {"x11", "wayland", "hyprland"}
    ):
        return False
    for item, local_release in _receipt_nodes(result):
        # Present but malformed safety evidence is not equivalent to absence.
        for key in (
            "released",
            "release_confirmed",
            "release_ack",
            "held_input",
            "unknown_release",
            "uncertain_outcome",
            "terminal",
        ):
            if key in item and type(item[key]) is not bool:
                return True
        if (
            "release" in item
            and not isinstance(item["release"], dict)
            and (item["release"] not in ("confirmed", "released", "complete", "completed"))
        ):
            return True
        if (
            item.get("released") is False
            or item.get("release_confirmed") is False
            or item.get("release_ack") is False
            and not local_release
            or item.get("held_input") is True
            or item.get("unknown_release") is True
            or item.get("uncertain_outcome") is True
            or item.get("terminal") is True
            or "state" in item
            and item["state"]
            not in (
                # No session/grant resolved yet; no held input possible.
                "unstarted",
                "starting",
                "active",
                "paused",
                "closed",
                "cancelled",
                "fresh_target_required",
            )
            or "status" in item
            and item["status"]
            not in (
                "executed",
                "verified",
                "not_satisfied",
                "interrupted",
                "unavailable",
                "rejected",
                "failed",
                "satisfied",
                "visual_review_required",
                "complete",
                "completed",
                "ok",
                "success",
                "released",
                "confirmed",
                "observed",
            )
            or item.get("release") in ("unknown", "held", "failed", "unconfirmed")
        ):
            return True
        cleanup = item.get("cleanup")
        if isinstance(cleanup, dict) and (
            cleanup.get("complete") is not True
            or cleanup.get("status") in ("failed", "incomplete", "unknown")
        ):
            return True
        if cleanup in (False, "failed", "incomplete", "unknown"):
            return True
    return False


def safe_input_receipt(result: dict) -> bool:
    """Require affirmative aggregate release or non-dispatch, not missing risk."""
    if safety_terminal(result):
        return False
    execution = result.get("execution")
    cleanup = result.get("cleanup")
    aggregates = [result]
    if isinstance(execution, dict):
        aggregates.append(execution)
    if isinstance(cleanup, dict) and cleanup.get("complete") is True:
        aggregates.append(cleanup)
    if any(
        item.get("released") is True or item.get("release_confirmed") is True for item in aggregates
    ):
        return True
    # A not-sent suffix or contradictory top-level flag cannot settle an earlier
    # sent step. Without independent release, all present dispatch evidence must
    # agree with the aggregate non-dispatch receipt.
    for item, _ in _receipt_nodes(result):
        if any(key in item and item[key] is not False for key in ("injected", "sent")):
            return False
    return any(item.get("injected") is False or item.get("sent") is False for item in aggregates)


def input_outcome(result: dict) -> str:
    """Classify input dispatch/release from receipts, never from reason text."""
    if not isinstance(result, dict):
        return "release_unknown"
    if isinstance(result, dict) and (
        result
        == {
            "status": "unsupported_operation",
            "backend": result.get("backend"),
            "operation": "inventory_targets",
            "dispatch": "none",
            "supported_next_step": "start",
        }
        and result.get("backend") in {"x11", "wayland", "hyprland"}
    ):
        return "not_dispatched"
    nodes = list(_receipt_nodes(result))
    if safety_terminal(result):
        return "release_unknown"
    dispatch_evidence = [
        item[key] for item, _ in nodes for key in ("injected", "sent") if key in item
    ]
    if dispatch_evidence and all(value is False for value in dispatch_evidence):
        return "not_dispatched"
    if any(
        item.get("released") is True or item.get("release_confirmed") is True for item, _ in nodes
    ):
        return "released_verified"
    return "release_unknown"


def audit_reason_code(reason: object) -> str:
    """Return a fixed public reason for durable audit; never retain arbitrary text."""
    if isinstance(reason, str) and reason in _AUDIT_REASON_CODES:
        return reason
    return "computer_rejected"


# Receipt statuses the foreground tool loop publishes as failed calls.
FAILED_RECEIPT_STATUSES = frozenset(
    {"unavailable", "not_satisfied", "rejected", "failed", "unknown", "interrupted"}
)


def audit_outcome_code(result: object, *, succeeded: bool) -> str:
    """Return fixed audit code for a result without labelling successes rejections."""
    result = result if isinstance(result, dict) else {}
    evidence = result.get("verification")
    evidence = evidence if isinstance(evidence, dict) else {}
    value = result.get("reason") or evidence.get("reason") or result.get("status")
    if succeeded and not (isinstance(value, str) and value in _AUDIT_REASON_CODES):
        return "computer_succeeded"
    return audit_reason_code(value)


def failure_guidance(result: dict, *, terminal: bool = False, view_returned: bool = False) -> dict:
    """Keep native reasons and receipts intact, adding a conservative summary."""
    evidence = result.get("verification")
    evidence = evidence if isinstance(evidence, dict) else {}
    reason = (
        result.get("reason")
        or evidence.get("reason")
        or result.get("error")
        or (result.get("status") if result.get("status") in _PREFLIGHT_RETRY else None)
    )
    if not isinstance(reason, str):
        reason = "computer_not_satisfied"
    outcome = input_outcome(result)
    terminal = terminal or safety_terminal(result)
    summary = guidance(
        reason,
        terminal=terminal,
        safe_receipt=safe_input_receipt(result),
        input_outcome=outcome,
        view_returned=view_returned,
    )
    if not summary["terminal"]:
        for source in (result, evidence, result.get("diagnostics")):
            if (
                isinstance(source, dict)
                and isinstance(source.get("next_action"), str)
                and source["next_action"]
                not in {
                    "",
                    "stop",
                    "operator_intervention_required",
                }
            ):
                summary["next_action"] = source["next_action"]
                break
        action = summary["next_action"]
        if action in {
            "inspect_new_observation", "inspect_returned_view_and_replan",
            "inspect_returned_view_without_replaying_action",
            "inspect_returned_view_and_use_new_modal_binding",
        } and not view_returned:
            summary["next_action"] = "observe_fresh"
        elif view_returned and (
            action.startswith("observe_") or action == "inspect_session_and_reconcile_effect"
        ):
            summary["next_action"] = "inspect_returned_view_and_replan"
        elif action == "observe_fresh_recovered_binding":
            summary["instruction"] = (
                "Observe the recovered application without a crop and verify the target. "
                "Do not replay the previous action or reuse stale coordinates."
            )
        execution = result.get("execution")
        if (
            result.get("released") is True
            or result.get("release_confirmed") is True
            or isinstance(execution, dict)
            and execution.get("released") is True
        ):
            summary["instruction"] = (
                "Owned input is cleanly released according to the receipt. "
                + summary["instruction"]
            )
        elif outcome == "not_dispatched":
            summary["instruction"] = (
                "The previous requested input was not sent. " + summary["instruction"]
            )
        if action == "operator_release_required":
            summary["instruction"] = "Stop input; have the operator check safety and release."
        elif action == "start_fresh_session_and_reconcile" or (
            result.get("fresh_session_required") is True
            or result.get("state") in {"closed", "cancelled"}
        ):
            summary.update(
                next_action="start_fresh_session_and_reconcile",
                instruction="Start a fresh authorized session before planning new input. "
                "Do not use the closed binding or replay the previous action.",
            )
        elif result.get("state") == "paused":
            summary.update(
                next_action="resume",
                instruction="Resume with the current generation and inspect the resulting view. "
                "Do not replay the previous action.",
            )
        elif reason == "user_active" and action == "inspect_returned_view_and_replan":
            summary["next_action"] = "wait_for_human"
        if view_returned and evidence.get("next_action") == "observe_fresh_recovered_binding":
            # Controller recovery prose is written before it attempts capture.
            # Project only its guidance fields; keep the native evidence intact.
            result = {**result, "verification": {
                key: value for key, value in evidence.items()
                if key not in {"next_action", "instruction"}
            }}
    return {**result, **summary}


def action_next_step(receipt: dict, view: dict | None = None) -> str:
    """One recommendation for the foreground result; not input authority."""
    verification = receipt.get("verification")
    verification = verification if isinstance(verification, dict) else {}
    action = receipt.get("next_action") or verification.get("next_action")
    reason = receipt.get("reason") or verification.get("reason")
    if action in ("stop", "operator_release_required", "operator_intervention_required") or (
        safety_terminal(receipt)
    ):
        return "Stop input; have the operator inspect safety and release state."
    if action == "start_fresh_session_and_reconcile" or receipt.get("state") in (
        "closed", "cancelled",
    ):
        return "Start a fresh authorized session if more input is needed; do not replay."
    if action == "resume" or receipt.get("state") == "paused":
        return "Resume with the current generation and inspect the resulting view; do not replay."
    if action == "install_keyboard_library":
        return _KEYBOARD_INSTALL
    if reason == "user_active" or action in (
        "wait_for_human", "wait_for_intended_application_then_observe_without_crop",
        "observe_intended_application",
    ):
        return "Wait for the user to finish or restore the intended focus before acting."
    if view is not None:
        if reason == "app_window_unfocused":
            return ("The app opened without focus. Inspect the map and activate its window "
                    "before typing. Do not launch again.")
        if view.get("modal") and view.get("modal_kind") != "safe_application":
            return "Stop input at the unrecognized dialog and let the user handle it."
        if view.get("focused") is False:
            return "Inspect the returned view; confirm the intended application before acting."
        if view.get("input_supported") is False:
            return "Inspect the returned view; do not act while its input blocker remains."
        target = "visible menu" if verification.get("menu_visible") is True else (
            "returned dialog" if view.get("modal") else "returned view"
        )
        modal = " and exact expected_modal" if view.get("modal") else ""
        return f"Inspect the {target}; use its binding{modal} for new input, not replay."
    if action in ("inspect_session_status", "inspect_session_and_reconcile_effect"):
        return "Check session status for the current state and generation."
    if action == "refresh_inventory_and_reselect_target":
        return "Refresh the target inventory and reselect the intended application."
    if action == "retry_with_supported_operation":
        return "Choose a supported operation; do not reuse the rejected action ID."
    if action in {"observe_again_without_crop", "observe_fresh_recovered_binding"}:
        return "Observe the intended application without a crop before planning a new action."
    return "No current view was delivered; observe if more input is needed, and do not replay."
