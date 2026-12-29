"""Provider refusals fast-fail (#800), and every model failure reaches a user
as a neutral, model-agnostic sentence.

The refusal fixture is the event the Codex backend sends inside an HTTP 200
stream: event ``error`` with ``error.type == "invalid_request"`` and
``error.code == "cyber_policy"``. Only the transport (the client's session) is
replaced; parsing, classification, the retry loop and the breaker are real.
"""

from __future__ import annotations

import json
import time

import pytest

from src.error_presentation import (
    INTERNAL_ERROR_TEXT,
    LLM_CONFIG_TEXT,
    LLM_REFUSED_TEXT,
    LLM_SETUP_TEXT,
    LLM_TOO_LARGE_TEXT,
    LLM_UNAVAILABLE_LATER_TEXT,
    LLM_UNAVAILABLE_TEXT,
    agent_llm_failure_label,
    user_facing_llm_failure,
)
from src.llm.circuit_breaker import CircuitOpenError
from src.llm.errors import (
    LLMAuthError,
    LLMCapacityError,
    LLMClientRetiredError,
    LLMContextLengthError,
    LLMIncompleteResponseError,
    LLMRateLimitError,
    LLMRequestError,
    LLMTransportError,
    is_content_refusal,
)
from src.llm.openai_codex import CodexChatClient
from src.llm.recovery import RecoveryPolicy, generate_with_recovery

REFUSAL_EVENT = {
    "type": "error",
    "error": {
        "type": "invalid_request",
        "code": "cyber_policy",
        "message": "This content was flagged.",
    },
}

# Words that would expose the provider, the model or the plumbing to a user.
EXPOSING = ("openai", "codex", "gpt", "flagged", "cyber", "llm", "invalid_request",
            "provider", "capacity", "quota", "usage limit", "api")


class _Auth:
    async def get_access_token(self):
        return "tok"

    def get_account_id(self):
        return "acct"

    def mark_rate_limited(self):
        pass

    async def mark_current_auth_failed(self):
        return False

    async def force_refresh(self, stale):
        return True


class _Lines:
    def __init__(self, lines):
        self._lines = [ln.encode() for ln in lines]

    def __aiter__(self):
        async def gen():
            for ln in self._lines:
                yield ln
        return gen()


class _Body:
    """Error body reader: ``read(n)`` hands the bytes out once."""

    def __init__(self, data: bytes):
        self._data = data

    async def read(self, n=-1):
        data, self._data = self._data, b""
        return data


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}"


def _stream(*events) -> object:
    lines = _Lines([_sse(e) for e in events])
    return type("R", (), {"status": 200, "headers": {}, "content": lines})()


def _http_error(status: int, body: dict) -> object:
    return type("R", (), {
        "status": status,
        "headers": {"Content-Type": "application/json"},
        "content": _Body(json.dumps(body).encode()),
    })()


def _client_with(monkeypatch, responses):
    """A real client whose session hands out *responses* in order."""
    client = CodexChatClient(auth=_Auth(), model="gpt-5.6-terra",
                             retry_base_delay=0.0, retry_max_delay=0.0)
    counts = {"posts": 0, "breaker_failures": 0}
    original = client.breaker.record_failure

    def record_failure():
        counts["breaker_failures"] += 1
        original()

    monkeypatch.setattr(client.breaker, "record_failure", record_failure)
    queue = list(responses)

    class _CM:
        async def __aenter__(self):
            counts["posts"] += 1
            return queue.pop(0) if len(queue) > 1 else queue[0]

        async def __aexit__(self, *exc):
            return False

    class _Session:
        closed = False

        def post(self, url, **kwargs):
            return _CM()

    async def _session():
        return _Session()

    monkeypatch.setattr(client, "_get_session", _session)
    return client, counts


async def _send(client):
    return await client._send_with_retries(
        {"model": "gpt-5.6-terra"}, client._read_stream, lambda r: not r
    )


# ---------------------------------------------------------------------------
# #800: a refusal is sent once, fast-fails, and never counts as an outage
# ---------------------------------------------------------------------------
class TestRefusalFastFails:
    @pytest.mark.asyncio
    async def test_stream_refusal_is_sent_once_and_not_counted_by_the_breaker(self, monkeypatch):
        client, counts = _client_with(monkeypatch, [_stream(REFUSAL_EVENT)])
        with pytest.raises(LLMRequestError) as ei:
            await _send(client)
        assert ei.value.code == "cyber_policy"
        assert is_content_refusal(ei.value)
        assert counts["posts"] == 1
        assert counts["breaker_failures"] == 0

    @pytest.mark.asyncio
    async def test_response_failed_refusal_is_sent_once(self, monkeypatch):
        failed = {"type": "response.failed",
                  "response": {"error": dict(REFUSAL_EVENT["error"])}}
        client, counts = _client_with(monkeypatch, [_stream(failed)])
        with pytest.raises(LLMRequestError) as ei:
            await _send(client)
        assert ei.value.code == "cyber_policy"
        assert counts["posts"] == 1
        assert counts["breaker_failures"] == 0

    @pytest.mark.asyncio
    async def test_http_400_refusal_keeps_its_policy_code(self, monkeypatch):
        body = {"error": {"type": "invalid_request", "code": "cyber_policy", "message": "no"}}
        client, counts = _client_with(monkeypatch, [_http_error(400, body)])
        with pytest.raises(LLMRequestError) as ei:
            await _send(client)
        assert ei.value.code == "cyber_policy"
        assert counts["posts"] == 1

    @pytest.mark.asyncio
    async def test_http_400_other_codes_are_left_as_they_were(self, monkeypatch):
        body = {"error": {"type": "invalid_request_error", "code": "model_not_found"}}
        client, _ = _client_with(monkeypatch, [_http_error(400, body)])
        with pytest.raises(LLMRequestError) as ei:
            await _send(client)
        assert ei.value.code is None
        assert not is_content_refusal(ei.value)

    @pytest.mark.asyncio
    async def test_a_real_stream_failure_still_retries(self, monkeypatch):
        broken = {"type": "error", "error": {"type": "internal_error", "code": "stream_reset"}}
        client, counts = _client_with(monkeypatch, [_stream(broken)])
        with pytest.raises(LLMTransportError):
            await _send(client)
        assert counts["posts"] == client.max_retries > 1
        assert counts["breaker_failures"] == client.max_retries

    @pytest.mark.asyncio
    async def test_the_next_request_goes_through_after_a_refusal(self, monkeypatch):
        ok = [{"type": "response.output_text.delta", "delta": "fine"},
              {"type": "response.completed", "response": {}}]
        refusals = [_stream(REFUSAL_EVENT) for _ in range(5)]
        client, counts = _client_with(monkeypatch, [*refusals, _stream(*ok)])
        for _ in refusals:  # more refusals in a row than any breaker threshold
            with pytest.raises(LLMRequestError):
                await _send(client)
        assert await _send(client) == "fine"
        assert counts["posts"] == len(refusals) + 1
        assert counts["breaker_failures"] == 0

    @pytest.mark.asyncio
    async def test_recovery_makes_one_attempt_and_returns_at_once(self):
        calls = {"n": 0}

        async def attempt():
            calls["n"] += 1
            raise LLMRequestError("refused", code="cyber_policy")

        started = time.monotonic()
        with pytest.raises(LLMRequestError):
            await generate_with_recovery(attempt, policy=RecoveryPolicy(deadline_seconds=300.0))
        assert calls["n"] == 1
        assert time.monotonic() - started < 1.0


# ---------------------------------------------------------------------------
# Neutral, model-agnostic user text
# ---------------------------------------------------------------------------
CASES = [
    (LLMRequestError("refused", code="cyber_policy"), LLM_REFUSED_TEXT, "refused by the model"),
    (LLMRequestError("refused", code="content_policy_violation"), LLM_REFUSED_TEXT,
     "refused by the model"),
    (LLMContextLengthError("too long"), LLM_TOO_LARGE_TEXT, "request too large for the model"),
    (LLMRequestError("overflow", code="context_length_exceeded"), LLM_TOO_LARGE_TEXT,
     "request too large for the model"),
    (LLMAuthError("no account"), LLM_SETUP_TEXT, "model setup needs attention from the operator"),
    (LLMRateLimitError("429"), LLM_UNAVAILABLE_LATER_TEXT, "model temporarily unavailable"),
    (LLMRequestError("bad model"), LLM_CONFIG_TEXT, "model rejected the request (configuration)"),
    (LLMIncompleteResponseError("cut", code="output_truncated"), LLM_UNAVAILABLE_TEXT,
     "model temporarily unavailable"),
    (LLMClientRetiredError("reloaded"), LLM_UNAVAILABLE_TEXT, "model temporarily unavailable"),
    (ConnectionError(), LLM_UNAVAILABLE_TEXT, "model temporarily unavailable"),
    (LLMCapacityError("busy"), LLM_UNAVAILABLE_TEXT, "model temporarily unavailable"),
    (LLMTransportError("reset"), LLM_UNAVAILABLE_TEXT, "model temporarily unavailable"),
    (CircuitOpenError("codex_api", 30.0), LLM_UNAVAILABLE_TEXT, "model temporarily unavailable"),
    (TimeoutError(), LLM_UNAVAILABLE_TEXT, "model temporarily unavailable"),
    (KeyError("x"), INTERNAL_ERROR_TEXT, "model call failed"),
    # Adapter-produced request-error codes that are not operator settings.
    (LLMRequestError("key", code="invalid_api_key"), LLM_SETUP_TEXT,
     "model setup needs attention from the operator"),
    (LLMRequestError("quota", code="insufficient_quota"), LLM_UNAVAILABLE_LATER_TEXT,
     "model temporarily unavailable"),
    (LLMRequestError("cut", code="output_truncated"), LLM_UNAVAILABLE_TEXT,
     "model temporarily unavailable"),
    (LLMRequestError("blank", code="empty_response"), LLM_UNAVAILABLE_TEXT,
     "model temporarily unavailable"),
    # An infrastructure code that merely mentions a policy is not a refusal.
    (LLMRequestError("x", code="policy_service_unavailable"), LLM_CONFIG_TEXT,
     "model rejected the request (configuration)"),
]


@pytest.mark.parametrize(("exc", "text", "label"), CASES)
def test_each_failure_kind_maps_to_its_agreed_sentence_and_label(exc, text, label):
    assert user_facing_llm_failure(exc) == text
    assert agent_llm_failure_label(exc) == label


@pytest.mark.parametrize(("exc", "text", "label"), CASES)
def test_no_user_text_or_agent_label_exposes_the_provider_or_model(exc, text, label):
    for shown in (user_facing_llm_failure(exc), agent_llm_failure_label(exc)):
        lowered = shown.lower()
        assert not [w for w in EXPOSING if w in lowered], shown


def test_the_users_sentence_never_carries_the_exception_text():
    exc = LLMTransportError("Codex stream failed: error: This content was flagged; "
                            "invalid_request; cyber_policy")
    assert user_facing_llm_failure(exc) == LLM_UNAVAILABLE_TEXT


def test_a_classifier_failure_still_yields_neutral_text(monkeypatch):
    import src.error_presentation as presentation

    def broken(_exc):
        raise RuntimeError("classifier bug")

    monkeypatch.setattr(presentation, "_llm_failure_kind", broken)
    exc = LLMTransportError("Codex stream failed")
    assert user_facing_llm_failure(exc) == INTERNAL_ERROR_TEXT
    assert agent_llm_failure_label(exc) == "model call failed"



# ---------------------------------------------------------------------------
# Round 2: each fast-fail signal on its own, negative controls, other shapes
# ---------------------------------------------------------------------------
def _ev(error: dict) -> dict:
    return {"type": "error", "error": error}


@pytest.mark.asyncio
async def test_invalid_request_type_alone_fast_fails_without_a_refusal_label(monkeypatch):
    client, counts = _client_with(monkeypatch, [_stream(_ev({"type": "invalid_request"}))])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert counts == {"posts": 1, "breaker_failures": 0}
    assert not is_content_refusal(ei.value)


@pytest.mark.asyncio
async def test_refusal_code_alone_fast_fails_as_a_refusal(monkeypatch):
    client, counts = _client_with(monkeypatch, [_stream(_ev({"code": "cyber_policy"}))])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert counts == {"posts": 1, "breaker_failures": 0}
    assert is_content_refusal(ei.value)


@pytest.mark.asyncio
async def test_a_policy_named_infrastructure_fault_is_retried_not_refused(monkeypatch):
    fault = _ev({"type": "internal_error", "code": "policy_service_unavailable"})
    client, counts = _client_with(monkeypatch, [_stream(fault)])
    with pytest.raises(LLMTransportError):
        await _send(client)
    assert counts["posts"] == client.max_retries
    assert counts["breaker_failures"] == client.max_retries


@pytest.mark.asyncio
async def test_capacity_stays_its_own_path(monkeypatch):
    busy = _ev({"type": "service_unavailable_error", "code": "server_is_overloaded"})
    client, counts = _client_with(monkeypatch, [_stream(busy)])
    with pytest.raises(LLMCapacityError):
        await _send(client)
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_a_flat_error_event_keeps_its_refusal_code(monkeypatch):
    flat = {"type": "error", "code": "content_policy_violation", "message": "no"}
    client, counts = _client_with(monkeypatch, [_stream(flat)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert ei.value.code == "content_policy_violation"
    assert counts == {"posts": 1, "breaker_failures": 0}


REFUSAL_ITEM = {"type": "message", "status": "completed",
                "content": [{"type": "refusal", "refusal": "No."}]}


@pytest.mark.asyncio
async def test_plain_reader_refusal_only_reply_is_sent_once(monkeypatch):
    done = {"type": "response.completed", "response": {"output": [REFUSAL_ITEM]}}
    client, counts = _client_with(monkeypatch, [_stream(done)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert ei.value.code == "refusal"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_plain_reader_filtered_empty_reply_is_sent_once(monkeypatch):
    stopped = {"type": "response.incomplete",
               "response": {"incomplete_details": {"reason": "content_filter"}}}
    client, counts = _client_with(monkeypatch, [_stream(stopped)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert ei.value.code == "content_filter"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_partial_output_before_a_filter_stop_is_kept(monkeypatch):
    from src.llm.errors import LLMIncompleteResponseError

    events = [{"type": "response.output_text.delta", "delta": "partial"},
              {"type": "response.incomplete",
               "response": {"incomplete_details": {"reason": "content_filter"}}}]
    client, counts = _client_with(monkeypatch, [_stream(*events)])
    with pytest.raises(LLMIncompleteResponseError) as ei:
        await _send(client)
    assert str(ei.value.partial_text) == "partial"
    assert counts["posts"] == 1


@pytest.mark.asyncio
async def test_tool_reader_filtered_empty_reply_is_sent_once(monkeypatch):
    stopped = {"type": "response.incomplete",
               "response": {"incomplete_details": {"reason": "content_filter"}}}
    client, counts = _client_with(monkeypatch, [_stream(stopped)])
    with pytest.raises(LLMRequestError) as ei:
        await client.chat_with_tools([{"role": "user", "content": "hi"}], "sys", [])
    assert ei.value.code == "content_filter"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_http_400_context_overflow_keeps_its_code_for_the_rescue_ladder(monkeypatch):
    body = {"error": {"type": "invalid_request_error", "code": "context_length_exceeded"}}
    client, counts = _client_with(monkeypatch, [_http_error(400, body)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert ei.value.code == "context_length_exceeded"
    assert counts["posts"] == 1
    assert user_facing_llm_failure(ei.value) == LLM_TOO_LARGE_TEXT


@pytest.mark.asyncio
async def test_the_auxiliary_fallback_never_resends_a_refusal():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.llm.auxiliary import AuxiliaryLLMClient

    aux = SimpleNamespace(chat=AsyncMock(side_effect=LLMRequestError("no", code="cyber_policy")))
    primary = SimpleNamespace(chat=AsyncMock(return_value="ok"))
    with pytest.raises(LLMRequestError):
        await AuxiliaryLLMClient(aux, primary).chat([], "sys", task="background_followup")
    primary.chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_auxiliary_fallback_still_covers_an_outage():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.llm.auxiliary import AuxiliaryLLMClient

    aux = SimpleNamespace(chat=AsyncMock(side_effect=LLMTransportError("reset")))
    primary = SimpleNamespace(chat=AsyncMock(return_value="ok"))
    client = AuxiliaryLLMClient(aux, primary)
    assert await client.chat([], "sys", task="background_followup") == "ok"
    primary.chat.assert_awaited_once()


# ---------------------------------------------------------------------------
# Round 3: settlement at the terminal, terminal output, framing, metadata
# ---------------------------------------------------------------------------
class _LinesThenError:
    """Stream lines, then a read error (the terminal already arrived)."""

    def __init__(self, lines, exc):
        self._lines = [ln.encode() for ln in lines]
        self._exc = exc

    def __aiter__(self):
        async def gen():
            for ln in self._lines:
                yield ln
            raise self._exc
        return gen()


def _raw(lines) -> object:
    return type("R", (), {"status": 200, "headers": {}, "content": _Lines(lines)})()


FILTERED = {"type": "response.incomplete",
            "response": {"status": "incomplete",
                         "incomplete_details": {"reason": "content_filter"}}}
COMPLETED_REFUSAL = {"type": "response.completed",
                     "response": {"status": "completed", "output": [REFUSAL_ITEM]}}


@pytest.mark.asyncio
async def test_a_discarded_call_does_not_count_as_output_before_a_filter_stop(monkeypatch):
    events = [
        {"type": "response.output_item.added", "output_index": 0,
         "item": {"type": "function_call", "call_id": "c1", "name": "demo"}},
        {"type": "response.function_call_arguments.done", "output_index": 0, "arguments": "{}"},
        FILTERED,
    ]
    client, counts = _client_with(monkeypatch, [_stream(*events)])
    with pytest.raises(LLMRequestError) as ei:
        await client.chat_with_tools([{"role": "user", "content": "hi"}], "sys", [])
    assert ei.value.code == "content_filter"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [COMPLETED_REFUSAL, FILTERED])
@pytest.mark.parametrize("reader", ["plain", "tools"])
async def test_a_refusal_at_the_terminal_survives_a_later_read_error(monkeypatch, terminal, reader):
    import aiohttp

    resp = _stream(terminal)
    resp.content = _LinesThenError([_sse(terminal) + "\n", "\n"],
                                   aiohttp.ClientPayloadError("truncated trailers"))
    client, counts = _client_with(monkeypatch, [resp])
    with pytest.raises(LLMRequestError) as ei:
        if reader == "plain":
            await _send(client)
        else:
            await client.chat_with_tools([{"role": "user", "content": "hi"}], "sys", [])
    assert is_content_refusal(ei.value)
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_a_refusal_inside_an_incomplete_terminal_is_a_refusal(monkeypatch):
    cut = {"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
        "output": [dict(REFUSAL_ITEM, status="incomplete")]}}
    client, counts = _client_with(monkeypatch, [_stream(cut)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert ei.value.code == "refusal"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_terminal_only_text_before_a_filter_stop_is_kept(monkeypatch):
    from src.llm.errors import LLMIncompleteResponseError

    cut = {"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": "content_filter"},
        "output": [{"type": "message", "status": "incomplete",
                    "content": [{"type": "output_text", "text": "partial"}]}]}}
    client, _ = _client_with(monkeypatch, [_stream(cut)])
    with pytest.raises(LLMIncompleteResponseError) as ei:
        await _send(client)
    assert str(ei.value.partial_text) == "partial"


@pytest.mark.asyncio
async def test_whitespace_beside_a_refusal_is_not_an_answer(monkeypatch):
    item = dict(REFUSAL_ITEM, content=[{"type": "output_text", "text": "\n"},
                                       *REFUSAL_ITEM["content"]])
    done = {"type": "response.completed", "response": {"status": "completed", "output": [item]}}
    client, counts = _client_with(monkeypatch, [_stream(done)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert ei.value.code == "refusal"
    assert counts["posts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["data:", "data: "])
async def test_sse_data_lines_parse_with_or_without_the_space(monkeypatch, prefix):
    client, counts = _client_with(monkeypatch, [_raw([prefix + json.dumps(REFUSAL_EVENT), ""])])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert ei.value.code == "cyber_policy"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_http_400_overflow_names_the_rejecting_account(monkeypatch):
    body = {"error": {"type": "invalid_request_error", "code": "context_length_exceeded"}}
    client, _ = _client_with(monkeypatch, [_http_error(400, body)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert ei.value.account_key  # the observer can learn this account's limit


@pytest.mark.asyncio
async def test_a_reader_refusal_names_the_request_model(monkeypatch):
    client, _ = _client_with(monkeypatch, [_stream(COMPLETED_REFUSAL)])
    with pytest.raises(LLMRequestError) as ei:
        await client._send_with_retries({"model": "request-model"}, client._read_stream,
                                        lambda r: not r)
    assert ei.value.model == "request-model"


def test_local_unavailability_and_missing_provider_read_correctly():
    from src.error_presentation import LLM_SETUP_TEXT
    from src.llm.errors import LLMNotConfiguredError, LLMUnavailableError

    assert user_facing_llm_failure(LLMUnavailableError("guard")) == LLM_UNAVAILABLE_TEXT
    assert user_facing_llm_failure(LLMNotConfiguredError("none")) == LLM_SETUP_TEXT
    assert isinstance(LLMUnavailableError("x"), RuntimeError)  # old RuntimeError catches still hold


# ---------------------------------------------------------------------------
# Round 4: answer blocks only, settle at the terminal, signal normalization
# ---------------------------------------------------------------------------
async def _read_with(client, reader):
    msgs = [{"role": "user", "content": "hi"}]
    if reader == "plain":
        return await _send(client)
    if reader == "tools":
        return await client.chat_with_tools(msgs, "sys", [])
    return await client.chat_with_tools(msgs, "sys", [], progress_observer=lambda e: None)


READERS = ["plain", "tools", "observed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("prefix", ["data:", "data: "])
async def test_every_reader_parses_data_lines_with_or_without_the_space(
    monkeypatch, reader, prefix
):
    client, counts = _client_with(monkeypatch, [_raw([prefix + json.dumps(REFUSAL_EVENT), ""])])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert ei.value.code == "cyber_policy"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_every_reader_uses_terminal_only_text_before_a_filter_stop(monkeypatch, reader):
    from src.llm.errors import LLMIncompleteResponseError

    cut = {"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": "content_filter"},
        "output": [{"type": "message", "status": "incomplete",
                    "content": [{"type": "output_text", "text": "partial"}]}]}}
    client, _ = _client_with(monkeypatch, [_stream(cut)])
    if reader == "plain":
        with pytest.raises(LLMIncompleteResponseError) as ei:
            await _read_with(client, reader)
        assert str(ei.value.partial_text) == "partial"
    else:
        result = await _read_with(client, reader)
        assert (result.text, result.stop_reason) == ("partial", "incomplete")


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("terminal", ["response.incomplete", "response.completed"])
async def test_a_refusal_parts_own_text_is_not_answer_text(monkeypatch, terminal, reader):
    part = dict(REFUSAL_ITEM["content"][0], text="DETAIL FROM SERVER")
    response = {"status": "completed", "output": [dict(REFUSAL_ITEM, content=[part])]}
    if terminal == "response.incomplete":
        response.update(status="incomplete", incomplete_details={"reason": "content_filter"})
    client, counts = _client_with(monkeypatch, [_stream({"type": terminal, "response": response})])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert is_content_refusal(ei.value)
    assert counts["posts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_a_declared_partial_survives_a_later_read_error(monkeypatch, reader):
    import aiohttp

    from src.llm.errors import LLMIncompleteResponseError

    cut = {"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": "content_filter"},
        "output": [{"type": "message", "status": "incomplete",
                    "content": [{"type": "output_text", "text": "partial"}]}]}}
    resp = _stream(cut)
    resp.content = _LinesThenError([_sse(cut) + "\n", "\n"],
                                   aiohttp.ClientPayloadError("truncated trailers"))
    client, counts = _client_with(monkeypatch, [resp, _ok()])
    if reader == "plain":
        with pytest.raises(LLMIncompleteResponseError) as ei:
            await _read_with(client, reader)
        assert str(ei.value.partial_text) == "partial"
    else:
        result = await _read_with(client, reader)
        assert (result.text, result.stop_reason) == ("partial", "incomplete")
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_a_failed_response_carrying_a_refusal_is_a_refusal(monkeypatch, reader):
    failed = {"type": "response.failed", "response": {"status": "failed", "output": [REFUSAL_ITEM]}}
    client, counts = _client_with(monkeypatch, [_stream(failed)])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert ei.value.code == "refusal"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_refusal_evidence_before_a_lost_stream_is_a_refusal(monkeypatch, reader):
    lines = [_sse({"type": "response.output_item.done", "output_index": 0,
                   "item": REFUSAL_ITEM}) + "\n", "data: [DONE]\n"]
    client, counts = _client_with(monkeypatch, [_raw(lines)])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert ei.value.code == "refusal"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_a_flat_invalid_request_code_fast_fails(monkeypatch):
    flat = {"type": "error", "code": "invalid_request"}
    client, counts = _client_with(monkeypatch, [_stream(flat)])
    with pytest.raises(LLMRequestError):
        await _send(client)
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_an_unwrapped_http_400_refusal_keeps_its_code(monkeypatch):
    body = {"type": "invalid_request", "code": "cyber_policy", "message": "no"}
    client, _ = _client_with(monkeypatch, [_http_error(400, body)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert ei.value.code == "cyber_policy"


@pytest.mark.asyncio
async def test_a_refusal_code_wins_over_a_generic_capacity_marker(monkeypatch):
    mixed = _ev({"type": "server_error", "code": "cyber_policy"})
    client, counts = _client_with(monkeypatch, [_stream(mixed)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert is_content_refusal(ei.value)
    assert counts == {"posts": 1, "breaker_failures": 0}


class _RotatingAuth(_Auth):
    """Serves acct-1 until it is rate limited, then acct-2."""

    def __init__(self):
        self.account = "acct-1"

    def get_account_id(self):
        return self.account

    def mark_rate_limited(self):
        self.account = "acct-2"


@pytest.mark.asyncio
async def test_http_400_overflow_names_the_account_that_rejected_it_after_rotation(monkeypatch):
    from src.llm.account_key import opaque_account_key

    body = {"error": {"type": "invalid_request_error", "code": "context_length_exceeded"}}
    quota = _http_error(429, {"error": {"type": "usage_not_included"}})
    client, counts = _client_with(monkeypatch, [quota, _http_error(400, body)])
    client.auth = _RotatingAuth()
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert counts["posts"] == 2
    assert ei.value.account_key == opaque_account_key("acct-2")
    assert ei.value.account_key != opaque_account_key("acct-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_an_error_event_split_across_data_lines_is_one_event(monkeypatch, reader):
    split = _raw(['event: error\n', 'data: {"type":"error",\n',
                  'data: "error":{"type":"invalid_request","code":"cyber_policy"}}\n', '\n'])
    client, counts = _client_with(monkeypatch, [split])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert ei.value.code == "cyber_policy"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_a_byte_order_mark_does_not_hide_the_first_event(monkeypatch, reader):
    client, counts = _client_with(
        monkeypatch, [_raw(["﻿data: " + json.dumps(REFUSAL_EVENT) + "\n", "\n"])]
    )
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert ei.value.code == "cyber_policy"
    assert counts["posts"] == 1


def test_a_malformed_line_never_swallows_the_next_event():
    from src.llm.openai_codex import _SSE_DONE, _SSEDataDecoder

    sse = _SSEDataDecoder()
    assert sse.feed(b"data: {not json\n") is None
    assert sse.feed(b'data: {"type":"response.created"}\n') == {"type": "response.created"}
    assert sse.feed(b"data: [DONE]\n") is _SSE_DONE
    assert sse.finish() == 1


def test_an_event_that_never_completes_is_dropped_at_the_bound():
    from src.llm.openai_codex import _SSEDataDecoder

    sse = _SSEDataDecoder()
    sse._MAX_PENDING_CHARS = 64
    assert sse.feed(b'data: {"a":[\n') is None
    for _ in range(40):
        assert sse.feed(b"data: 1,\n") is None
    assert sse._pending == []  # nothing kept past the bound
    assert sse.feed(b"\n") is None and sse.malformed == 1

# ---------------------------------------------------------------------------
# Round 5: framing, lost streams, answer reconciliation, evidence precedence
# ---------------------------------------------------------------------------
def _msg(s):
    return {"type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": s}]}


def _delta(s, i=0):
    return {"type": "response.output_text.delta", "delta": s, "output_index": i,
            "content_index": 0}


def _end(*items, **kw):
    return {"type": "response.completed",
            "response": {"status": "completed", "output": list(items), **kw}}


def _cut(*items, reason="content_filter"):
    return {"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": reason}, "output": list(items)}}


def _ok():
    return _stream(_delta("second"), _end())


SPLIT_EVENTS = {
    "object middle line": ['data: {"type":"error","error":\n',
                           'data: {"type":"invalid_request","code":"cyber_policy"}\n',
                           "data: }\n", "\n"],
    "string middle line": ['data: {"type":"error","code":\n', 'data: "cyber_policy"\n',
                           "data: }\n", "\n"],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("name", SPLIT_EVENTS)
async def test_a_parseable_interior_line_is_part_of_its_event(monkeypatch, reader, name):
    client, counts = _client_with(monkeypatch, [_raw(SPLIT_EVENTS[name]), _ok()])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert ei.value.code == "cyber_policy"
    assert counts == {"posts": 1, "breaker_failures": 0}


def test_a_long_multi_line_event_is_parsed_a_bounded_number_of_times(monkeypatch):
    from src.llm import openai_codex
    from src.llm.openai_codex import _SSEDataDecoder

    lines = [b'data: {"type":"response.completed", "response":{"output":[\n']
    lines += [b'data: {"type":"message","content":[{"type":"output_text","text":"A line."}]},\n'
              ] * 2000
    lines += [b'data: {"type":"message","content":[]}]}}\n', b"\n"]
    parsed = []
    real = openai_codex.json.loads
    monkeypatch.setattr(openai_codex.json, "loads", lambda s, *a, **k: (
        parsed.append(len(s)), real(s, *a, **k))[1])
    sse = _SSEDataDecoder()
    events = [e for e in (sse.feed(line) for line in lines) if e is not None]
    assert len(events) == 1 and len(events[0]["response"]["output"]) == 2001
    assert sse.finish() == 0
    assert sum(parsed) <= 2 * sum(map(len, lines))  # linear, not quadratic


@pytest.mark.parametrize("frame", ["null", "[]", "1", '"text"'])
def test_a_json_value_that_is_not_an_object_is_malformed_and_skipped(frame):
    from src.llm.openai_codex import _SSEDataDecoder

    sse = _SSEDataDecoder()
    assert sse.feed(f"data: {frame}\n".encode()) is None
    assert sse.feed(b'data: {"type":"response.created"}\n') == {"type": "response.created"}
    assert sse.finish() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_a_non_object_frame_before_a_refusal_is_skipped(monkeypatch, reader):
    lines = ["data: []\n", "\n", _sse(REFUSAL_EVENT) + "\n", "\n"]
    client, counts = _client_with(monkeypatch, [_raw(lines), _ok()])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert ei.value.code == "cyber_policy" and counts["posts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [False, True])
async def test_a_null_frame_never_settles_an_empty_reply(observed):
    from tests.test_silent_loop_empty_reply import _outcome, completed, malformed_then

    null_then = ["data: null\n", "\n", _sse(completed([])) + "\n", "\n"]
    as_malformed = await _outcome(malformed_then([completed([])]), allow=True, observed=observed)
    assert await _outcome(null_then, allow=True, observed=observed) == as_malformed
    assert as_malformed[0][0] == "returned" and as_malformed[1] > 1  # not settled on post 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("evidence", ["item", "refusal.done", "part", "delta"])
@pytest.mark.parametrize("error", ["payload", "timeout", "reset"])
async def test_refusal_evidence_survives_a_transport_error(monkeypatch, reader, evidence, error):
    import aiohttp

    ev = {
        "item": {"type": "response.output_item.done", "output_index": 0, "item": REFUSAL_ITEM},
        "refusal.done": {"type": "response.refusal.done", "output_index": 0, "refusal": "No."},
        "part": {"type": "response.content_part.done", "output_index": 0, "content_index": 0,
                 "part": REFUSAL_ITEM["content"][0]},
        "delta": {"type": "response.refusal.delta", "output_index": 0, "content_index": 0,
                  "delta": "sample"},
    }[evidence]
    first = _stream()
    first.content = _LinesThenError([_sse(ev) + "\n", "\n"], {
        "payload": aiohttp.ClientPayloadError("stream lost"),
        "timeout": TimeoutError(),
        "reset": ConnectionResetError("reset"),
    }[error])
    client, counts = _client_with(monkeypatch, [first, _ok()])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert ei.value.code == "refusal"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_text_then_a_transport_error_still_retries(monkeypatch, reader):
    import aiohttp

    first = _stream()
    first.content = _LinesThenError([_sse(_delta("par")) + "\n", "\n"],
                                    aiohttp.ClientPayloadError("stream lost"))
    client, counts = _client_with(monkeypatch, [first, _ok()])
    result = await _read_with(client, reader)
    assert str(getattr(result, "text", result)) == "second"
    assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_every_answer_block_counts_when_nothing_streamed(monkeypatch, reader):
    client, _ = _client_with(monkeypatch, [_stream(_end(_msg("first"), _msg(" second")))])
    result = await _read_with(client, reader)
    assert str(getattr(result, "text", result)) == "first second"


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_an_answer_after_blank_text_is_not_hidden_by_a_refusal_item(monkeypatch, reader):
    client, counts = _client_with(
        monkeypatch, [_stream(_end(_msg("\n"), _msg("answer"), REFUSAL_ITEM))])
    result = await _read_with(client, reader)
    assert str(getattr(result, "text", result)).strip() == "answer" and counts["posts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_a_terminal_snapshot_that_extends_the_stream_is_used(monkeypatch, reader):
    from src.llm.errors import LLMIncompleteResponseError

    client, _ = _client_with(monkeypatch, [_stream(_delta("par"), _cut(_msg("partial")))])
    if reader == "plain":
        with pytest.raises(LLMIncompleteResponseError) as ei:
            await _read_with(client, reader)
        assert str(ei.value.partial_text) == "partial"
    else:
        result = await _read_with(client, reader)
        assert (result.text, result.stop_reason) == ("partial", "incomplete")


@pytest.mark.asyncio
async def test_an_unrelated_event_name_never_turns_an_outage_into_a_refusal(monkeypatch):
    from src.llm.errors import LLMCapacityError

    noise = {"type": "response.refusal_check.done", "status": "passed"}
    overload = _ev({"type": "service_unavailable_error", "code": "server_is_overloaded"})
    client, _ = _client_with(monkeypatch, [_stream(noise, overload)])
    with pytest.raises(LLMCapacityError):
        await _send(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [
    {"type": "error", "code": "context_length_exceeded"},
    _ev({"type": "server_error", "code": "context_length_exceeded"}),
])
async def test_an_explicit_overflow_keeps_its_code(monkeypatch, event):
    started = {"type": "response.refusal.delta", "output_index": 0, "delta": ""}
    client, counts = _client_with(monkeypatch, [_stream(started, event)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert ei.value.code == "context_length_exceeded" and counts["posts"] == 1


@pytest.mark.asyncio
async def test_an_unwrapped_http_error_keeps_its_code_in_the_message(monkeypatch):
    body = {"type": "invalid_request", "code": "cyber_policy", "message": "no"}
    client, _ = _client_with(monkeypatch, [_http_error(400, body)])
    with pytest.raises(LLMRequestError) as ei:
        await _send(client)
    assert "cyber_policy" in str(ei.value) and "invalid_request" in str(ei.value)


# ---------------------------------------------------------------------------
# Round 6: refusal text on loss, settled terminals, event shapes, wire errors
# ---------------------------------------------------------------------------
REFUSAL_DELTA = {"type": "response.refusal.delta", "output_index": 0, "content_index": 0,
                 "delta": "sample"}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("ending", ["done", "eof"])
async def test_refusal_text_without_a_terminal_is_a_refusal(monkeypatch, reader, ending):
    lines = [_sse(REFUSAL_DELTA) + "\n", "\n"] + (["data: [DONE]\n", "\n"] if ending == "done"
                                                  else [])
    client, counts = _client_with(monkeypatch, [_raw(lines), _ok()])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert ei.value.code == "refusal" and counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_an_empty_refusal_part_never_overrides_an_outage(monkeypatch):
    from src.llm.errors import LLMCapacityError

    empty = {"type": "response.output_item.done", "output_index": 0, "item": {
        "type": "message", "status": "incomplete", "content": [{"type": "refusal", "refusal": ""}]}}
    overload = _ev({"type": "service_unavailable_error", "code": "server_is_overloaded"})
    client, _ = _client_with(monkeypatch, [_stream(empty, overload)])
    with pytest.raises(LLMCapacityError):
        await _send(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("terminal", ["incomplete", "completed"])
async def test_a_terminal_flushed_by_the_read_error_stays_settled(monkeypatch, reader, terminal):
    import aiohttp

    from src.llm.errors import LLMIncompleteResponseError

    event = _cut(_msg("partial")) if terminal == "incomplete" else _end(_msg("answer"))
    head, tail = json.dumps(event).split(",", 1)
    first = _stream()
    first.content = _LinesThenError(["data: " + head + ",\n", "data: " + tail + "\n"],
                                    aiohttp.ClientPayloadError("lost"))
    client, counts = _client_with(monkeypatch, [first, _ok()])
    if terminal == "incomplete" and reader == "plain":
        with pytest.raises(LLMIncompleteResponseError) as ei:
            await _read_with(client, reader)
        assert str(ei.value.partial_text) == "partial"
    else:
        result = await _read_with(client, reader)
        assert str(getattr(result, "text", result)) == ("partial" if terminal == "incomplete"
                                                        else "answer")
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_an_event_without_a_string_type_is_skipped(monkeypatch, reader):
    finished = {"type": "response.refusal.done", "output_index": 0, "refusal": "No."}
    client, counts = _client_with(
        monkeypatch, [_stream({"type": []}, finished, {"type": 1}, _end(REFUSAL_ITEM)), _ok()])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert is_content_refusal(ei.value) and counts["posts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_malformed_content_and_deltas_are_skipped(monkeypatch, reader):
    bad_delta = dict(_delta("x"), delta=42)
    client, counts = _client_with(monkeypatch, [_stream(
        bad_delta, _delta("answer"), _end({"type": "message", "content": 1}))])
    result = await _read_with(client, reader)
    assert str(getattr(result, "text", result)) == "answer" and counts["posts"] == 1
    client, counts = _client_with(
        monkeypatch, [_stream(_end(REFUSAL_ITEM, {"type": "message", "content": 1})), _ok()])
    with pytest.raises(LLMRequestError):
        await _read_with(client, reader)
    assert counts["posts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize("frame", ["{}", '{"type": null}'])
async def test_an_object_without_a_type_never_settles_an_empty_reply(observed, frame):
    from tests.test_silent_loop_empty_reply import _outcome, completed, malformed_then

    lines = [f"data: {frame}\n", "\n", _sse(completed([])) + "\n", "\n"]
    as_malformed = await _outcome(malformed_then([completed([])]), allow=True, observed=observed)
    assert await _outcome(lines, allow=True, observed=observed) == as_malformed


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_a_raw_connection_reset_is_retried_like_a_payload_error(monkeypatch, reader):
    first = _stream()
    first.content = _LinesThenError([_sse(_delta("par")) + "\n", "\n"],
                                    ConnectionResetError("reset"))
    client, counts = _client_with(monkeypatch, [first, _ok()])
    result = await _read_with(client, reader)
    assert str(getattr(result, "text", result)) == "second"
    assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("lines, wire_events", [([], 0), ([_sse(_delta("par")) + "\n"], 1)])
async def test_the_end_of_stream_flush_is_not_wire_progress(monkeypatch, lines, wire_events):
    first = _stream()
    first.content = _LinesThenError(lines, TimeoutError())
    client, _ = _client_with(monkeypatch, [first])
    client.max_retries = 1
    events = []
    with pytest.raises(Exception):
        await client.chat_with_tools([{"role": "user", "content": "hi"}], "sys", [],
                                     progress_observer=events.append)
    kinds = [getattr(e, "kind", None) or getattr(e, "phase", None) or e for e in events]
    assert sum(1 for k in kinds if k == "wire") == wire_events


# ---------------------------------------------------------------------------
# Round 7: malformed completions, failed snapshots, unusable calls, frame shapes
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{"type": "response.completed", "response": None},
                                 {"type": "response.completed", "response": {"output": 1}}])
async def test_a_malformed_completion_never_releases_calls_for_execution(monkeypatch, bad,
                                                                        tmp_path):
    from unittest.mock import AsyncMock

    from src.tools.result_validator import ToolResult
    from tests.characterization.test_chat_tool_loop import build, run_loop
    from tests.fakes import FakeMessage
    from tests.test_provider_stream_acceptance import events

    monkeypatch.chdir(tmp_path)
    first = _stream(*events("arguments")[1:], bad)
    client, counts = _client_with(monkeypatch, [first, _ok()])
    bot, _ = build([])
    bot.llm_gateway.codex_client = client
    client.chat = AsyncMock(return_value="COMPLETE")
    effect = bot.tool_executor.execute = AsyncMock(return_value=ToolResult(output="ok"))
    result = await run_loop(bot, FakeMessage("go"))
    effect.assert_not_awaited()
    assert result[0] == "second" and result[2] is False and result[3] == []
    assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_a_legacy_empty_completion_object_still_settles(monkeypatch, reader):
    client, counts = _client_with(
        monkeypatch, [_stream(_delta("answer"), {"type": "response.completed", "response": {}})])
    result = await _read_with(client, reader)
    assert str(getattr(result, "text", result)) == "answer" and counts["posts"] == 1


@pytest.mark.asyncio
async def test_an_empty_refusal_in_a_failed_snapshot_never_overrides_an_outage(monkeypatch):
    from src.llm.errors import LLMCapacityError

    empty = {"type": "message", "status": "incomplete",
             "content": [{"type": "refusal", "refusal": ""}]}
    busy = {"type": "service_unavailable_error", "code": "server_is_overloaded"}
    failed = {"type": "response.failed",
              "response": {"status": "failed", "error": busy, "output": [empty]}}
    client, _ = _client_with(monkeypatch, [_stream(failed)])
    with pytest.raises(LLMCapacityError):
        await _send(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_call", [
    {"type": "function_call", "call_id": "c1", "name": "parse_time", "arguments": "not-json"},
    {"type": "function_call"},
    {"type": "function_call", "call_id": "c1", "name": "parse_time", "arguments": None},
])
@pytest.mark.parametrize("reader", ["tools", "observed"])
async def test_a_call_that_cannot_run_never_answers_a_refusal(monkeypatch, bad_call, reader):
    client, counts = _client_with(monkeypatch, [_stream(_end(REFUSAL_ITEM, bad_call)), _ok()])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert is_content_refusal(ei.value) and counts["posts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"type": "response.output_item.done", "output_index": 0, "item": None},
    {"type": "response.output_item.added", "output_index": 0, "item": None},
    {"type": "response.function_call_arguments.delta", "output_index": [], "delta": "x"},
    {"type": "response.function_call_arguments.done", "output_index": [], "arguments": "{}"},
])
@pytest.mark.parametrize("reader", ["tools", "observed"])
async def test_malformed_item_and_argument_frames_are_skipped(monkeypatch, bad, reader):
    client, counts = _client_with(monkeypatch, [_stream(REFUSAL_DELTA, bad, REFUSAL_EVENT), _ok()])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert is_content_refusal(ei.value) and counts == {"posts": 1, "breaker_failures": 0}


# ---------------------------------------------------------------------------
# Round 8: calls run only from undamaged, well-formed generations
# ---------------------------------------------------------------------------
async def _dispatch(monkeypatch, tmp_path, seq, *, loop=False, first=None):
    from unittest.mock import AsyncMock

    from src.tools.result_validator import ToolResult
    from tests.characterization.test_autonomous_loop import build as build_loop
    from tests.characterization.test_autonomous_loop import run_iteration
    from tests.characterization.test_chat_tool_loop import build, run_loop
    from tests.fakes import FakeMessage

    monkeypatch.chdir(tmp_path)
    client, counts = _client_with(monkeypatch, [first or _stream(*seq), _ok()])
    bot, _ = (build_loop if loop else build)([])
    bot.llm_gateway.codex_client = client
    client.chat = AsyncMock(return_value="COMPLETE")
    effect = bot.tool_executor.execute = AsyncMock(return_value=ToolResult(output="ok"))
    result = await (run_iteration(bot) if loop else run_loop(bot, FakeMessage("go")))
    return counts, effect.await_args_list, result


def _call_frames():
    from tests.test_provider_stream_acceptance import events

    add, delta, done, item = events("item")[1:]
    return add, delta, done, item, delta["delta"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cid, executions", [("once", 1), (42, 0), (None, 0)])
@pytest.mark.parametrize("loop", [False, True])
async def test_one_call_runs_at_most_once_and_never_with_a_bad_id(monkeypatch, tmp_path, cid,
                                                                   executions, loop):
    add, delta, done, item, args = _call_frames()
    call = dict(add["item"], arguments=args, status="completed", call_id=cid)
    seq = [dict(add, item=dict(add["item"], call_id=cid)), delta, dict(done, arguments=args),
           dict(item, item=call), _end(call)]
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, seq, loop=loop)
    assert len(effects) == executions
    assert _recovered(result, loop)
    if not executions:
        assert counts == {"posts": 2, "breaker_failures": 1}  # retried, never executed


@pytest.mark.asyncio
@pytest.mark.parametrize("middle, runs", [({"delta": "42"}, "echo 42ok"),
                                          ({"delta": 42}, None),
                                          ({"delta": "42", "output_index": []}, None)])
@pytest.mark.parametrize("loop", [False, True])
async def test_arguments_with_a_gap_never_run(monkeypatch, tmp_path, middle, runs, loop):
    add, delta, done, item, args = _call_frames()
    correct = dict(add["item"], arguments=args.replace("ok", "42ok"), status="completed")
    seq = [add, dict(delta, delta=args[:-4]), dict(delta, **middle), dict(delta, delta=args[-4:]),
           done, dict(item, item=correct), _end(correct)]
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, seq, loop=loop)
    assert [c.args[1]["command"] for c in effects] == ([runs] if runs else [])
    assert _recovered(result, loop)
    assert counts == ({"posts": 2, "breaker_failures": 0} if runs
                      else {"posts": 2, "breaker_failures": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("output", [[None], [{"type": "message", "content": [None]}],
                                    [{"type": "function_call"}]])
@pytest.mark.parametrize("loop", [False, True])
async def test_a_completion_with_a_malformed_item_releases_no_call(monkeypatch, tmp_path, output,
                                                                   loop):
    add, delta, done, _item, _args = _call_frames()
    seq = [add, delta, done, {"type": "response.completed", "response": {"output": output}}]
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, seq, loop=loop)
    assert not effects and counts == {"posts": 2, "breaker_failures": 1}
    assert _recovered(result, loop)


@pytest.mark.asyncio
@pytest.mark.parametrize("cid", ["", None, 42, "absent"])
@pytest.mark.parametrize("reader", ["tools", "observed"])
async def test_a_call_without_a_usable_id_never_answers_a_refusal(monkeypatch, cid, reader):
    add, _delta_, _done, _item, args = _call_frames()
    call = dict(add["item"], arguments=args, status="completed")
    if cid == "absent":
        call.pop("call_id")
    else:
        call["call_id"] = cid
    from src.tools.registry import TOOLS

    run_command = next(t for t in TOOLS if t["name"] == "run_command")  # the real catalog
    client, counts = _client_with(monkeypatch, [_stream(_end(REFUSAL_ITEM, call)), _ok()])
    observer = {"progress_observer": lambda e: None} if reader == "observed" else {}
    with pytest.raises(LLMRequestError) as ei:
        await client.chat_with_tools([{"role": "user", "content": "hi"}], "sys", [run_command],
                                     **observer)
    assert is_content_refusal(ei.value) and counts["posts"] == 1


@pytest.mark.asyncio
async def test_a_usable_call_beside_a_refusal_is_accepted(monkeypatch):
    from src.tools.registry import TOOLS

    run_command = next(t for t in TOOLS if t["name"] == "run_command")
    add, _delta_, _done, _item, args = _call_frames()
    call = dict(add["item"], arguments=args, status="completed")
    client, counts = _client_with(monkeypatch, [_stream(_end(REFUSAL_ITEM, call))])
    result = await client.chat_with_tools([{"role": "user", "content": "hi"}], "sys",
                                          [run_command])
    assert [(c.id, c.name, c.parse_error) for c in result.tool_calls] == [
        ("once", "run_command", None)]
    assert result.stop_reason == "tool_use" and counts["posts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["tools", "observed"])
async def test_unusable_ids_and_schema_metadata_never_abort_a_refusal(monkeypatch, reader):
    add, _delta_, _done, _item, _args = _call_frames()
    for first in (
        _stream(REFUSAL_DELTA, dict(add, item=dict(add["item"], call_id=[])), REFUSAL_EVENT),
        _stream(_end(REFUSAL_ITEM, dict(add["item"], call_id={}, arguments="{}"))),
        _stream({"type": "response.created", "response": None}, REFUSAL_EVENT),
    ):
        client, counts = _client_with(monkeypatch, [first, _ok()])
        with pytest.raises(LLMRequestError) as ei:
            await _read_with(client, reader)
        assert is_content_refusal(ei.value) and counts["posts"] == 1
    client, _ = _client_with(monkeypatch, [_stream(
        {"type": "response.created", "response": {"tools": None}}, _delta("answer"), _end())])
    assert (await _read_with(client, reader)).text == "answer"


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_text_a_failed_response_throws_away_never_outweighs_its_refusal(monkeypatch, reader):
    msg = dict(_msg("I will check."), phase="commentary")
    busy = {"type": "service_unavailable_error", "code": "server_is_overloaded"}
    failed = {"type": "response.failed", "response": {
        "status": "failed", "error": busy,
        "output": [msg, dict(REFUSAL_ITEM, phase="final_answer")]}}
    prefix = [_delta("I will check."),
              {"type": "response.output_item.done", "output_index": 0, "item": msg}]
    client, counts = _client_with(monkeypatch, [_stream(*prefix, failed), _ok()])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert is_content_refusal(ei.value) and counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"type": "response.function_call_arguments.delta", "output_index": 0},
    {"type": "response.output_item.added", "output_index": 0},
    {"type": "response.output_item.done", "output_index": 0},
])
async def test_a_frame_missing_its_payload_never_settles_silence(monkeypatch, bad):
    client, counts = _client_with(monkeypatch, [_stream(bad, _end()), _ok()])
    result = await client.chat_with_tools([], "sys", [], allow_empty_reply=True)
    assert result.text == "second" and counts["posts"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("ev, noted", [(REFUSAL_DELTA, True),
                                       (dict(REFUSAL_DELTA, delta=" "), False)])
async def test_finished_refusal_text_is_noted_for_the_wall_owner(monkeypatch, reader, ev, noted):
    from src.llm.openai_codex import attempt_refusal_evidence

    holder: list = []
    token = attempt_refusal_evidence.set(holder)
    try:
        client, _ = _client_with(monkeypatch, [_stream(ev, REFUSAL_EVENT)])
        with pytest.raises(LLMRequestError):
            await _read_with(client, reader)
    finally:
        attempt_refusal_evidence.reset(token)
    assert bool(holder) is noted


# ---------------------------------------------------------------------------
# Round 9: nothing malformed, one identity per call, final states only
# ---------------------------------------------------------------------------
def _named_frames(index=0, cid="once", item_id="fc_A"):
    add, delta, done, item, args = _call_frames()
    full = dict(add["item"], id=item_id, call_id=cid, arguments=args, status="completed")
    return {
        "add": dict(add, output_index=index, item=dict(full, arguments="", status="in_progress")),
        "delta": dict(delta, output_index=index, item_id=item_id),
        "done": dict(done, output_index=index, item_id=item_id),
        "item": dict(item, output_index=index),
        "full": full,
        "args": args,
    }


def _gapped(middle, index=0):
    f = _named_frames(index)
    correct = dict(f["full"], arguments=f["args"].replace("ok", "42ok"))
    lead = [{"type": "reasoning", "id": "rs_0", "summary": []}] * index
    return [f["add"], dict(f["delta"], delta=f["args"][:-4]), middle,
            dict(f["delta"], delta=f["args"][-4:]), f["done"], dict(f["item"], item=correct),
            _end(*lead, correct)]


@pytest.mark.asyncio
@pytest.mark.parametrize("name, seq", [
    ("event with a list type",
     lambda: _gapped(dict(_named_frames()["delta"], type=[], delta="42"))),
    ("a null event", lambda: _gapped(None)),
    ("a delta without an index", lambda: _gapped(
        {"type": "response.function_call_arguments.delta", "item_id": "fc_A", "delta": "42"}, 1)),
    ("a negative index", lambda: _gapped(
        dict(_named_frames(1)["delta"], output_index=-1, delta="42"), 1)),
])
@pytest.mark.parametrize("loop", [False, True])
async def test_a_dropped_or_unroutable_fragment_releases_no_call(monkeypatch, tmp_path, name, seq,
                                                                 loop):
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, seq(), loop=loop)
    assert not effects and counts == {"posts": 2, "breaker_failures": 1}
    assert _recovered(result, loop)


@pytest.mark.asyncio
async def test_a_string_fragment_still_assembles_the_whole_command(monkeypatch, tmp_path):
    counts, effects, result = await _dispatch(
        monkeypatch, tmp_path, _gapped(dict(_named_frames()["delta"], delta="42")))
    assert [c.args[1]["command"] for c in effects] == ["echo 42ok"]
    assert counts == {"posts": 2, "breaker_failures": 0} and _recovered(result, False)


def _complete_call():
    f = _named_frames()
    return [f["add"], f["delta"], f["done"]], f


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["message content null", "call status incomplete",
                                  "call status in progress", "response status failed",
                                  "response status in progress", "no response object",
                                  "done item in progress"])
@pytest.mark.parametrize("loop", [False, True])
async def test_only_a_final_well_formed_completion_releases_calls(monkeypatch, tmp_path, name,
                                                                  loop):
    frames, f = _complete_call()
    full = f["full"]
    tail = {
        "message content null": [_end({"type": "message", "content": None})],
        "call status incomplete": [_end(dict(full, status="incomplete"))],
        "call status in progress": [_end(dict(full, status="in_progress"))],
        "response status failed": [_end(full, status="failed")],
        "response status in progress": [_end(full, status="in_progress")],
        "no response object": [{"type": "response.completed"}],
        "done item in progress": [dict(f["item"], item=dict(full, status="in_progress")),
                                  _end(full)],
    }[name]
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, frames + tail, loop=loop)
    assert not effects and counts == {"posts": 2, "breaker_failures": 1}
    assert _recovered(result, loop)


@pytest.mark.asyncio
@pytest.mark.parametrize("final_change", [{"call_id": "twice"}, {"name": "parse_time"}])
@pytest.mark.parametrize("loop", [False, True])
async def test_one_output_item_has_one_identity(monkeypatch, tmp_path, final_change, loop):
    f = _named_frames()
    final = dict(f["full"], **final_change)
    seq = [f["add"], f["delta"], dict(f["done"], arguments=f["args"]), dict(f["item"], item=final),
           _end(final)]
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, seq, loop=loop)
    assert not effects and counts == {"posts": 2, "breaker_failures": 1}
    assert _recovered(result, loop)


@pytest.mark.asyncio
async def test_two_distinct_calls_with_the_same_command_both_run(monkeypatch, tmp_path):
    a, b = _named_frames(0, "one", "fc_A"), _named_frames(1, "two", "fc_B")
    seq = [a["add"], a["delta"], a["done"], b["add"], b["delta"], b["done"],
           _end(a["full"], b["full"])]
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, seq)
    assert [c.args[1]["command"] for c in effects] == ["echo ok", "echo ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["tools", "observed"])
async def test_a_blank_call_id_never_answers_a_refusal(monkeypatch, reader):
    from src.tools.registry import TOOLS

    run_command = next(t for t in TOOLS if t["name"] == "run_command")
    call = dict(_named_frames()["full"], call_id=" ")
    client, counts = _client_with(monkeypatch, [_stream(_end(REFUSAL_ITEM, call)), _ok()])
    observer = {"progress_observer": lambda e: None} if reader == "observed" else {}
    with pytest.raises(LLMRequestError) as ei:
        await client.chat_with_tools([{"role": "user", "content": "hi"}], "sys", [run_command],
                                     **observer)
    assert is_content_refusal(ei.value) and counts["posts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("ending", ["eof", "reset", "line too long"])
async def test_a_direct_refusal_item_or_a_refused_line_read_settles_as_a_refusal(
    monkeypatch, reader, ending
):
    import aiohttp

    direct = {"type": "response.output_item.done", "output_index": 0,
              "item": REFUSAL_ITEM["content"][0]}
    first = _stream()
    first.content = (
        _Lines([_sse(direct) + "\n", "\n"]) if ending == "eof" else _LinesThenError(
            [_sse(direct) + "\n", "\n"],
            ConnectionResetError("reset") if ending == "reset"
            else aiohttp.http_exceptions.LineTooLong("x" * 8)))
    client, counts = _client_with(monkeypatch, [first, _ok()])
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, reader)
    assert ei.value.code == "refusal" and counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize("bad", [
    {"type": "response.output_item.added", "output_index": [], "item": {"type": "reasoning"}},
    {"type": "response.output_item.done", "output_index": None, "item": {"type": "message"}},
])
async def test_a_bad_index_on_any_item_never_settles_silence(observed, bad):
    from tests.test_silent_loop_empty_reply import _outcome, completed, malformed_then

    lines = [_sse(bad) + "\n", "\n", _sse(completed([])) + "\n", "\n"]
    as_malformed = await _outcome(malformed_then([completed([])]), allow=True, observed=observed)
    assert await _outcome(lines, allow=True, observed=observed) == as_malformed


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize("bad", [
    {"type": "response.output_item.done", "output_index": 1, "item": {"type": "function_call"}},
    {"type": "response.function_call_arguments.delta", "output_index": 3, "delta": "x"},
    {"type": "response.function_call_arguments.done", "output_index": 3},
])
async def test_orphan_call_frames_never_settle_silence(observed, bad):
    from tests.test_silent_loop_empty_reply import _outcome, completed

    lines = [_sse(bad) + "\n", "\n", _sse(completed([])) + "\n", "\n"]
    outcome, posts, _breaker = await _outcome(lines, allow=True, observed=observed)
    assert posts > 1 and outcome != ("returned", "", 0, "end_turn")


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot, reason, outcome", [
    ([], "content_filter", "content_filter"),
    ([{"type": "message", "content": [{"type": "output_text", "text": "  "}]}], "content_filter",
     "content_filter"),
    ([_msg("partial")], "content_filter", "retry"),
    ([_msg("partial")], "max_output_tokens", "retry"),
    ([_msg("partial"), REFUSAL_ITEM], "content_filter", "refusal"),
])
async def test_a_damaged_attempt_never_settles_as_a_partial(monkeypatch, snapshot, reason, outcome):
    bad = dict(_named_frames()["delta"], delta=42)
    first = _stream(bad, _cut(*snapshot, reason=reason))
    client, counts = _client_with(monkeypatch, [first, _ok()])
    if outcome == "retry":
        assert (await _read_with(client, "tools")).text == "second"
        assert counts == {"posts": 2, "breaker_failures": 1}
        return
    with pytest.raises(LLMRequestError) as ei:
        await _read_with(client, "tools")
    assert ei.value.code == outcome and counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
async def test_refusal_text_in_an_incomplete_snapshot_is_noted_for_the_wall(monkeypatch):
    from src.llm.openai_codex import attempt_refusal_evidence

    holder: list = []
    token = attempt_refusal_evidence.set(holder)
    try:
        client, _ = _client_with(monkeypatch, [_stream(_cut(REFUSAL_ITEM))])
        with pytest.raises(LLMRequestError):
            await _read_with(client, "tools")
    finally:
        attempt_refusal_evidence.reset(token)
    assert holder == [True]


# ---------------------------------------------------------------------------
# Round 10: the final output accounts for every streamed call
# ---------------------------------------------------------------------------
def _recovered(result, loop):
    """A rejected generation was retried and answered with the queued second."""
    if loop:
        return str(result) == "second" and not result.is_error
    return result[0] == "second" and result[2] is False


def _r10():
    f, g, h = _named_frames(), _named_frames(1, "right", "fc_B"), _named_frames(0, "twice", "fc_A")
    other = dict(f["full"], arguments=f["args"].replace("ok", "new"))

    def finish(q):
        return dict(q["item"], item=q["full"])

    closed = [f["add"], f["delta"], f["done"], finish(f)]
    return f, g, h, other, finish, closed


def _misrouted():
    f, g, _h, _other, _finish, _closed = _r10()
    args = f["args"]
    left = dict(f["full"], arguments=args.replace("ok", "L"))
    right = dict(g["full"], arguments=args.replace("ok", "42R"))
    return [f["add"], g["add"], dict(f["delta"], delta=args[:-4]),
            dict(g["delta"], delta=args[:-4]), dict(g["delta"], output_index=0, delta="42"),
            dict(f["delta"], delta='L"}'), dict(g["delta"], delta='R"}'), f["done"], g["done"],
            dict(f["item"], item=left), dict(g["item"], item=right), _end(left, right)]


R10_REJECTED = {
    "position reused after its call closed": lambda: (lambda f, g, h, o, fin, c: c + [
        h["add"], _end(h["full"])])(*_r10()),
    "snapshot reuses a call id": lambda: (lambda f, g, h, o, fin, c: [
        _end(f["full"], dict(g["full"], call_id="once", arguments=o["arguments"]))])(*_r10()),
    "snapshot reuses a provider item": lambda: (lambda f, g, h, o, fin, c: [
        _end(f["full"], dict(f["full"], call_id="twice"))])(*_r10()),
    "final output omits a streamed call": lambda: (lambda f, g, h, o, fin, c: c + [
        g["add"], g["delta"], g["done"], fin(g), _end(f["full"])])(*_r10()),
    "arguments.done disagrees": lambda: (lambda f, g, h, o, fin, c: [
        f["add"], f["delta"], dict(f["done"], arguments=o["arguments"]), fin(f),
        _end(f["full"])])(*_r10()),
    "final arguments disagree": lambda: (lambda f, g, h, o, fin, c: c + [_end(o)])(*_r10()),
    "a fragment routed to another item": _misrouted,
    "done-only call disagrees with the snapshot": lambda: (lambda f, g, h, o, fin, c: [
        fin(f), _end(dict(h["full"], arguments=o["arguments"]))])(*_r10()),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", R10_REJECTED)
@pytest.mark.parametrize("loop", [False, True])
async def test_streamed_calls_must_match_the_final_output(monkeypatch, tmp_path, name, loop):
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, R10_REJECTED[name](),
                                              loop=loop)
    assert not effects and _recovered(result, loop)
    assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("loop", [False, True])
async def test_a_final_output_that_replaces_a_call_with_a_refusal_refuses(monkeypatch, tmp_path,
                                                                          loop):
    f, g, h, other, finish, closed = _r10()
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, closed + [_end(REFUSAL_ITEM)],
                                              loop=loop)
    assert not effects and counts == {"posts": 1, "breaker_failures": 0}
    if loop:
        assert result.failure_class == "refused"


@pytest.mark.asyncio
async def test_a_refusal_beside_its_matching_call_still_runs_the_call(monkeypatch, tmp_path):
    f, g, h, other, finish, closed = _r10()
    counts, effects, result = await _dispatch(
        monkeypatch, tmp_path, closed + [_end(f["full"], REFUSAL_ITEM)])
    assert [c.args[1]["command"] for c in effects] == ["echo ok"]


class _RawLines:
    def __init__(self, lines):
        self._lines = list(lines)

    def __aiter__(self):
        async def gen():
            for line in self._lines:
                yield line
        return gen()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload, runs", [(b"echo \xff", None),
                                           ("echo \ufffd".encode(), "echo \ufffd")])
@pytest.mark.parametrize("loop", [False, True])
async def test_lossy_decoding_never_reaches_a_call(monkeypatch, tmp_path, payload, runs, loop):
    full = _named_frames()["full"]
    line = _sse(_end(full)).encode().replace(b"echo ok", payload)
    first = _stream()
    first.content = _RawLines([line + b"\n", b"\n"])
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, [], loop=loop, first=first)
    assert [c.args[1]["command"] for c in effects] == ([runs] if runs else [])
    if runs is None:
        assert _recovered(result, loop) and counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("refused", [True, False])
async def test_an_older_line_limit_error_is_a_transport_loss(monkeypatch, reader, refused):
    first = _stream()
    lines = [_sse(REFUSAL_DELTA) + "\n", "\n"] if refused else [_sse(_delta("par")) + "\n"]
    first.content = _LinesThenError(lines, ValueError("Chunk too big"))
    client, counts = _client_with(monkeypatch, [first, _ok()])
    if refused:
        with pytest.raises(LLMRequestError) as ei:
            await _read_with(client, reader)
        assert ei.value.code == "refusal" and counts == {"posts": 1, "breaker_failures": 0}
    else:
        result = await _read_with(client, reader)
        assert str(getattr(result, "text", result)) == "second"
        assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [False, True])
async def test_a_done_only_call_is_never_quiet_success(monkeypatch, observed):
    f, g, h, other, finish, closed = _r10()
    client, counts = _client_with(monkeypatch, [_stream(finish(f), _end()), _ok()])
    extra = {"progress_observer": lambda e: None} if observed else {}
    result = await client.chat_with_tools([], "sys", [], allow_empty_reply=True, **extra)
    assert result.text == "second" and counts["posts"] == 2


R10_ITEM_SHAPES = {
    "message done with null content": lambda f, g: [
        dict(g["item"], item={"type": "message", "content": None}), _end(f["full"], _msg(""))],
    "reasoning at a negative index": lambda f, g: [
        {"type": "response.output_item.done", "output_index": -1,
         "item": {"type": "reasoning", "summary": []}}, _end(f["full"])],
    "final message with null text": lambda f, g: [
        _end(f["full"], {"type": "message", "content": [{"type": "output_text", "text": None}]})],
    "final call with a null status": lambda f, g: [_end(dict(f["full"], status=None))],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", R10_ITEM_SHAPES)
@pytest.mark.parametrize("loop", [False, True])
async def test_malformed_items_in_any_representation_release_no_call(monkeypatch, tmp_path, name,
                                                                      loop):
    f, g = _named_frames(), _named_frames(1, "right", "fc_B")
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, R10_ITEM_SHAPES[name](f, g),
                                              loop=loop)
    assert not effects and _recovered(result, loop)
    assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
async def test_a_rejected_completion_keeps_its_reason_in_the_diagnostic(monkeypatch):
    f, g, h, other, finish, closed = _r10()
    client, _ = _client_with(monkeypatch, [_stream(*closed, _end(other))])
    with pytest.raises(Exception) as ei:
        await _read_with(client, "tools")
    cause = ei.value.__cause__ or ei.value
    assert getattr(cause, "error_code", None) == "rejected_completion"
    assert "disagree with the final output" in str(cause) and "echo" not in str(cause)


# ---------------------------------------------------------------------------
# Round 11: argument evidence that exists, usable provider ids, final states
# ---------------------------------------------------------------------------
def _r11():
    f, g, h, other, finish, closed = _r10()
    full = f["full"]
    identity = {k: v for k, v in full.items() if k != "arguments"}
    return f, other, finish, closed, full, identity


R11_RUNS_ONCE = {
    "populated opening item, final copy": lambda f, o, fin, c, full, ident: [
        dict(f["add"], item=full), _end(full)],
    "arguments.done copy, identity-only close": lambda f, o, fin, c, full, ident: [
        f["add"], dict(f["done"], arguments=f["args"]), dict(f["item"], item=ident), _end(full)],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", R11_RUNS_ONCE)
@pytest.mark.parametrize("loop", [False, True])
async def test_matching_calls_without_every_copy_still_run_once(monkeypatch, tmp_path, name, loop):
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, R11_RUNS_ONCE[name](*_r11()),
                                              loop=loop)
    assert [c.args[1]["command"] for c in effects] == ["echo ok"]
    assert counts == {"posts": 2, "breaker_failures": 0} and _recovered(result, loop)


@pytest.mark.asyncio
async def test_a_populated_call_beside_a_refusal_still_runs(monkeypatch, tmp_path):
    f, other, finish, closed, full, identity = _r11()
    counts, effects, result = await _dispatch(
        monkeypatch, tmp_path, [dict(f["add"], item=full), _end(full, REFUSAL_ITEM)])
    assert [c.args[1]["command"] for c in effects] == ["echo ok"]


R11_REJECTED = {
    "populated opening item disagrees": lambda f, o, fin, c, full, ident: [
        dict(f["add"], item=o), fin(f), _end(full)],
    "fragment after the arguments finished": lambda f, o, fin, c, full, ident: [
        f["add"], dict(f["done"], arguments=o["arguments"]), f["delta"],
        dict(f["item"], item=o), _end(o)],
    "arguments.done names another tool": lambda f, o, fin, c, full, ident: [
        f["add"], f["delta"], dict(f["done"], arguments=f["args"], name="parse_time"),
        fin(f), _end(full)],
    "final copy without arguments": lambda f, o, fin, c, full, ident: c + [_end(ident)],
    "open call, final copy without arguments": lambda f, o, fin, c, full, ident: [
        f["add"], f["delta"], _end(ident)],
    "explicit null response status": lambda f, o, fin, c, full, ident: [_end(full, status=None)],
    "streamed call moved to another position": lambda f, o, fin, c, full, ident: c + [
        _end(_msg(""), full)],
    "streamed call renamed in the final copy": lambda f, o, fin, c, full, ident: c + [
        _end(dict(full, name="parse_time"))],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", R11_REJECTED)
@pytest.mark.parametrize("loop", [False, True])
async def test_disagreeing_or_unfinished_evidence_runs_nothing(monkeypatch, tmp_path, name, loop):
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, R11_REJECTED[name](*_r11()),
                                              loop=loop)
    assert not effects and _recovered(result, loop)
    assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", [[], {}])
@pytest.mark.parametrize("reader", ["tools", "observed"])
async def test_an_unusable_provider_item_id_never_breaks_a_refusal(monkeypatch, bad_id, reader):
    f, other, finish, closed, full, identity = _r11()
    for first in (_stream(_end(REFUSAL_ITEM, dict(full, id=bad_id, arguments="{"))),
                  _stream(*closed, _end(REFUSAL_ITEM, dict(full, id=bad_id)))):
        client, counts = _client_with(monkeypatch, [first, _ok()])
        with pytest.raises(LLMRequestError) as ei:
            await _read_with(client, reader)
        assert is_content_refusal(ei.value) and counts["posts"] == 1
    client, counts = _client_with(monkeypatch, [_stream(_end(dict(full, id=bad_id))), _ok()])
    assert (await _read_with(client, reader)).text == "second"
    assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
async def test_a_loop_whose_answer_refuses_beside_a_bad_item_id_stops_refused(monkeypatch,
                                                                             tmp_path):
    f, other, finish, closed, full, identity = _r11()
    counts, effects, result = await _dispatch(
        monkeypatch, tmp_path, [_end(REFUSAL_ITEM, dict(full, id=[], arguments="{"))], loop=True)
    assert not effects and result.failure_class == "refused"
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_end", [{"output": None}, None])
async def test_an_unsettled_completion_shape_keeps_its_reason(monkeypatch, bad_end):
    f, other, finish, closed, full, identity = _r11()
    terminal = ({"type": "response.completed", "response": bad_end} if bad_end is None
                else _end(**bad_end))
    client, _ = _client_with(monkeypatch, [_stream(*closed, terminal)])
    with pytest.raises(Exception) as ei:
        await _read_with(client, "tools")
    cause = ei.value.__cause__ or ei.value
    assert getattr(cause, "error_code", None) == "rejected_completion"
    assert "unsettled output shape" in str(cause)


# ---------------------------------------------------------------------------
# Round 12: decoder limits, no-parameter calls, open copies, isolated checks
# ---------------------------------------------------------------------------
def _without(d, key):
    return {k: v for k, v in d.items() if k != key}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["tools", "observed"])
@pytest.mark.parametrize("ending", ["partial", "refused", "overflow"])
async def test_an_opening_copy_the_decoder_refuses_never_breaks_settlement(monkeypatch, reader,
                                                                           ending):
    import sys

    f, other, finish, closed, full, identity = _r11()
    raw = '{"n":' + "1" * (sys.get_int_max_str_digits() + 1) + "}"
    opening = dict(f["add"], item=dict(f["add"]["item"], arguments=raw))
    fail = {"type": "response.failed", "response": {"status": "failed", "error": {
        "type": "invalid_request_error", "code": "content_policy_violation"}}}
    seq = {
        "partial": [_delta("partial", 1), opening, f["done"], _cut(reason="max_output_tokens")],
        "refused": [dict(REFUSAL_DELTA, output_index=1), opening, f["done"], fail],
        "overflow": [opening, f["done"],
                     _ev({"type": "invalid_request_error", "code": "context_length_exceeded"})],
    }[ending]
    client, counts = _client_with(monkeypatch, [_stream(*seq), _ok()])
    if ending == "partial":
        result = await _read_with(client, reader)
        assert (result.stop_reason, result.text, result.tool_calls) == ("incomplete", "partial", [])
    else:
        with pytest.raises(LLMRequestError) as ei:
            await _read_with(client, reader)
        assert ei.value.code == ("refusal" if ending == "refused" else "context_length_exceeded")
    assert counts["posts"] == 1


def _no_parameter_call():
    from src.tools.registry import TOOLS

    f, other, finish, closed, full, identity = _r11()
    tool = next(x for x in TOOLS if x["name"] == "list_schedules")
    n = dict(full, name="list_schedules", arguments="{}")
    op = dict(f["add"], item=dict(n, status="in_progress", arguments=""))
    close = dict(f["item"], item=_without(n, "arguments"))
    return tool, n, op, close, f


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["identity close", "arguments.done", "no close",
                                   "no final list", "beside a refusal"])
async def test_a_no_parameter_call_runs_once_from_the_only_copy(monkeypatch, shape):
    tool, n, op, close, f = _no_parameter_call()
    seq = {
        "identity close": [op, close, _end(n)],
        "arguments.done": [op, f["done"], _end(n)],
        "no close": [op, _end(n)],
        "no final list": [op, close, _end()],
        "beside a refusal": [op, close, _end(n, REFUSAL_ITEM)],
    }[shape]
    client, counts = _client_with(monkeypatch, [_stream(*seq), _ok()])
    result = await client.chat_with_tools([{"role": "user", "content": "hi"}], "sys", [tool])
    assert [(c.id, c.input, c.parse_error) for c in result.tool_calls] == [("once", {}, None)]
    assert counts == {"posts": 1, "breaker_failures": 0}
    # The text replayed is the copy the call ran with: the final list's, or the
    # legacy empty default only when no frame supplied any.
    assert result.tool_calls[0].codex_replay.arguments == (
        "" if shape == "no final list" else n["arguments"])


R12_REJECTED = {
    "opening copy disagrees with the fragments": lambda f, o, fin, c, full, ident: [
        dict(f["add"], item=o), f["delta"], _end(full)],
    "opening copy disagrees with the final copy": lambda f, o, fin, c, full, ident: [
        dict(f["add"], item=o), _end(full)],
    "arguments.done names another call id": lambda f, o, fin, c, full, ident: [
        f["add"], f["delta"], dict(f["done"], arguments=f["args"], call_id="different"),
        fin(f), _end(full)],
    "unusable provider id on the opening item": lambda f, o, fin, c, full, ident: [
        dict(f["add"], item=dict(f["add"]["item"], id=[])), _without(f["delta"], "item_id"),
        _without(f["done"], "item_id"), dict(f["item"], item=_without(full, "id")),
        _end(_without(full, "id"))],
    "unusable provider id on the done item": lambda f, o, fin, c, full, ident: [
        dict(f["add"], item=_without(f["add"]["item"], "id")), _without(f["delta"], "item_id"),
        _without(f["done"], "item_id"), dict(f["item"], item=dict(full, id={})),
        _end(_without(full, "id"))],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", R12_REJECTED)
@pytest.mark.parametrize("loop", [False, True])
async def test_each_new_check_rejects_on_its_own(monkeypatch, tmp_path, name, loop):
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, R12_REJECTED[name](*_r11()),
                                              loop=loop)
    assert not effects and _recovered(result, loop)
    assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["an empty fragment before the complete copy",
                                  "null provider ids throughout"])
async def test_compatible_shapes_still_run_once(monkeypatch, tmp_path, name):
    f, other, finish, closed, full, identity = _r11()
    if name == "an empty fragment before the complete copy":
        seq = [f["add"], dict(f["delta"], delta=""), dict(f["done"], arguments=f["args"]),
               finish(f), _end(full)]
    else:
        seq = [dict(f["add"], item=dict(f["add"]["item"], id=None)),
               dict(f["delta"], item_id=None), dict(f["done"], item_id=None),
               dict(f["item"], item=dict(full, id=None)), _end(dict(full, id=None))]
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, seq)
    assert [c.args[1]["command"] for c in effects] == ["echo ok"]
    assert counts == {"posts": 2, "breaker_failures": 0}


# ---------------------------------------------------------------------------
# Round 13: closed items stay closed; envelope decoder limits; close-state pins
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("loop", [False, True])
async def test_a_late_arguments_copy_never_reopens_a_closed_item(monkeypatch, tmp_path, loop):
    f, other, finish, closed, full, identity = _r11()
    close = dict(f["item"], item=identity)
    late = dict(f["done"], arguments=f["args"], call_id="once", name="run_command")
    counts, effects, result = await _dispatch(
        monkeypatch, tmp_path, [f["add"], f["done"], close, late, _end()], loop=loop)
    assert not effects and _recovered(result, loop)
    assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
async def test_a_late_arguments_copy_after_a_refusal_still_refuses(monkeypatch, tmp_path):
    f, other, finish, closed, full, identity = _r11()
    close = dict(f["item"], item=identity)
    refused = {"type": "response.output_item.done", "output_index": 1, "item": REFUSAL_ITEM}
    late = dict(f["done"], arguments=f["args"], call_id="once", name="run_command")
    counts, effects, result = await _dispatch(
        monkeypatch, tmp_path, [f["add"], f["done"], close, refused, late, _end()])
    assert not effects and counts == {"posts": 1, "breaker_failures": 0}
    from src.error_presentation import LLM_REFUSED_TEXT

    assert result[0] == LLM_REFUSED_TEXT and result[2] is True
    _, loop_effects, loop_result = await _dispatch(
        monkeypatch, tmp_path, [f["add"], f["done"], close, refused, late, _end()], loop=True)
    assert not loop_effects
    assert loop_result.is_error and loop_result.failure_class == "refused"


@pytest.mark.asyncio
async def test_the_final_copy_still_supplies_a_closed_calls_text(monkeypatch, tmp_path):
    f, other, finish, closed, full, identity = _r11()
    close = dict(f["item"], item=identity)
    counts, effects, result = await _dispatch(monkeypatch, tmp_path,
                                              [f["add"], f["done"], close, _end(full)])
    assert [e.args[1]["command"] for e in effects] == ["echo ok"]
    assert _recovered(result, False) and counts == {"posts": 2, "breaker_failures": 0}


def _envelope_beyond_the_decoder(form, interior=None):
    import sys

    if sys.get_int_max_str_digits() == 0:
        pytest.skip("the interpreter has no integer digit limit to exceed")
    digits = "1" * (sys.get_int_max_str_digits() + 1)
    if form == "first line":
        middle = interior or {"type": "error",
                              "error": {"type": "internal_error", "code": "stream_reset"}}
        return ['data:{"type":"response.in_progress","response":{"meta":' + digits
                + ',"detail":\n', "data:" + json.dumps(middle) + "\n", "data:}}\n", "\n"]
    if form == "split":
        return ['data: {"type":"response.in_progress",\n',
                'data: "response":{"meta":' + digits + "}}\n", "\n"]
    return ['data:{"type":"response.in_progress","response":{"meta":' + digits + "}}\n", "\n"]


def _lines_of(event):
    return [_sse(event) + "\n", "\n"]


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["split", "single line"])
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("case", ["partial", "answer", "refused", "overflow"])
async def test_an_envelope_beyond_the_decoder_never_aborts_the_reader(monkeypatch, form, reader,
                                                                      case):
    from src.llm.errors import LLMIncompleteResponseError

    bad = _envelope_beyond_the_decoder(form)
    fail = {"type": "response.failed", "response": {"status": "failed", "error": {
        "type": "invalid_request_error", "code": "content_policy_violation"}}}
    wire = {
        "partial": _lines_of(_delta("partial")) + bad + _lines_of(_cut(reason="max_output_tokens")),
        "answer": bad + _lines_of(_delta("answer")) + _lines_of(_end()),
        "refused": _lines_of(REFUSAL_DELTA) + bad + _lines_of(fail),
        "overflow": bad + _lines_of(_ev({"type": "invalid_request_error",
                                         "code": "context_length_exceeded"})),
    }[case]
    client, counts = _client_with(monkeypatch, [_raw(wire), _ok()])
    if case == "answer":
        result = await _read_with(client, reader)
        assert str(getattr(result, "text", result)) == "answer"
    elif case == "partial":
        if reader == "plain":
            with pytest.raises(LLMIncompleteResponseError) as ei:
                await _read_with(client, reader)
            assert str(ei.value.partial_text) == "partial"
        else:
            result = await _read_with(client, reader)
            assert (result.stop_reason, result.text, result.tool_calls) == (
                "incomplete", "partial", [])
    else:
        with pytest.raises(LLMRequestError) as ei:
            await _read_with(client, reader)
        assert ei.value.code == ("refusal" if case == "refused" else "context_length_exceeded")
    assert counts == {"posts": 1, "breaker_failures": 0}


def _close_state_frames():
    f, other, finish, closed, full, identity = _r11()
    close = dict(f["item"], item=identity)
    return f, finish, full, close


CLOSE_STATE_REJECTED = {
    "fragment after arguments.done": lambda f, fin, full, close: [
        f["add"], f["done"], f["delta"], _end(full)],
    "fragment after the item closed": lambda f, fin, full, close: [
        f["add"], close, f["delta"], _end(full)],
    "the item closed twice": lambda f, fin, full, close: [f["add"], close, close, _end(full)],
    "explicit empty copy on arguments.done": lambda f, fin, full, close: [
        f["add"], dict(f["done"], arguments=""), close, _end(full)],
    "explicit empty copy on the done item": lambda f, fin, full, close: [
        f["add"], dict(f["item"], item=dict(full, arguments="")), _end(full)],
}
CLOSE_STATE_ACCEPTED = {
    "null item id on a fragment": lambda f, fin, full, close: [
        f["add"], dict(f["delta"], item_id=None), f["done"], fin(f), _end(full)],
    "null item id on arguments.done": lambda f, fin, full, close: [
        f["add"], f["delta"], dict(f["done"], item_id=None), fin(f), _end(full)],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CLOSE_STATE_REJECTED)
async def test_each_close_state_rule_rejects_on_its_own(monkeypatch, tmp_path, name):
    counts, effects, result = await _dispatch(monkeypatch, tmp_path,
                                              CLOSE_STATE_REJECTED[name](*_close_state_frames()))
    assert not effects and _recovered(result, False)
    assert counts == {"posts": 2, "breaker_failures": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CLOSE_STATE_ACCEPTED)
async def test_a_null_item_id_on_a_frame_is_unbound(monkeypatch, tmp_path, name):
    counts, effects, result = await _dispatch(monkeypatch, tmp_path,
                                              CLOSE_STATE_ACCEPTED[name](*_close_state_frames()))
    assert [e.args[1]["command"] for e in effects] == ["echo ok"]
    assert _recovered(result, False) and counts == {"posts": 2, "breaker_failures": 0}


# ---------------------------------------------------------------------------
# Round 14: a decoder-refused first line discards its whole event
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("case", ["policy", "overflow", "interior answer", "interior policy"])
async def test_a_refused_first_line_never_dispatches_its_interior(monkeypatch, reader, case):
    policy = _ev({"type": "invalid_request_error", "code": "content_policy_violation"})
    interior = {"interior answer": _delta("inside "), "interior policy": policy}.get(case)
    block = _envelope_beyond_the_decoder("first line", interior)
    after = {
        "policy": _lines_of(policy),
        "overflow": _lines_of(_ev({"type": "invalid_request_error",
                                   "code": "context_length_exceeded"})),
    }.get(case, _lines_of(_delta("answer")) + _lines_of(_end()))
    client, counts = _client_with(monkeypatch, [_raw(block + after), _ok()])
    if case.startswith("interior"):
        result = await _read_with(client, reader)
        assert str(getattr(result, "text", result)) == "answer"
    else:
        with pytest.raises(LLMRequestError) as ei:
            await _read_with(client, reader)
        assert ei.value.code == ("content_policy_violation" if case == "policy"
                                 else "context_length_exceeded")
    assert counts == {"posts": 1, "breaker_failures": 0}


@pytest.mark.parametrize("form", ["split", "single line", "first line"])
def test_a_decoder_refused_event_counts_once(form):
    from src.llm.openai_codex import _SSEDataDecoder

    decoder = _SSEDataDecoder()
    assert all(decoder.feed(line.encode()) is None for line in _envelope_beyond_the_decoder(form))
    assert decoder.finish() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["split", "single line", "first line"])
@pytest.mark.parametrize("loop", [False, True])
async def test_a_decoder_refused_event_releases_no_buffered_call(monkeypatch, tmp_path, form,
                                                                 loop):
    f, other, finish, closed, full, identity = _r11()
    wire = [line for event in closed for line in _lines_of(event)]
    wire += _envelope_beyond_the_decoder(form) + _lines_of(_end(full))
    counts, effects, result = await _dispatch(monkeypatch, tmp_path, [], first=_raw(wire),
                                              loop=loop)
    assert not effects and _recovered(result, loop)
    assert counts == {"posts": 2, "breaker_failures": 1}
