"""Bounded GUI actions. Visual change is not semantic task success."""

import math
import re
from copy import deepcopy
from typing import Any

from .actions import _REQUIRED, click_payload
from .effects import expectation_arguments
from .geometry import GeometryError, opaque_id
from .models import ComputerError
from .policy import exact_keys, integer
from .runtime.primitives import parse_key_chord


def crop_arguments(crop, width=None, height=None):
    """Validate source-pixel crop shape, then optional selected-source extent."""
    exact_keys(crop, {"x", "y", "width", "height"}, {"x", "y", "width", "height"})
    for key in ("x", "y"):
        integer(crop[key], 0, 999_999)
    for key in ("width", "height"):
        integer(crop[key], 1, 1_000_000)
    if (width is not None and crop["x"] + crop["width"] > width) or (
        height is not None and crop["y"] + crop["height"] > height
    ):
        raise ComputerError("invalid_bounds")
    return dict(crop)


def action_arguments(inp):
    fields = {
        "focus": {"x", "y"},
        "activate_window": {"window_choice"},
        "open_app": {"desktop_id"},
        "click": {"x", "y"},
        "double_click": {"x", "y"},
        "right_click": {"x", "y"},
        "middle_click": {"x", "y"},
        "scroll": {"x", "y", "direction", "count"},
        "type": {"text"},
        "key": {"key"},
        "replace_field": {"text", "target"},
        "replace_field_pixels": {"text", "region"},
        "drag": {"points", "duration"},
        "polyline": {"points", "duration"},
    }
    optional = {"expected_modal", "modifiers", "count", "region"}
    exact_keys(inp, _REQUIRED | set().union(*fields.values()) | optional, _REQUIRED)
    operation = inp["operation"]
    if type(operation) is not str or operation not in fields:
        raise ComputerError("unsupported_operation")
    clicks = {"click", "double_click", "right_click", "middle_click"}
    allowed = {"expected_modal"} | (
        {"count", "modifiers", "region"} if operation in clicks else set()
    )
    if operation in {"scroll", "drag", "polyline"}:
        allowed.add("modifiers")
    required = fields[operation] - ({"x", "y"} if "region" in inp else set())
    exact_keys(inp, _REQUIRED | fields[operation] | allowed, _REQUIRED | required)
    if "region" in inp:
        if "x" in inp or "y" in inp:
            raise ComputerError("invalid_target")
        crop_arguments(inp["region"])
    if operation in clicks:
        integer(inp.get("count", 2 if operation == "double_click" else 1), 1, 3)
    if operation in {"focus", "activate_window", "open_app"} and inp["expect"] != {
        "type": "visual_change"
    }:
        raise ComputerError("focus_visual_verification_required")
    if operation in clicks | {"scroll", "drag", "polyline"}:
        modifiers = inp.get("modifiers", [])
        if (
            type(modifiers) is not list
            or len(modifiers) > 4
            or any(
                type(m) is not str or m not in {"ctrl", "alt", "shift", "super"} for m in modifiers
            )
            or len(set(modifiers)) != len(modifiers)
        ):
            raise ComputerError("invalid_modifiers")
    for key in ("session_id", "source_id", "action_id", "observation_id", "expected_modal"):
        if key in inp:
            try:
                opaque_id(inp[key])
            except GeometryError:
                raise ComputerError("invalid_arguments") from None
    for key in ("generation", "consent_generation", "source_revision"):
        integer(inp[key], 1, 2**63 - 1)
    expected = inp["expect"]
    expectation_arguments(expected)
    if expected["type"] == "field_text_equals" and operation != "replace_field":
        raise ComputerError("field_text_verification_requires_replace_field")
    if expected["type"] == "pointer_at":
        if (
            operation != "click"
            or "region" in inp
            or any(expected[k] != inp[k] for k in ("x", "y"))
        ):
            raise ComputerError("postcondition_target_mismatch")
    if operation in {"activate_window", "open_app"}:
        target = inp.get("window_choice", inp.get("desktop_id"))
        pattern = (
            r"[0-9a-f]{32}"
            if operation == "activate_window"
            else r"[A-Za-z0-9][A-Za-z0-9._+-]{0,110}\.desktop"
        )
        if "expected_modal" in inp or type(target) is not str or not re.fullmatch(pattern, target):
            raise ComputerError("invalid_target")
    elif operation in {"focus", "click", "double_click", "right_click", "middle_click", "scroll"}:
        if "region" not in inp:
            for key in ("x", "y"):
                integer(inp[key], 0, 999_999)
        if operation == "scroll":
            if type(inp["direction"]) is not str or inp["direction"] not in {
                "up",
                "down",
                "left",
                "right",
            }:
                raise ComputerError("invalid_arguments")
            integer(inp["count"], 1, 20)
    elif operation in {"type", "replace_field", "replace_field_pixels"}:
        text = inp["text"]
        minimum = 0 if operation in {"replace_field", "replace_field_pixels"} else 1
        if (
            type(text) is not str
            or not minimum <= len(text) <= 512
            or any(ord(c) < 32 and c not in "\n\t" for c in text)
        ):
            raise ComputerError("invalid_text")
        try:
            text.encode("utf-8")
        except UnicodeError:
            raise ComputerError("invalid_text") from None
        if operation == "replace_field":
            try:
                opaque_id(inp["target"])
            except GeometryError:
                raise ComputerError("invalid_target") from None
            if expected != {"type": "field_text_equals", "target": inp["target"], "text": text}:
                raise ComputerError("field_text_verification_required")
        elif operation == "replace_field_pixels":
            # Tab/Return must not advance focus or submit this compound action.
            if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in text):
                raise ComputerError("invalid_text")
            if expected["type"] not in {"visual_change", "region_changed"}:
                raise ComputerError("pixel_field_visual_verification_required")
    elif operation == "key":
        try:
            parse_key_chord(inp["key"])
        except ValueError:
            raise ComputerError("unsupported_key") from None
    else:
        points, duration = inp["points"], inp["duration"]
        if type(points) is not list or not 2 <= len(points) <= 256:
            raise ComputerError("invalid_target")
        for point in points:
            if type(point) is not list or len(point) != 2:
                raise ComputerError("invalid_target")
            for value in point:
                integer(value, 0, 999_999)
        if (
            type(duration) not in (int, float)
            or not math.isfinite(duration)
            or not 0 <= duration <= 1
        ):
            raise ComputerError("invalid_bounds")


def reconcile_accessible_action(inp, original, current):
    """Translate an original-view handle, never discover a new input target.

    Handles and parent handles are capture-local. All remaining native metadata
    must match, including full identity/ancestry, role, bounds, state, and text.
    A matching raster is neither necessary nor sufficient for native identity.
    The caller must separately enforce exact source/focus/lifecycle binding.
    """
    result = deepcopy(inp)
    if inp["operation"] != "replace_field":
        return result
    old = [node for node in original.accessibility if node.get("handle") == inp["target"]]
    identities = ("node_identity", "root_identity", "ancestor_identity")
    if len(old) != 1 or any(
        not isinstance(old[0].get(key), str) or not old[0][key] for key in identities
    ):
        raise ComputerError("accessible_native_identity_unavailable")
    identity = tuple(old[0][key] for key in identities)

    def candidates(observation):
        return [
            node
            for node in observation.accessibility
            if tuple(node.get(key) for key in identities) == identity
        ]

    matches = candidates(current)
    if len(candidates(original)) != 1 or len(matches) != 1:
        raise ComputerError("accessible_target_changed")

    def metadata(node):
        return {key: value for key, value in node.items() if key not in {"handle", "parent"}}

    if metadata(matches[0]) != metadata(old[0]):
        raise ComputerError("accessible_target_changed")
    result["target"] = matches[0]["handle"]
    result["expect"]["target"] = matches[0]["handle"]
    return result


def action_payload(inp, observation, *, x11=False):
    inp = dict(inp)
    if "region" in inp:
        region = crop_arguments(inp["region"], observation.width, observation.height)
        if inp["operation"] != "replace_field_pixels":
            inp["x"] = region["x"] + (region["width"] - 1) // 2
            inp["y"] = region["y"] + (region["height"] - 1) // 2
    if inp["expect"]["type"] == "region_changed":
        crop_arguments(
            {k: inp["expect"][k] for k in ("x", "y", "width", "height")},
            observation.width,
            observation.height,
        )
    if inp["operation"] == "replace_field" or inp["expect"]["type"] == "field_text_equals":
        target_id = inp.get("target", inp["expect"].get("target"))
        matches = [node for node in observation.accessibility if node.get("handle") == target_id]
        if (
            len(matches) != 1
            or matches[0].get("text_readable") is not True
            or (
                inp["operation"] == "replace_field"
                and "replace_field" not in matches[0].get("capabilities", [])
            )
        ):
            raise ComputerError("accessible_target_unavailable")
    source = observation.source
    if any(
        inp[key] != getattr(source, key)
        for key in ("source_id", "source_revision", "consent_generation")
    ):
        raise ComputerError("stale_source_binding")
    if observation.modal is not None:
        if (
            observation.modal_kind != "safe_application"
            or inp.get("expected_modal") != observation.modal
        ):
            raise ComputerError("unexpected_modal")
    elif "expected_modal" in inp:
        raise ComputerError("stale_modal_binding")
    if inp["operation"] == "click":
        payload, target = click_payload(inp, observation)
        for key in ("count", "modifiers"):
            if key in inp:
                payload[key] = inp[key]
    else:
        payload = {key: inp[key] for key in ("source_id", "source_revision", "consent_generation")}
        payload.update(
            type={"drag": "polyline"}.get(inp["operation"], inp["operation"]),
            expected=dict(inp["expect"]),
        )
        if x11 and inp["operation"] == "drag":
            # An attached drag may encounter an XDND icon; isolated drags
            # verify against the delivered raster. Neither is a paint stroke.
            payload["ordinary_drag"] = True
        for key in (
            "text",
            "target",
            "points",
            "duration",
            "x",
            "y",
            "direction",
            "count",
            "modifiers",
        ):
            if key in inp:
                payload[key] = inp[key]
        if inp["operation"] == "key":
            payload["chord"] = inp["key"]
        if inp["operation"] == "replace_field_pixels":
            payload["region"] = dict(region)
        try:
            if inp["operation"] == "replace_field_pixels":
                for x, y in (
                    (region["x"], region["y"]),
                    (region["x"] + region["width"] - 1, region["y"] + region["height"] - 1),
                ):
                    source.input_point(
                        observation.delivered_to_source, x, y, observation.width, observation.height
                    )
            if "x" in inp:
                source.input_point(
                    observation.delivered_to_source,
                    inp["x"],
                    inp["y"],
                    observation.width,
                    observation.height,
                )
            for point in inp.get("points", []):
                source.input_point(
                    observation.delivered_to_source, *point, observation.width, observation.height
                )
        except GeometryError:
            raise ComputerError("invalid_target") from None
        target = None
    if "expected_modal" in inp:
        payload["expected_modal"] = inp["expected_modal"]
    return payload, target


def visual_receipt(raw, observation):
    """Compare independent digests; never trust a supplied verdict."""
    unknown = {"status": "unknown", "reason": "input_outcome_unknown"}
    if (
        type(raw) is not dict
        or raw.get("released") is not True
        or type(raw.get("injected")) is not bool
    ):
        return unknown
    if raw.get("status") == "unavailable" and raw["injected"] is False:
        refused: dict[str, Any] = {
            "status": "unavailable",
            "reason": "backend_refused",
            "execution": {"injected": False, "released": True},
        }
        reason = raw.get("reason")
        if isinstance(reason, str) and reason in {
            "unsupported_character", "unsupported_key", "libxkbcommon_x11_missing"
        }:
            refused["reason"] = reason
        if reason == "unsupported_character":
            characters = raw.get("unsupported_characters", raw.get("characters"))
            if type(characters) is not list or not 1 <= len(characters) <= 512:
                return unknown
            normalized, seen = [], set()
            for character in characters:
                if type(character) is not dict:
                    return unknown
                index, codepoint = character.get("index"), character.get("codepoint")
                if type(index) is not int or not 0 <= index < 512 or index in seen:
                    return unknown
                if isinstance(codepoint, str) and re.fullmatch(r"U\+[0-9A-F]{4,6}", codepoint):
                    codepoint = int(codepoint[2:], 16)
                if (
                    type(codepoint) is not int
                    or not 0 <= codepoint <= 0x10FFFF
                    or 0xD800 <= codepoint <= 0xDFFF
                ):
                    return unknown
                seen.add(index)
                normalized.append({"index": index, "codepoint": f"U+{codepoint:04X}"})
            refused["unsupported_characters"] = normalized
        return refused
    if raw["injected"] is not True or raw.get("status") not in {
        "executed",
        "verified",
        "not_satisfied",
    }:
        return unknown
    result: dict[str, Any] = {
        "status": "executed",
        "execution": {"injected": True, "released": True},
        "verification": {
            "status": "unavailable",
            "type": "visual_change",
            "scope": "raster_change_only",
        },
    }
    evidence = raw.get("postcondition")
    if type(evidence) is not dict or evidence.get("status") == "unavailable":
        return result
    source = observation.source
    if (
        evidence.get("type") != "visual_change"
        or evidence.get("method") != "raster_digest_after_release"
        or type(evidence.get("target_application_matches")) is not bool
        or any(
            type(evidence.get(key)) is not type(getattr(source, key))
            or evidence.get(key) != getattr(source, key)
            for key in ("source_id", "source_revision", "consent_generation")
        )
    ):
        return unknown
    actual = evidence.get("actual")
    if (
        type(actual) is not dict
        or set(actual) != {"before_sha256", "after_sha256"}
        or any(
            type(v) is not str or len(v) != 64 or any(c not in "0123456789abcdef" for c in v)
            for v in actual.values()
        )
    ):
        return unknown
    binding = evidence["target_application_matches"]
    satisfied = binding and actual["before_sha256"] != actual["after_sha256"]
    result["status"] = "verified" if satisfied else "not_satisfied"
    result["verification"].update(
        status="satisfied" if satisfied else "not_satisfied",
        actual=dict(actual),
        method="raster_digest_after_release",
        target_application_matches=binding,
    )
    return result
