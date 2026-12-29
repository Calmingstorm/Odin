"""One refusal, one account: classify before applying any retry or rotation policy."""
from __future__ import annotations

import pytest

from src.llm.codex_refusal import classify_refusal


@pytest.mark.parametrize("error", [
    {"type": "usage_limit_reached", "code": "slow_down"},
    {"type": "usage_not_included"},
    {"type": "insufficient_quota"},
    {"code": "insufficient_quota"},
    {"code": "credit_balance_exhausted"},
    {"code": "organization_usage_limit_exceeded", "type": "rate_limit_exceeded"},
])
def test_quota_wins_over_retry_advice_and_throttle_markers(error):
    headers = {"Retry-After": "30"}
    assert classify_refusal({"error": error}, headers, http_429=True) is None
    assert classify_refusal(error, headers, http_429=True) is None
    event = {"type": "response.failed", "response": {"error": error}}
    assert classify_refusal(event, headers) is None


@pytest.mark.parametrize("payload", [
    None, [], "not JSON", {}, {"error": "slow_down"}, {"response": ["error"]},
    {"error": {"type": ["rate_limit_exceeded"], "code": {}}},
    {"error": {"code": "usage_limit_reached"}},  # type only, not a quota code
    {"type": "credit_balance_exhausted"},  # code only, not a quota type
    {"type": "error", "code": "server_is_overloaded"},
    {"error": {"type": "invalid_request_error", "message": "rate_limit_exceeded"}},
])
def test_only_http_429_implies_throttle_without_structured_marker(payload):
    assert classify_refusal(payload, None, http_429=True) == 5.0
    assert classify_refusal(payload, {"Retry-After": "5"}) is None


def test_message_delay_does_not_make_a_capacity_error_a_throttle():
    event = {"type": "error", "code": "server_is_overloaded", "message": "try again in 2s"}
    assert classify_refusal(event, {}) is None
    assert classify_refusal(event, {}, http_429=True) == 2.0


@pytest.mark.parametrize("field", ["type", "code"])
@pytest.mark.parametrize("marker", ["slow_down", "rate_limit_exceeded"])
def test_stream_throttles_with_or_without_envelope(field, marker):
    error = {field: marker, "retry_after": 120.5}
    assert classify_refusal(error, {}) == 120.5
    assert classify_refusal({"type": "error", "error": error}, {}) == 120.5
    event = {"type": "response.failed", "response": {"error": error}}
    assert classify_refusal(event, {}) == 120.5


@pytest.mark.parametrize("headers", [
    {"X-Codex-Primary-Used-Percent": "100", "x-codex-primary-window-minutes": "300"},
    {"x-codex-secondary-used-percent": 102.5, "x-codex-secondary-window-minutes": 10080},
    {
        "x-codex-rate-limit-reached-type": "Secondary_Window",
        "x-codex-secondary-used-percent": "90",
        "x-codex-secondary-window-minutes": "10080",
        "x-codex-secondary-reset-after-seconds": "900",
    },
])
def test_full_account_window_overrides_throttle_even_in_a_stream(headers):
    error = {"code": "slow_down", "retry_after": 3}
    assert classify_refusal(None, headers, http_429=True) is None
    assert classify_refusal(error, headers) is None
    assert classify_refusal({"error": {**error, "headers": headers}}, {}) is None


@pytest.mark.parametrize("headers", [
    {"x-codex-primary-used-percent": "100"},  # not a window without a duration
    {"x-codex-primary-used-percent": "100", "x-codex-primary-window-minutes": "0"},
    {"x-codex-secondary-used-percent": "NaN", "x-codex-secondary-window-minutes": "300"},
    {"x-codex-rate-limit-reached-type": "primary"},
    {"x-codex-primary-over-secondary-limit-percent": "100", "x-ratelimit-remaining": "0"},
    {
        "x-codex-active-limit": "codex_other",
        "x-codex-other-primary-used-percent": "100",
        "x-codex-other-primary-window-minutes": "300",
        "x-codex-primary-used-percent": "99.9",
        "x-codex-primary-window-minutes": "300",
    },
    {
        "x-codex-rate-limit-reached-type": "secondary",
        "x-codex-primary-used-percent": "25",
        "x-codex-primary-window-minutes": "300",
        "x-codex-primary-reset-after-seconds": "900",
    },
])
def test_partial_unmatched_and_other_buckets_are_not_account_exhaustion(headers):
    assert classify_refusal(None, headers, http_429=True) == 5.0


def test_distinct_header_sources_do_not_make_one_full_window():
    error = {"code": "slow_down", "headers": {"x-codex-primary-used-percent": 100}}
    assert classify_refusal(error, {"x-codex-primary-window-minutes": "300"}) == 5.0


def test_most_specific_header_first_then_fall_back_through_stream_envelopes():
    inner = {"ReTrY-AfTeR": " 11.25 "}
    error = {"code": "slow_down", "headers": inner, "retry_after": 10, "message": "try again in 9s"}
    response = {"error": error, "headers": {"retry-after": 12}}
    event = {"type": "response.failed", "response": response, "headers": {"Retry-After": "13"}}
    outer = {"RETRY-AFTER": "14"}
    assert classify_refusal(event, outer) == 11.25
    assert classify_refusal({"error": error}, outer, http_429=True) == 14.0
    inner["ReTrY-AfTeR"] = "not a date"
    assert classify_refusal(event, outer) == 12.0
    response["headers"] = ["malformed"]
    assert classify_refusal(event, outer) == 13.0
    del event["headers"]
    assert classify_refusal(event, outer) == 14.0
    assert classify_refusal(event, {}) == 10.0


@pytest.mark.parametrize(("header", "expected"), [
    ("Thu, 01 Jan 1970 00:04:00 GMT", 229.5),
    ("Thu Jan  1 00:04:00 1970", 229.5),
    ("Thu, 01 Jan 1970 00:00:01 GMT", 0.0),
    ("0", 0.0),
    ("301", 301.0),
])
def test_retry_after_date_or_seconds_without_a_recovery_cap(monkeypatch, header, expected):
    monkeypatch.setattr("src.llm.codex_refusal.time", lambda: 10.5)
    headers = {"Retry-After": header}
    delay = classify_refusal(None, headers, http_429=True)
    assert isinstance(delay, float) and delay == expected
    assert classify_refusal({"code": "slow_down", "headers": headers}, None) == expected


@pytest.mark.parametrize("value", [
    None, [], {}, True, -1, float("nan"), float("inf"), "-3", "NaN", "1_000", "", "4s",
    pytest.param(10**400, id="overflowing-int"), pytest.param("9" * 400, id="overflowing-string"),
])
def test_invalid_advice_falls_back_without_raising(value):
    event = {"type": "error", "code": "slow_down", "retry_after": value, "message": ["1s"]}
    assert classify_refusal(event, {None: None, "Retry-After": value}) == 5.0


@pytest.mark.parametrize(("message", "expected"), [
    ("Rate limit. Please try again in 11.054s. More details follow.", 11.054),
    ("TRY AGAIN IN 250 MS", 0.25),
    ("Try again in 1 second", 1.0),
    ("try again in 2.5 seconds", 2.5),
    ("try again in 0s", 0.0),
    ("try again in -1s", 5.0),
    ("try again in 3 sessions", 5.0),
    ("try again in " + "9" * 400 + "s", 5.0),
])
def test_text_advice_as_last_resort(message, expected):
    error = {"code": "rate_limit_exceeded", "message": message}
    assert classify_refusal(error, []) == expected
    assert classify_refusal({"error": error}, {}, http_429=True) == expected
