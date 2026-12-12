"""User-facing exception presentation — the single formatter for error text
that reaches an end user.

Two boundaries consume this today: Discord chat (``intake_pipeline``'s
catch-all and outer handlers) and WebUI chat (the WebSocket ``chat_error``
path). Neither Discord nor Web owns the policy, so it lives here.

The formatter is total and non-throwing (any internal failure falls back to
the exception type name) and its output is bounded, HTML-free,
control-character-free, mention-safe, and secret-scrubbed. It never renders
``discord.HTTPException`` bodies: ``str(exc)``/``.text`` carry the raw HTTP
response, and Discord 500s are whole Cloudflare HTML pages (the 2026-07-16
incident dumped them into chat verbatim). Full diagnostics stay in the
journal via ``exc_info`` at the call sites.
"""

from __future__ import annotations

import unicodedata

import discord

from .llm.secret_scrubber import scrub_output_secrets

_HTML_MARKERS = ("<html", "<!doctype")


def _clean_detail(detail: str) -> str:
    """Shared normalization for ANY exception-derived text fragment.

    Every fragment that can carry upstream-controlled bytes — ``str(exc)``
    first lines and HTTP ``response.reason`` phrases alike — must pass
    through here before reaching a user: category-C strip (C0, DEL, C1,
    format chars; tab deliberately retained — a plain ``ch >= " "`` check
    lets U+007F and U+0080..U+009F through), HTML-page fragments dropped,
    mass mentions neutralized with a zero-width space, and secrets scrubbed
    (exception text can echo connection strings and keys — scrubbing inside
    the formatter means no boundary can forget to).
    """
    detail = "".join(
        ch for ch in detail if ch == "\t" or not unicodedata.category(ch).startswith("C")
    )
    if any(m in detail.lower() for m in _HTML_MARKERS):
        return ""
    detail = detail.replace("@everyone", "@\u200beveryone").replace("@here", "@\u200bhere")
    detail = scrub_output_secrets(detail)
    return detail.strip()


def sanitize_error_text(text: str, limit: int = 200) -> str:
    """Bounded, HTML-free, mention-safe, secret-scrubbed form of an
    error-reason STRING for operator-visible storage (subsystem status
    reasons, transition history). String-input sibling of
    ``format_user_facing_error`` — same normalization, same total
    non-throwing contract; safe-looking literals ("manual", "capacity")
    pass through unchanged.
    """
    try:
        lines = [ln.strip() for ln in str(text).strip().splitlines() if ln.strip()]
        return _clean_detail(lines[0] if lines else "")[:limit]
    except Exception:
        return ""


def format_user_facing_error(exc: BaseException, limit: int = 200) -> str:
    """Bounded one-line exception summary safe to show an end user.

    ``limit`` bounds THIS function's output; call sites may prepend short
    context prefixes ("LLM API error: ", "LLM error: "), so a stored or
    displayed string can exceed it by the prefix length — the safety
    properties (HTML-free, control-free, mention-safe, scrubbed) are
    prefix-independent.

    ``discord.HTTPException`` renders structured fields only — the reason
    phrase is upstream-controlled text, so it goes through the SAME
    ``_clean_detail`` normalization as generic detail, and a non-int
    ``status`` renders as ``?``.
    """
    name = type(exc).__name__
    try:
        if isinstance(exc, discord.HTTPException):
            status = getattr(exc, "status", None)
            status_s = str(status) if isinstance(status, int) else "?"
            reason = _clean_detail(
                str(getattr(getattr(exc, "response", None), "reason", "") or "")
            )
            return f"Discord API error: HTTP {status_s} {reason}".strip()[:limit]
        try:
            text = str(exc)
        except Exception:
            text = ""
        lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
        detail = _clean_detail(lines[0] if lines else "")
        funnel = getattr(exc, "routing_funnel", None)
        if isinstance(funnel, list) and funnel:
            steps: list[str] = []
            for item in funnel[:8]:
                if not isinstance(item, dict):
                    continue
                label = item.get("name") or item.get("step") or item.get("filter")
                count = item.get("count")
                if not isinstance(count, int):
                    count = item.get("remaining")
                if isinstance(label, str):
                    rendered = _clean_detail(label)
                    if rendered:
                        steps.append(
                            f"{rendered}: {count}" if isinstance(count, int) else rendered
                        )
            if steps:
                detail = f"{detail}; routing: {' -> '.join(steps)}" if detail else (
                    f"routing: {' -> '.join(steps)}"
                )
        out = f"{name}: {detail}" if detail else name
        return out[:limit]
    except Exception:
        return name


# ---------------------------------------------------------------------------
# Model-agnostic failure text
# ---------------------------------------------------------------------------
# What a chat user is told when a model request fails. Odin speaks in the
# first person and never names the provider, the model or the error class:
# for all a user can tell, the model could be running locally. The detailed
# reason (``format_user_facing_error``) stays in the journal and the
# operator's turn trace.
LLM_REFUSED_TEXT = (
    "I couldn't complete that request. Try rephrasing it or breaking it into smaller steps."
)
LLM_UNAVAILABLE_TEXT = (
    "I couldn't finish that — I'm temporarily unavailable. Please try again in a few minutes."
)
LLM_UNAVAILABLE_LATER_TEXT = (
    "I couldn't finish that — I'm temporarily unavailable. Please try again later."
)
LLM_SETUP_TEXT = "I can't respond right now — my setup needs attention from the operator."
LLM_TOO_LARGE_TEXT = (
    "That's more than I can take in at once. Try a smaller or more specific request."
)
LLM_CONFIG_TEXT = (
    "I couldn't complete that because of a problem with my configuration. "
    "The operator needs to check my settings."
)
INTERNAL_ERROR_TEXT = (
    "Something went wrong on my side while working on that. Please try again."
)
TURN_TIME_LIMIT_TEXT = "That ran past my time limit, so I stopped. Try a smaller request."
INCOMPLETE_RESPONSE_NOTE = "[This response was cut off before it finished.]"

_TOO_LARGE_CODES = frozenset({"context_length_exceeded", "request_too_large"})
# Request-error codes the adapters emit that are not operator settings.
_SETUP_CODES = frozenset({"invalid_api_key"})
_LATER_CODES = frozenset({"insufficient_quota"})
_UNAVAILABLE_CODES = frozenset({"output_truncated", "empty_response"})


def _llm_failure_kind(exc: BaseException) -> str:
    """Classify a model-request failure without exposing provider detail."""
    import asyncio

    import aiohttp

    from .llm.circuit_breaker import CircuitOpenError
    from .llm.errors import (
        LLMAuthError,
        LLMClientRetiredError,
        LLMContextLengthError,
        LLMError,
        LLMIncompleteResponseError,
        LLMNotConfiguredError,
        LLMRateLimitError,
        LLMRequestError,
        LLMUnavailableError,
        is_content_refusal,
    )

    if is_content_refusal(exc):
        return "refused"
    code = getattr(exc, "code", None)
    if isinstance(exc, LLMContextLengthError) or code in _TOO_LARGE_CODES:
        return "too_large"
    if isinstance(exc, (LLMAuthError, LLMNotConfiguredError)) or code in _SETUP_CODES:
        return "setup"
    if isinstance(exc, LLMUnavailableError):
        return "unavailable"
    if isinstance(exc, LLMRateLimitError) or code in _LATER_CODES:
        return "unavailable_later"
    if code in _UNAVAILABLE_CODES:
        return "unavailable"
    if isinstance(exc, (LLMIncompleteResponseError, LLMClientRetiredError)):
        # A reply cut short, or a client retired by a reload: neither is a
        # configuration problem the operator must fix.
        return "unavailable"
    if isinstance(exc, LLMRequestError):
        return "config"
    if isinstance(exc, (LLMError, CircuitOpenError, TimeoutError, asyncio.TimeoutError,
                        ConnectionError, aiohttp.ClientError)):
        return "unavailable"
    return "internal"


_USER_TEXT = {
    "refused": LLM_REFUSED_TEXT,
    "too_large": LLM_TOO_LARGE_TEXT,
    "setup": LLM_SETUP_TEXT,
    "unavailable_later": LLM_UNAVAILABLE_LATER_TEXT,
    "config": LLM_CONFIG_TEXT,
    "unavailable": LLM_UNAVAILABLE_TEXT,
    "internal": INTERNAL_ERROR_TEXT,
}

_AGENT_LABEL = {
    "refused": "refused by the model",
    "too_large": "request too large for the model",
    "setup": "model setup needs attention from the operator",
    "unavailable_later": "model temporarily unavailable",
    "config": "model rejected the request (configuration)",
    "unavailable": "model temporarily unavailable",
    "internal": "model call failed",
}


def user_facing_llm_failure(exc: BaseException) -> str:
    """The neutral sentence a chat user sees for a failed model request.

    Total and non-throwing: an unexpected failure here falls back to the
    generic internal-error sentence, never to exception text.
    """
    try:
        return _USER_TEXT[_llm_failure_kind(exc)]
    except Exception:
        return INTERNAL_ERROR_TEXT


def agent_llm_failure_label(exc: BaseException) -> str:
    """Short provider-free label for an agent's failed model request.

    The parent model reads it and may repeat it to a user, so it names the
    kind of failure only.
    """
    try:
        return _AGENT_LABEL[_llm_failure_kind(exc)]
    except Exception:
        return _AGENT_LABEL["internal"]
