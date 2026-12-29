from __future__ import annotations

import asyncio
import json
import platform
import re
import string
import time
import unicodedata
from collections.abc import Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

import aiohttp

from ..audio import listener
from ..config.schema import effort_incompatibility_error
from ..odin_log import get_logger
from .backoff import DEFAULT_BASE_DELAY, DEFAULT_MAX_DELAY, DEFAULT_MAX_RETRIES, compute_backoff
from .cache_session import current_session_id
from .circuit_breaker import CircuitBreaker, breaker_call
from .client_lifecycle import ClientLifecycle, leased_call
from .codex_auth import CodexAuth, CodexAuthPool
from .codex_refusal import classify_refusal
from .codex_throttle import ThrottleRoute, current_route
from .cost_tracker import CostTracker, estimate_tokens
from .errors import (
    LLMAuthError,
    LLMCapacityError,
    LLMIncompleteResponseError,
    LLMRateLimitError,
    LLMRequestError,
    LLMTransportError,
    is_refusal_code,
)
from .progress import GenerationProgress, GenerationProgressObserver, emit_progress
from .recovery import RecoveryPolicy
from .secret_scrubber import scrub_output_secrets
from .strict_tool_adapter import RequestToolAdapter
from .tool_replay import CODEX_ARGUMENT_LIMIT, CodexReplay, codex_arguments
from .types import ChatText, LLMResponse, ToolCall

log = get_logger("codex")
_private_audio: ContextVar[bool] = ContextVar("codex_private_audio", default=False)
_request_tool_adapter: ContextVar[RequestToolAdapter | None] = ContextVar(
    "codex_request_tool_adapter", default=None
)


def _reject_known_bad_pair(model: str | None, effort: str | None) -> None:
    """Request-construction boundary: a KNOWN-incompatible model/effort pair
    fails locally before any HTTP — no retry, no account rotation, and the
    capacity breaker never sees a request that was never sent. Catches the
    drift case no earlier boundary can: an agent holding a fixed model
    override while its non-overridden effort tracks live config (or vice
    versa) can only become invalid at call time."""
    err = effort_incompatibility_error(model, effort)
    if err:
        raise LLMRequestError(err)


CODEX_API_URL = "https://chatgpt.com/backend-api/codex/responses"

# How Odin names himself to the Codex backend: his own name, the way OpenClaw
# sends its own, never another client's identity.
ODIN_ORIGINATOR = "odin"
ODIN_USER_AGENT = f"odin ({platform.system()}; {platform.machine()})"

# Streaming transport timeouts (config-overridable via the ctor).
# request_timeout is a generous whole-request backstop — high-effort
# reasoning turns legitimately stream past the old 600s total cap, which
# killed healthy generations at exactly 10 minutes and burned a retry
# re-generating them from scratch. stream_stall_timeout instead bounds
# silence between socket reads: a healthy SSE stream delivers events
# continuously, so a long gap means a dead connection that should fail
# fast into the retry engine rather than waiting out the backstop.
DEFAULT_REQUEST_TIMEOUT = 3600
DEFAULT_STREAM_STALL_TIMEOUT = 180
CONNECT_TIMEOUT = 30

# Cap the error-body read: error responses are only ever *described*
# (status, MIME type, byte count, extracted JSON error fields — never raw
# bytes), so a hostile or broken front door cannot trade an error page for
# memory. Large enough that any genuine API error object fits whole; a
# body larger than the cap is truncated and therefore classified as
# non-structured (transport) — acceptable, since real API error objects
# are tiny and anything this size is an edge artifact.
_ERROR_BODY_READ_CAP = 65536


async def _read_error_body_bounded(content) -> tuple[bytes, bool]:
    """Drain the error body up to the cap and report whether it overflowed.

    ``StreamReader.read(n)`` returns as soon as ANY bytes are buffered —
    up to *n*, not exactly *n* — so a single call can hand back a chunked
    JSON error truncated mid-object, and truncated JSON would misclassify
    a deterministic API rejection as a retryable transport failure. Loop
    to EOF (or the cap) so classification always sees the complete body
    of any genuinely-sized error object. When the body exactly fills the
    cap, probe one additional byte: a valid JSON prefix must never classify
    unread trailing data as a deterministic request rejection.
    """
    chunks: list[bytes] = []
    remaining = _ERROR_BODY_READ_CAP
    while remaining > 0:
        chunk = await content.read(remaining)
        if not chunk:
            return b"".join(chunks), False
        chunks.append(chunk)
        remaining -= len(chunk)

    overflowed = bool(await content.read(1))
    return b"".join(chunks), overflowed


_ASCII_MIME_TOKEN_CHARS = frozenset(string.ascii_letters + string.digits + "!#$%&'*+-.^_`|~")


def _safe_mime(content_type: str | None) -> str:
    """Return a safe ASCII ``type/subtype`` token or ``unknown``.

    Content-Type is upstream-controlled. Validate both non-empty components
    against the explicit RFC token alphabet (never Unicode ``isalnum``), bound
    the rendered value, and reject any candidate changed by the shared secret
    scrubber so token-shaped credentials cannot enter exception text or logs.
    Parameters are not rendered.
    """
    candidate = (content_type or "").split(";", 1)[0].strip()
    normalized = candidate.lower()
    parts = candidate.split("/")
    if (
        len(candidate) > 64
        or len(parts) != 2
        or any(not part for part in parts)
        or any(ch not in _ASCII_MIME_TOKEN_CHARS for part in parts for ch in part)
        or scrub_output_secrets(candidate) != candidate
        or scrub_output_secrets(normalized) != normalized
    ):
        return "unknown"
    return normalized


def _parse_structured_error(error_body: str) -> dict | None:
    """Return the parsed JSON object when the API itself spoke, else None.

    A JSON *object* body is the only shape the backend's error surface
    produces; anything else — an HTML edge page, an empty body, bare
    string/list JSON, truncated junk — is an edge/proxy artifact and gets
    transport treatment. Content-Type is deliberately not consulted:
    proxies mislabel in both directions, so the body bytes are authority
    (2026-08-14 edge incident: HTTP 403 carrying chatgpt.com's HTML error
    page killed a healthy turn as a "request" error).
    """
    text = error_body.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _structured_error_code(structured: dict | None) -> str | None:
    """The ``error.code`` of a structured error body, when it is a recognized
    content refusal or a context overflow."""
    err = structured.get("error") if isinstance(structured, dict) else None
    if not isinstance(err, dict):
        err = structured if isinstance(structured, dict) else None  # an unwrapped body
    code = err.get("code") if isinstance(err, dict) else None
    if is_refusal_code(code) or code in ("context_length_exceeded", "audio_too_large"):
        return code
    return None


def _clean_error_field(value: str, limit: int = 200) -> str:
    """First line of a JSON error field: control chars stripped, mass
    mentions neutralized, secrets scrubbed, bounded — and dropped entirely
    if it smuggles markup, keeping the raise-site invariant (no LLMError
    message ever carries an HTML fragment, even inside a structured
    error's own fields)."""
    stripped = value.strip()
    line = stripped.splitlines()[0].strip() if stripped else ""
    line = "".join(ch for ch in line if ch == "\t" or not unicodedata.category(ch).startswith("C"))
    low = line.lower()
    if "<html" in low or "<!doctype" in low or re.search(r"<(?:!|/?[A-Za-z])[^>]*>", line):
        return ""
    line = line.replace("@everyone", "@\u200beveryone").replace("@here", "@\u200bhere")
    return scrub_output_secrets(line)[:limit]


def _sanitized_error_fields(container: dict, *, unwrapped: bool = False) -> list[str]:
    """Sanitized known error fields from a parsed error container:
    ``container["error"].{message,type,code}`` plus top-level
    ``detail``/``message`` — deduped, order-preserving. Shared by the
    HTTP-status descriptor and the SSE terminal-event message builder."""
    fields: list[str] = []
    err = container.get("error")
    if unwrapped and not isinstance(err, dict):
        err = container  # an HTTP body that carries its fields at the top level
    if isinstance(err, dict):
        for key in ("message", "type", "code"):
            val = err.get(key)
            if isinstance(val, str):
                cleaned = _clean_error_field(val)
                if cleaned:
                    fields.append(cleaned)
    for key in ("detail", "message"):
        val = container.get(key)
        if isinstance(val, str):
            cleaned = _clean_error_field(val)
            if cleaned:
                fields.append(cleaned)
    return list(dict.fromkeys(fields))


def _describe_error_body(content_type: str | None, raw: bytes, structured: dict | None) -> str:
    """Bounded, structure-aware descriptor of a non-2xx response body.

    Raise sites embed THIS instead of raw body excerpts (``errors.py``
    contract): non-structured bodies are described by shape only; structured
    bodies contribute their sanitized known fields (``error.message/type/
    code``, top-level ``detail``/``message``).
    """
    if structured is None:
        return f"non-JSON error body ({_safe_mime(content_type)}, {len(raw)} bytes)"
    fields = _sanitized_error_fields(structured, unwrapped=True)
    if not fields:
        return "structured JSON error body"
    return "; ".join(fields)[:400]


# Request-invalid error types: the REST spelling, and the one the Codex
# stream uses for in-stream rejections such as a content-policy refusal.
_INVALID_REQUEST_TYPES = frozenset({"invalid_request_error", "invalid_request"})

# Markers the backend uses for model-tier capacity exhaustion. These arrive
# INSIDE an HTTP 200 as SSE error events, so no status-code branch ever sees
# them; matched against both error.type and error.code. Observed live
# (2026-07-29/30 sol degradation): type=service_unavailable_error with
# code=server_is_overloaded, plus bare server_error.
_CAPACITY_ERROR_MARKERS = frozenset(
    {
        "service_unavailable_error",
        "server_is_overloaded",
        "server_error",
    }
)


# Output can start before either reader has usable text (e.g. reasoning or a
# function call). Lifecycle event names alone are not evidence of delivery.
_OUTPUT_EVENT_PREFIXES = (
    "response.output_", "response.content_part.", "response.function_call_arguments.",
    "response.reasoning", "response.refusal.",
)


class _ThrottleRetryError(Exception):
    """Leave the response context before borrowing an account or sleeping."""

    def __init__(self, delay: float, active: int, *, replay: bool = True):
        self.delay = delay
        self.active = active
        self.replay = replay


class CodexStreamError(RuntimeError):
    """The SSE stream reported a terminal failure event (response.failed / error).

    Carries the structured fields parsed from the event's error object so the
    retry engine can classify capacity failures without substring matching.
    The message is ``{event_type}: {sanitized known error fields}`` — never a
    raw event dump: SSE error fields are upstream-controlled text like any
    response body, so they get the same bounded known-field treatment as the
    HTTP-status descriptors (classification and ``.code`` semantics ride the
    parsed attributes, not the message).
    """

    def __init__(
        self,
        message: str,
        *,
        error_type: str | None = None,
        error_code: str | None = None,
        retry_after: float | None = None,
        server_input_tokens: int | None = None,
        before_output: bool = False,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.error_code = error_code
        self.retry_after = retry_after
        # Server-authoritative usage from the failure event, when the event
        # carried one (strictly parsed; None otherwise — never an estimate).
        self.server_input_tokens = server_input_tokens
        self.before_output = before_output
        self.throttle_delay: float | None = None

    @property
    def is_capacity(self) -> bool:
        return (
            self.error_type in _CAPACITY_ERROR_MARKERS or self.error_code in _CAPACITY_ERROR_MARKERS
        )


def _usage_token_from_field(usage: object, field: str) -> int | None:
    if not isinstance(usage, dict):
        return None
    value = usage.get(field)
    if type(value) is not int or value < 0:
        return None
    return value


def _cache_tokens_from_usage(usage: object) -> tuple[int | None, int | None]:
    """Strictly parse prompt-cache attribution from the usage echo.

    The Responses API nests it under ``input_tokens_details``; absent or
    malformed values are ``None`` (never zero) so consumers can tell "the
    provider reported nothing" from "the provider reported no cache hit".
    """
    if not isinstance(usage, dict):
        return None, None
    details = usage.get("input_tokens_details")
    return (
        _usage_token_from_field(details, "cached_tokens"),
        _usage_token_from_field(details, "cache_write_tokens"),
    )


def _reasoning_tokens_from_usage(usage: object) -> int | None:
    """Read reported reasoning usage without treating missing/invalid as zero."""
    if not isinstance(usage, dict):
        return None
    return _usage_token_from_field(usage.get("output_tokens_details"), "reasoning_tokens")


def _server_input_tokens_from_usage(usage: object) -> int | None:
    """Strictly parse the server's accepted-input count from a usage object.

    Absent, malformed, boolean, negative, or non-integer ⇒ ``None``. The
    observer never substitutes the client estimate for this value.
    """
    return _usage_token_from_field(usage, "input_tokens")


def _shows_delivery(event_type: str, event: dict) -> bool:
    """Even a lifecycle event or a flat error can acknowledge the recording."""
    if event_type.startswith(_OUTPUT_EVENT_PREFIXES):
        return True
    for payload in (event, event.get("response")):
        if not isinstance(payload, dict):
            continue
        usage = payload.get("usage")
        if payload.get("output") or any(
            _usage_token_from_field(usage, field)
            for field in ("input_tokens", "output_tokens", "total_tokens")
        ):
            return True
    return False


def _stream_error_from_event(
    event_type: str, event: dict, *, before_output: bool = False, headers=None,
) -> CodexStreamError:
    """Build a classified CodexStreamError from a terminal SSE event.

    The error object lives at ``event["error"]`` for bare ``error`` events
    and at ``event["response"]["error"]`` for ``response.failed``; tolerate
    both plus absence (classification simply stays empty and the failure is
    treated as transport, today's behavior). The message carries only the
    sanitized known fields — event dicts are upstream-controlled and can
    smuggle markup or secrets through ``error.message``, so they never get
    dumped raw into an exception that later boundaries render.
    """
    err = event.get("error")
    if not isinstance(err, dict):
        resp_obj = event.get("response")
        err = resp_obj.get("error") if isinstance(resp_obj, dict) else None
    if not isinstance(err, dict):
        # A flat error event carries its code and message at the top level;
        # its own ``type`` is the event name, never an error type.
        err = {k: event[k] for k in ("code", "message", "param") if isinstance(event.get(k), str)}
    error_type = err.get("type")
    error_code = err.get("code")
    retry_after = err.get("retry_after")
    # Authoritative usage rides the failure event's response object when the
    # server provides one; strictly parsed, never estimated.
    resp_obj = event.get("response")
    response = resp_obj if isinstance(resp_obj, dict) else {}
    usage = response.get("usage")
    server_input_tokens = _server_input_tokens_from_usage(usage)
    if _private_audio.get():
        # Messages can echo private input. Only render bounded identifiers;
        # classification still uses the original fields above.
        err = {key: value for key in ("type", "code")
               if isinstance(value := err.get(key), str)
               and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", value)}
    fields = _sanitized_error_fields({"error": err})
    detail = "; ".join(fields)[:400] if fields else "unstructured stream error event"
    exc = CodexStreamError(
        f"{event_type}: {detail}",
        error_type=error_type if isinstance(error_type, str) else None,
        error_code=error_code if isinstance(error_code, str) else None,
        retry_after=retry_after if isinstance(retry_after, (int, float)) else None,
        server_input_tokens=server_input_tokens,
        before_output=before_output,
    )
    exc.throttle_delay = classify_refusal(event, headers)
    return exc


class _EmptyFinalEvidence:
    """Reader-local proof that a stream ended in a deliberately empty final reply.

    Only a caller that allows an empty reply (a silent loop's quiet iteration)
    creates one. The reader decides ``settled`` from evidence that
    normalization erases: a ``response.completed`` with a valid payload, no
    refusal, no skipped malformed frame, no unfinished call item and no
    incomplete terminal. The retry predicate and the reader's empty-stream
    warning both read this one decision; it is never inferred from an empty
    result.
    """

    __slots__ = ("settled",)

    def __init__(self) -> None:
        self.settled = False


def _has_refusal(part: object) -> bool:
    """True when an output item or content part is a refusal, or contains one."""
    if not isinstance(part, dict):
        return False
    if part.get("type") == "refusal":
        return True
    content = part.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "refusal" for block in content
    )


_SSE_DONE = object()
_NO_COPY = object()  # a call with no argument text from any frame yet

# aiohttp bounds one stream line at twice the session's read buffer, in bytes:
# 8 MiB here. Each Codex event is one ``data:`` line, and response.created /
# response.completed repeat the request's instructions and whole tool catalog,
# so the longest line grows with the published MCP catalog (about 1.9 MB was
# measured for 512 MCP tools averaging 2 KiB of schema). This is a deliberate
# transport ceiling with headroom, not a promise that every legal MCP
# configuration fits: nothing bounds the schema bytes of all servers together.
# Memory is used only by a line that long; flow control scales with the buffer.
_READ_BUFSIZE = 1 << 22


class _SSEDataDecoder:
    """Decode the JSON events of a Codex SSE stream.

    The backend sends each event as one ``data:`` line, decoded at once. SSE
    also allows one event's data across several ``data:`` lines: when a line
    is the unfinished start of a JSON document, the event's data lines are
    collected and parsed once, joined with newlines, when the event ends (a
    blank line or the end of the stream). Each line is parsed at most twice.
    A line that fails inside its own text is malformed on its own. A
    byte-order mark at the start is ignored. Only JSON objects with a string
    ``type`` are events; anything else counts as malformed and is skipped."""

    # One event collected across lines keeps the single-line ceiling, counted
    # here in decoded characters plus one separator per line (the line reader
    # counts bytes), and at most this many lines, which bounds the per-line
    # overhead of an event split into many tiny lines.
    _MAX_PENDING_CHARS = 2 * _READ_BUFSIZE
    _MAX_PENDING_LINES = 16_384

    def __init__(self) -> None:
        self._pending: list[str] | None = None  # None: not collecting an event
        self._pending_chars = 0
        self._started = False
        self.malformed = 0

    def feed(self, raw_line: bytes) -> Any:
        """An event (always a dict), ``_SSE_DONE``, or None when there is none yet."""
        try:
            line = raw_line.decode("utf-8")
            lossy = False
        except UnicodeDecodeError:
            # Bytes that are not UTF-8: decoded with replacement characters,
            # so the text reads as before, but the line is no longer what was
            # sent and counts as malformed (it can never carry a call).
            line = raw_line.decode("utf-8", errors="replace")
            lossy = True
        if not self._started:
            self._started = True
            line = line.removeprefix("\ufeff")
        line = line.strip()
        if not line:
            return self._end_event()
        if not line.startswith("data:"):
            return None
        if lossy:
            self.malformed += 1
        # The space after the field colon is optional in SSE.
        data = line[5:].removeprefix(" ")
        if self._pending is not None:
            self._collect(data)
            return None
        if data == "[DONE]":
            return _SSE_DONE
        try:
            value = json.loads(data)
        except json.JSONDecodeError as exc:
            if exc.pos < len(data):
                # Not the start of a longer document (the error is inside the
                # line, not at its end): malformed, and the next line is new.
                self.malformed += 1
                return None
            self._pending = []
            self._pending_chars = 0
            self._collect(data)
            return None
        except (ValueError, RecursionError):
            # Text the decoder refuses (too many digits, nesting too deep): this
            # line may start a longer event, so the whole event is discarded
            # through its blank line and counted once; the next event is read.
            self._discard_event()
            return None
        return self._event(value)

    def _discard_event(self) -> None:
        """Drop the rest of the current event: its lines are kept nowhere and
        the event counts as one malformed event when it ends."""
        self._pending = []
        self._pending_chars = self._MAX_PENDING_CHARS + 1

    def _collect(self, data: str) -> None:
        if self._pending_chars > self._MAX_PENDING_CHARS:
            return  # past the bound: the event is malformed; keep nothing more
        self._pending.append(data)  # type: ignore[union-attr]
        self._pending_chars += len(data) + 1
        if (
            self._pending_chars > self._MAX_PENDING_CHARS
            or len(self._pending) > self._MAX_PENDING_LINES  # type: ignore[arg-type]
        ):
            self._discard_event()

    def _end_event(self) -> dict | None:
        if self._pending is None:
            return None
        pending, self._pending = self._pending, None
        if self._pending_chars > self._MAX_PENDING_CHARS:
            self.malformed += 1
            return None
        try:
            value = json.loads("\n".join(pending))
        except (ValueError, RecursionError):  # invalid, or beyond the decoder's limits
            self.malformed += 1
            return None
        return self._event(value)

    def _event(self, value: object) -> dict | None:
        # An event is an object with a string type; unknown names stay
        # forward-compatible, anything else is malformed.
        if isinstance(value, dict) and isinstance(value.get("type"), str):
            return value
        self.malformed += 1
        return None

    def finish(self) -> int:
        """Count an unfinished event as malformed; the total malformed count."""
        if self._pending is not None:
            self._pending = None
            self.malformed += 1
        return self.malformed


class _WireLines:
    """Iterate a response's lines. The stream's end, or a transport failure
    (kept in ``lost``), yields one final blank line so an event still being
    collected is decided, then ends the iteration; the reader decides what a
    lost stream means after its loop. That final line is not network
    progress (``flushing`` is set while it is handed out). A raw connection
    error is kept as the aiohttp payload error the retry paths handle.

    A line refused as too long is different: it is not the end of an event,
    and the event being collected may continue in it. The iteration then ends
    with no blank line, so that event is never decided from its first lines;
    the reader treats the lost stream as unsettled."""

    def __init__(self, content: object) -> None:
        self._lines = content.__aiter__()  # type: ignore[attr-defined]
        self._ended = False
        self.flushing = False
        self.lost: BaseException | None = None

    def __aiter__(self) -> _WireLines:
        return self

    async def __anext__(self) -> bytes:
        if self._ended:
            raise StopAsyncIteration
        refused_line = False
        try:
            return await self._lines.__anext__()
        except StopAsyncIteration:
            pass
        except ValueError as exc:
            # The line reader's own limit on older aiohttp ("Chunk too big");
            # only the iterator call is covered here.
            lost = aiohttp.ClientPayloadError(f"stream read failed: {type(exc).__name__}")
            lost.__cause__ = exc
            self.lost = lost
            refused_line = True
        except (aiohttp.ClientError, TimeoutError) as exc:
            self.lost = exc
        except (ConnectionError, aiohttp.http_exceptions.HttpProcessingError) as exc:
            # A raw socket error, or a line the reader refuses (LineTooLong).
            lost = aiohttp.ClientPayloadError(f"stream read failed: {type(exc).__name__}")
            lost.__cause__ = exc
            self.lost = lost
            refused_line = isinstance(exc, aiohttp.http_exceptions.LineTooLong)
        self._ended = True
        if refused_line:
            raise StopAsyncIteration
        self.flushing = True
        return b"\n"


_REFUSAL_EVENTS = frozenset({"response.refusal.delta", "response.refusal.done"})


def _refusal_text(part: object) -> bool:
    """True for a refusal part that carries refusal text."""
    if not isinstance(part, dict) or part.get("type") != "refusal":
        return False
    text = part.get("refusal")
    return isinstance(text, str) and bool(text.strip())


def _response_has_refusal_text(event: dict) -> bool:
    """True when a failed or settled response's own output holds refusal text."""
    response = event.get("response")
    output = response.get("output") if isinstance(response, dict) else None
    for item in output if isinstance(output, list) else ():
        content = item.get("content") if isinstance(item, dict) else None
        if _refusal_text(item) or (
            isinstance(content, list) and any(_refusal_text(block) for block in content)
        ):
            return True
    return False


def _usable_calls(calls: object) -> list:
    """Calls the dispatcher can run: an id and a name, with arguments that
    parsed. A call it would only send back for reissue is not an answer to a
    refusal."""
    return [
        call for call in (calls if isinstance(calls, list) else [])
        if getattr(call, "name", "") and getattr(call, "id", "")
        and not getattr(call, "parse_error", None)
    ]


def _output_index(event: dict) -> int | None:
    """An event's output index: an integer (0 when absent), else None."""
    index = event.get("output_index", 0)
    return index if isinstance(index, int) and not isinstance(index, bool) else None


def _call_index(event: dict) -> int | None:
    """A call frame's output index: present and a non-negative integer, else
    None. A missing index is never taken as 0, so a fragment cannot be routed
    to another call."""
    index = event.get("output_index")
    if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
        return index
    return None


def _completed_refusal(event_type: str, event: dict) -> bool:
    """Definitive refusal evidence: refusal text the model sent, as a delta, a
    finished refusal, or a done part or output item that holds it. A started
    but empty refusal part is not."""
    if event_type in ("response.refusal.delta", "response.refusal.done"):
        text = event.get("delta" if event_type.endswith(".delta") else "refusal")
        return isinstance(text, str) and bool(text.strip())
    if event_type == "response.content_part.done":
        return _refusal_text(event.get("part"))
    if event_type == "response.output_item.done":
        item = event.get("item")
        content = item.get("content") if isinstance(item, dict) else None
        return _refusal_text(item) or (
            isinstance(content, list) and any(_refusal_text(block) for block in content)
        )
    return False


def _reconcile_terminal_text(text_parts: list[str], response_obj: object) -> None:
    """Use the terminal snapshot's answer text when it extends what streamed.

    Streamed deltas stay authoritative: a snapshot that does not start with
    the streamed text is ignored, and an identical one adds nothing."""
    streamed = "".join(text_parts)
    terminal = _terminal_output_text(response_obj)
    if len(terminal) > len(streamed) and terminal.startswith(streamed):
        text_parts[:] = [terminal]


def _answer_text(block: object) -> str:
    """Text of an answer-bearing content block: ``output_text`` or an untyped
    legacy block. A refusal or other typed block's ``text`` is not an answer."""
    if not isinstance(block, dict) or block.get("type") not in (None, "output_text", "text"):
        return ""
    text = block.get("text")
    return text if isinstance(text, str) else ""


def _terminal_output_text(response_obj: object) -> str:
    """The message text carried by a terminal response payload."""
    output = response_obj.get("output") if isinstance(response_obj, dict) else None
    parts: list[str] = []
    for item in output if isinstance(output, list) else ():
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        content = item.get("content")
        for block in content if isinstance(content, list) else ():
            text = _answer_text(block)
            if text:
                parts.append(text)
    return "".join(parts)


def _response_has_refusal(event: dict) -> bool:
    """True when a terminal response payload's output holds a refusal."""
    response = event.get("response")
    output = response.get("output") if isinstance(response, dict) else None
    return isinstance(output, list) and any(_has_refusal(item) for item in output)


# Set by the owner of a wall that can cancel a generation (the agent iteration
# wall) to a list for one physical attempt. A reader appends to it when finished
# refusal text arrives, so a cancelled attempt that was already refused is not
# sent again.
attempt_refusal_evidence: ContextVar[list | None] = ContextVar(
    "codex_attempt_refusal_evidence", default=None
)


def _note_attempt_refusal() -> None:
    holder = attempt_refusal_evidence.get()
    if holder is not None and not holder:
        holder.append(True)


def _refused_attempt(lost: BaseException | None = None) -> LLMRequestError:
    """The refusal for an attempt whose output is not accepted (a failure, a
    lost or damaged stream): its text is thrown away, so it cannot outweigh
    finished refusal evidence."""
    error = LLMRequestError(
        "Codex returned only a refusal", provider="codex", model=None, code="refusal"
    )
    if lost is not None:
        error.__cause__ = lost
    return error


def _call_identity_ok(item: dict) -> bool:
    """A function call the dispatcher can key and run: a non-empty string id
    and name, and string arguments when present."""
    call_id, name = item.get("call_id"), item.get("name")
    return (
        isinstance(call_id, str) and bool(call_id.strip())
        and isinstance(name, str) and bool(name.strip())
        and ("arguments" not in item or isinstance(item["arguments"], str))
        and item.get("status") in (None, "completed", "in_progress")
    )


def _call_done_ok(item: dict, pending: dict | None) -> bool:
    """A call's done item. It may carry only its arguments when the call it
    finishes is open (its identity came with ``output_item.added``); any id or
    name it does carry must be that call's, its arguments must be text and its
    status final. With no open call it needs a full identity of its own."""
    if not _final_status(item):
        return False
    if "arguments" in item and not isinstance(item["arguments"], str):
        return False
    if pending is None:
        return _call_identity_ok(item)
    return all(
        key not in item or item[key] == pending[field]
        for key, field in (("call_id", "call_id"), ("name", "name"))
    )


def _usable_item_id(value: object) -> bool:
    """A provider item id that can identify an item: non-blank text."""
    return isinstance(value, str) and bool(value.strip())


def _same_item(event: dict, pending: dict) -> bool:
    """A call frame that names its provider item names the open call's item."""
    return not (
        event.get("item_id") is not None and pending.get("item_id") is not None
        and event["item_id"] != pending["item_id"]
    )


def _item_frame_ok(event: dict, item: dict) -> bool:
    """A non-call item frame: a supplied index is a non-negative integer, and a
    message's supplied content is a list of readable blocks."""
    if "output_index" in event and _call_index(event) is None:
        return False
    if item.get("type") == "message" and "content" in item:
        content = item["content"]
        return isinstance(content, list) and all(_text_block_ok(b) for b in content)
    return True


def _streamed_calls_match(response: dict, streamed: dict) -> bool:
    """When the completion lists its output, it must account for every call
    that streamed: each at its position with the same id, name and arguments
    (byte for byte, as they are replayed). The list itself has one position,
    one call id and one provider item per call. Calls that appear only in the
    snapshot are allowed; with no list (the legacy ``response: {}``) the
    streamed calls stand."""
    output = response.get("output", [])
    snapshot: dict = {}
    positions: set = set()
    items: set = set()
    for index, item in enumerate(output):
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        call_id, item_id = item.get("call_id"), item.get("id")
        if item_id is not None and not _usable_item_id(item_id):
            return False  # checked before it is used as a key
        if not isinstance(item.get("arguments"), str):
            return False  # a listed call states its arguments
        if call_id in snapshot or index in positions or (item_id is not None and item_id in items):
            return False
        snapshot[call_id] = (index, item.get("name"), item.get("arguments"))
        positions.add(index)
        if item_id is not None:
            items.add(item_id)
    if not output:
        return True
    for call_id, (index, name, arguments) in streamed.items():
        if call_id not in snapshot:
            return False  # omitted or replaced by the final output
        s_index, s_name, s_arguments = snapshot[call_id]
        if s_index != index or s_name != name:
            return False
        if arguments is not None and s_arguments != arguments:
            return False  # compared wherever streamed evidence exists
    return True


def _completion_settles_calls(response: dict) -> bool:
    """A completion well-formed enough to release calls for execution: no
    contradicting status, object output items, list content of objects, and
    calls with a usable identity. Text is read from it either way."""
    if not _final_status(response):
        return False
    for item in response.get("output", []):
        if not isinstance(item, dict):
            return False
        if item.get("type") == "message" and "content" in item and not (
            isinstance(item["content"], list)
            and all(_text_block_ok(b) for b in item["content"])
        ):
            return False
        if item.get("type") == "function_call" and not (
            _call_identity_ok(item) and _final_status(item)
        ):
            return False
    return True


def _text_block_ok(block: object) -> bool:
    """A content block of a message: an object, whose answer text (when it is
    an answer block that carries ``text``) is a string."""
    if not isinstance(block, dict):
        return False
    if block.get("type") in (None, "output_text", "text") and "text" in block:
        return isinstance(block["text"], str)
    return True


def _final_status(item: dict) -> bool:
    """No status, or ``completed``; a supplied null is not an omitted status."""
    return "status" not in item or item["status"] == "completed"


def _raise_if_refused(text: str, calls: object, refusal_seen: bool, filtered: bool,
                      model: str | None = None) -> None:
    """Fast-fail a reply that carried only a refusal, or that the content
    filter stopped before any output. Resending the same input only collects
    more refusals, so neither is treated as an empty reply worth retrying.
    Substantive output that did arrive (text beyond whitespace, or a call
    that survives settlement) is returned as before. The request's model is
    stamped by the retry engine."""
    if (text or "").strip() or calls:
        return
    if refusal_seen:
        raise LLMRequestError(
            "Codex returned only a refusal", provider="codex", model=model, code="refusal"
        )
    if filtered:
        raise LLMRequestError(
            "Codex output was stopped by the content filter",
            provider="codex", model=model, code="content_filter",
        )


_CALL_ARGUMENT_EVENTS = frozenset({
    "response.function_call_arguments.delta", "response.function_call_arguments.done",
})
_CALL_ITEM_EVENTS = frozenset({"response.output_item.added", "response.output_item.done"})


def _snapshot_agrees_with_stream(
    output: list, position_kind: dict[int, str], position_item: dict[int, str],
    item_positions: dict[str, int], item_kinds: dict[str, str] | None = None,
) -> bool:
    """The final output list agrees with every position and provider item the stream
    claimed (#829): each provider id names one listed item, at the position it streamed
    at; a position keeps the provider id it streamed with; and a call is listed where a
    call streamed, never where another item did. Positions the stream never named are
    the list's own (snapshot-only items keep their legacy acceptance). A provider id
    keeps the kind it streamed as. The list may leave out items or ids the stream
    already delivered (streamed calls must still be listed, see _streamed_calls_match);
    only a contradiction settles nothing."""
    seen: set[str] = set()
    for index, item in enumerate(output):
        if not isinstance(item, dict):
            continue  # other checks reject a malformed list
        kind = position_kind.get(index)
        if kind is not None and (kind == "call") != (item.get("type") == "function_call"):
            return False
        item_id = item.get("id")
        if item_id is None:
            continue
        if not isinstance(item_id, str) or item_id in seen:
            return False
        seen.add(item_id)
        listed_kind = "call" if item.get("type") == "function_call" else "other"
        if item_kinds and item_kinds.get(item_id, listed_kind) != listed_kind:
            return False
        if item_positions.get(item_id, index) != index:
            return False
        if position_item.get(index, item_id) != item_id:
            return False
    return True


def _completed_payload_allows_empty_final(response_obj: object) -> bool:
    """A ``response.completed`` payload that can carry a deliberately empty reply.

    A response object (status completed when sent, no error, no incomplete
    details) whose output is a list of completed reasoning and message items
    only, every message holding output text parts whose text is a string.
    Anything else, such as a refusal, another item type or a malformed shape,
    is not proof of a deliberate empty reply.
    """
    if not isinstance(response_obj, dict):
        return False
    if not _final_status(response_obj):  # a supplied null is not an omitted status
        return False
    if response_obj.get("error") or response_obj.get("incomplete_details"):
        return False
    output = response_obj.get("output")
    if not isinstance(output, list):
        return False
    for item in output:
        if not isinstance(item, dict) or item.get("status") not in (None, "completed"):
            return False
        if item.get("type") == "reasoning":
            continue
        content = item.get("content")
        if item.get("type") != "message" or not isinstance(content, list):
            return False
        if not all(
            isinstance(block, dict)
            and block.get("type") == "output_text"
            and isinstance(block.get("text"), str)
            for block in content
        ):
            return False
    return True


class CodexChatClient(ClientLifecycle):
    """Chat client using OpenAI Codex backend API (ChatGPT subscription)."""

    def __init__(
        self,
        auth: CodexAuth | CodexAuthPool,
        model: str,
        reasoning_effort: str | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_delay: float = DEFAULT_BASE_DELAY,
        retry_max_delay: float = DEFAULT_MAX_DELAY,
        pool_max_connections: int = 10,
        pool_keepalive_timeout: int = 30,
        request_timeout: int = DEFAULT_REQUEST_TIMEOUT,
        stream_stall_timeout: int = DEFAULT_STREAM_STALL_TIMEOUT,
    ) -> None:
        self.auth = auth
        self.model = model
        self.audio_enabled: Callable[[], bool] = lambda: True
        self.listener_usage = CostTracker()
        # None omits the reasoning field entirely (backend default applies) —
        # the auxiliary client stays None until its model is compatibility-probed.
        self.reasoning_effort = reasoning_effort
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        self.retry_max_delay = retry_max_delay
        self.pool_max_connections = pool_max_connections
        self.pool_keepalive_timeout = pool_keepalive_timeout
        self.request_timeout = request_timeout
        self.stream_stall_timeout = stream_stall_timeout
        self.breaker = CircuitBreaker("codex_api")
        self.recovery_policy: Callable[[], RecoveryPolicy] = RecoveryPolicy
        self._open_requests = 0
        self._session: aiohttp.ClientSession | None = None
        self._total_requests: int = 0
        self._total_reused: int = 0
        # Tool conversion cache — avoids re-converting same tools across tool loop iterations
        self._last_tools_list: list[dict] | None = None
        self._last_tools_converted: list[dict] = []
        # Token estimates from last call (for callers that use chat() which returns str)
        self._last_input_tokens: int = 0
        self._last_output_tokens: int = 0

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                limit=self.pool_max_connections,
                limit_per_host=self.pool_max_connections,
                keepalive_timeout=self.pool_keepalive_timeout,
                enable_cleanup_closed=True,
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                auto_decompress=False,
                headers={"Accept-Encoding": "identity"},
                read_bufsize=_READ_BUFSIZE,
            )
        return self._session

    @property
    def provider_name(self) -> str:
        return "codex"

    @property
    def model_name(self) -> str:
        return self.model

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    def pool_stats(self) -> dict:
        return self.get_pool_metrics()

    def eligible_account_keys_snapshot(self) -> frozenset[str]:
        """Opaque identities for accounts the auth layer may serve now."""
        try:
            from .account_key import opaque_account_key

            if isinstance(self.auth, CodexAuthPool):
                raw_ids = self.auth.eligible_account_ids_snapshot()
            else:
                raw = self.auth.get_account_id()
                raw_ids = frozenset({raw}) if isinstance(raw, str) and raw else frozenset()
            return frozenset(
                key for account_id in raw_ids if (key := opaque_account_key(account_id)) is not None
            )
        except Exception:
            log.exception("Could not resolve eligible Codex account keys")
            return frozenset()

    @asynccontextmanager
    async def _open_request(self):
        self._open_requests += 1
        try:
            yield
        finally:
            self._open_requests -= 1

    def get_pool_metrics(self) -> dict:
        """Return HTTP connection pool metrics for observability."""
        active = 0
        if self._session and not self._session.closed and self._session.connector:
            try:
                active = len(self._session.connector._acquired)
            except (AttributeError, TypeError):
                pass
        return {
            "http_pool_max_connections": self.pool_max_connections,
            "http_pool_keepalive_timeout": self.pool_keepalive_timeout,
            "http_pool_active_connections": active,
            "http_pool_total_requests": self._total_requests,
        }

    # ------------------------------------------------------------------
    # Auth adapters — self.auth may be a CodexAuthPool (multi-account) or a
    # bare CodexAuth (single). The pool variants pin an account index to the
    # request so failure marking hits the account that actually served it.
    # ------------------------------------------------------------------

    def _record_quota_headers(self, headers: object, account_id: str | None) -> None:
        """Total: quota telemetry can never affect the request it rode on."""
        tracker = getattr(self.auth, "quota", None)
        if tracker is None:
            return
        try:
            from .account_key import opaque_account_key

            tracker.record_headers(opaque_account_key(account_id), headers)
        except Exception:
            log.debug("Codex quota header capture failed (non-fatal)", exc_info=True)

    async def _token_for(self, index: int) -> tuple[str, str | None]:
        """Re-fetch the (token, account_id) pair for a pinned account."""
        if isinstance(self.auth, CodexAuthPool):
            return await self.auth.token_for(index)
        return await self.auth.get_access_token(), self.auth.get_account_id()

    async def _mark_limited(self, index: int) -> None:
        if isinstance(self.auth, CodexAuthPool):
            await self.auth.mark_limited(index)
        elif hasattr(self.auth, "mark_rate_limited"):
            self.auth.mark_rate_limited()

    async def _mark_auth_failed(self, index: int) -> bool:
        if isinstance(self.auth, CodexAuthPool):
            return await self.auth.mark_auth_failed(index)
        if hasattr(self.auth, "mark_current_auth_failed"):
            return await self.auth.mark_current_auth_failed()
        return False

    async def _force_refresh(self, index: int, stale_token: str | None) -> bool:
        if isinstance(self.auth, CodexAuthPool):
            return await self.auth.force_refresh(index, stale_token)
        if hasattr(self.auth, "force_refresh"):
            return await self.auth.force_refresh(stale_token)
        return False

    @staticmethod
    def _auth_headers(token: str, account_id: str | None) -> dict:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "originator": ODIN_ORIGINATOR,
            "User-Agent": ODIN_USER_AGENT,
        }
        if account_id:
            headers["ChatGPT-Account-Id"] = account_id
        return headers

    @staticmethod
    def _bind_cache_session(body: dict) -> None:
        """Carry the conversation's own ID so the backend keeps its cache.

        ``_send_with_retries`` sends the same value as the ``session_id``
        header, which is what keeps a conversation on one cache machine.
        Requests outside a conversation are unchanged.
        """
        session_id = current_session_id()
        if session_id:
            body["prompt_cache_key"] = session_id

    @leased_call
    async def chat(
        self,
        messages: list[dict],
        system: str,
        max_tokens: int | None = None,
        *,
        model: str | None = None,
    ) -> str:
        """Send a chat request via the Codex backend API (streaming).

        The optional third argument is accepted for the shared provider
        interface. The Responses request shape is intentionally unchanged.
        """
        resolved_model = model or self.model
        effort = self.reasoning_effort
        _reject_known_bad_pair(resolved_model, effort)
        native = await listener.prepare(self, messages, resolved_model)
        audio = listener.has_audio(messages)
        body = {
            "model": resolved_model,
            "instructions": system + listener.GUIDANCE if audio else system,
            "input": self._convert_audio_messages(messages, native) if audio
            else self._convert_messages(messages),
            "store": False,
            "stream": True,
        }
        if effort:
            body["reasoning"] = {"effort": effort}
        self._bind_cache_session(body)
        # Note: Codex Responses API does not support max_output_tokens.
        # Callers needing short responses should use prompt instructions instead.

        if audio:
            body = listener.AudioRequest(body)
            body.require_route = native is not None
            listener.fit(body)
        input_tokens = self._estimate_body_input_tokens(body)
        started = time.monotonic()

        def accounted(text: str) -> ChatText:
            # Keep historical input/output estimates unchanged, with provider
            # truth carried independently on the accepted result.
            result = text if isinstance(text, ChatText) else ChatText(
                text, model=resolved_model, input_tokens=0, output_tokens=0,
            )
            result.model = resolved_model
            result.input_tokens = input_tokens
            result.output_tokens = estimate_tokens(text) if text else 0
            result.estimated_input_tokens = input_tokens
            result.input_token_provenance = "estimated_legacy_4char"
            result.output_token_provenance = "estimated_text_v1"
            result.provenance_provider = "codex"
            result.provenance_model = resolved_model
            result.provenance_reasoning_effort = effort or None
            result.duration_ms = max(0, int((time.monotonic() - started) * 1000))
            return result

        try:
            text = await self._stream_request(body)
        except LLMIncompleteResponseError as exc:
            exc.partial_text = accounted(exc.partial_text)
            exc.model = resolved_model
            raise
        if audio and text:
            input_tokens = self._estimate_body_input_tokens(body)
            await listener.commit(body)
        text = accounted(text)
        output_tokens = estimate_tokens(text) if text else 0
        self._last_input_tokens = input_tokens
        self._last_output_tokens = output_tokens
        return text

    def _convert_audio_messages(self, messages: list[dict], native: bool | None) -> list[dict]:
        """Keep user parts in order and replay paired calls even in plain chat."""
        result: list[dict] = []
        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list) or msg.get("role", "user") != "user":
                result.extend(self._convert_messages_with_tools([msg]))
                continue
            caption = "\n".join(str(b.get("text", "")) for b in content
                                if isinstance(b, dict) and b.get("type") == "text")
            parts: list[dict] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "audio":
                    parts.extend(listener.project(block, native, caption))
                    continue
                single = {"role": "user", "content": [block]}
                for item in self._convert_messages_with_tools([single]):
                    if item["type"] == "message":
                        parts.extend(item["content"])
                        continue
                    if parts:
                        result.append({"type": "message", "role": "user", "content": parts})
                        parts = []
                    if kind == "tool_result" and "audio_blocks" in block:
                        extra = listener.project(block, native)
                        if any(p["type"] == "input_audio" for p in extra):
                            text = {"type": "input_text", "text": item["output"]}
                            item["output"] = [text, *extra]
                        else:
                            item["output"] += "\n" + "\n".join(p["text"] for p in extra)
                    result.append(item)
            if parts:
                result.append({"type": "message", "role": "user", "content": parts})
        return result

    @staticmethod
    def _convert_image_block(block: dict) -> dict[str, str] | None:
        source = block.get("source")
        if not isinstance(source, dict) or source.get("type") != "base64":
            return None
        media_type = source.get("media_type", "image/png")
        data = source.get("data", "")
        part = {"type": "input_image", "image_url": f"data:{media_type};base64,{data}"}
        if (isinstance(block.get("__computer_frame__"), dict)
                and block.get("__computer_image_detail__") == "high"):
            part["detail"] = "high"
        return part

    def _convert_messages(self, messages: list[dict]) -> list[dict]:
        """Convert internal message format to Codex Responses API format."""
        codex_messages = []
        for msg in messages:
            content = msg.get("content", "")
            # Extract text from list-format content blocks (tool_use, tool_result, etc.)
            if isinstance(content, list):
                text_parts = []
                image_parts = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            text_parts.append(block.get("text", ""))
                        elif block.get("type") == "image":
                            part = self._convert_image_block(block)
                            if part is not None:
                                image_parts.append(part)
                        elif block.get("type") == "tool_use":
                            text_parts.append(f"[Used tool: {block.get('name', 'unknown')}]")
                        elif block.get("type") == "tool_result":
                            result_content = block.get("content", "")
                            if isinstance(result_content, str):
                                summary = result_content[:200]
                            elif isinstance(result_content, list):
                                summary = " ".join(
                                    b.get("text", "")[:200]
                                    for b in result_content
                                    if isinstance(b, dict) and b.get("type") == "text"
                                )
                            else:
                                summary = str(result_content)[:200]
                            text_parts.append(f"[Tool result: {summary}]")
                # If we have images, build multimodal content
                if image_parts:
                    msg_content = []
                    if text_parts:
                        msg_content.append({"type": "input_text", "text": " ".join(text_parts)})
                    msg_content.extend(image_parts)
                    if msg_content:
                        codex_messages.append(
                            {
                                "type": "message",
                                "role": "user",
                                "content": msg_content,
                            }
                        )
                    continue
                content = " ".join(text_parts)
                if not content:
                    continue
            elif not isinstance(content, str):
                continue

            role = msg["role"]
            # Map roles: Responses API supports user, assistant, developer, system
            if role not in ("user", "assistant", "developer", "system"):
                role = "user"

            # User messages use input_text, assistant messages use output_text
            content_type = "output_text" if role == "assistant" else "input_text"

            codex_messages.append(
                {
                    "type": "message",
                    "role": role,
                    "content": [{"type": content_type, "text": content}],
                }
            )
        return codex_messages

    # ------------------------------------------------------------------
    # Tool calling support
    # ------------------------------------------------------------------

    @staticmethod
    def _convert_tools(tools: list[dict]) -> list[dict]:
        """Compile the request-local catalog without mutating canonical tools."""
        from .strict_tool_adapter import compile_catalog

        return compile_catalog(tools).wire_tools

    def _convert_messages_with_tools(self, messages: list[dict]) -> list[dict]:
        """Convert internal message format to Codex Responses API format with tool support.

        Unlike _convert_messages (which flattens tool blocks to text), this method
        preserves tool call / tool result structure for the Responses API:

        - Assistant text → {"type": "message", "role": "assistant", "content": [output_text]}
        - tool_use block →
          {"type": "function_call", "call_id": ..., "name": ..., "arguments": "..."}
        - tool_result block → {"type": "function_call_output", "call_id": ..., "output": "..."}
        - User text → {"type": "message", "role": "user", "content": [input_text]}
        - Image blocks → {"type": "message", "role": "user", "content": [input_image]}
        """
        codex_input: list[dict] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")

            if isinstance(content, str):
                if not content:
                    continue
                ct = "output_text" if role == "assistant" else "input_text"
                codex_input.append(
                    {
                        "type": "message",
                        "role": (
                            role if role in ("user", "assistant", "developer", "system") else "user"
                        ),
                        "content": [{"type": ct, "text": content}],
                    }
                )
                continue

            if not isinstance(content, list):
                continue

            # Process list-format content blocks
            text_parts: list[str] = []
            image_parts: list[dict] = []

            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type", "")

                if btype == "text":
                    text_parts.append(block.get("text", ""))

                elif btype == "tool_use":
                    # Flush any accumulated text first
                    if text_parts:
                        codex_input.append(
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": " ".join(text_parts)}],
                            }
                        )
                        text_parts = []
                    # Convert to OpenAI function_call item
                    tool_input = block.get("input", {})
                    replay_arguments = codex_arguments(block)
                    codex_input.append(
                        {
                            "type": "function_call",
                            "call_id": block.get("id", ""),
                            "name": block.get("name", ""),
                            "arguments": (
                                replay_arguments if replay_arguments is not None else (
                                    json.dumps(tool_input)
                                    if isinstance(tool_input, dict)
                                    else str(tool_input)
                                )
                            ),
                        }
                    )

                elif btype == "tool_result":
                    # Convert to OpenAI function_call_output item
                    result_content = block.get("content", "")
                    if isinstance(result_content, list):
                        output = " ".join(
                            b.get("text", "")
                            for b in result_content
                            if isinstance(b, dict) and b.get("type") == "text"
                        )
                    elif isinstance(result_content, str):
                        output = result_content
                    else:
                        output = str(result_content)
                    codex_input.append(
                        {
                            "type": "function_call_output",
                            "call_id": block.get("tool_use_id", ""),
                            "output": output,
                        }
                    )

                elif btype == "image":
                    part = self._convert_image_block(block)
                    if part is not None:
                        image_parts.append(part)

            # Flush remaining text/image parts
            if text_parts or image_parts:
                msg_content: list[dict] = []
                if text_parts:
                    ct = "output_text" if role == "assistant" else "input_text"
                    msg_content.append({"type": ct, "text": " ".join(text_parts)})
                msg_content.extend(image_parts)
                if msg_content:
                    codex_input.append(
                        {
                            "type": "message",
                            "role": (
                                role
                                if role in ("user", "assistant", "developer", "system")
                                else "user"
                            ),
                            "content": msg_content,
                        }
                    )

        return codex_input

    @staticmethod
    def _estimate_body_input_tokens(body: dict) -> int:
        """Estimate input tokens from a Codex API request body."""
        chars = len(body.get("instructions", ""))
        audio_tokens = 0
        for item in body.get("input", []):
            if isinstance(item, dict):
                chars += len(item.get("arguments", ""))
                for field in ("content", "output"):
                    value = item.get(field, [])
                    if isinstance(value, str):
                        chars += len(value)
                    elif isinstance(value, list):
                        for block in value:
                            if isinstance(block, dict):
                                chars += len(block.get("text", ""))
                            if (isinstance(block, listener.AudioPart)
                                    and block["type"] == "input_audio"):
                                audio_tokens += block.tokens
        return estimate_tokens("x" * chars) + audio_tokens

    def _convert_tools_cached(self, tools: list[dict]) -> list[dict]:
        """Convert tools with identity-based caching.

        Within a tool loop, the same tools list object is passed on every
        iteration. This avoids re-converting 70+ tool definitions each time.
        """
        if tools is not self._last_tools_list:
            from .strict_tool_adapter import compile_catalog

            self._tool_adapter = compile_catalog(tools)
            self._last_tools_converted = self._tool_adapter.wire_tools
            self._last_tools_list = tools
        return self._last_tools_converted

    @leased_call
    async def chat_with_tools(
        self,
        messages: list[dict],
        system: str,
        tools: list[dict],
        *,
        reasoning_effort: str | None = None,
        model: str | None = None,
        progress_observer: GenerationProgressObserver | None = None,
        allow_empty_reply: bool = False,
    ) -> LLMResponse:
        """Send a request with tool definitions, return structured LLMResponse.

        Args:
            messages: Conversation history in internal format.
            system: System prompt text.
            tools: Tool definitions in internal format (converted internally).
            reasoning_effort: Per-request override of the configured effort
                (None = use self.reasoning_effort). Resolved into a LOCAL
                value — never assigned onto self, which concurrent chat and
                agent calls would race.
            model: Per-request override of the configured model (None/empty
                = use self.model). Same locality rule as reasoning_effort.
            allow_empty_reply: The caller asked for silence unless something
                matters (a silent loop): a settled empty final reply is a
                success on its first attempt instead of an empty response to
                retry. Invocation-local; never sent on the wire.

        Returns:
            LLMResponse with text, tool_calls, and stop_reason.
        """
        # Immutable pre-await locals: the body AND the response provenance are
        # built from these, so a live reload during the request cannot make
        # the trajectory stamp diverge from what was actually sent.
        effort = reasoning_effort if reasoning_effort is not None else self.reasoning_effort
        resolved_model = model if model else self.model
        _reject_known_bad_pair(resolved_model, effort)
        from .strict_tool_adapter import compile_catalog

        adapter = compile_catalog(tools)
        native = await listener.prepare(self, messages, resolved_model)
        audio = listener.has_audio(messages)
        body = {
            "model": resolved_model,
            "instructions": system + listener.GUIDANCE if audio else system,
            "input": self._convert_audio_messages(messages, native) if audio
            else self._convert_messages_with_tools(messages),
            "tools": adapter.wire_tools,
            "tool_choice": "auto",
            "store": False,
            "stream": True,
        }
        if effort:
            body["reasoning"] = {"effort": effort}
        self._bind_cache_session(body)

        if audio:
            body = listener.AudioRequest(body)
            body.require_route = native is not None
            listener.fit(body)
        stream_kwargs: dict = {}
        if progress_observer is not None:
            stream_kwargs["progress_observer"] = progress_observer
        if allow_empty_reply:
            stream_kwargs["allow_empty_reply"] = True
        token = _request_tool_adapter.set(adapter)
        try:
            result = await self._stream_tool_request(body, **stream_kwargs)
        finally:
            _request_tool_adapter.reset(token)
        input_tokens = self._estimate_body_input_tokens(body)
        if audio and result.stop_reason != "incomplete" and (
            result.text or result.tool_calls or allow_empty_reply
        ):
            await listener.commit(body)
        output_chars = len(result.text)
        for tc in result.tool_calls:
            output_chars += len(tc.name) + len(json.dumps(tc.input))
        result.input_tokens = input_tokens
        result.output_tokens = estimate_tokens("x" * output_chars) if output_chars else 0
        result.estimated_input_tokens = input_tokens
        result.input_token_provenance = "estimated_legacy_4char"
        result.output_token_provenance = "estimated_text_v1"
        result.provenance_provider = "codex"
        result.provenance_model = resolved_model
        result.provenance_reasoning_effort = effort or None
        return result

    async def _stream_tool_request(
        self,
        body: dict,
        *,
        progress_observer: GenerationProgressObserver | None = None,
        allow_empty_reply: bool = False,
    ) -> LLMResponse:
        """Send a streaming request and parse both text and function_call events.

        With ``allow_empty_reply``, a stream the reader proves to be a settled
        empty final reply is a success (one request, success bookkeeping);
        every other empty result keeps the retry and breaker treatment.
        """
        empty_final = _EmptyFinalEvidence() if allow_empty_reply else None

        def is_empty(r) -> bool:
            return not (r.text or r.tool_calls) and not (
                empty_final is not None and empty_final.settled
            )

        if progress_observer is None:
            if empty_final is None:
                return await self._send_with_retries(body, self._read_tool_stream, is_empty)
            return await self._send_with_retries(
                body, lambda resp: self._read_tool_stream(resp, empty_final=empty_final), is_empty
            )

        async def observed_reader(resp):
            text_chars = argument_chars = 0

            def observe(event):
                nonlocal text_chars, argument_chars
                text_chars += event.text_chars
                argument_chars += event.tool_argument_chars
                emit_progress(progress_observer, event)

            try:
                if empty_final is None:
                    return await self._read_tool_stream(resp, progress_observer=observe)
                return await self._read_tool_stream(
                    resp, progress_observer=observe, empty_final=empty_final
                )
            except (CodexStreamError, TimeoutError, aiohttp.ClientError):
                emit_progress(
                    progress_observer,
                    GenerationProgress(
                        "discarded",
                        "codex",
                        discarded_text_chars=text_chars,
                        discarded_tool_argument_chars=argument_chars,
                    ),
                )
                log.warning(
                    "Codex discarded partial stream: text_chars=%d; tool_argument_chars=%d",
                    text_chars,
                    argument_chars,
                )
                raise

        return await self._send_with_retries(
            body,
            observed_reader,
            lambda r: r.stop_reason != "incomplete" and is_empty(r),
            progress_observer=progress_observer,
        )

    async def _stream_request(self, body: dict) -> str:
        """Send a streaming request and collect the full response text."""
        if isinstance(body, listener.AudioRequest) and body.listening:
            # Listener refusal is a local omission, not evidence about the
            # primary attempt for its outer deadline/recovery layer.
            scope = attempt_refusal_evidence.set(None)
            try:
                return await self._send_with_retries(
                    body, lambda resp: self._read_stream(resp, listening=True), lambda r: not r,
                )
            finally:
                attempt_refusal_evidence.reset(scope)
        return await self._send_with_retries(
            body,
            self._read_stream,
            lambda r: not r,
        )

    @breaker_call
    async def _send_with_retries(
        self,
        body: dict,
        reader,
        result_is_empty,
        *,
        progress_observer: GenerationProgressObserver | None = None,
    ):
        # A size rejection is deterministic. Rebuild the selection once, never
        # rerun the producing tool or truncate an encoded recording in place.
        try:
            return await self._send_attempts(body, reader, result_is_empty, progress_observer)
        except LLMRequestError as exc:
            if (exc.code != "audio_too_large"
                    or any(p.item.in_flight for p in listener.active(body))
                    or not listener.reduce_once(body)):
                raise
            if (isinstance(body, listener.AudioRequest) and body.listening
                    and not listener.active(body)):
                raise
        return await self._send_attempts(body, reader, result_is_empty, progress_observer)

    async def _send_attempts(self, body: dict, reader, result_is_empty, progress_observer):
        """Shared retry/rotation/breaker engine for both streaming paths.

        The text and tool paths previously carried duplicated copies of this
        loop, which is how the 429/5xx breaker double-count crept in (the
        status branch recorded a failure, then the terminal path fell through
        to a second record_failure). Invariant here: each failed attempt
        records exactly ONE breaker failure for infrastructure errors or
        exhausted quota. Temporary throttles do not consume these attempts.

        The account serving the request is pinned by the pool's int-compatible
        ownership lease at acquire time (preserved through retries/reloads), so
        429/401 marking penalizes the account that actually failed — under
        concurrent traffic "whatever account is current when I take the lock"
        is frequently a different, healthy one.
        """
        audio = listener.active(body)
        # Retained clips are ordinary request content. Only an ambiguous
        # *first* delivery must escape without an automatic inner resend.
        first_send = any(not part.item.delivered for part in audio)
        private = bool(audio) or isinstance(body, listener.AudioRequest)
        check_route = bool(audio) or (
            isinstance(body, listener.AudioRequest) and body.require_route
        )
        post_options: dict[str, Any] = {"allow_redirects": False} if private else {}
        session = await self._get_session()
        self._total_requests += 1
        last_error = None
        route = current_route.get() or ThrottleRoute(self.recovery_policy().deadline_seconds)
        route.transport = self.breaker
        token, account_id, acct_idx = await route.after_rotation(
            self.auth, observer=progress_observer,
        )

        # max_retries counts total attempts here (historical semantics: 3 ⇒
        # three tries); clamp so a configured 0 means "one attempt, no
        # retries" — the sibling providers' meaning — instead of "make no
        # request at all", which would silently suppress every Codex call
        # now that the retry config is actually plumbed.
        attempts = max(1, self.max_retries)
        attempt = -1
        while attempt + 1 < attempts:
            attempt += 1
            emit_progress(
                progress_observer,
                GenerationProgress("retry", "codex", attempt=attempt + 1),
            )
            try:
                headers = self._auth_headers(token, account_id)
                if body.get("prompt_cache_key"):
                    headers["session_id"] = body["prompt_cache_key"]
                listener.validate_send(body)
                if audio:
                    await listener.flight(audio, True)
                if check_route and not listener.allowed(self.audio_enabled):
                    await listener.flight(audio, False)
                    raise LLMRequestError("Audio route changed before send", provider="codex")
                if audio:
                    if (isinstance(self.auth, CodexAuthPool)
                            and account_id not in self.auth.eligible_account_ids_snapshot()):
                        await listener.flight(audio, False)
                        raise LLMRateLimitError("No ready Codex audio account", provider="codex")
                    # aiohttp's default JSON serializer uses the same encoding.
                    log.debug("Codex audio request: wire_bytes=%d", len(json.dumps(body)))
                async with self._open_request(), session.post(
                    CODEX_API_URL,
                    headers=headers,
                    json=body,
                    **post_options,
                    timeout=aiohttp.ClientTimeout(
                        total=self.request_timeout,
                        sock_connect=CONNECT_TIMEOUT,
                        sock_read=self.stream_stall_timeout,
                    ),
                ) as resp:
                    # Quota headers ride every reply (200, 401, 429, 5xx alike).
                    # Record them now, keyed to the account pinned for THIS
                    # attempt, before status handling can rotate the pool.
                    self._record_quota_headers(getattr(resp, "headers", None), account_id)
                    if resp.status == 200:
                        try:
                            privacy = _private_audio.set(private)
                            try:
                                result = await reader(resp)
                            finally:
                                _private_audio.reset(privacy)
                        except LLMIncompleteResponseError as e:
                            if isinstance(e.partial_text, ChatText):
                                from .account_key import opaque_account_key

                                e.partial_text.account_key = opaque_account_key(account_id)
                            raise
                        except LLMRequestError as e:
                            # A refusal the reader settled: name the request's
                            # own model (the reader cannot see the body).
                            if e.model is None:
                                e.model = str(body.get("model") or self.model)
                            raise
                        except CodexStreamError as e:
                            # A rejection code alone isn't proof of non-delivery
                            # once the stream has started producing output.
                            release_audio = bool(audio) and e.before_output
                            if e.throttle_delay is not None and not is_refusal_code(e.error_code):
                                if release_audio:
                                    await listener.flight(audio, False)
                                raise _ThrottleRetryError(
                                    e.throttle_delay, self._open_requests,
                                    replay=not first_send or e.before_output,
                                ) from e
                            if audio and e.error_code == "audio_too_large":
                                if release_audio:
                                    await listener.flight(audio, False)
                                raise LLMRequestError(
                                    "Codex rejected audio size", provider="codex",
                                    code=e.error_code, model=body["model"],
                                ) from e
                            # An explicit content refusal takes precedence over a
                            # generic capacity marker in the same event.
                            if (
                                e.is_capacity
                                and not is_refusal_code(e.error_code)
                                and e.error_code != "context_length_exceeded"
                            ):
                                # Model-tier capacity exhaustion (e.g.
                                # server_is_overloaded) inside a 200. Every
                                # account shares it, so: no account rotation,
                                # no client-breaker count, no inner retry
                                # burn. Escape immediately — the deadline-
                                # based recovery layer owns the wait and
                                # counts one model-breaker failure per failed
                                # logical generation.
                                if release_audio:
                                    await listener.flight(audio, False)
                                raise LLMCapacityError(
                                    f"Codex capacity: {e}",
                                    provider="codex",
                                    model=str(body.get("model") or self.model),
                                    retry_after=e.retry_after,
                                ) from e
                            if (
                                e.error_type in _INVALID_REQUEST_TYPES
                                or e.error_code in _INVALID_REQUEST_TYPES
                                or e.error_code == "context_length_exceeded"
                                or is_refusal_code(e.error_code)
                            ):
                                # The request itself is invalid for this model
                                # (context overflow is the dominant case):
                                # deterministic, so retrying the identical
                                # payload burns attempts on a guaranteed
                                # failure. Fast-fail as a REQUEST error — the
                                # agent overflow recovery keys on ``code``.
                                # The client breaker counts infrastructure
                                # health, not payload validity: untouched.
                                # A content-policy refusal arrives inside the
                                # stream as type ``invalid_request`` (not the
                                # REST spelling): resending it only collects
                                # more refusals, so it fast-fails here too.
                                from .account_key import opaque_account_key

                                if release_audio:
                                    await listener.flight(audio, False)
                                raise LLMRequestError(
                                    f"Codex stream failed: {e}",
                                    provider="codex",
                                    model=str(body.get("model") or self.model),
                                    code=e.error_code or e.error_type,
                                    # Provider truth for the observer: the
                                    # failure event's own usage (None unless
                                    # the server sent one) and the opaque key
                                    # of the account that served THIS attempt.
                                    server_input_tokens=e.server_input_tokens,
                                    account_key=opaque_account_key(account_id),
                                ) from e
                            # response.failed / error event: the "200" turned
                            # out to be a failure mid-stream — retryable.
                            self.breaker.record_failure()
                            last_error = str(e)
                            if not first_send and attempt < self.max_retries - 1:
                                wait = compute_backoff(
                                    attempt,
                                    self.retry_base_delay,
                                    self.retry_max_delay,
                                )
                                log.warning(
                                    "Codex stream failed (attempt %d/%d): %s. Retrying in %.1fs...",
                                    attempt + 1,
                                    self.max_retries,
                                    last_error,
                                    wait,
                                )
                                await asyncio.sleep(wait)
                                continue
                            raise LLMTransportError(
                                f"Codex stream failed: {last_error}",
                                provider="codex",
                                model=str(body.get("model") or self.model),
                            ) from e
                        if not result_is_empty(result):
                            self.breaker.record_success()
                            if isinstance(self.auth, CodexAuthPool):
                                self.auth.clear_quota_check_failure_for_account(account_id)
                            if isinstance(result, (LLMResponse, ChatText)):
                                # Per-attempt account provenance: the pool may
                                # rotate between attempts, so the stamp is the
                                # account that served THIS successful attempt.
                                from .account_key import opaque_account_key

                                result.account_key = opaque_account_key(account_id)
                            return result
                        log.warning(
                            "Codex returned 200 with empty response (attempt %d/%d)",
                            attempt + 1,
                            self.max_retries,
                        )
                        if not first_send and attempt < self.max_retries - 1:
                            wait = compute_backoff(
                                attempt,
                                self.retry_base_delay,
                                self.retry_max_delay,
                            )
                            await asyncio.sleep(wait)
                            continue
                        self.breaker.record_failure()
                        return result

                    retryable_server_status = resp.status in (500, 502, 503, 504)
                    if audio and (retryable_server_status or resp.status == 429):
                        # The status alone is enough; reading the error body
                        # can itself time out.
                        await listener.flight(audio, False)
                    try:
                        raw_error, body_overflowed = await _read_error_body_bounded(resp.content)
                    except (TimeoutError, aiohttp.ClientError):
                        if resp.status != 429:
                            raise
                        raw_error, body_overflowed = b"", True
                    error_body = raw_error.decode("utf-8", errors="replace")
                    structured = None if body_overflowed else _parse_structured_error(error_body)
                    descriptor = "audio request failed" if private else _describe_error_body(
                        resp.headers.get("Content-Type"), raw_error, structured
                    )
                    if audio and resp.status != 429 and (resp.status == 401 or (
                        400 <= resp.status < 500 and structured is not None
                    )):
                        await listener.flight(audio, False)

                    if resp.status == 401:
                        body_l = error_body.lower()
                        invalidated = (
                            "token_invalidated" in body_l
                            or "invalidated" in body_l
                            or "sign in again" in body_l
                        )
                        # Likely-stale/revoked bearer (generic 401, first try):
                        # actually exercise the refresh token — merely dropping
                        # the cached token re-serves the same unexpired bearer —
                        # then retry the SAME account once.
                        if (
                            attempt == 0
                            and not invalidated
                            and await self._force_refresh(
                                acct_idx,
                                token,
                            )
                        ):
                            log.warning("Codex auth 401, token refreshed, retrying...")
                            token, account_id = await self._token_for(acct_idx)
                            continue
                        # Invalidated, refresh failed, or a 401 that survived
                        # the refresh: this account can't authenticate. Bench
                        # it (long backoff) and move to the next account.
                        rotated = await self._mark_auth_failed(acct_idx)
                        if rotated and attempt < self.max_retries - 1:
                            log.warning("Codex 401: skipped failed account, retrying on next...")
                            token, account_id, acct_idx = await route.after_rotation(
                                self.auth, observer=progress_observer)
                            continue
                        self.breaker.record_failure()
                        raise LLMAuthError(
                            f"Codex 401 (auth failed, no healthy account): {descriptor}",
                            provider="codex",
                            model=str(body.get("model") or self.model),
                        )

                    if resp.status == 429:
                        delay = classify_refusal(structured, resp.headers, http_429=True)
                        if delay is not None:
                            raise _ThrottleRetryError(delay, self._open_requests)
                        await self._mark_limited(acct_idx)
                        self.breaker.record_failure()
                        last_error = f"HTTP 429: {descriptor}"
                        if attempt < self.max_retries - 1 and (
                            not first_send or isinstance(self.auth, CodexAuthPool)
                        ):
                            wait = compute_backoff(
                                attempt,
                                self.retry_base_delay,
                                self.retry_max_delay,
                            )
                            log.warning(
                                "Codex rate limited (attempt %d/%d): %s. "
                                "Rotating + retry in %.1fs...",
                                attempt + 1,
                                self.max_retries,
                                last_error,
                                wait,
                            )
                            await asyncio.sleep(wait)
                            token, account_id, acct_idx = await route.after_rotation(
                                self.auth, observer=progress_observer)
                            continue
                        # Internal rotation is exhausted at this point (every
                        # attempt marked its account limited and re-acquired).
                        # Typed so the outer recovery FAST-FAILS instead of
                        # spending its budget cycling limited accounts —
                        # quota semantics stay exactly as before.
                        raise LLMRateLimitError(
                            f"Codex API error (429): {descriptor}",
                            provider="codex",
                            model=str(body.get("model") or self.model),
                        )

                    if retryable_server_status or structured is None:
                        # Retryable server errors — and, since the 2026-08-14
                        # edge incident, ANY status whose body is not a JSON
                        # object: an HTML/opaque error page means the front
                        # door failed, not that this request is invalid, so
                        # it gets the same transport treatment (backoff +
                        # retry here, deadline recovery above) instead of
                        # killing the turn on one attempt. 401/429 never
                        # reach here — their branches keep dedicated
                        # refresh/rotation and quota semantics.
                        # An opaque error page is a front-door rejection, but
                        # a non-200 success, redirect or unread body isn't.
                        if (audio and not retryable_server_status
                                and resp.status >= 400 and not body_overflowed):
                            await listener.flight(audio, False)
                        self.breaker.record_failure()
                        last_error = f"HTTP {resp.status}: {descriptor}"
                        if not first_send and attempt < self.max_retries - 1:
                            wait = compute_backoff(
                                attempt,
                                self.retry_base_delay,
                                self.retry_max_delay,
                            )
                            log.warning(
                                "Codex API error (attempt %d/%d): %s. Retrying in %.1fs...",
                                attempt + 1,
                                self.max_retries,
                                last_error,
                                wait,
                            )
                            await asyncio.sleep(wait)
                            continue
                        raise LLMTransportError(
                            f"Codex API error ({resp.status}): {descriptor}",
                            provider="codex",
                            model=str(body.get("model") or self.model),
                        )

                    # Structured (JSON-object) non-2xx outside the dedicated
                    # branches: the API itself rejected the request (bad
                    # model, malformed input) — deterministic, so retrying
                    # the identical payload burns attempts on a guaranteed
                    # failure. Fast-fail, never retried. A content refusal or a
                    # context overflow keeps its code (presentation, and the
                    # overflow rescue ladder, key on it); other codes are left
                    # as they were.
                    from .account_key import opaque_account_key

                    raise LLMRequestError(
                        f"Codex API error ({resp.status}): {descriptor}",
                        provider="codex",
                        model=str(body.get("model") or self.model),
                        code=_structured_error_code(structured),
                        # The rejecting attempt's account, as the stream path
                        # records it: the window observer learns from it.
                        account_key=opaque_account_key(account_id),
                    )

            except _ThrottleRetryError as refusal:
                token, account_id, acct_idx = await route.reroute(
                    self.auth, acct_idx, refusal.delay, refusal.active,
                    observer=progress_observer, replay=refusal.replay,
                )
                attempt -= 1  # Clear refusal, not a transport attempt.
            except (TimeoutError, aiohttp.ClientError) as e:
                # asyncio.TimeoutError: the total/sock_read timeouts can fire
                # mid-stream; TimeoutError is not an aiohttp.ClientError and
                # previously escaped both the retry loop and breaker bookkeeping.
                self.breaker.record_failure()
                last_error = type(e).__name__ if private else str(e) or type(e).__name__
                if not first_send and attempt < self.max_retries - 1:
                    wait = compute_backoff(attempt, self.retry_base_delay, self.retry_max_delay)
                    log.warning(
                        "Codex connection error (attempt %d/%d): %s. Retrying in %.1fs...",
                        attempt + 1,
                        self.max_retries,
                        last_error,
                        wait,
                    )
                    await asyncio.sleep(wait)
                else:
                    raise LLMTransportError(
                        f"Codex API connection failed: {last_error}",
                        provider="codex",
                        model=str(body.get("model") or self.model),
                    ) from e

        raise RuntimeError(f"Codex API failed after {self.max_retries} retries: {last_error}")

    async def _read_tool_stream(
        self,
        resp: aiohttp.ClientResponse,
        *,
        progress_observer: GenerationProgressObserver | None = None,
        empty_final: _EmptyFinalEvidence | None = None,
    ) -> LLMResponse:
        """Read SSE stream and extract text content and function calls.

        Handles these SSE event types:
        - response.output_text.delta: incremental text
        - response.output_item.added: new output item (detect function_call type)
        - response.function_call_arguments.delta: streaming JSON arguments
        - response.function_call_arguments.done: complete arguments
        - response.output_item.done: finalize the output item
        - response.completed: final response object (fallback)

        ``empty_final`` (a caller that allows an empty reply) receives this
        attempt's decision on whether the stream is a settled empty final.
        """
        if empty_final is not None:
            empty_final.settled = False
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        server_input_tokens: int | None = None
        server_output_tokens: int | None = None
        cached_tokens: int | None = None
        cache_write_tokens: int | None = None
        reasoning_tokens: int | None = None
        incomplete = False
        incomplete_reason = None
        terminal_received = False
        # Evidence for a deliberately empty final reply, kept before
        # normalization erases it (see _EmptyFinalEvidence).
        completed_payload_ok = False
        malformed_frames = 0
        # A recognized call frame with an unusable payload: nothing from this
        # attempt is accepted (refusal evidence still decides), so a damaged
        # call can never run.
        damaged = False
        rejected: str | None = None  # why the last completion settled nothing
        raw_arguments: dict[str, str] = {}  # call id -> the argument text it ran with
        positions_used: set[int] = set()
        refusal_seen = False
        refusal_done = False  # a finished refusal part or item, not just a started one

        # Track in-progress function calls by output_index
        pending_calls: dict[int, dict] = {}  # {index: {"call_id": ..., "name": ..., "args": ""}}
        call_indices: dict[str, int] = {}
        # Every frame that names an output position or a provider item claims it (#829):
        # a position holds one kind of item ("call" or "other") and at most one provider
        # id, and a provider id names one position, both ways, for the whole stream.
        position_kind: dict[int, str] = {}
        position_item: dict[int, str] = {}
        item_positions: dict[str, int] = {}
        item_kinds: dict[str, str] = {}  # a provider id names one kind of item, indexed or not
        event_types_seen: list[str] = []
        adapter = _request_tool_adapter.get()
        resolution_seen = False
        output_started = False

        def settle_arguments(call_info: dict, supplied: str | None) -> object:
            """A call's argument text from the evidence that exists: a complete
            copy on this frame, the fragments, a populated opening copy, or the
            text it already finished with. None when they disagree; _NO_COPY
            when there is none yet (a later copy, or the legacy empty default
            at the end, supplies it)."""
            evidence = [
                copy for copy in (
                    supplied,
                    call_info["args"] if call_info["fragments"] else None,
                    call_info["opening"],
                    raw_arguments.get(call_info["call_id"]),
                ) if copy is not None
            ]
            if any(copy != evidence[0] for copy in evidence):
                return None
            return evidence[0] if evidence else _NO_COPY

        def frame_item_id(event: dict, item: object) -> tuple[bool, object]:
            """The provider id a frame names: its item's ``id`` and its top-level
            ``item_id`` must agree when both are given; either one alone counts."""
            nested = item.get("id") if isinstance(item, dict) else None
            top = event.get("item_id")
            if nested is not None and top is not None and nested != top:
                return False, None
            return True, nested if nested is not None else top

        def claim(idx: int | None, kind: str, item_id: object = None,
                  call_info: dict | None = None) -> bool:
            """Whether this frame's position and provider id agree with everything the
            stream named before, recording them. A call that opened without a provider
            id learns it from its first frame that has one."""
            if idx is not None and position_kind.setdefault(idx, kind) != kind:
                return False  # a call where another item is, or the reverse
            if item_id is None:
                return True
            if not _usable_item_id(item_id):
                return False
            assert isinstance(item_id, str)
            if item_kinds.setdefault(item_id, kind) != kind:
                return False  # a call's provider id on another kind of frame, or the reverse
            if idx is None:
                return True
            if item_positions.setdefault(item_id, idx) != idx:
                return False  # one provider item at two positions
            if position_item.setdefault(idx, item_id) != item_id:
                return False  # one position under two provider items
            if call_info is not None:
                if call_info["item_id"] is None:
                    call_info["item_id"] = item_id
                return call_info["item_id"] == item_id
            return True

        def finish_call(call_id: str, name: str, raw_args: str) -> ToolCall:
            if not isinstance(raw_args, str):
                return ToolCall(
                    id=call_id,
                    name=name,
                    input={},
                    parse_error="malformed tool arguments (not a string)",
                )
            try:
                byte_count = len(raw_args.encode("utf-8"))
            except UnicodeEncodeError:
                # JSON can carry lone surrogates, which have no UTF-8 byte
                # representation. Preserve today's canonical acceptance but
                # never retain unbounded or falsely byte-exact evidence.
                replay = None
                log.warning("Codex replay evidence omitted: invalid_utf8=true")
            else:
                replay = CodexReplay(raw_args) if byte_count <= CODEX_ARGUMENT_LIMIT else None
                if replay is None:
                    log.warning(
                        "Codex replay evidence omitted: argument_bytes=%d limit_bytes=%d",
                        byte_count, CODEX_ARGUMENT_LIMIT,
                    )
            try:
                arguments = json.loads(raw_args) if raw_args else {}
            except (ValueError, RecursionError):
                # Invalid JSON, or text the decoder refuses (too many digits,
                # nesting too deep): a call that cannot run, never an escape.
                return ToolCall(
                    id=call_id,
                    name=name,
                    input={},
                    parse_error="malformed tool arguments (invalid JSON)",
                    codex_replay=replay,
                )
            if adapter is not None:
                try:
                    arguments = adapter.accept(name, arguments)
                except ValueError as exc:
                    return ToolCall(
                        id=call_id,
                        name=name,
                        input={},
                        parse_error=f"invalid tool arguments: {exc}",
                        codex_replay=replay,
                    )
                except Exception as exc:
                    log.exception(
                        "Codex tool adapter failure for name=%s type=%s",
                        name, type(exc).__name__,
                        # Traceback source lines and exception messages may
                        # contain argument text. Emit only sanitized exception
                        # metadata, not the original traceback or message.
                        exc_info=(RuntimeError, RuntimeError("redacted adapter failure"), None),
                    )
                    return ToolCall(
                        id=call_id,
                        name=name,
                        input={},
                        parse_error=(
                            "invalid tool arguments: internal adapter error "
                            f"({type(exc).__name__})"
                        ),
                        codex_replay=replay,
                    )
            return ToolCall(id=call_id, name=name, input=arguments, codex_replay=replay)

        sse = _SSEDataDecoder()
        wire = _WireLines(resp.content)
        async for raw_line in wire:
            if not wire.flushing:
                emit_progress(progress_observer, GenerationProgress("wire", "codex"))
            event = sse.feed(raw_line)
            if event is None:
                continue
            if event is _SSE_DONE:
                break

            event_type = event.get("type", "")
            event_types_seen.append(event_type)
            output_started = output_started or _shows_delivery(event_type, event)
            if (
                event_type in _REFUSAL_EVENTS
                or _has_refusal(event.get("item"))
                or _has_refusal(event.get("part"))
                or (event_type in ("response.completed", "response.incomplete")
                    and _response_has_refusal(event))
            ):
                refusal_seen = True
            if _completed_refusal(event_type, event):
                refusal_done = True
                _note_attempt_refusal()
            if event_type == "response.created" and adapter is not None:
                created = event.get("response")
                usable = isinstance(created, dict) and isinstance(created.get("tools", []), list)
                adapter.record_resolution(event if usable else None)  # unusable = unknown
                resolution_seen = True
            if (
                event_type
                in {
                    "response.reasoning_text.delta",
                    "response.reasoning_summary_text.delta",
                }
                and isinstance(event.get("delta"), str)
                and event["delta"]
            ):
                emit_progress(progress_observer, GenerationProgress("substantive", "codex"))

            # Every frame that names a position belongs to that output item: text,
            # content parts, reasoning, refusals and non-call items claim it as
            # "other" (call frames claim theirs in their own branches below).
            frame_index = _call_index(event)
            frame_item = event.get("item")
            frame_id_ok, frame_id = frame_item_id(event, frame_item)
            if not frame_id_ok:
                damaged = True  # one frame naming two provider items
            elif (
                (frame_index is not None or frame_id is not None)
                and event_type not in _CALL_ARGUMENT_EVENTS
                and not (event_type in _CALL_ITEM_EVENTS and isinstance(frame_item, dict)
                         and frame_item.get("type") == "function_call")
                and not claim(frame_index, "other", frame_id)
            ):
                damaged = True

            # A text event must carry its text as a string: a missing or
            # non-string value is malformed, whatever it normalizes to.
            if event_type in ("response.output_text.delta", "response.output_text.done"):
                field = "delta" if event_type.endswith(".delta") else "text"
                if not isinstance(event.get(field), str):
                    malformed_frames += 1

            # Incremental text
            if event_type == "response.output_text.delta":
                delta = event.get("delta", "")
                if isinstance(delta, str) and delta:
                    text_parts.append(delta)
                    emit_progress(
                        progress_observer,
                        GenerationProgress("substantive", "codex", text_chars=len(delta)),
                    )

            # Complete text (sometimes sent instead of deltas)
            elif event_type == "response.output_text.done":
                done_text = event.get("text", "")
                if isinstance(done_text, str) and done_text and not text_parts:
                    text_parts.append(done_text)

            # New output item — detect function_call type
            elif event_type == "response.output_item.added":
                item = event.get("item")
                if not isinstance(item, dict):
                    damaged = True
                    continue
                if item.get("type") != "function_call":
                    if not _item_frame_ok(event, item):
                        malformed_frames += 1  # never proof of silence, never of effects
                    continue
                idx = _call_index(event)
                if (
                    idx is None or not _call_identity_ok(item)
                    or (item.get("id") is not None and not _usable_item_id(item["id"]))
                    or idx in positions_used or item["call_id"] in call_indices
                    or not frame_id_ok or not claim(idx, "call", frame_id)
                ):
                    damaged = True  # an unusable, reused or repeated call identity
                    continue
                emit_progress(progress_observer, GenerationProgress("substantive", "codex"))
                call_indices[item["call_id"]] = idx
                positions_used.add(idx)
                opening = item.get("arguments")
                pending_calls[idx] = {
                    "call_id": item["call_id"],
                    "name": item["name"],
                    "item_id": item.get("id"),
                    "args": "",  # the fragments, joined
                    "fragments": False,  # whether any fragment arrived
                    # A populated opening copy is evidence of its own, never
                    # joined to the fragments; the usual placeholder is empty.
                    "opening": opening if isinstance(opening, str) and opening else None,
                    "closed": False,  # arguments.done or the done item arrived
                    "item_done": False,
                }

            # Streaming function call arguments
            elif event_type == "response.function_call_arguments.delta":
                idx = _call_index(event)
                delta = event.get("delta")
                call_info = pending_calls.get(idx) if idx is not None else None
                if (
                    call_info is None or idx is None or not isinstance(delta, str)
                    or not _same_item(event, call_info)
                    or not frame_id_ok or not claim(idx, "call", frame_id, call_info)
                    or call_info["closed"] or call_info["call_id"] in raw_arguments
                ):
                    # A gap, a stray fragment, or one after the arguments
                    # finished: the arguments cannot be trusted.
                    damaged = True
                    continue
                call_info["args"] += delta
                if delta:
                    call_info["fragments"] = True  # an empty fragment is not evidence
                    emit_progress(
                        progress_observer,
                        GenerationProgress(
                            "substantive", "codex", tool_argument_chars=len(delta),
                        ),
                    )

            # Function call arguments complete
            elif event_type == "response.function_call_arguments.done":
                idx = _call_index(event)
                call_info = pending_calls.get(idx) if idx is not None else None
                if call_info is None or idx is None or (
                    "arguments" in event and not isinstance(event["arguments"], str)
                ) or not _same_item(event, call_info) or any(
                    key in event and event[key] != call_info[field]
                    for key, field in (("call_id", "call_id"), ("name", "name"))
                ) or not frame_id_ok or not claim(idx, "call", frame_id, call_info):
                    damaged = True
                    continue
                if call_info["item_done"]:
                    # The item already closed: a late copy cannot make the call
                    # executable (the final output may still supply its text).
                    damaged = True
                    continue
                arguments = settle_arguments(call_info, event.get("arguments"))
                call_info["closed"] = True
                if arguments is None:
                    damaged = True  # copies of the arguments disagree
                    continue
                if not isinstance(arguments, str) or call_info["call_id"] in raw_arguments:
                    continue  # no copy yet, or the same complete copy again
                raw_arguments[call_info["call_id"]] = arguments
                tool_calls.append(finish_call(call_info["call_id"], call_info["name"], arguments))

            # Output item done — finalize any remaining pending call at this index
            elif event_type == "response.output_item.done":
                item = event.get("item")
                if not isinstance(item, dict):
                    damaged = True
                    continue
                if item.get("type") != "function_call":
                    if not _item_frame_ok(event, item):
                        malformed_frames += 1  # never proof of silence, never of effects
                    continue
                idx = _call_index(event)
                pending = pending_calls.get(idx) if idx is not None else None
                if idx is None or pending is None or pending["item_done"] or not _call_done_ok(
                    item, pending
                ) or (
                    item.get("id") is not None and (
                        not _usable_item_id(item["id"])
                        or (pending["item_id"] is not None and item["id"] != pending["item_id"])
                    )
                ) or not frame_id_ok or not claim(idx, "call", frame_id, pending):
                    damaged = True  # an orphan, repeated or mismatched done item
                    continue
                call_info = pending
                call_info["item_done"] = call_info["closed"] = True
                # Without its own copy, the done item only confirms the call.
                arguments = settle_arguments(call_info, item.get("arguments"))
                if arguments is None:
                    damaged = True  # copies of the arguments disagree
                    continue
                if not isinstance(arguments, str) or call_info["call_id"] in raw_arguments:
                    continue  # no copy yet (the final output may supply it), or confirmed
                raw_arguments[call_info["call_id"]] = arguments
                tool_calls.append(finish_call(call_info["call_id"], call_info["name"], arguments))

            # Terminal failure events: the HTTP 200 turned out to be a failed
            # generation — surface it so the retry engine treats it as an
            # error instead of returning partial output as a completed turn.
            elif event_type in ("response.failed", "error"):
                exc = _stream_error_from_event(
                    event_type, event, before_output=not (output_started or sse.malformed),
                    headers=getattr(resp, "headers", None),
                )
                refused = refusal_done or _response_has_refusal_text(event)
                if refused and exc.error_code != "context_length_exceeded":
                    # Definitive refusal evidence wins: this attempt's text is
                    # thrown away, so it cannot be the answer.
                    exc.error_code = "refusal"
                if exc.throttle_delay is None:
                    log.warning("Codex stream terminal failure %s", exc)
                raise exc

            # Incomplete (length-capped / filtered): keep the partial output
            # but mark it so callers can tell it isn't a normal completion.
            elif event_type == "response.incomplete":
                if _response_has_refusal_text(event):
                    refusal_done = True
                    _note_attempt_refusal()
                if damaged:
                    cut_obj = event.get("response")
                    cut_details = cut_obj.get("incomplete_details") if isinstance(
                        cut_obj, dict) else None
                    filtered = isinstance(cut_details, dict) and cut_details.get(
                        "reason") == "content_filter"
                    said = "".join(text_parts) + _terminal_output_text(cut_obj)
                    if filtered and not said.strip() and not refusal_done:
                        # An empty filter stop is final whatever else broke.
                        _raise_if_refused("", (), False, True)
                    malformed_frames += 1
                    rejected = "a damaged call frame"
                    continue  # a damaged attempt settles nothing, partial or not
                terminal_received = True
                incomplete = True
                response_obj = event.get("response")
                reasoning_tokens = _reasoning_tokens_from_usage(
                    response_obj.get("usage") if isinstance(response_obj, dict) else None
                )
                details = (response_obj if isinstance(response_obj, dict) else {}).get(
                    "incomplete_details"
                )
                reason = (details.get("reason") if isinstance(details, dict) else None) or "unknown"
                incomplete_reason = reason
                _reconcile_terminal_text(text_parts, response_obj)
                log.warning(
                    "Codex stream incomplete (reason: %s) — returning partial output",
                    "redacted" if _private_audio.get() else reason,
                )
                # Settled at the terminal, so a later read error cannot turn a
                # refusal into a retryable transport failure. An incomplete
                # response's calls are discarded, so only text counts here.
                _raise_if_refused("".join(text_parts), (), refusal_seen,
                                  reason == "content_filter")
                break  # the response is settled; a later read error cannot overturn it

            # Final response object — fallback
            elif event_type == "response.completed":
                response_obj = event.get("response", {})
                if _response_has_refusal_text(event):
                    refusal_done = True
                    _note_attempt_refusal()
                if not isinstance(response_obj, dict) or not isinstance(
                    response_obj.get("output", []), list
                ):
                    # Not proof of completion: never settle on it, and never
                    # release the calls collected so far for execution.
                    malformed_frames += 1
                    rejected = "an unsettled output shape"
                    continue
                calls_at_stake = bool(tool_calls or pending_calls) or any(
                    isinstance(item, dict) and item.get("type") == "function_call"
                    for item in response_obj.get("output", [])
                )
                streamed = {
                    call.id: (call_indices.get(call.id), call.name, raw_arguments.get(call.id))
                    for call in tool_calls
                }
                open_copies = {
                    rec["call_id"]: settle_arguments(rec, None)
                    for rec in pending_calls.values()
                    if rec["call_id"] not in raw_arguments  # not yet finished
                }
                streamed.update({
                    # An unfinished call contributes the argument text it has;
                    # with none yet (None), the final copy supplies it.
                    rec["call_id"]: (
                        index, rec["name"],
                        open_copies[rec["call_id"]]
                        if isinstance(open_copies[rec["call_id"]], str) else None,
                    )
                    for index, rec in pending_calls.items()
                    if rec["call_id"] in open_copies
                })
                rejected = (
                    "a damaged call frame" if damaged
                    else None if not calls_at_stake
                    else "no response object" if "response" not in event
                    else "a malformed frame" if malformed_frames or sse.malformed
                    else "argument copies that disagree"
                    if any(copy is None for copy in open_copies.values())
                    else "an unfinished call and no final output list"
                    if not response_obj.get("output")
                    and any(not rec["closed"] for rec in pending_calls.values())
                    else "an unsettled output shape"
                    if not _completion_settles_calls(response_obj)
                    else "a final output list that disagrees with the streamed items"
                    if not _snapshot_agrees_with_stream(
                        response_obj.get("output", []), position_kind, position_item,
                        item_positions, item_kinds,
                    )
                    else "calls that disagree with the final output"
                    if not _streamed_calls_match(response_obj, streamed)
                    else None
                )
                if rejected is not None:
                    # Calls are released only by a well-formed completion of an
                    # undamaged stream with nothing malformed in it, whose final
                    # output accounts for every streamed call; this one settles
                    # nothing.
                    malformed_frames += 1
                    continue
                terminal_received = True
                completed_payload_ok = _completed_payload_allows_empty_final(response_obj)
                # Server-authoritative accepted input from the usage echo —
                # strictly parsed; the client estimate is a separate field
                # and is never substituted for this one.
                usage = response_obj.get("usage")
                server_input_tokens = _server_input_tokens_from_usage(usage)
                server_output_tokens = _usage_token_from_field(usage, "output_tokens")
                cached_tokens, cache_write_tokens = _cache_tokens_from_usage(usage)
                reasoning_tokens = _reasoning_tokens_from_usage(usage)
                output = response_obj.get("output", [])
                _reconcile_terminal_text(text_parts, response_obj)
                for output_index, item in enumerate(output):
                    item_type = item.get("type", "") if isinstance(item, dict) else ""
                    if item_type == "function_call":
                        # Fallback: pick up function calls from completed event
                        call_id = item.get("call_id", "")
                        call_indices[call_id] = output_index
                        if not any(tc.id == call_id for tc in tool_calls):
                            args_str = item.get("arguments", "")
                            tool_calls.append(finish_call(call_id, item.get("name", ""), args_str))
                for rec in pending_calls.values():
                    # A closed call no copy ever described: the legacy empty
                    # default, applied only now that nothing else can supply it.
                    if rec["closed"] and not any(tc.id == rec["call_id"] for tc in tool_calls):
                        raw_arguments[rec["call_id"]] = ""
                        tool_calls.append(finish_call(rec["call_id"], rec["name"], ""))
                _raise_if_refused("".join(text_parts), _usable_calls(tool_calls), refusal_seen,
                                  False)
                break  # the response is settled; a later read error cannot overturn it

        if wire.lost is not None and not terminal_received:
            if refusal_done:
                raise _refused_attempt(wire.lost)
            raise wire.lost
        malformed_frames += sse.finish()

        # Argument completion may arrive interleaved. Replay the provider's
        # output order, not the order in which parallel calls happened to finish.
        if call_indices:
            tool_calls.sort(key=lambda call: call_indices.get(call.id, len(call_indices)))

        if adapter is not None and not resolution_seen:
            adapter.record_resolution(None)
        if not terminal_received and refusal_done:
            # Definitive refusal evidence before the stream ended: a refusal,
            # never a retryable outage (unaccepted text and calls do not count).
            raise _refused_attempt()
        if not terminal_received and damaged:
            raise CodexStreamError(
                "Codex stream carried malformed call frames; nothing was accepted",
                error_code="malformed_stream",
            )
        if not terminal_received and rejected is not None:
            raise CodexStreamError(
                f"Codex completion settled nothing ({rejected}; calls={len(tool_calls)})",
                error_code="rejected_completion",
            )
        if not terminal_received:
            # Argument/item completion and [DONE] are not response acceptance.
            # Nothing has escaped this reader or executed; the existing transport
            # recovery can retry this generation without replaying prior tools.
            raise CodexStreamError(
                "Unexpected stream EOF without response terminal "
                f"(partial_chars={sum(map(len, text_parts))}, calls={len(tool_calls)})",
                error_code="unexpected_eof",
            )
        text = "".join(text_parts)
        _raise_if_refused(
            text, [] if incomplete else _usable_calls(tool_calls), refusal_seen,
            incomplete and incomplete_reason == "content_filter",
        )
        settled_empty_final = (
            not text
            and not tool_calls
            and completed_payload_ok
            and not incomplete
            and not malformed_frames
            and not refusal_seen
            and not pending_calls
        )
        if empty_final is not None:
            empty_final.settled = settled_empty_final
        if not text and not tool_calls:
            if empty_final is not None and settled_empty_final:
                log.debug("Codex tool stream ended in an empty final reply the caller allows")
            else:
                log.warning(
                    "Codex tool stream empty (events: %s, pending: %s)",
                    event_types_seen,
                    list(pending_calls.keys()),
                )

        if incomplete:
            stop_reason = "incomplete"
            # Completed arguments do not override response-level settlement.
            tool_calls = []
        elif tool_calls:
            stop_reason = "tool_use"
        else:
            stop_reason = "end_turn"
        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            server_input_tokens=server_input_tokens,
            server_output_tokens=server_output_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_tokens=reasoning_tokens,
        )

    async def _read_stream(self, resp: aiohttp.ClientResponse, *, listening: bool = False) -> str:
        """Read SSE stream and extract text content."""
        text_parts = []
        listener_chars = 0
        output_started = False
        terminal_received = False
        incomplete = False
        incomplete_reason = None
        refusal_seen = False
        server_input_tokens = server_output_tokens = None
        cached_tokens = cache_write_tokens = reasoning_tokens = None
        refusal_done = False  # a finished refusal part or item, not just a started one

        sse = _SSEDataDecoder()
        wire = _WireLines(resp.content)
        async for raw_line in wire:
            event = sse.feed(raw_line)
            if event is None:
                continue
            if event is _SSE_DONE:
                break

            # Handle different SSE event types
            event_type = event.get("type", "")
            output_started = output_started or _shows_delivery(event_type, event)
            if (
                event_type in _REFUSAL_EVENTS
                or _has_refusal(event.get("item"))
                or _has_refusal(event.get("part"))
                or (event_type in ("response.completed", "response.incomplete")
                    and _response_has_refusal(event))
            ):
                refusal_seen = True
            if _completed_refusal(event_type, event):
                refusal_done = True
                _note_attempt_refusal()

            # response.output_text.delta — incremental text
            if event_type == "response.output_text.delta":
                delta = event.get("delta", "")
                if isinstance(delta, str) and delta:
                    if listening:
                        listener_chars += len(delta)
                        if listener_chars > listener.MAX_ANSWER:
                            raise LLMRequestError(
                                "Listener output exceeded bound", provider="codex"
                            )
                    text_parts.append(delta)

            # response.output_text.done — complete text (sometimes sent instead of deltas)
            elif event_type == "response.output_text.done":
                done_text = event.get("text", "")
                if isinstance(done_text, str) and done_text and not text_parts:
                    if listening and len(done_text) > listener.MAX_ANSWER:
                        raise LLMRequestError("Listener output exceeded bound", provider="codex")
                    text_parts.append(done_text)

            # Terminal failure events — surface to the retry engine instead of
            # returning partial output as a normal completion.
            elif event_type in ("response.failed", "error"):
                exc = _stream_error_from_event(
                    event_type, event, before_output=not (output_started or sse.malformed),
                    headers=getattr(resp, "headers", None),
                )
                refused = refusal_done or _response_has_refusal_text(event)
                if refused and exc.error_code != "context_length_exceeded":
                    # Definitive refusal evidence wins: this attempt's text is
                    # thrown away, so it cannot be the answer.
                    exc.error_code = "refusal"
                if exc.throttle_delay is None:
                    log.warning("Codex stream terminal failure %s", exc)
                raise exc

            elif event_type == "response.incomplete":
                terminal_received = True
                incomplete = True
                response = event.get("response")
                response = response if isinstance(response, dict) else {}
                reasoning_tokens = _reasoning_tokens_from_usage(response.get("usage"))
                if listening:
                    usage = response.get("usage")
                    server_input_tokens = _usage_token_from_field(usage, "input_tokens")
                    server_output_tokens = _usage_token_from_field(usage, "output_tokens")
                details = response.get("incomplete_details")
                reason = (details.get("reason") if isinstance(details, dict) else None) or "unknown"
                incomplete_reason = reason
                _reconcile_terminal_text(text_parts, response)
                log.warning(
                    "Codex stream incomplete (reason: %s) — returning partial output",
                    "redacted" if _private_audio.get() else reason,
                )
                _raise_if_refused("".join(text_parts), (), refusal_seen,
                                  reason == "content_filter")
                break  # the response is settled; a later read error cannot overturn it

            # response.completed — final response object
            elif event_type == "response.completed":
                response = event.get("response", {})
                if _response_has_refusal_text(event):
                    refusal_done = True
                    _note_attempt_refusal()
                if not isinstance(response, dict) or not isinstance(
                    response.get("output", []), list
                ):
                    continue  # not proof of completion (as in the tool reader)
                if listening and (refusal_seen or not _completed_payload_allows_empty_final(
                    {"output": [], **response}
                )):
                    raise LLMRequestError("Listener answer did not settle", provider="codex")
                terminal_received = True
                usage = response.get("usage")
                server_input_tokens = _usage_token_from_field(usage, "input_tokens")
                server_output_tokens = _usage_token_from_field(usage, "output_tokens")
                details = usage.get("input_tokens_details") if isinstance(usage, dict) else None
                cached_tokens = _usage_token_from_field(details, "cached_tokens")
                cache_write_tokens = _usage_token_from_field(details, "cache_write_tokens")
                reasoning_tokens = _reasoning_tokens_from_usage(usage)
                _reconcile_terminal_text(text_parts, response)
                _raise_if_refused("".join(text_parts), (), refusal_seen, False)
                break  # the response is settled; a later read error cannot overturn it

        if wire.lost is not None and not terminal_received:
            if refusal_done:
                raise _refused_attempt(wire.lost)
            raise wire.lost
        if not terminal_received:
            if refusal_done:
                # Definitive refusal evidence before the stream ended: a
                # refusal, never a retryable outage.
                raise _refused_attempt()
            raise CodexStreamError(
                "Unexpected stream EOF without response terminal "
                f"(partial_chars={sum(map(len, text_parts))})",
                error_code="unexpected_eof",
            )
        _raise_if_refused(
            "".join(text_parts), (), refusal_seen,
            incomplete and incomplete_reason == "content_filter",
        )
        result = ChatText(
            "".join(text_parts), model="", input_tokens=0, output_tokens=0,
            server_input_tokens=server_input_tokens,
            server_output_tokens=server_output_tokens,
            cached_tokens=cached_tokens, cache_write_tokens=cache_write_tokens,
            reasoning_tokens=reasoning_tokens,
        )
        if incomplete:
            raise LLMIncompleteResponseError(
                "Codex returned an incomplete response", partial_text=result,
                provider="codex", model=self.model, code="output_truncated",
            )
        if not text_parts:
            log.warning("Codex stream returned 200 but produced no text content")
        return result
