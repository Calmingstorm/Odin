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


async def test_partial_text_cut_by_the_filter_is_not_a_clean_reply():
    stream = [event({"content": "partial"}), event(finish="content_filter")]
    client, _ = _client([Response(sse(stream))])
    with pytest.raises(LLMIncompleteResponseError) as caught:
        await client.chat_with_tools(MESSAGES, "system", [])
    assert caught.value.partial_text == "partial" and not is_content_refusal(caught.value)


async def test_a_plain_text_reply_is_unchanged():
    stream = [event({"content": "hello"}), event(finish="stop")]
    client, _ = _client([Response(sse(stream))])
    result = await client.chat_with_tools(MESSAGES, "system", [])
    assert (result.text, result.stop_reason) == ("hello", "end_turn")
