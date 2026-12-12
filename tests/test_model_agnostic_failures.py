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
