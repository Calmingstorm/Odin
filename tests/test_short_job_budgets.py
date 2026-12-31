"""Exercise short jobs through the real callbacks, stopping at the transport."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.learning.reflector import ConversationReflector
from src.llm.auxiliary import AuxiliaryLLMClient
from src.llm.ollama import OllamaClient
from src.llm.openai_compatible import DeepSeekClient, OpenAICompatibleClient
from src.sessions.manager import SEGMENT_HARD_CHARS, SEGMENT_TRUNCATION_MARKER, SessionManager
from tests.test_llm_gateway import _cfg, _gw
from tests.test_scheduled_events import _channel, _handlers


def _reply(text):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}


@pytest.mark.parametrize("fallback", [False, True])
async def test_summary_survives_thinking_and_stays_bounded(tmp_path, fallback):
    main = OllamaClient(max_tokens=5000)
    main._request_with_retry = AsyncMock(return_value={"message": {"content": "Summary. " * 900}})
    gateway = _gw(_cfg("ollama"), ollama=main)
    if fallback:
        profile = SimpleNamespace(total_window_tokens=65536, max_output_tokens=7000)
        helper = OpenAICompatibleClient("test", "other", model_profiles={"helper": profile})
        helper._request_with_retry = AsyncMock(side_effect=RuntimeError("offline"))
        gateway.auxiliary_llm_client = AuxiliaryLLMClient(
            helper, main, provider="compat", model="helper",
        )
    sessions = gateway.sessions = SessionManager(
        max_history=1000, max_age_hours=24, persist_dir=str(tmp_path), token_budget=1,
    )
    gateway.wire_callbacks()
    for i in range(25):
        sessions.add_message("chat", "user", f"message {i} " * 80)
    await sessions.get_history_with_compaction("chat")
    if fallback:
        assert helper._request_with_retry.await_args.args[0]["max_tokens"] == 7000
    assert main._request_with_retry.await_args.args[0]["options"]["num_predict"] == 5000
    stored = sessions.get("chat").summary_segments[-1]["summary"]
    assert stored.startswith("Summary.") and stored.endswith(SEGMENT_TRUNCATION_MARKER)
    assert len(stored) <= SEGMENT_HARD_CHARS


@pytest.mark.parametrize("method", ["set_text_fn", "set_consolidation_fn"])
async def test_lesson_json_and_model_window(method):
    profile = SimpleNamespace(total_window_tokens=6000, max_output_tokens=5500)
    client = OpenAICompatibleClient("test", "other", openrouter_routing=SimpleNamespace(
        catalogue_profiles={"selected": profile},
    ))
    lesson = '[{"category":"fact","key":"color","content":"Blue."}]'
    client._request_with_retry = AsyncMock(return_value=_reply(lesson))
    aux = AuxiliaryLLMClient(client, None, provider="compat", model="selected")
    gateway = _gw(_cfg("ollama"), ollama=OllamaClient(), aux=aux)
    gateway.wire_callbacks()
    callback = getattr(gateway.reflector, method).call_args.args[0]
    assert await callback([{"role": "user", "content": "x" * 5000}], "sys") == lesson
    assert ConversationReflector._parse_entries(lesson)[0]["content"] == "Blue."
    body = client._request_with_retry.await_args.args[0]
    assert body["model"] == "selected" and 2000 < body["max_tokens"] <= 4000


async def test_digest_allows_thinking_and_keeps_the_last_finding():
    client = OpenAICompatibleClient("test", "model")
    summary = "Healthy. " * 300 + "Last check failed."
    client._request_with_retry = AsyncMock(return_value=_reply(summary))
    channel = _channel()
    handler = _handlers(
        get_channel=lambda _: channel, llm_gateway=SimpleNamespace(active_client=client),
    )
    await handler._on_scheduled_digest({"id": "daily", "channel_id": "1"})
    assert client._request_with_retry.await_args.args[0]["max_tokens"] == 4096
    posted = "".join(call.args[0] for call in channel.send.await_args_list)
    prefix = "**Daily Infrastructure Digest**\n\n"
    assert posted == prefix + summary


@pytest.mark.parametrize("deepseek", [True, False])
async def test_compatible_probe_keeps_existing_limit(deepseek):
    client = DeepSeekClient("test") if deepseek else OpenAICompatibleClient("test", "model")
    client._request_with_retry = AsyncMock(return_value=_reply("ok"))
    assert await _gw()._probe_aux(client) is None
    assert client._request_with_retry.await_args.args[0]["max_tokens"] == (1024 if deepseek else 1)


async def test_large_window_summary_has_the_full_reasoning_allowance():
    profile = SimpleNamespace(total_window_tokens=128_000, max_output_tokens=32_768)
    client = OpenAICompatibleClient("test", "main", model_profiles={"main": profile})
    client._request_with_retry = AsyncMock(return_value=_reply("All complete."))
    gateway = _gw(_cfg("compat"), kimi=client)
    gateway.wire_callbacks()
    callback = gateway.sessions.set_compaction_fn.call_args.args[0]
    assert await callback([{"role": "user", "content": "x" * 15_000}], "sys") == "All complete."
    assert client._request_with_retry.await_args.args[0]["max_tokens"] == 1500 + 24_576


@pytest.mark.parametrize("length", [81_000, 100_000])
async def test_long_chat_never_loses_the_original_summary_budget(length):
    client = OllamaClient(num_ctx=32_768)
    client._request_with_retry = AsyncMock(return_value={"message": {"content": "OK"}})
    gateway = _gw(_cfg("ollama"), ollama=client)
    gateway.wire_callbacks()
    callback = gateway.sessions.set_compaction_fn.call_args.args[0]
    await callback([{"role": "user", "content": "x" * length}], "sys")
    assert client._request_with_retry.await_args.args[0]["options"]["num_predict"] == 1500


async def test_short_job_respects_small_ollama_window():
    client = OllamaClient(num_ctx=4096)
    client._request_with_retry = AsyncMock(return_value={"message": {"content": "OK"}})
    gateway = _gw(_cfg("ollama"), ollama=client)
    gateway.wire_callbacks()
    callback = gateway.sessions.set_compaction_fn.call_args.args[0]
    assert await callback([{"role": "user", "content": "x" * 5000}], "sys") == "OK"
    assert 1500 < client._request_with_retry.await_args.args[0]["options"]["num_predict"] <= 2096
