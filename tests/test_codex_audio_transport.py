"""Synthetic request evidence only. Exercise both Codex readers and HTTP retry policy."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.image_retention import request_bytes_bound
from src.audio import AudioEvidence, audio_budget, audio_turn, checkpoint_hook, listener
from src.audio.delivery import audio_tokens
from src.audio.prepare import Prepared
from src.llm import errors
from src.llm.codex_auth import CodexAuthPool
from src.llm.context_budget import estimate_request_tokens, resolve_context_budget
from src.llm.context_compressor import compress_tool_context, emergency_compress_for_window
from src.llm.errors import LLMCapacityError, LLMRequestError, LLMTransportError
from src.llm.model_breaker import ModelCapacityBreaker
from src.llm.recovery import RecoveryPolicy, generate_with_recovery
from src.llm.tool_history import settled_call_ids
from tests.test_codex_reliability import FakeResp, FakeSession, _client, _mem_pool, _sse

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("audio_worker_available")]
SOL = "gpt-6.2-sol"


def _clip(key="A", owner="one", data=b"abc", end=3.5, voice=False):
    p = Prepared(data=data, media_type="audio/ogg", start_s=1.5, end_s=end,
                 total_s=end, conversion="original")
    return AudioEvidence(p, f"receipt {key}", "listen for beats", voice, owner, key, key)


def _user(*clips):
    return {"role": "user", "content": [
        {"type": "audio", "text": item.receipt, "audio": item} for item in clips
    ]}


def _tool(*clips):
    return [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "call-9", "name": "analyze_audio", "input": {}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "call-9", "content": "truncated manifest",
             "audio_blocks": clips},
        ]},
    ]


def _ok(text="answer", terminal="response.completed"):
    return FakeResp(200, sse_lines=_sse([
        {"type": "response.output_text.delta", "delta": text},
        {"type": terminal, "response": {"usage": {"input_tokens": 123, "output_tokens": 77}}},
    ]))


def _error(code, status=400):
    return FakeResp(status, json.dumps({"error": {"code": code, "message": "private"}}).encode())


def _capacity_error(*preceding, **response_fields):
    return FakeResp(200, sse_lines=_sse([
        *preceding,
        {"type": "response.failed", "response": {
            "error": {"code": "server_is_overloaded"}, **response_fields,
        }},
    ]))


def _client_and_wire(*script, auth=None, accounts=None):
    wire: list[dict] = []

    class Session(FakeSession):
        def post(self, *args, **kwargs):
            if accounts is not None:
                accounts.append(kwargs["headers"]["ChatGPT-Account-Id"])
            wire.append(json.loads(json.dumps(kwargs["json"])))
            assert kwargs.get("allow_redirects") is False
            return super().post(*args, **kwargs)

    client: Any = _client(auth=auth, max_retries=3)
    client._get_session = AsyncMock(return_value=Session(list(script)))
    return client, wire


async def _chat(client, messages, tools, model):
    if tools:
        return (await client.chat_with_tools(messages, "main system", [], model=model)).text
    return await client.chat(messages, "main system", model=model)


@pytest.mark.parametrize("tools", [False, True])
async def test_native_order_pairing_checkpoint_and_send_once(tools):
    a, b = _clip(voice=True), _clip("B", data=b"xy")
    user = _user(a)
    user["content"] = [
        {"type": "text", "text": "before"}, *user["content"],
        {"type": "image", "source": {"type": "base64", "data": "eA=="}},
        {"type": "text", "text": "after"},
    ]
    messages = [user, *_tool(b)]
    client, wire = _client_and_wire(_ok(), _ok())
    client.model = SOL
    states = []

    async def save():
        states.append((len(wire), a.in_flight, a.delivered, b.in_flight, b.delivered))

    hook = checkpoint_hook.set(save)
    try:
        assert await _chat(client, messages, tools, listener.ASTRA) == "answer"
        assert await _chat(client, messages, tools, SOL) == "answer"
    finally:
        checkpoint_hook.reset(hook)
    assert states == [(0, True, False, True, False), (1, False, True, False, True)]
    assert client.model == SOL and not a.prepared.data and not b.prepared.data
    first, second = wire
    assert first["model"] == listener.ASTRA
    msg, call, output = first["input"]
    assert [part["type"] for part in msg["content"]] == [
        "input_text", "input_text", "input_audio", "input_image", "input_text",
    ]
    assert "addressed voice note" in msg["content"][1]["text"]
    assert msg["content"][2] == {"type": "input_audio", "audio_url": "data:audio/ogg;base64,YWJj"}
    assert call["call_id"] == output["call_id"] == "call-9"
    assert output["type"] == "function_call_output"
    assert output["output"][0]["text"] == "truncated manifest"
    assert "receipt B" in output["output"][1]["text"]
    assert output["output"][2]["audio_url"] == "data:audio/ogg;base64,eHk="
    assert "input_audio" not in json.dumps(second)
    assert listener.HEARD in second["input"][-1]["output"]
    assert client.listener_usage.get_totals()["requests"] == 0


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("answer_format", ["{}", "```\n{}\n```", "  ```json\r\n{}\r\n```\n"])
async def test_listener_isolated_and_checkpointed_before_main_retry(tools, answer_format):
    a, b = _clip(voice=True), _clip("B", voice=True)
    chat = [{"role": "user", "content": "unrelated history"}, _user(a), *_tool(b)]
    client, wire = _client_and_wire(
        _ok(answer_format.format('{"B":"quiet","A":"not eleven"}')),
        _error("invalid_request"), _ok(),
    )
    client.model = listener.ASTRA
    checkpoints = []

    async def save():
        checkpoints.append((len(wire), a.observation, b.observation))

    hook = checkpoint_hook.set(save)
    try:
        with pytest.raises(LLMRequestError, match="audio request failed"):
            await _chat(client, chat, tools, SOL)
        assert await _chat(client, chat, tools, SOL) == "answer"
    finally:
        checkpoint_hook.reset(hook)
    assert checkpoints == [(0, "", ""), (1, "not eleven", "quiet")]
    assert len(wire) == 3 and wire[1] == wire[2]
    listen, main, _ = wire
    assert set(listen) == {"model", "store", "stream", "instructions", "input"}
    assert listen["model"] == listener.ASTRA and not listen["store"]
    assert "unrelated history" not in json.dumps(listen) and "main system" not in json.dumps(listen)
    assert "receipt" not in json.dumps(listen) and "manifest" not in json.dumps(listen)
    parts = listen["input"][0]["content"]
    assert json.loads(parts[0]["text"])["voice"] is True
    assert json.loads(parts[2]["text"])["voice"] is False
    assert "listen for beats" in parts[2]["text"]
    assert main["model"] == SOL and "audio_url" not in json.dumps(main)
    assert "not eleven" in main["input"][1]["content"][0]["text"]
    assert "quiet" in main["input"][-1]["output"] and main["input"][-1]["call_id"] == "call-9"
    assert "not eleven" not in json.dumps(chat) and "quiet" not in json.dumps(chat)
    assert client.listener_usage.get_by_tool()["audio_listener"]["input_tokens"] == 123
    assert client.listener_usage.get_by_user()["one"]["output_tokens"] == 77


async def test_listener_throttle_never_delays_main_model_probe(monkeypatch):
    breaker = ModelCapacityBreaker(SOL, generation_threshold=1)
    breaker.record_generation_failure()
    breaker._opened_at = 0
    waits = AsyncMock()
    monkeypatch.setattr("src.llm.codex_throttle.sleep", waits)
    client, wire = _client_and_wire(
        FakeResp(429, headers={"Retry-After": "5"}), _ok(), _ok(), auth=_mem_pool(1),
    )
    answer = await generate_with_recovery(
        lambda: client.chat([_user(_clip())], "", model=SOL),
        policy=RecoveryPolicy(deadline_seconds=120), breaker=breaker,
    )
    waits.assert_not_awaited()
    assert [w["model"] for w in wire] == [listener.ASTRA, SOL]
    assert "Audio unavailable" in json.dumps(wire[1])
    assert answer == "answer" and breaker.is_closed


async def test_listener_throttle_shares_step_deadline_but_not_main_exclusions(monkeypatch):
    waits = AsyncMock()
    monkeypatch.setattr("src.llm.codex_throttle.sleep", waits)
    client, wire = _client_and_wire(
        FakeResp(429, headers={"Retry-After": "60"}), _ok(), auth=_mem_pool(1),
    )
    answer = await generate_with_recovery(
        lambda: client.chat([_user(_clip())], "", model=SOL),
        policy=RecoveryPolicy(deadline_seconds=120), step_deadline=time.monotonic() + 10,
    )
    waits.assert_not_awaited()
    assert answer == "answer"
    assert [w["model"] for w in wire] == [listener.ASTRA, SOL]
    assert "Audio unavailable" in json.dumps(wire[1])


async def test_owners_never_share_listener_and_bad_sibling_is_local():
    a, b, c = _clip(), _clip("B", owner="two"), _clip("C")
    client, wire = _client_and_wire(_ok('{"A":"heard","C":""}'), _ok('{"B":"also"}'), _ok())
    await client.chat([_user(a, b, c)], "", model=SOL)
    assert [len(w["input"][0]["content"]) for w in wire] == [4, 2, 3]
    assert a.delivered and b.delivered and not c.delivered
    assert "unavailable: C 1.5–3.5s" in c.observation
    assert client.listener_usage.get_totals()["requests"] == 2


@pytest.mark.parametrize("failure", [
    TimeoutError(), _error("server_error", 502), FakeResp(200), _ok(""),
    _ok('{"A":"part"}', "response.incomplete"), _ok('{"unknown":"label"}'),
    _ok('{"A":"one","A":"two"}'), _ok("not JSON"), _ok("a" * 48_001),
    _ok('```json\n{"A":"one","A":"two"}\n```'),
    _ok('```json\n```\n{"A":"heard"}\n```\n```'),
    _ok('```python\n{"A":"heard"}\n```'),
    _ok('```json\n{"A":"heard"}\n```\nextra text'),
    FakeResp(200, sse_lines=_sse([{"type": "error", "code": "unclassified"}])),
])
async def test_ambiguous_or_invalid_listener_does_not_retry(failure):
    item = _clip()
    client, wire = _client_and_wire(failure, _ok(), _ok())
    for _ in range(2):
        assert await client.chat([_user(item)], "", model=SOL) == "answer"
    assert len(wire) == 3 and not item.delivered
    assert "unavailable" in item.observation
    assert all("audio_url" not in json.dumps(main) for main in wire[1:])


async def test_cancellation_keeps_uncertain_checkpoint_and_blocks_replay():
    item = _clip()
    client, wire = _client_and_wire(_ok())
    client._read_stream = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await client.chat([_user(item)], "", model=SOL)
    assert item.in_flight and not item.delivered and len(wire) == 1
    assert "omitted" in listener.project(_user(item)["content"][0], True)[0]["text"]


async def test_native_ambiguous_failure_not_delivered_or_automatically_replayed():
    item = _clip()
    client, wire = _client_and_wire(TimeoutError(), _ok())
    with pytest.raises(LLMTransportError):
        await client.chat([_user(item)], "", model=listener.ASTRA)
    assert not item.delivered and item.in_flight
    await client.chat([_user(item)], "", model=listener.ASTRA)
    assert "input_audio" not in json.dumps(wire[1])


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("failure_kind", [
    "capacity", 500, 502, 503, 504, "edge-page", "503-timeout",
])
async def test_native_pre_acceptance_failure_releases_audio_for_outer_recovery(tools, failure_kind):
    if failure_kind == "capacity":
        failure = _capacity_error({"type": "response.created", "response": {}})
        expected_error = LLMCapacityError
    else:
        if failure_kind == "edge-page":
            failure = FakeResp(403, b"<html>gateway error</html>")
        elif failure_kind == "503-timeout":
            failure = FakeResp(503)
            failure.content.read = AsyncMock(side_effect=TimeoutError)
        else:
            failure = _error("server_error", failure_kind)
        expected_error = LLMTransportError
    item = _clip()
    messages = [_user(item)]
    client, wire = _client_and_wire(failure, _ok(), _ok())
    checkpoints, waits = [], []

    async def save():
        checkpoints.append((len(wire), item.in_flight, item.delivered))

    def on_wait(_, __, error):
        waits.append((len(wire), item.in_flight, type(error)))

    hook = checkpoint_hook.set(save)
    try:
        result = await generate_with_recovery(
            lambda: _chat(client, messages, tools, listener.ASTRA),
            policy=RecoveryPolicy(backoff_base=0, backoff_cap=0), on_wait=on_wait,
        )
        assert result == "answer"
        assert await _chat(client, messages, tools, listener.ASTRA) == "answer"
    finally:
        checkpoint_hook.reset(hook)
    assert waits == [(1, False, expected_error)]
    assert checkpoints == [(0, True, False), (1, False, False), (1, True, False), (2, False, True)]
    # The rejected POST and the successful POST each held one occurrence. Only
    # the successful attempt delivered it; subsequent requests omit the bytes.
    assert [json.dumps(w).count("data:audio/ogg;base64,YWJj") for w in wire] == [1, 1, 0]
    assert item.delivered and not item.prepared.data


@pytest.mark.parametrize("status", [202, 307])
async def test_opaque_non_error_status_is_not_proof_of_rejection(status):
    item = _clip()
    messages = [_user(item)]
    client, wire = _client_and_wire(FakeResp(status), _ok())
    with pytest.raises(LLMTransportError):
        await _chat(client, messages, False, listener.ASTRA)
    assert item.in_flight and not item.delivered
    assert await _chat(client, messages, False, listener.ASTRA) == "answer"
    assert [json.dumps(w).count("audio_url") for w in wire] == [1, 0]


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("output", [
    "text-delta", "text-done", "reasoning", "item", "terminal", "usage",
])
async def test_native_capacity_after_output_never_replays_audio(tools, output):
    events = {
        "text-delta": {"type": "response.output_text.delta", "delta": "partial"},
        "text-done": {"type": "response.output_text.done", "text": "partial"},
        "reasoning": {"type": "response.reasoning_summary_text.delta", "delta": "partial"},
        "item": {"type": "response.output_item.added", "output_index": 0,
                 "item": {"type": "function_call", "call_id": "call-1", "name": "sample"}},
    }
    if output == "terminal":
        failure = _capacity_error(output=[{"type": "message", "content": []}])
    elif output == "usage":
        failure = _capacity_error(usage={"input_tokens": 5, "output_tokens": 1})
    else:
        failure = _capacity_error(events[output])
    item = _clip()
    messages = [_user(item)]
    client, wire = _client_and_wire(failure, _ok())
    with pytest.raises(LLMCapacityError):
        await _chat(client, messages, tools, listener.ASTRA)
    assert item.in_flight and not item.delivered
    assert await _chat(client, messages, tools, listener.ASTRA) == "answer"
    assert [json.dumps(w).count("audio_url") for w in wire] == [1, 0]
    assert "Audio omitted" in json.dumps(wire[1])


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("code", ["audio_too_large", "context_length_exceeded"])
async def test_native_request_rejection_after_output_never_replays_audio(tools, code):
    failure = FakeResp(200, sse_lines=_sse([
        {"type": "response.output_text.delta", "delta": "partial"},
        {"type": "error", "code": code},
    ]))
    a, b = _clip(), _clip("B")
    messages = [_user(a, b)]
    client, wire = _client_and_wire(failure, _ok())
    with pytest.raises(LLMRequestError) as exc:
        await _chat(client, messages, tools, listener.ASTRA)
    assert exc.value.code == code and len(wire) == 1
    assert all(item.in_flight and not item.delivered for item in (a, b))
    assert await _chat(client, messages, tools, listener.ASTRA) == "answer"
    assert [json.dumps(w).count("audio_url") for w in wire] == [2, 0]


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("terminal", ["error", "response.failed"])
async def test_audio_stream_logs_error_identifiers_not_message(caplog, tools, terminal):
    error = {"type": "invalid_request_error", "code": "audio_too_large",
             "message": "private recording echoed here", "param": "private parameter"}
    payload = {"error": error}
    event = {"type": terminal, **(payload if terminal == "error" else {"response": payload})}
    client, wire = _client_and_wire(FakeResp(200, sse_lines=_sse([event])), _ok())
    await _chat(client, [_user(_clip())], tools, listener.ASTRA)
    assert "audio_url" in json.dumps(wire[0])
    assert any("Codex stream terminal failure" in line and "invalid_request_error" in line
               and "audio_too_large" in line for line in caplog.messages)
    assert "private" not in caplog.text


async def test_audio_error_does_not_render_free_text_in_identifier_fields(caplog):
    error = {"type": "private speech", "code": "audio_too_large"}
    client, _ = _client_and_wire(FakeResp(200, sse_lines=_sse([{"type": "error", "error": error}])),
                                 _ok())
    await client.chat([_user(_clip())], "", model=listener.ASTRA)
    assert "audio_too_large" in caplog.text and "private" not in caplog.text


@pytest.mark.parametrize("stream", [True, False])
async def test_size_rejection_reduces_once_preserving_paired_receipt(stream):
    event = {"type": "error", "code": "audio_too_large"}
    failure = FakeResp(200, sse_lines=_sse([event])) if stream else _error("audio_too_large")
    a, b = _clip(), _clip("B")
    client, wire = _client_and_wire(failure, _ok())
    await client.chat_with_tools([_user(a), *_tool(b)], "", [], model=listener.ASTRA)
    assert [json.dumps(w).count("audio_url") for w in wire] == [2, 1]
    assert wire[1]["input"][-1]["call_id"] == "call-9"
    assert b.delivered and not a.delivered and not a.in_flight
    assert listener.DROPPED in a.observation
    assert "audio_url" in wire[1]["input"][-1]["output"][-1]


async def test_second_size_failure_not_retried_and_context_overflow_is_distinct():
    a, b = _clip(), _clip("B")
    client, wire = _client_and_wire(_error("audio_too_large"), _error("audio_too_large"),
                                    _error("context_length_exceeded"))
    for code in ("audio_too_large", "context_length_exceeded"):
        with pytest.raises(LLMRequestError) as exc:
            await client.chat([_user(a, b)], "", model=listener.ASTRA)
        assert exc.value.code == code
    assert [json.dumps(w).count("audio_url") for w in wire] == [2, 1, 2]
    assert not a.in_flight and not b.in_flight


async def test_listener_size_rejection_can_only_resend_a_smaller_selection():
    a, b = _clip(), _clip("B")
    client, wire = _client_and_wire(_error("audio_too_large"), _ok('{"A":"yes"}'), _ok())
    await client.chat([_user(a, b)], "", model=SOL)
    assert [json.dumps(w).count("audio_url") for w in wire] == [2, 1, 0]
    assert a.delivered and "deferred" in b.observation
    client, wire = _client_and_wire(_error("audio_too_large"), _ok())
    await client.chat([_user(_clip())], "", model=SOL)
    assert [w["model"] for w in wire] == [listener.ASTRA, SOL]


async def test_request_limits_include_nested_occurrences_padding_and_exact_boundaries(monkeypatch):
    monkeypatch.setattr(listener, "INLINE_BYTES", len("data:audio/ogg;base64,YQ=="))
    monkeypatch.setattr(listener, "REQUEST_BYTES", 4)
    a, b = _clip(end=1200.5), _clip("B", data=b"x")
    c, d = _clip("C", data=b"abcd"), _clip("D", end=1200.50001)
    client, wire = _client_and_wire(_ok())
    messages = [_user(a), *_tool(c, d, a, b)]
    await client.chat(messages, "", model=listener.ASTRA)
    assert json.dumps(wire[0]).count("audio_url") == 2
    assert a.delivered and b.delivered and not c.delivered and not d.delivered
    assert "byte limit" in c.observation and "invalid duration" in d.observation
    assert listener.DROPPED in str(wire[0]["input"][0])
    assert not a.observation
    assert 36_000 < client._last_input_tokens < 37_000


async def test_actual_send_revalidates_final_body_and_rejects_untyped_audio(monkeypatch):
    item = _clip()
    part = listener.AudioPart(item)
    body: dict = {"instructions": "", "input": [{"output": [part]}], "model": listener.ASTRA}
    listener.fit(body)
    listener.validate_send(body)
    monkeypatch.setattr(listener, "REQUEST_BYTES", 2)
    with pytest.raises(LLMRequestError, match="service limits"):
        listener.validate_send(body)
    body["input"][0]["output"][0] = dict(part)
    with pytest.raises(LLMRequestError, match="Unexpected"):
        listener.validate_send(body)


async def test_context_defer_before_listener_and_restored_metadata_omitted(monkeypatch):
    a = _clip()
    monkeypatch.setattr(listener, "input_budget_floor_for_model", lambda model: 1)
    client, wire = _client_and_wire(_ok())
    messages = [_user(a), *_tool(dict(a)), {"role": "user", "content": [{"type": "audio"}]}]
    await client.chat(messages, "", model=SOL)
    assert "context limit" in a.observation
    assert "audio_url" not in json.dumps(wire) and json.dumps(wire).count("Audio omitted") == 2


async def test_route_disabled_and_rechecked_after_checkpoint():
    a = _clip()
    client, wire = _client_and_wire(_ok())
    client.audio_enabled = lambda: False
    await client.chat([_user(a)], "", model=SOL)
    assert "omitted" in json.dumps(wire) and not a.delivered
    client.audio_enabled = lambda: True

    async def disable():
        client.audio_enabled = lambda: False

    hook = checkpoint_hook.set(disable)
    try:
        with pytest.raises(LLMRequestError, match="route changed"):
            await client.chat([_user(a)], "", model=listener.ASTRA)
    finally:
        checkpoint_hook.reset(hook)
    assert not a.in_flight and not a.delivered and len(wire) == 1


async def test_listener_known_rejection_rotates_only_within_same_ready_pool():
    pool = MagicMock(spec=CodexAuthPool)
    pool.acquire = AsyncMock(side_effect=[("x", "a", 0), ("y", "b", 1), ("y", "b", 1)])
    pool.eligible_account_ids_snapshot.return_value = {"a", "b"}
    client, wire = _client_and_wire(_error("insufficient_quota", 429), _ok('{"A":"notes"}'),
                                    _ok(), auth=pool)
    item = _clip()
    await client.chat([_user(item)], "", model=SOL)
    assert [w["model"] for w in wire] == [listener.ASTRA, listener.ASTRA, SOL]
    assert item.delivered and pool.acquire.await_count == 3
    pool.mark_limited.assert_awaited_once_with(0)


def _stream_throttle(*preceding, **response_fields):
    return FakeResp(200, sse_lines=_sse([
        *preceding,
        {"type": "response.failed", "response": {
            "error": {"code": "rate_limit_exceeded", "headers": {"Retry-After": "99999"},
                      "message": "private recording echoed here"},
            **response_fields,
        }},
    ]))


@pytest.mark.parametrize("stream", [False, True], ids=["http", "sse"])
@pytest.mark.parametrize("route", ["native", "tools", "listener"])
async def test_clear_audio_throttle_uses_another_account_for_one_send(route, stream, caplog):
    pool = _mem_pool(2)
    await pool.set_active(0)
    item = _clip()
    refusal = (_stream_throttle({"type": "response.created", "response": {}},
                                {"type": "response.in_progress",
                                 "response": {"usage": None, "output": []}}) if stream
               else FakeResp(429, headers={"Retry-After": "99999"}))
    accounts = []
    client, wire = _client_and_wire(
        refusal, _ok('{"A":"notes"}' if route == "listener" else "answer"), _ok(),
        auth=pool, accounts=accounts,
    )
    model = SOL if route == "listener" else listener.ASTRA
    messages = [_user(item)]
    assert await _chat(client, messages, route == "tools", model) == "answer"
    assert item.delivered and not item.in_flight
    if route != "listener":
        assert await _chat(client, messages, route == "tools", model) == "answer"
    assert accounts == ["acct-0", "acct-1", "acct-0"]
    assert [json.dumps(w).count("data:audio/ogg;base64,YWJj") for w in wire] == [1, 1, 0]
    assert pool._manual_active_index == 0 and not pool.current.is_rate_limited()
    assert "private recording" not in caplog.text


@pytest.mark.parametrize("tools", [False, True])
async def test_untyped_event_before_answer_is_skipped(tools):
    client, wire = _client_and_wire(FakeResp(200, sse_lines=_sse([
        {"response": {}},
        {"type": "response.output_text.delta", "delta": "answer"},
        {"type": "response.completed", "response": {}},
    ])))
    assert await _chat(client, [_user(_clip())], tools, listener.ASTRA) == "answer"
    assert len(wire) == 1


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("output", ["delta", "usage", "input", "output", "item", "flat"])
async def test_throttle_after_output_never_replays_first_audio_send(tools, output, caplog):
    if output == "delta":
        failure = _stream_throttle({"type": "response.output_text.delta", "delta": "partial"})
    elif output == "usage":
        failure = _stream_throttle(usage={"input_tokens": 5, "output_tokens": 1})
    elif output == "flat":
        failure = FakeResp(200, sse_lines=_sse([
            {"type": "error", "code": "rate_limit_exceeded", "usage": {"input_tokens": 5}},
        ]))
    else:
        response = ({"output": [{"type": "message"}]} if output == "item"
                    else {"usage": {f"{output}_tokens": 5}})
        failure = _stream_throttle({"type": "response.in_progress", "response": response},
                                   {"type": "response.in_progress", "response": {}})
    item = _clip()
    messages = [_user(item)]
    client, wire = _client_and_wire(failure, _ok(), auth=_mem_pool(2))
    with pytest.raises(errors.LLMRateLimitError) as exc:
        await _chat(client, messages, tools, listener.ASTRA)
    assert isinstance(exc.value, errors.CodexThrottleError)
    assert len(wire) == 1 and item.in_flight and not item.delivered
    assert client.breaker._failure_count == 0
    assert "private recording" not in str(exc.value) + caplog.text
    assert await _chat(client, messages, tools, listener.ASTRA) == "answer"
    assert [json.dumps(w).count("audio_url") for w in wire] == [1, 0]
    assert "Audio omitted" in json.dumps(wire[1])


@pytest.mark.parametrize("kind", ["quota", "throttle", "body-timeout"])
async def test_terminal_http_429_releases_first_audio_send(kind):
    item = _clip()
    messages = [_user(item)]
    quota = kind == "quota"
    refusal = _error("insufficient_quota", 429) if quota else FakeResp(429)
    refusal.headers["Retry-After"] = "99999"
    if kind == "body-timeout":
        refusal.content.read = AsyncMock(side_effect=TimeoutError)
    client, wire = _client_and_wire(refusal, _ok())
    with pytest.raises(errors.LLMRateLimitError) as exc:
        await _chat(client, messages, False, listener.ASTRA)
    assert len(wire) == 1 and not item.in_flight and not item.delivered
    assert client.auth.limited is quota
    assert client.breaker._failure_count == int(quota)
    expected = errors.LLMRateLimitError if quota else errors.CodexThrottleError
    assert type(exc.value) is expected
    assert await _chat(client, messages, False, listener.ASTRA) == "answer"
    assert [json.dumps(w).count("audio_url") for w in wire] == [1, 1]
    assert item.delivered and not item.in_flight


async def test_no_ready_listener_account_and_no_disclosure_to_retired_client():
    pool = MagicMock(spec=CodexAuthPool)
    pool.acquire = AsyncMock(return_value=("x", "a", 0))
    pool.eligible_account_ids_snapshot.return_value = set()
    client, wire = _client_and_wire(_ok(), auth=pool)
    item = _clip()
    await client.chat([_user(item)], "", model=SOL)
    assert not item.in_flight and not item.delivered
    assert len(wire) == 1 and wire[0]["model"] == SOL
    assert "unavailable" in json.dumps(wire) and "audio_url" not in json.dumps(wire)

    client, wire = _client_and_wire(_ok('{"A":"private words"}'))
    item = _clip()

    async def retire():
        if item.delivered:
            client.audio_enabled = lambda: False

    hook = checkpoint_hook.set(retire)
    try:
        with pytest.raises(LLMRequestError, match="route changed after listening"):
            await client.chat([_user(item)], "", model=SOL)
    finally:
        checkpoint_hook.reset(hook)
    assert item.observation == "private words" and len(wire) == 1
    assert "private words" not in str(listener.project(_user(item)["content"][0], None))


async def test_caption_receipt_dedup_and_ordinary_string_output():
    a, b = _clip(), _clip("B")
    msg = _user(a)
    msg["content"].insert(0, {"type": "text", "text": f"Compare. {a.receipt}"})
    tool = _tool(b)
    tool[1]["content"][0]["content"] = f"ok. {b.receipt}"
    tool[1]["content"].append({"type": "tool_result", "tool_use_id": "x", "content": "ok"})
    client, wire = _client_and_wire(_ok())
    await client.chat_with_tools([msg, *tool], "", [], model=listener.ASTRA)
    assert wire[0]["input"][-1]["output"] == "ok"
    assert json.dumps(wire).count(a.receipt) == json.dumps(wire).count(b.receipt) == 1


async def test_simultaneous_claim_rejected_and_no_reduction_without_audio():
    part = listener.AudioPart(_clip())
    await listener.flight([part], True)
    with pytest.raises(LLMRequestError, match="pending"):
        await listener.flight([part], True)
    assert not listener.reduce_once({"input": []})


@pytest.mark.parametrize("tools", [True, False])
@pytest.mark.parametrize("failure", ["timeout", "empty", "http", "stream"])
async def test_retained_audio_survives_inner_retries_and_expires_at_turn_end(tools, failure):
    error = {
        "timeout": TimeoutError(), "empty": _ok(""), "http": _error("server_error", 503),
        "stream": FakeResp(200, sse_lines=_sse([{"type": "error", "code": "other"}])),
    }[failure]
    client, wire = _client_and_wire(_ok(), error, _ok(), _ok())
    item = _clip(voice=True)
    messages = [_user(item)]
    before = request_bytes_bound(messages)
    async with audio_turn():
        await _chat(client, messages, tools, listener.ASTRA)
        assert item.delivered and not item.in_flight and not item.prepared.data
        assert item.media == b"abc" and audio_tokens(messages) == 128 + 60
        # The receipt's JSON boolean changed from false to true.
        assert request_bytes_bound(messages) == before - 1
        async with audio_turn():
            assert not item.media and audio_tokens(messages) == 0
        assert await _chat(client, messages, tools, listener.ASTRA) == "answer"
        assert wire[0] == wire[1] == wire[2]
        assert "data:audio/ogg;base64,YWJj" in json.dumps(wire[2])
    assert not item.media and not audio_tokens(messages)
    async with audio_turn():
        await _chat(client, messages, tools, listener.ASTRA)
    assert listener.HEARD in json.dumps(wire[3]) and "audio_url" not in json.dumps(wire[3])


async def test_mixed_ambiguous_first_delivery_only_blocks_the_new_part():
    old, new = _clip(), _clip("B", data=b"xyz")
    messages = [_user(old)]
    client, wire = _client_and_wire(_ok(), TimeoutError(), _ok())
    async with audio_turn():
        await client.chat(messages, "", model=listener.ASTRA)
        messages.extend(_tool(new))
        with pytest.raises(LLMTransportError):
            await client.chat(messages, "", model=listener.ASTRA)
        assert new.in_flight and not old.in_flight
        await client.chat(messages, "", model=listener.ASTRA)
        assert wire[0]["input"][0] == wire[1]["input"][0] == wire[2]["input"][0]
        assert [json.dumps(w).count("audio_url") for w in wire] == [1, 2, 1]
        assert "Audio omitted" in wire[2]["input"][-1]["output"]


@pytest.mark.parametrize("limit", ["bytes", "context", "server"])
async def test_oldest_first_eviction_keeps_newest_tool_output(monkeypatch, limit):
    old = _clip("old", data=b"a", end=100.0)
    middle = _clip("middle", data=b"bb", end=100.0)
    new = _clip("new", data=b"ccc", end=100.0)
    messages = [_user(old, middle)]
    responses = [_ok(), _ok(), _ok()]
    if limit == "server":
        responses.insert(1, _error("audio_too_large"))
    client, wire = _client_and_wire(*responses)
    async with audio_turn():
        await _chat(client, messages, True, listener.ASTRA)
        assert old.media and middle.media
        messages.extend(_tool(new))
        snapshot = None
        if limit == "bytes":
            monkeypatch.setattr(listener, "REQUEST_BYTES", 5)
        elif limit == "context":
            snapshot = resolve_context_budget(
                listener.ASTRA, observed_clamp=estimate_request_tokens(0) + 7000,
                density_milli=1500,
            )
        with audio_budget(snapshot):
            await _chat(client, messages, True, listener.ASTRA)
        assert not old.media and old.delivered and not old.observation
        assert middle.media and new.media and new.delivered
        assert audio_tokens(messages) == 2 * (128 + 2955)
        assert listener.DROPPED in json.dumps(wire[-1]["input"][0])
        assert "base64,YQ==" not in json.dumps(wire[-1])
        assert "base64,YmI=" in json.dumps(wire[-1])
        assert "base64,Y2Nj" in json.dumps(wire[-1]["input"][-1])
        await _chat(client, messages, True, listener.ASTRA)
        assert listener.HEARD in json.dumps(wire[-1])
        assert wire[-2]["input"][-1] == wire[-1]["input"][-1]


async def test_multiple_windows_can_exceed_twenty_minutes_together_but_not_individually():
    a, b = _clip(end=1200.41), _clip("B", end=35.1)
    client, wire = _client_and_wire(_ok(), _ok())
    async with audio_turn():
        await _chat(client, _tool(a), True, listener.ASTRA)
        await _chat(client, [*_tool(a), _user(b)], True, listener.ASTRA)
        assert wire[0]["input"] == wire[1]["input"][:2]
        assert json.dumps(wire[1]).count("audio_url") == 2


async def test_revalidate_context_at_send_and_listener_uses_its_own_budget():
    a = _clip()
    part = listener.AudioPart(a)
    body = {"model": listener.ASTRA, "instructions": "", "input": [{"content": [part]}]}
    listener.fit(body)
    client, wire = _client_and_wire(_ok('{"A":"quiet"}'), _ok(), _ok())
    async with audio_turn():
        with audio_budget(resolve_context_budget(SOL, observed_clamp=1)):
            with pytest.raises(LLMRequestError, match="context limit"):
                listener.validate_send(body)
            for _ in range(2):
                await _chat(client, [_user(a)], True, SOL)
            assert not a.media and a.observation == "quiet"
            assert wire[1] == wire[2] and "audio_url" not in json.dumps(wire[1])
            assert "quiet" in json.dumps(wire[1])


async def test_delegated_batch_still_admits_first_clip_under_byte_pressure(monkeypatch):
    monkeypatch.setattr(listener, "REQUEST_BYTES", 3)
    a, b = _clip(), _clip("B", data=b"xy")
    client, wire = _client_and_wire(_ok('{"A":"quiet"}'), _ok())
    async with audio_turn():
        await _chat(client, [_user(a, b)], True, SOL)
        assert a.delivered and not a.media and not b.delivered
        assert "byte limit" in b.observation and "base64,YWJj" in json.dumps(wire[0])
        assert "audio_url" not in json.dumps(wire[1]) and "quiet" in json.dumps(wire[1])


@pytest.mark.parametrize("emergency", [False, True])
async def test_compacting_old_tool_cycle_keeps_only_paired_receipt_and_private_handle(emergency):
    item = _clip()
    pair = _tool(item)
    pair[0]["content"].append({"type": "tool_use", "name": "other", "input": {}, "id": "x"})
    pair[1]["content"].append({"type": "tool_result", "tool_use_id": "x", "content": "x" * 5000})
    pair[1]["content"].append({"type": "text", "text": "unrelated output"})
    messages = [{"role": "user", "content": "question"}, *pair]
    client, wire = _client_and_wire(_ok(), _ok(), _ok())
    async with audio_turn():
        await _chat(client, messages, True, listener.ASTRA)
        for i in range(3):
            messages.extend([
                {"role": "assistant", "content": [
                    {"type": "tool_use", "name": "other", "input": {}, "id": str(i)},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": str(i), "content": "y" * 1500},
                ]},
            ])
        if emergency:
            compacted, report = emergency_compress_for_window(messages, target_chars=1600)
            assert report["fits"] and report["iterations_summarized"]
        else:
            compacted, count = compress_tool_context(
                messages, max_context_chars=1600, keep_recent=1,
            )
            assert count == 3
        settled_call_ids(compacted)
        text = json.dumps(compacted)
        assert item.receipt in text and "truncated manifest" not in text and "audio_url" not in text
        assert "YWJj" not in text and not item.prepared.data and audio_tokens(compacted)
        await _chat(client, compacted, True, listener.ASTRA)
        output = next(row for row in wire[1]["input"] if row.get("type") == "function_call_output")
        assert output["call_id"] == "call-9" and "base64,YWJj" in json.dumps(output)
    await _chat(client, compacted, True, listener.ASTRA)
    assert "audio_url" not in json.dumps(wire[2])
