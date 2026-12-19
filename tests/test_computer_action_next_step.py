"""Advice follows delivered evidence, not a requested effect or stale screenshot."""

import pytest

from src.computer.error_guidance import action_next_step, failure_guidance


@pytest.mark.parametrize(
    ("view", "advice"),
    [
        (None, "No current view was delivered"),
        ({"focused": False}, "confirm the intended application"),
        ({"input_supported": False}, "do not act while its input blocker remains"),
        ({"modal": "m", "modal_kind": "unknown"}, "Stop input at the unrecognized dialog"),
        ({"modal": "m", "modal_kind": "safe_application"}, "exact expected_modal"),
        ({"focused": True}, "use its binding"),
    ],
)
def test_new_binding_advice_depends_on_actual_delivery_and_blockers(view, advice):
    raw = {
        "status": "unavailable",
        "reason": "unexpected_dialog_transition",
        "execution": {"injected": False, "sent": False},
    }
    receipt = failure_guidance(raw, view_returned=view is not None)
    assert receipt["next_action"] == (
        "observe_fresh" if view is None else "inspect_returned_view_and_use_new_modal_binding"
    )
    assert advice in action_next_step(receipt, view)
    assert action_next_step({**raw, "released": False}, view).startswith("Stop input; have")


@pytest.mark.parametrize(
    ("action", "advice"),
    [
        ("resume", "Resume with the current generation"),
        ("start_fresh_session_and_reconcile", "Start a fresh authorized session"),
        ("wait_for_human", "Wait for the user"),
        ("inspect_session_status", "Check session status"),
        ("refresh_inventory_and_reselect_target", "Refresh the target inventory"),
        ("retry_with_supported_operation", "do not reuse the rejected action ID"),
        ("observe_fresh_recovered_binding", "without a crop"),
        ("operator_release_required", "Stop input"),
    ],
)
def test_no_view_advice_never_describes_missing_pixels_as_delivered(action, advice):
    raw = {
        "status": "unavailable",
        "execution": {"injected": False, "sent": False},
        "verification": {"next_action": action},
    }
    result = failure_guidance(raw)
    assert result["next_action"] == action
    assert result["replay_permitted"] is False
    assert advice in action_next_step(result)
    assert "returned view" not in action_next_step(result)


def test_unfocused_launch_never_recommends_a_second_dispatch():
    raw = {"status": "not_satisfied", "reason": "app_window_unfocused", "released": True}
    assert "Do not launch again" in action_next_step(raw, {"focused": False})
    assert "do not replay" in action_next_step(raw)
    assert "Stop input" in action_next_step({**raw, "released": False}, {"focused": False})
