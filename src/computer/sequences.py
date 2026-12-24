"""Finite plans grounded in ONE delivered view, not chained unseen observations.

Internal captures only veto previously planned targets. They cannot introduce
new coordinates, acknowledge dialogs, or authorize later calls. Native action
leases and release guardians are unchanged; each stroke is a separate action.
"""

import asyncio
from copy import deepcopy
from dataclasses import asdict, replace

from .actions import _REQUIRED
from .effects import (
    confirm_dialog_return,
    effect_receipt,
    human_yield_attempt,
    human_yield_retryable,
    measured_appearance,
    measured_disappearance,
    reconcile_menu_view,
    region_effect,
    stroke_effect,
)
from .error_guidance import InputBoundaryError
from .grounding import (
    OWN_STROKE_MAX_RADIUS,
    OWN_STROKE_RADIUS,
    POINTER_OPERATIONS,
    StationaryControl,
    accept_own_ink,
    control_redraw,
    native_keyboard_focus_trusted,
    pointer_anchor,
    pointer_target_stable,
)
from .gui_actions import action_arguments, action_payload, reconcile_accessible_action
from .models import ComputerError
from .policy import (
    DELIVERED_GROUNDING_SECONDS,
    FRAME_FRESH_SECONDS,
    MAX_ACTIONS,
    action_rpc_seconds,
    exact_keys,
    input_eligible,
    observation_input,
)
from .render import compact_sequence_receipt
from .store import canonical_hash

MAX_SEQUENCE_STEPS = 16
MAX_SEQUENCE_SECONDS = 60.0
MAX_SEQUENCE_POINTS = 512
MAX_SEQUENCE_TEXT = 1024
MAX_SEQUENCE_STROKE_SECONDS = 8.0


class _VisualTargetChangedError(ComputerError):
    def __init__(self, diagnostics: dict):
        super().__init__("sequence_visual_target_changed")
        self.diagnostics = diagnostics


def sequence_arguments(inp):
    """Validate the complete plan, including every later step, before input."""
    operation = inp.get("operation")
    collection = "strokes" if operation == "strokes" else "steps"
    binding = _REQUIRED - {"expect", "operation", "action_id"}
    required = binding | {"action_id", "operation", collection}
    exact_keys(inp, required | {"expected_modal"}, required)
    if type(operation) is not str or operation not in {"sequence", "strokes"}:
        raise ComputerError("unsupported_operation")
    items = inp[collection]
    if type(items) is not list or not 1 <= len(items) <= MAX_SEQUENCE_STEPS:
        raise ComputerError("invalid_sequence_length")
    shared = {key: inp[key] for key in binding | {"expected_modal"} if key in inp}
    steps, ids = [], set()
    for item in items:
        if operation == "strokes":
            exact_keys(
                item,
                {"action_id", "points", "duration", "modifiers"},
                {"action_id", "points", "duration"},
            )
            item = {**item, "operation": "polyline", "expect": {"type": "visual_change"}}
        else:
            exact_keys(
                item,
                {
                    "action_id",
                    "operation",
                    "expect",
                    "x",
                    "y",
                    "text",
                    "key",
                    "direction",
                    "count",
                    "duration",
                    "points",
                    "modifiers",
                    "region",
                    "target",
                },
                {"action_id", "operation", "expect"},
            )
        step = {**shared, **item}
        action_arguments(step)
        action_arguments({**step, "action_id": inp["action_id"]})
        if len(inp["action_id"]) > 96 or len(step["action_id"]) > 96:
            raise ComputerError("invalid_arguments")
        if step["action_id"] in ids or step["action_id"] == inp["action_id"]:
            raise ComputerError("action_id_conflict")
        ids.add(step["action_id"])
        steps.append(step)
    if (
        sum(len(s.get("points", [])) for s in steps) > MAX_SEQUENCE_POINTS
        or sum(len(s.get("text", "")) for s in steps) > MAX_SEQUENCE_TEXT
        or sum(s.get("duration", 0) for s in steps) > MAX_SEQUENCE_STROKE_SECONDS
    ):
        raise ComputerError("sequence_budget_exceeded")
    return steps


def _stable_target(controller, context, original, current, step, *, attached_keyboard=False,
                   reference=None, original_image=None, current_image=None, plan_start=None):
    """Exact original binding plus original target pixels, never new authority.

    reference, when given, is the model's view plus this plan's accepted ink:
    pixels captured right after each of its strokes, never a standing exemption.
    original_image and current_image are those observations' bytes, held in
    memory so that evidence rollover during the plan cannot remove them.
    """
    if current.geometry != original.geometry:
        raise ComputerError("sequence_target_changed")
    if step["operation"] == "replace_field":
        reconcile_accessible_action(step, original, current)
        return
    # A stroke paints over whatever is under its start, including this plan's
    # own paint, so those pixels are not a target. The window, focus and dialog
    # checks above and the native press-time hit test still apply.
    if step["operation"] == "polyline":
        return
    # With accepted ink, matching the model's ORIGINAL view is not matching the
    # reference: reverting the plan's own ink is a change too.
    if reference is None and plan_start is None and current.image_sha256 == original.image_sha256:
        return
    # A native focused editable node can tolerate selection/text changes without
    # accepting a different widget. No name-only or bounds-only rebinding.
    if step["operation"] in {"type", "key"} and (
        attached_keyboard or _same_focused_field(original, current)
    ):
        return
    if step["operation"] not in POINTER_OPERATIONS:
        raise _VisualTargetChangedError({
            "anchor": None,
            "reference_basis": None,
            "comparison": {"status": "non_pointer_operation"},
        })
    before = (reference if reference is not None
              else original_image if original_image is not None
              else controller.store.read_evidence(context, original.evidence_id)[0])
    after = (current_image if current_image is not None
             else controller.store.read_evidence(context, current.evidence_id)[0])
    x, y = pointer_anchor(step)
    comparison = {}
    redraw = None
    first_image = None
    if plan_start is not None:
        first, first_image = plan_start
        redraw = control_redraw(original, current, x, y)
        initial = control_redraw(original, first, x, y)
        if initial is not None and not isinstance(initial, StationaryControl):
            # The target had already changed before this plan injected anything.
            redraw = False
    if redraw is False:
        comparison["status"] = "native_control_changed"
    elif pointer_target_stable(
        before, after, x, y, diagnostics=comparison,
        plan_start=first_image, native_redraw=redraw,
    ):
        return
    raise _VisualTargetChangedError({
        "anchor": {"x": x, "y": y, "space": "delivered_image"},
        "reference_basis": (
            "original_with_accepted_ink" if reference is not None else "original"
        ),
        "comparison": comparison,
    })


def _own_stroke_radius(evidence):
    """Corridor half-width from the stroke's own measured ink, else the default.

    Only continuation-grade evidence (ink along the path, bounded change
    elsewhere) is trusted; the radius is measured once, in stroke_effect.
    """
    radius = (evidence.get("ink_radius_delivered_pixels")
              if isinstance(evidence, dict) and evidence.get("continuation_supported") is True
              else None)
    if type(radius) is not int:
        return OWN_STROKE_RADIUS
    return min(OWN_STROKE_MAX_RADIUS, max(OWN_STROKE_RADIUS, radius))


def _same_focused_field(original, current):
    def focused(observation):
        return [
            node
            for node in observation.accessibility
            if node.get("focused") is True
            and node.get("text_readable") is True
            and "replace_field" in node.get("capabilities", [])
        ]

    before, after = focused(original), focused(current)
    if len(before) != 1 or len(after) != 1:
        return False
    old, new = before[0], after[0]
    identities = ("node_identity", "root_identity", "ancestor_identity")
    if any(
        not isinstance(old.get(key), str) or not old[key] or old[key] != new.get(key)
        for key in identities
    ):
        return False
    return all(
        old.get(key) == new.get(key) for key in ("role", "bounds", "bounds_space", "capabilities")
    )


def _preflight_backend(grant, steps):
    # Static backend limits reject the WHOLE plan; actual native keymap
    # availability remains checked immediately before input by each guardian.
    for step in steps:
        if grant.platform == "wayland" and (
            step["expect"]["type"] not in {"visual_change", "region_changed"}
            or len(step.get("text", "")) > 256
        ):
            raise ComputerError("sequence_backend_limit")
        if any(127 <= ord(c) <= 159 for c in step.get("text", "")):
            raise ComputerError("invalid_text")


def _clean_key_noop(step, raw, result, *, binding_matches):
    """A key that dispatched cleanly into the same app but changed no pixels.

    Navigation keys are often no-ops (Ctrl+End at the end, Home at the start).
    That fails only effect verification, so the plan continues to its final
    visual review; the next keyboard step still requires the same focused field.
    Typing and pointer actions are not covered.
    """
    verification = result.get("verification") or {}
    execution = result.get("execution") or {}
    diagnostics = raw.get("diagnostics") if isinstance(raw, dict) else None
    actual = verification.get("actual") or {}
    transition = verification.get("native_transition") or {}
    return bool(
        step.get("operation") == "key"
        and result.get("status") == "not_satisfied"
        and verification.get("type") == "visual_change"
        and actual.get("before_sha256")
        and actual.get("before_sha256") == actual.get("after_sha256")
        and verification.get("target_application_matches") is True
        and transition.get("appeared") is not True
        and execution.get("injected") is True
        and execution.get("released") is True
        and isinstance(diagnostics, dict)
        and diagnostics.get("phase") == "complete"
        and diagnostics.get("release") == "confirmed"
        and diagnostics.get("steps_completed") == diagnostics.get("steps_planned")
        and binding_matches
    )


def _stroke_completed(step, raw, result, *, binding_matches):
    """Acknowledge a preplanned line, not a semantic mark or generic execution.

    Complete native dispatch and release on the same target continue the plan.
    Path evidence is measured and reported but not required: a stroke over the
    plan's own paint, the same color over itself, or a sparse grainy brush can
    change nothing measurable along the path. Lifecycle gates still veto NEXT
    input, and the plan ends with a visual review. Nothing proves a semantic mark.
    """
    if not isinstance(raw, dict):
        return False
    diagnostics = raw.get("diagnostics", {})
    if not isinstance(diagnostics, dict):
        return False
    planned, completed = (diagnostics.get(k) for k in ("steps_planned", "steps_completed"))
    verification = result.get("verification", {})
    return (
        step["operation"] == "polyline"
        and step["expect"] == {"type": "visual_change"}
        and result.get("status") == "executed"
        and raw.get("status") in {"executed", "verified"}
        and raw.get("injected") is True
        and raw.get("released") is True
        and raw.get("reason", "complete") == "complete"
        and diagnostics.get("phase") == "complete"
        and diagnostics.get("release") == "confirmed"
        and diagnostics.get("reason") == "complete"
        and type(planned) is int
        and type(completed) is int
        and planned > 0
        and completed == planned
        and binding_matches
        and (verification.get("target_application_matches") is True
             or verification.get("recovered_target_binding_matches") is True)
        and verification.get("semantic_mark_verified") is False
    )


async def execute_sequence(controller, context, inp):
    """Serialized finite plan. Uncertain input stops; known interruption yields."""
    state: dict[str, bool | str] = {"value": "unstarted", "reserved": False}
    try:
        return await _execute_sequence(controller, context, inp, state)
    except ComputerError as exc:
        # Errors escaping the plan preflight occur before begin_sequence and
        # before any backend act. Once reserved, per-step settlement owns truth.
        if isinstance(exc, InputBoundaryError) or state["reserved"]:
            raise
        raise InputBoundaryError(
            exc.code, execution={"injected": False, "sent": False},
            state=str(state["value"]),
        ) from exc


async def _execute_sequence(controller, context, inp, state):
    """Reserve and settle every step; never infer aggregate safety from a suffix."""
    from .controller import _bounded

    steps = sequence_arguments(inp)
    inp, steps = deepcopy(inp), deepcopy(steps)
    payload_hash = canonical_hash(inp)
    async with controller._actions:
        await controller._auth(context)
        grant = controller._grant(context, inp, generation=False)
        existing = controller.store.receipt(grant.session_id, inp["action_id"], payload_hash)
        if existing is not None:
            return compact_sequence_receipt(existing)
        grant = controller._grant(context, inp)
        state["value"] = grant.state
        live = controller._active(grant)
        if live.capabilities is None or live.capabilities.environment != grant.environment:
            raise ComputerError("attachment_unavailable")
        input_eligible(live.capabilities)
        if controller._delivered_observations.get(grant.session_id) != inp["observation_id"]:
            raise ComputerError("observation_not_delivered")
        original = live.observations.get(inp["observation_id"])
        if original is None:
            raise ComputerError("stale_observation")
        observation_input(grant, live, original)
        if not 0 <= controller.monotonic() - original.captured_at <= DELIVERED_GROUNDING_SECONDS:
            raise ComputerError("stale_observation")
        _preflight_backend(grant, steps)
        for step in steps:
            supported = getattr(live.backend, "input_limits", {}).get("effect_expectations")
            if supported is not None and step["expect"]["type"] not in supported:
                raise ComputerError("unsupported_postcondition")
            if step["operation"] == "replace_field_pixels":
                raise ComputerError("pixel_field_requires_single_action")
            try:
                action_payload(step, original)
                reconcile_accessible_action(step, original, original)
            except ComputerError:
                if original.modal is not None:
                    await controller._pause(grant.session_id)
                raise
        if not callable(getattr(live.backend, "act", None)):
            raise ComputerError("grounded_actions_unavailable")
        # The plan compares against the model's view until it ends. Hold its
        # bytes now: evidence rollover may retire the stored frame mid-plan.
        original_image = controller.store.read_evidence(context, original.evidence_id)[0]
        reserved = [
            (s["action_id"], canonical_hash({"sequence": inp["action_id"], "step": s}))
            for s in steps
        ]
        existing = controller.store.begin_sequence(
            grant,
            inp["action_id"],
            payload_hash,
            reserved,
            MAX_ACTIONS,
            provenance=getattr(live.backend, "application_provenance", None),
        )
        if existing is not None:
            return compact_sequence_receipt(existing)
        state["reserved"] = True
        controller._delivered_observations.pop(grant.session_id, None)
        live.observations.clear()
        deadline = min(
            controller.monotonic() + MAX_SEQUENCE_SECONDS,
            live.deadline,
            original.captured_at + DELIVERED_GROUNDING_SECONDS,
        )
        crop = (
            asdict(original.frame_metadata.crop)
            if original.frame_metadata is not None and original.frame_metadata.crop is not None
            else None
        )
        settled: list[dict] = []
        attempted: int | None = None
        # The model's view plus this plan's accepted ink, built from checkpoints.
        reference_image: bytes | None = None
        plan_start = None
        completed_steps, review_required = 0, False
        review_menu = False
        recovery_count = 0
        post_release_recovery_count = 0
        latest, latest_image = None, None
        reason, cancelled, stop_required, effect_uncertain = None, False, False, False
        dialog_returned = False
        visual_target_change = None

        def remaining():
            controller._active(grant)
            value = deadline - controller.monotonic()
            if value <= 0:
                raise ComputerError("sequence_deadline")
            return value

        async def capture(*, post_release_action=None):
            budget = min(5.0, remaining())
            return await _bounded(
                controller._capture(grant, crop=crop, strict_binding=True,
                                    post_release_action=post_release_action), budget
            )

        async def authorize():
            budget = min(5.0, remaining())
            await _bounded(controller._auth(context), budget)
            remaining()

        def stable_target(step):
            # Match single-action native keyboard policy: exact native
            # source/focus geometry, not unrelated canvas/caret raster changes.
            # Other pointer anchors still compare against the MODEL's original view.
            _stable_target(
                controller,
                context,
                original,
                latest,
                step,
                attached_keyboard=native_keyboard_focus_trusted(
                    grant, live, original, latest, now=controller.monotonic()
                ),
                reference=reference_image,
                original_image=original_image,
                current_image=latest_image,
                plan_start=(plan_start if grant.platform == "x11"
                            and grant.environment == "existing_session"
                            and step["operation"] in {
                                "click", "double_click", "middle_click", "right_click"
                            } and not recovery_count and not post_release_recovery_count else None),
            )

        async def prepare_step(index, step):
            nonlocal original, latest, latest_image, recovery_count
            assert latest is not None  # every step captures before preparing
            changed = latest.geometry != original.geometry
            available = controller._x11_recovery_available(grant, live, original)
            if available:
                changed |= not live.backend.recovery_matches(original.recovery_binding)
            if changed and available:
                # A reserved suffix has never been handed to backend.act. Only
                # the settled, confirmed-release prefix can precede recovery.
                if (attempted is not None or len(settled) != index
                        or any(r.get("execution", {}).get("released") is not True
                               for r in settled)):
                    raise ComputerError("input_outcome_unknown")
                reserved_only = frozenset({inp["action_id"], *(
                    s["action_id"] for s in steps[index:]
                )})
                latest, latest_image, rebound, info = await controller._prepare_x11_recovery(
                    context, grant, original, reserved_only=reserved_only, max_wait=remaining(),
                )
                recovery_count += 1
                remaining()
                if rebound is None:
                    raise ComputerError("user_active" if info["status"] == "user_active"
                                        else "x11_recovery_view_required")
                original = rebound
            stable_target(step)

        try:
            for index, step in enumerate(steps):
                await authorize()
                if latest is None:
                    latest, latest_image = await capture()
                await prepare_step(index, step)
                observation_input(grant, live, latest)
                bound_step = {**step, "source_revision": original.source.source_revision}
                dispatch_step = reconcile_accessible_action(bound_step, original, latest)
                payload, target = action_payload(
                    dispatch_step, latest,
                    x11=grant.platform == "x11",
                )
                await authorize()
                if not 0 <= controller.monotonic() - latest.captured_at <= FRAME_FRESH_SECONDS:
                    raise ComputerError("stale_observation")
                budget = min(action_rpc_seconds(payload), remaining())
                current, preimage = latest, latest_image  # what this dispatch was checked on
                if index == 0:
                    plan_start = (current, preimage)
                current_image = preimage  # a yield retry replaces preimage, never this
                latest, latest_image = None, None
                controller.store.charge_dispatch(grant, step["action_id"], MAX_ACTIONS)
                attempted = index
                raw, verify, action_deadline = await controller._dispatch_action(
                    live, payload, budget
                )
                human_yield = False
                yield_evidence = None
                if human_yield_retryable(raw):
                    # The first attempt's facts are known (nothing, or only
                    # motion, sent): no dispatch is in flight while preparing.
                    attempted = None
                    first_attempt = human_yield_attempt(raw)
                    try:
                        ready = await controller._human_yield_ready(
                            context, grant, live, original, current, dispatch_step, payload,
                            raw,
                            attached_keyboard=(
                                dispatch_step["operation"] in {"type", "key"}
                                and native_keyboard_focus_trusted(
                                    grant, live, original, current, now=controller.monotonic()
                                )
                            ),
                            reference=(reference_image if reference_image is not None
                                       else original_image),
                            budget=lambda: deadline - controller.monotonic(),
                        )
                    except BaseException:
                        # Keep the first attempt's release facts; no second dispatch.
                        controller.store.refund_no_dispatch(
                            grant.session_id, step["action_id"], raw
                        )
                        first = effect_receipt(raw, current, dispatch_step["expect"], target)
                        controller._finish_action(
                            live.capabilities, grant.session_id, step["action_id"], first
                        )
                        settled.append(first)
                        raise
                    if ready:
                        preimage = ready  # the second dispatch's own pre-dispatch capture
                        attempted = index  # the second dispatch crosses the boundary
                        retry_budget = max(0.0, deadline - controller.monotonic())
                        raw, verify, action_deadline = await controller._dispatch_action(
                            live, payload,
                            min(action_rpc_seconds(payload), retry_budget),
                        )
                        human_yield = True
                        yield_evidence = {"human_yield_first_attempt": first_attempt}
                    else:
                        attempted = index
                        if getattr(ready, "reason", None) is not None:
                            yield_evidence = {"human_yield_skipped": ready.reason}
                controller.store.refund_no_dispatch(grant.session_id, step["action_id"], raw)
                result = effect_receipt(raw, current, dispatch_step["expect"], target)
                if verify is not None:
                    # Record the released step before even the first optional
                    # read. If it expires the suffix remains undispatched.
                    controller._finish_action(
                        live.capabilities, grant.session_id, step["action_id"], result
                    )
                    settled.append(result)
                    attempted = None
                    raw = await controller._verify_action(verify, min(deadline, action_deadline))
                    result = effect_receipt(raw, current, dispatch_step["expect"], target)
                if human_yield:
                    result.setdefault("verification", {})["human_yield_retried"] = True
                if yield_evidence is not None:
                    result.setdefault("verification", {}).update(yield_evidence)
                # Never persist raster-only stroke success as semantic proof,
                # even if cancellation arrives before the checkpoint capture.
                stroke_effect(result, step, None, None, binding_matches=False)
                # Commit injection/release facts BEFORE any capture/auth await.
                controller._finish_action(
                    live.capabilities, grant.session_id, step["action_id"], result
                )
                if verify is None:
                    settled.append(result)
                else:
                    settled[index] = result
                attempted = None
                if result["status"] == "unknown":
                    stop_required = True
                    raise ComputerError("input_outcome_unknown")
                if result["status"] == "interrupted":
                    effect_uncertain = True
                await authorize()
                latest, latest_image = await capture(post_release_action=payload)
                exact_post_release_recovery = False
                # The current action is durably settled with known release.
                # Recover its ORIGINAL target before interpreting checkpoint
                # pixels or modal metadata from a temporarily focused other app.
                # This is not a retry of the dispatched prefix. Only aggregate
                # and never-dispatched suffix reservations may remain pending.
                disappeared = measured_disappearance(result)
                dialog_returned = (
                    not effect_uncertain and confirm_dialog_return(result, raw, current, latest)
                )
                recovered = None
                if not (disappeared or dialog_returned):
                    recovered = await controller._post_release_x11_recovery(
                        context, grant, current, latest,
                        execution=result.get("execution", {}),
                        reserved_only=frozenset({inp["action_id"], *(
                            s["action_id"] for s in steps[index + 1:]
                        )}),
                        max_wait=remaining(),
                    )
                if recovered is not None:
                    latest, latest_image, rebound, info = recovered
                    post_release_recovery_count += 1
                    result.setdefault("verification", {})["post_release_recovery"] = info
                    remaining()
                    if rebound is None:
                        if result["status"] not in {"unknown", "interrupted", "unavailable"}:
                            result["status"] = "executed"
                        result["verification"].update(
                            evidence_id=latest.evidence_id,
                            status="unavailable",
                        )
                        result["observation_id"] = latest.observation_id
                        controller._finish_action(
                            live.capabilities, grant.session_id, step["action_id"], result
                        )
                        raise ComputerError("user_active" if info["status"] == "user_active"
                                            else "x11_recovery_view_required")
                    # Exact native identity and full geometry were independently
                    # re-proved. Change only the snapshot epoch, retaining the
                    # MODEL's grounding and the actual pre-dispatch evidence.
                    current = rebound
                    exact_post_release_recovery = True
                    original = replace(original, source=replace(
                        original.source, source_revision=latest.source.source_revision
                    ))
                if (
                    step["expect"]["type"] == "region_changed"
                    or step["operation"] in {"polyline", "drag"}
                ) and not effect_uncertain:
                    before_image = current_image
                    region_effect(
                        result,
                        step["expect"],
                        before_image,
                        latest_image,
                        binding_matches=latest.geometry == current.geometry,
                    )
                    stroke_effect(
                        result,
                        step,
                        before_image,
                        latest_image,
                        binding_matches=latest.geometry == current.geometry,
                        recovered_binding_matches=(
                            exact_post_release_recovery and step["operation"] == "polyline"
                        ),
                    )
                if (
                    latest.modal != current.modal
                    and (
                        latest.modal is not None
                        or (
                            not disappeared
                            and grant.platform == "x11"
                            and grant.environment == "existing_session"
                        )
                    )
                    and not dialog_returned
                    and not (
                        latest.modal_kind == "safe_application" and measured_appearance(result)
                    )
                ):
                    if result["status"] not in {"unknown", "interrupted"}:
                        result["status"] = "not_satisfied"
                    result.setdefault("verification", {}).update(
                        status="not_satisfied", reason="unexpected_dialog_transition"
                    )
                result.setdefault("verification", {}).update(evidence_id=latest.evidence_id)
                result["observation_id"] = latest.observation_id
                review_menu = reconcile_menu_view(
                    result, live.backend,
                    binding_matches=latest.geometry == current.geometry and recovered is None,
                )
                stroke_completed = _stroke_completed(
                    step,
                    raw,
                    result,
                    binding_matches=(
                        latest.geometry == current.geometry and latest.modal == current.modal
                    ),
                )
                key_noop = _clean_key_noop(
                    step, raw, result,
                    binding_matches=(
                        latest.geometry == current.geometry and latest.modal == current.modal
                    ),
                )
                if stroke_completed or key_noop:
                    result["verification"].update(
                        continuation_accepted=True,
                        visual_review_required=True,
                    )
                if key_noop:
                    result["verification"]["no_visible_effect"] = True
                controller._finish_action(
                    live.capabilities, grant.session_id, step["action_id"], result
                )
                if review_menu and index + 1 == len(steps):
                    # A visible popup is a decision point, never permission to
                    # run an unseen suffix. Only the final step can end cleanly.
                    completed_steps += 1
                    review_required = True
                    break
                if result["status"] != "verified" and not (stroke_completed or key_noop):
                    if result.get("reason") == "libxkbcommon_x11_missing":
                        raise ComputerError("libxkbcommon_x11_missing")
                    raise ComputerError("sequence_step_not_verified")
                completed_steps += 1
                review_required |= stroke_completed or key_noop
                # No redraw exemption after uncertain input, a human yield,
                # accepted ink, a scroll or a native binding excursion.
                if (human_yield or result["status"] != "verified"
                        or step["operation"] in {"polyline", "scroll"}
                        or latest.geometry != current.geometry
                        or result["execution"].get("released") is not True
                        or result["execution"].get("injected") is not True):
                    plan_start = None
                if (step["operation"] == "polyline" and latest_image is not None
                        and preimage is not None
                        and result.get("execution", {}).get("released") is True):
                    # Path-shaped ink only. A drag moves an element, so the next
                    # anchor near it must still compare against the model's view.
                    if reference_image is None:
                        reference_image = original_image
                    reference_image = accept_own_ink(
                        reference_image, preimage, latest_image, step["points"],
                        _own_stroke_radius(
                            result.get("verification", {}).get("path_evidence")
                        ),
                    )
                if index + 1 < len(steps):
                    # These are NEXT-input vetoes, not retroactive failures of
                    # a verified final step. Returning to a parent still changes
                    # the input target; deliver it for inspection, not the suffix.
                    if disappeared or dialog_returned or (
                        isinstance(raw, dict) and raw.get("sampled_target_changed") is True
                        and not (exact_post_release_recovery and stroke_completed)
                    ):
                        raise ComputerError("sequence_sampled_target_changed")
                    # The next iteration can mechanically recover an exact
                    # target before its never-dispatched step. Changed raster
                    # anchors and dialogs remain vetoes, not new authority.
        except (Exception, asyncio.CancelledError) as exc:
            cancelled = isinstance(exc, asyncio.CancelledError)
            reason = (
                "sequence_cancelled"
                if cancelled
                else exc.code
                if isinstance(exc, ComputerError)
                else "sequence_interrupted"
            )
            if isinstance(exc, _VisualTargetChangedError):
                # This veto precedes dispatch of the current step. Settled here
                # counts only attempted steps, not the unsent receipts below.
                visual_target_change = {
                    **exc.diagnostics,
                    "blocked_step": {
                        "action_id": step["action_id"],
                        "index": index,  # zero-based, like the sequence itself
                        "operation": step["operation"],
                    },
                    "completed_steps": completed_steps,
                    "attempted_not_completed_steps": len(settled) - completed_steps,
                    "unsent_steps": len(steps) - len(settled),
                }
            stop_required |= cancelled or attempted is not None
            if attempted is not None:
                # Set the cleanup requirement before a possibly failing write.
                result = {
                    "status": "unknown",
                    "reason": "input_outcome_unknown",
                    "execution": {"injected": None, "released": False},
                }
                settled.append(result)
                controller._finish_action(
                    live.capabilities, grant.session_id, steps[attempted]["action_id"], result
                )
        finally:
            if live.task_context is not None:
                live.task_context.action_finished()
            # Cleanup cannot be skipped if durable settlement itself fails.
            try:
                for step in steps[len(settled) :]:
                    controller._finish_action(
                        live.capabilities,
                        grant.session_id,
                        step["action_id"],
                        {
                            "status": "unavailable",
                            "reason": "sequence_not_dispatched",
                            "execution": {"injected": False, "released": True},
                        },
                    )
                verification = {
                    "type": "sequence",
                    "status": (
                        "interrupted"
                        if reason is not None
                        else "visual_review_required"
                        if review_required
                        else "satisfied"
                    ),
                    "scope": "individual_postconditions_only",
                    "step_action_ids": [s[0] for s in reserved],
                    "settled_steps": len(settled),
                    "total_steps": len(steps),
                    "grounding_observation_id": original.observation_id,
                    "automatic_replay": False,
                    "pre_dispatch_recoveries": recovery_count,
                    "post_release_recoveries": post_release_recovery_count,
                    "frame_status": "available" if latest is not None else "unavailable",
                }
                if visual_target_change is not None:
                    verification["visual_target_change"] = visual_target_change
                if latest is not None:
                    verification["evidence_id"] = latest.evidence_id
                if review_menu:
                    verification.update(
                        visual_review_required=True, menu_visible=True, newly_mapped=False,
                        next_action="inspect_returned_view_and_replan",
                    )
                elif review_required:
                    verification.update(
                        visual_review_required=True,
                        semantic_mark_verified=False,
                        next_action="inspect_final_marks_before_new_input",
                    )
                if reason is not None:
                    verification["next_action"] = (
                        "install_keyboard_library" if reason == "libxkbcommon_x11_missing"
                        else "inspect_interruption_then_plan_new_action_ids"
                    )
                    if live.task_context is not None:
                        live.task_context.invalidate(reason)
                result = {
                    "status": ("executed" if review_required else "verified")
                    if reason is None
                    else "unknown"
                    if stop_required
                    else "interrupted"
                    if effect_uncertain
                    else "not_satisfied",
                    "verification": verification,
                    "execution": {
                        "injected": (
                            True
                            if any(s.get("execution", {}).get("injected") is True for s in settled)
                            else None
                            if any(
                                s.get("execution", {}).get("injected") is not False for s in settled
                            )
                            else False
                        ),
                        "released": not stop_required
                        and all(s.get("execution", {}).get("released") is True for s in settled),
                        "completed_steps": completed_steps,
                        "verified_steps": sum(s.get("status") == "verified" for s in settled),
                        "planned_steps": len(steps),
                    },
                }
                if reason is not None:
                    result["reason"] = reason
                controller._finish_action(
                    live.capabilities, grant.session_id, inp["action_id"], result
                )
            except BaseException:
                stop_required = True
                raise
            finally:
                if stop_required:
                    # Never delay uncertain release for a screenshot.
                    await controller._stop(grant.session_id, "cancelled")
        if cancelled:
            raise asyncio.CancelledError
        receipt = compact_sequence_receipt(
            controller.store.receipt(grant.session_id, inp["action_id"], payload_hash)
        )
        if (
            reason is not None
            and latest is not None
            and latest.modal is not None
            and latest.modal != original.modal
            and not stop_required
            and not dialog_returned
        ):
            # Preserve ordinary-action unexpected-modal policy. Pausing revokes
            # the old generation, so do not publish its frame as actionable.
            await controller._pause(grant.session_id)
            return receipt
        if (latest is not None and latest_image is not None
                and not stop_required and not live.revoked):
            # A known interruption yields its new view to the MODEL, not another
            # step. Only actual final/interruption delivery grants later authority.
            return {
                **receipt,
                "next_observation": controller._observation_response(
                    live, grant, latest, latest_image
                ),
            }
        return receipt
