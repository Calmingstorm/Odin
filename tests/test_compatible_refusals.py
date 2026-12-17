"""#825: the OpenAI-compatible adapter treats a content refusal as final.

A refusal is sent once, never counts against the client breaker, reaches the
user as the neutral refusal sentence, and a filtered finish is not a clean
completion. Transport failures and ordinary empty replies keep their handling.
"""
from __future__ import annotations

import json

import pytest

from src.error_presentation import LLM_REFUSED_TEXT, user_facing_llm_failure
from src.llm.errors import (
    LLMIncompleteResponseError,
    LLMRequestError,
    LLMTransportError,
    is_content_refusal,
)
from src.llm.openai_compatible import OpenAICompatibleClient
from tests.test_compatible_streaming import Response, event, install, sse

MESSAGES = [{"role": "user", "content": "hi"}]


class ErrorResponse:
    def __init__(self, status, body):
        self.status = status
        self.headers = {"Content-Type": "application/json"}
        self._body = json.dumps(body)

    async def text(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


def _client(responses, retries=1):
    client = OpenAICompatibleClient("key", "model", provider_name="compat", max_retries=retries)
    sent = install(client, responses)
    return client, sent


REFUSAL_ERROR = {"error": {"type": "invalid_request_error", "code": "content_policy_violation"}}


async def test_a_streamed_refusal_is_sent_once_and_is_final():
    client, sent = _client([Response(sse([REFUSAL_ERROR], done=False))] * 2)
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert not isinstance(caught.value, LLMTransportError)
    assert caught.value.code == "content_policy_violation" and is_content_refusal(caught.value)
    assert len(sent) == 1 and client.breaker.state == "closed"
    assert user_facing_llm_failure(caught.value) == LLM_REFUSED_TEXT


async def test_a_refusal_in_an_error_event_is_final():
    wire = b"event: error\r\ndata: " + json.dumps(REFUSAL_ERROR).encode() + b"\r\n\r\n"
    client, sent = _client([Response(wire)] * 2)
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert is_content_refusal(caught.value) and len(sent) == 1


async def test_an_error_event_without_a_refusal_is_still_retried_as_transport():
    wire = b"event: error\r\ndata: {\"error\": {\"code\": \"server_error\"}}\r\n\r\n"
    client, sent = _client([Response(wire)] * 2)
    with pytest.raises(LLMTransportError):
        await client.chat_with_tools(MESSAGES, "system", [])
    assert len(sent) == 2


async def test_a_structured_http_400_refusal_keeps_its_code():
    client, sent = _client([ErrorResponse(400, REFUSAL_ERROR)])
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert caught.value.code == "content_policy_violation"
    assert user_facing_llm_failure(caught.value) == LLM_REFUSED_TEXT
    assert client.breaker.state == "closed" and len(sent) == 1


async def test_an_http_400_without_a_refusal_is_unchanged():
    client, _ = _client([ErrorResponse(400, {"error": {"code": "invalid_model"}})])
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert caught.value.code is None and not is_content_refusal(caught.value)


@pytest.mark.parametrize("stream, code", [
    ([event({"refusal": "No."}), event(finish="stop")], "refusal"),
    ([event({"content": ""}), event(finish="content_filter")], "content_filter"),
])
async def test_a_refusal_only_or_filtered_empty_reply_is_a_refusal(stream, code):
    for allow in (False, True):
        client, sent = _client([Response(sse(stream))] * 2)
        with pytest.raises(LLMRequestError) as caught:
            await client.chat_with_tools(
                MESSAGES, "system", [], **({"allow_empty_reply": True} if allow else {}))
        assert caught.value.code == code and is_content_refusal(caught.value)
        assert len(sent) == 1


async def test_partial_text_cut_by_the_filter_is_an_incomplete_reply():
    # As the Codex client: the text and its accounting are kept, no call runs, and
    # chat, loops and agents show it with the cut-off notice.
    stream = [
        event({"content": "partial"}),
        event({"tool_calls": [{"index": 0, "id": "c1", "function": {
            "name": "run_command", "arguments": "{}"}}]}),
        event(finish="content_filter"),
        {"choices": [], "usage": {"prompt_tokens": 80, "completion_tokens": 7}},
    ]
    client, _ = _client([Response(sse(stream))])
    result = await client.chat_with_tools(MESSAGES, "system", [])
    assert (result.text, result.tool_calls, result.stop_reason) == ("partial", [], "incomplete")
    assert (result.server_input_tokens, result.provenance_provider) == (80, "compat")


async def test_the_direct_lane_reports_a_filtered_partial_as_incomplete():
    stream = [event({"content": "partial"}), event(finish="content_filter")]
    client, _ = _client([Response(sse(stream))])
    with pytest.raises(LLMIncompleteResponseError) as caught:
        await client.chat(MESSAGES, "system")
    assert caught.value.partial_text == "partial" and not is_content_refusal(caught.value)


async def test_filtered_tool_calls_without_text_are_a_refusal():
    stream = [
        event({"tool_calls": [{"index": 0, "id": "c1", "function": {
            "name": "run_command", "arguments": "{}"}}]}),
        event(finish="content_filter"),
    ]
    client, _ = _client([Response(sse(stream))])
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert caught.value.code == "content_filter"


async def test_a_flat_error_object_with_a_refusal_code_is_final():
    flat = {"type": "error", "code": "content_policy_violation", "message": "No."}
    client, sent = _client([Response(sse([flat], done=False))] * 2)
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert is_content_refusal(caught.value)
    assert len(sent) == 1 and client.breaker.state == "closed"


async def test_an_upstream_refusal_in_a_400_is_not_a_streaming_problem():
    body = {"error": {"code": "content_policy_violation",
                      "message": "Upstream provider refused this prompt"}}
    client, _ = _client([ErrorResponse(400, body)])
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert caught.value.code == "content_policy_violation"


async def test_an_upstream_error_in_a_400_is_not_a_streaming_problem():
    body = {"error": {"code": "bad_request", "message": "Upstream provider error"}}
    client, _ = _client([ErrorResponse(400, body)])
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert caught.value.code != "streaming_not_supported"


async def test_a_real_streaming_rejection_is_still_reported():
    body = {"error": {"message": "stream_options is not supported"}}
    client, _ = _client([ErrorResponse(400, body)])
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert caught.value.code == "streaming_not_supported"


@pytest.mark.parametrize("status", [400, 429])
async def test_a_flat_http_refusal_object_is_final(status):
    body = {"type": "invalid_request_error", "code": "content_policy_violation", "message": "No"}
    client, sent = _client([ErrorResponse(status, body)] * 3, retries=2)
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert caught.value.code == "content_policy_violation"
    assert len(sent) == 1 and client.breaker.state == "closed"


async def test_a_responses_style_failed_event_with_a_refusal_is_final():
    failed = {"response": {"error": {"code": "content_policy_violation", "message": "No"}}}
    wire = b"event: response.failed\r\ndata: " + json.dumps(failed).encode() + b"\r\n\r\n"
    client, sent = _client([Response(wire)] * 2)
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert is_content_refusal(caught.value)
    assert len(sent) == 1 and client.breaker.state == "closed"


@pytest.mark.parametrize("payload", [
    {"type": "invalid_request_error", "code": "content_policy_violation", "message": "No"},
    {"code": "content_policy_violation", "message": "No"},
    {"response": {"error": {"code": "content_policy_violation", "message": "No"}}},
])
@pytest.mark.parametrize("after_a_call", [False, True])
async def test_an_unnamed_refusal_payload_is_final_wherever_it_arrives(payload, after_a_call):
    events = []
    if after_a_call:
        events = [
            event({"tool_calls": [{"index": 0, "id": "c1", "function": {
                "name": "run_command", "arguments": "{}"}}]}),
            event(finish="tool_calls"),
        ]
    client, sent = _client([Response(sse([*events, payload]))] * 2)
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert is_content_refusal(caught.value)
    assert len(sent) == 1 and client.breaker.state == "closed"


@pytest.mark.parametrize("payload", [
    {"type": "error", "code": "content_policy_violation", "choices": []},
    {"type": "response.failed", "code": "content_policy_violation", "choices": []},
    {"response": {"error": {"code": "content_policy_violation"}}, "choices": []},
    {"type": "error", "code": "content_policy_violation", "choices": [], "error": None},
    {"response": {"error": {"code": "content_policy_violation"}}, "error": None},
])
async def test_a_refusal_with_an_empty_choices_list_is_still_final(payload):
    events = [
        event({"tool_calls": [{"index": 0, "id": "c1", "function": {
            "name": "run_command", "arguments": "{}"}}]}),
        event(finish="tool_calls"),
        payload,
    ]
    client, sent = _client([Response(sse(events))] * 2)
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert is_content_refusal(caught.value) and len(sent) == 1


@pytest.mark.parametrize("payload", [
    {"type": "error", "code": "server_error", "choices": [], "error": None},
    {"type": "response.failed", "response": {"error": {"code": "server_error"}}, "error": None},
    {"response": {"status": "failed"}, "choices": [], "error": None},
    {"code": "server_error", "choices": [], "error": None},
])
async def test_a_failure_event_with_a_null_error_field_releases_no_call(payload):
    # An explicit failure outranks the null error field: the call is never released.
    events = [
        event({"tool_calls": [{"index": 0, "id": "c1", "function": {
            "name": "run_command", "arguments": "{}"}}]}),
        event(finish="tool_calls"),
        payload,
    ]
    client, sent = _client([Response(sse(events))] * 2)
    with pytest.raises(LLMTransportError):
        await client.chat_with_tools(MESSAGES, "system", [])
    assert len(sent) == 2


@pytest.mark.parametrize("kind", ["content_policy_violation", "refusal", "content_filter"])
async def test_a_refusal_type_with_a_null_error_field_is_final(kind):
    # Re-review of PR #850: the refusal is named only by its type, beside empty choices.
    events = [
        event({"tool_calls": [{"index": 0, "id": "c1", "function": {
            "name": "run_command", "arguments": "{}"}}]}),
        event(finish="tool_calls"),
        {"type": kind, "choices": [], "error": None},
    ]
    client, sent = _client([Response(sse(events))] * 2)
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert is_content_refusal(caught.value) and len(sent) == 1


@pytest.mark.parametrize("payload", [
    {"type": "failed", "choices": [], "error": None},
    {"status": "failed", "choices": [], "error": None},
])
async def test_a_failed_type_or_status_with_a_null_error_field_releases_no_call(payload):
    events = [
        event({"tool_calls": [{"index": 0, "id": "c1", "function": {
            "name": "run_command", "arguments": "{}"}}]}),
        event(finish="tool_calls"),
        payload,
    ]
    client, sent = _client([Response(sse(events))] * 2)
    with pytest.raises(LLMTransportError):
        await client.chat_with_tools(MESSAGES, "system", [])
    assert len(sent) == 2


async def test_a_plain_chunk_with_ids_and_a_null_error_field_is_normal():
    stream = [
        event({"content": "hello"}, id="c-1", object="chat.completion.chunk", model="m",
              error=None),
        event(finish="stop", id="c-1", object="chat.completion.chunk", model="m", error=None),
    ]
    client, sent = _client([Response(sse(stream))] * 2)
    result = await client.chat_with_tools(MESSAGES, "system", [])
    assert (result.text, result.stop_reason) == ("hello", "end_turn") and len(sent) == 1


async def test_a_typed_policy_refusal_with_a_null_error_field_is_final():
    events = [
        event({"tool_calls": [{"index": 0, "id": "c1", "function": {
            "name": "run_command", "arguments": "{}"}}]}),
        event(finish="tool_calls"),
        {"type": "invalid_request_error", "code": "content_policy_violation", "choices": [],
         "error": None},
    ]
    client, sent = _client([Response(sse(events))] * 2)
    with pytest.raises(LLMRequestError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert is_content_refusal(caught.value) and len(sent) == 1


async def test_a_usage_chunk_with_a_null_error_field_is_a_normal_chunk():
    # Some gateways send "error": null on ordinary chunks; that is not an error.
    stream = [
        event({"content": "hello"}), event(finish="stop"),
        {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1}, "error": None},
    ]
    client, sent = _client([Response(sse(stream))] * 2)
    result = await client.chat_with_tools(MESSAGES, "system", [])
    assert (result.text, result.stop_reason) == ("hello", "end_turn") and len(sent) == 1


async def test_a_plain_text_reply_is_unchanged():
    stream = [event({"content": "hello"}), event(finish="stop")]
    client, _ = _client([Response(sse(stream))])
    result = await client.chat_with_tools(MESSAGES, "system", [])
    assert (result.text, result.stop_reason) == ("hello", "end_turn")
