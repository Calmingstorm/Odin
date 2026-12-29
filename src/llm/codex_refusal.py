"""Recognize short Codex throttles without consulting or changing account state."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC
from email.utils import parsedate_to_datetime
from time import time

from .codex_quota import limit_reached, parse_quota_headers

_QUOTA_TYPES = ("usage_limit_reached", "usage_not_included", "insufficient_quota")
_QUOTA_CODES = (
    "insufficient_quota", "credit_balance_exhausted", "organization_usage_limit_exceeded",
)
_THROTTLES = ("rate_limit_exceeded", "slow_down")
_TRY_AGAIN = re.compile(
    r"\btry again in\s*([0-9]+(?:\.[0-9]+)?)\s*(ms|s|seconds?)\b", re.IGNORECASE
)


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _full_window(headers: Mapping[str, object], now: float) -> bool:
    # Only the account's primary/secondary windows, never parallel metered
    # buckets or a bare reached-type with no corresponding window. A full
    # window can explain a refusal even without a known reset deadline.
    snapshot = parse_quota_headers(headers, account_key="", observed_at=now)
    if snapshot is None or not (snapshot.primary or snapshot.secondary):
        return False
    return limit_reached(snapshot, now)


def _seconds(value: object) -> float | None:
    if isinstance(value, str):
        value = value.strip()
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
            return None
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        delay = float(value)
    except OverflowError:
        return None
    return delay if math.isfinite(delay) and delay >= 0 else None


def _retry_after(headers: Mapping[str, object], now: float) -> float | None:
    for name, value in headers.items():
        if not isinstance(name, str) or name.lower() != "retry-after":
            continue
        delay = _seconds(value)
        if delay is not None or not isinstance(value, str):
            return delay
        try:
            date = parsedate_to_datetime(value.strip())
            if date.tzinfo is None:  # Obsolete HTTP asctime dates are also GMT.
                date = date.replace(tzinfo=UTC)
            return max(0.0, date.timestamp() - now)
        except (ValueError, TypeError, OverflowError, OSError, IndexError):
            return None
    return None


def classify_refusal(payload: object, headers: object, *, http_429: bool = False) -> float | None:
    """Return unjittered seconds for a throttle, or None for quota and other errors.

    Pass the decoded 429 body (possibly None), a terminal SSE event, or its
    error object, plus the HTTP response headers. Zero is valid retry advice.
    """
    event = _mapping(payload)
    response = _mapping(event.get("response"))
    error = _mapping(event.get("error")) or _mapping(response.get("error")) or event
    kind, code = error.get("type"), error.get("code")
    if kind in _QUOTA_TYPES or code in _QUOTA_CODES:
        return None
    if not http_429 and kind not in _THROTTLES and code not in _THROTTLES:
        return None

    # An in-stream refusal can carry newer advice than the original HTTP 200.
    # Don't splice partial quota windows together across different observations.
    layers = (error, response, event) if error is not event else (event,)
    embedded = [_mapping(obj.get("headers")) for obj in layers if obj.get("headers")]
    outer = _mapping(headers)
    sources = [outer, *embedded] if http_429 else [*embedded, outer]
    now = time()
    if any(_full_window(source, now) for source in sources):
        return None
    for source in sources:
        delay = _retry_after(source, now)
        if delay is not None:
            return delay
    delay = _seconds(error.get("retry_after"))
    if delay is not None:
        return delay
    message = error.get("message")
    if isinstance(message, str) and (match := _TRY_AGAIN.search(message)):
        delay = _seconds(match[1])
        if delay is not None:
            return delay / 1000 if match[2].lower() == "ms" else delay
    return 5.0
