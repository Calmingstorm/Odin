"""Offline user, tool, MCP and agent audio handoffs. No external requests."""

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import audio
from src.agents.image_retention import request_bytes_bound
from src.agents.manager import AgentInfo, _run_agent
from src.audio import delivery, listener, store
from src.audio.prepare import Prepared
from src.discord.housekeeping import Housekeeping
from src.discord.mcp_dispatch import dispatch_mcp_tool
from src.llm.openai_codex import CodexChatClient
from src.tools.mcp.outcomes import MCPToolOutcome
from src.tools.media_result import BinaryAttachment
from src.tools.result_validator import ToolResult
from tests.fakes import FakeLLM, FakeMessage, make_bot, text_response, tool_call_response

DATA = b"synthetic-audio-sentinel"
SCOPE = {"user_id": "user", "channel_id": "channel", "credential": ""}
pytestmark = pytest.mark.usefixtures("audio_worker_available")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(store, "_store", None)
    monkeypatch.setattr(store, "_live_retention", None)


@pytest.fixture
def decoder(monkeypatch):
    async def decode(data, **kwargs):
        if data == b"bad":
            raise ValueError("bad audio")
        return Prepared(data=data, media_type="audio/wav", start_s=0.0, end_s=1.5,
                        total_s=2.0, conversion="test conversion", deferred=True)

    mock = AsyncMock(side_effect=decode)
    monkeypatch.setattr("src.audio.prepare.prepare", mock)
    return mock


async def test_voice_receipt_scoped_original_and_active_checkpoint(tmp_path, decoder):
    ttl = [120]
    store.configure_audio_store(tmp_path, live_retention=lambda: ttl[0])
    kwargs = dict(SCOPE, message_id="msg", index=2, filename="private/voice.ogg?signature",
                  media_type="audio/ogg; codecs=opus", voice=True, question="private caption")
    block = await audio.upload(DATA, **kwargs)
    item = block["audio"]
    assert item.owner == "user" and item.voice and item.prepared.data == DATA
    assert "Voice note: voice.ogg" in item.receipt and "message=msg; item=2" in item.receipt
    assert "deferred to 2.0s" in item.receipt and "start_s=1.5" in item.receipt
    assert copy.deepcopy(block)["audio"] is item
    assert item.key and not item.delivered
    assert store.read_clip(item["clip"], **SCOPE) == (DATA, "voice.ogg", "audio/ogg")
    store.authorize_clip(item["clip"], **SCOPE, expected_sha256=hashlib.sha256(DATA).hexdigest())
    for changed in ({"expected_sha256": "0" * 64}, {"credential": "web"}):
        with pytest.raises(ValueError, match="reattach"):
            scope = {**SCOPE, "expected_sha256": item["sha256"], **changed}
            store.authorize_clip(item["clip"], **scope)
    item.observation = "private notes"
    item.delivered = True
    rendered = json.dumps(block)
    assert all(secret not in rendered for secret in (DATA.decode(), "signature", "private"))
    restored = audio.AudioEvidence.from_checkpoint(json.loads(rendered)["audio"],
        owner=item.owner, question=item.question, observation=item.observation)
    assert restored.delivered and restored.observation == item.observation
    assert not restored.prepared.data
    ttl[0] = 0
    with pytest.raises(ValueError):
        store.read_clip(item["clip"], **SCOPE)
    assert store.sweep_audio_store() == 1
    one_turn = await audio.upload(DATA, **kwargs)
    assert "one turn only" in one_turn["text"] and not one_turn["audio"]["clip"]
    with pytest.raises(ValueError, match="50 MiB"):
        await audio.upload(bytes(50 * 1024 * 1024 + 1), **kwargs)
    assert decoder.await_count == 2


async def test_fingerprint_range_guard_and_retry_binding(decoder):
    item = await audio.evidence(DATA, question="tempo?")
    assert item.fingerprint == (await audio.evidence(DATA, question="tempo?")).fingerprint
    assert item.fingerprint != (await audio.evidence(DATA, question="other?")).fingerprint
    assert item.fingerprint != (await audio.evidence(DATA + b"new", question="tempo?")).fingerprint
    with pytest.raises(ValueError, match="source changed"):
        await audio.evidence(DATA + b"new", expected_sha256=item["sha256"])
    assert decoder.await_count == 4
    hook = AsyncMock()
    binding = audio.checkpoint_hook.set(hook)
    try:
        await audio.checkpoint_if_active()
    finally:
        audio.checkpoint_hook.reset(binding)
    await audio.checkpoint_if_active()
    hook.assert_awaited_once()


def mixed(status="ok"):
    return MCPToolOutcome(status, "ordered item text", "fixture", "listen", attachments=(
        BinaryAttachment(2, "audio", "audio/wav", DATA),
        BinaryAttachment(3, "resource", "audio/wav", b"not promoted"),
        BinaryAttachment(4, "audio", "audio/wav", b"bad"),
        BinaryAttachment(5, "audio", "audio/wav", DATA + b"two"),
    ))


@pytest.mark.parametrize("status", ["ok", "failed", "uncertain"])
async def test_mcp_sources_scoped_status_and_consumer_gate(status, decoder):
    manager = SimpleNamespace(execute=AsyncMock(return_value=mixed(status)))
    raw = await dispatch_mcp_tool(manager, "mcp_fixture_listen", {})
    assert len(raw.attachments) == 4 and len(raw.audio_sources) == 3
    for client in (None, "compat", SimpleNamespace(provider_name="ollama", model="gpt-6.3-astra")):
        disabled = await delivery.for_model(raw, client, "user")
        assert not disabled.audio_sources and disabled.attachments == raw.attachments
    token = audio.consumer_provider.set("compat")
    try:
        assert not audio.enabled("codex")
    finally:
        audio.consumer_provider.reset(token)
    decoder.assert_not_awaited()
    result = await delivery.for_model(raw, "codex", "user")
    assert result.ok == (status == "ok") and result.uncertain_outcome == (status == "uncertain")
    assert result.attachments == raw.attachments and not result.audio_sources
    assert [p.prepared.data for p in result.audio_blocks] == [DATA, DATA + b"two"]
    assert "item 4: audio unavailable" in result.output and "item 3" not in result.output
    assert not any(DATA.decode() in value for value in (repr(result), str(result),
                                                        json.dumps(result.as_dict())))
    assert "not heard" in delivery.text_only(result).output
    assert "not heard" in (await delivery.for_model(result, "compat", "user")).output
    manager.execute.assert_awaited_once()


async def test_mcp_bounded_expansion_is_per_call(decoder):
    part = Prepared(data=bytes(33 * 1024 * 1024), media_type="audio/wav", start_s=0,
                    end_s=100, total_s=100, conversion="synthetic")
    decoder.side_effect = None
    decoder.return_value = part
    result = await delivery.for_model(ToolResult("files", audio_sources=mixed().audio_sources),
                                      "codex", "user")
    assert decoder.await_count == 2 and len(result.audio_blocks) == 1
    assert result.output.count("deferred") == 2


async def test_loop_skips_delivered_content_not_changed_files(decoder):
    heard: set[str] = set()
    binding = audio.loop_heard.set(heard)
    try:
        item = await audio.evidence(DATA)
        raw = ToolResult(item.receipt, audio_blocks=(item,))
        assert (await delivery.for_model(raw, "codex", "user")).audio_blocks
        messages = [{"content": "text"}, {"content": [None, {"type": "text", "text": "x"},
            {"type": "audio", "audio": item}, {"type": "tool_result", "audio_blocks": (item,)}]}]
        assert delivery.audio_tokens(messages) == 2 * (128 + 45)
        pending_size = request_bytes_bound(messages)
        item.delivered = True
        assert not delivery.audio_tokens(messages)
        sent_size = request_bytes_bound(messages)
        assert pending_size > sent_size + 2 * len(DATA)
        item.observation = "abcd"
        assert request_bytes_bound(messages) > sent_size
        assert delivery.audio_tokens(messages) == 2 * (64 + 2)
        result = await delivery.for_model(raw, "codex", "user")
        assert not result.audio_blocks and "Unchanged" in result.output
        changed = await audio.evidence(DATA + b"new")
        assert (await delivery.for_model(ToolResult("new", audio_blocks=(changed,)),
                                         "codex", "user")).audio_blocks
    finally:
        audio.loop_heard.reset(binding)


@pytest.mark.parametrize("loop", [True, False])
async def test_concurrent_mcp_results_pair_with_calls_and_keep_private(loop, decoder):
    fake = FakeLLM([tool_call_response(("mcp_one", {}), ("mcp_two", {})), text_response("done")])
    fake.provider_name = "codex"
    bot = make_bot(fake_llm=fake)
    second = asyncio.Event()

    async def execute(name, arguments):
        if name == "mcp_one":
            await second.wait()
        else:
            second.set()
        return MCPToolOutcome("ok", name, "fixture", "record", attachments=(
            BinaryAttachment(3, "audio", "audio/wav", DATA + name.encode()),))

    manager = SimpleNamespace(has_tool=lambda name: name.startswith("mcp_"),
                              execute=AsyncMock(side_effect=execute))
    bot.tool_loop._mcp_manager = bot.mcp_manager = manager
    if loop:
        bot.turn_recorder._maybe_loop_reflect = lambda **kwargs: None
        answer = await bot.tool_loop.run_autonomous(
            "inspect", SimpleNamespace(id="room"), None, "user")
    else:
        answer = (await bot.tool_loop.run(FakeMessage("inspect"),
                        [{"role": "user", "content": "inspect"}]))[0]
    assert answer == "done"
    continuation = fake.messages_of_call(1)
    results = continuation[-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["call-1", "call-2"]
    for block, name in zip(results, ("mcp_one", "mcp_two"), strict=True):
        assert block["audio_blocks"][0].prepared.data == DATA + name.encode()
        assert name in block["content"] and "MCP content item 3" in block["content"]
        assert "tool_attachment_manifest" in block["content"]
    assert DATA.decode() not in json.dumps(await bot.audit.search(), default=str)
    assert manager.execute.await_count == 2


async def test_agent_evidence_stays_out_of_trajectory(decoder):
    item = await audio.evidence(DATA, question="private")
    agent = AgentInfo(id="media", label="media", goal="inspect", channel_id="room",
                      requester_id="user", requester_name="User",
                      messages=[{"role": "user", "content": "inspect"}])
    saver = SimpleNamespace(save=AsyncMock())
    iteration = AsyncMock(side_effect=[
        {"tool_calls": [{"id": "c", "name": "analyze_audio", "input": {}}]}, {"text": "done"}])
    await _run_agent(agent, "", [], iteration,
                     AsyncMock(return_value=ToolResult(item.receipt, audio_blocks=(item,))),
                     max_iterations=2, trajectory_saver=saver)
    assert agent.messages[2]["content"][0]["audio_blocks"] == (item,)
    record = json.dumps(saver.save.call_args.args[0].to_dict())
    assert "audio_blocks" not in record and DATA.decode() not in record


@pytest.mark.parametrize("surface", ["agent", "loop"])
async def test_native_result_survives_tool_cycle_only_within_its_run(surface, decoder):
    item = await audio.evidence(DATA)
    client = CodexChatClient(auth=SimpleNamespace(get_account_id=lambda: "fake"),
                             model=listener.ASTRA)
    requests = []

    async def stream(body, **kwargs):
        requests.append(json.loads(json.dumps(body["input"])))
        if len(requests) == 1:
            return tool_call_response(("analyze_audio", {}))
        if len(requests) == 2:
            return tool_call_response(("list_tasks", {}), id_prefix="next")
        return text_response("done")

    client._stream_tool_request = stream
    tool = AsyncMock(side_effect=[ToolResult(item.receipt, audio_blocks=(item,)), "ok"])
    if surface == "agent":
        agent = AgentInfo(id="a", label="a", goal="inspect", channel_id="room",
                          requester_id="user", requester_name="User",
                          messages=[{"role": "user", "content": "inspect"}])

        async def iteration(messages, system, tools, **kwargs):
            result = await client.chat_with_tools(messages, system, tools)
            return {"text": result.text, "tool_calls": result.tool_calls}

        await _run_agent(agent, "", [], iteration, tool, max_iterations=3)
        assert agent.result == "done" and not delivery.audio_tokens(agent.messages)
    else:
        bot = make_bot(fake_llm=client, config_overrides={
            "llm_provider": {"model": listener.ASTRA},
        })
        bot.turn_recorder._maybe_loop_reflect = lambda **kwargs: None
        bot.tool_loop.dispatch_loop_tool = tool
        answer = await bot.tool_loop.run_autonomous("inspect", SimpleNamespace(id="room"),
                                                   None, "user")
        assert answer == "done"
    assert tool.await_count == 2 and len(requests) == 3
    assert requests[2][:len(requests[1])] == requests[1]
    assert [json.dumps(r).count("audio_url") for r in requests] == [0, 1, 1]
    assert item.delivered and not item.media and not item.prepared.data


async def test_cancelled_turn_releases_media_even_in_inherited_task_context(decoder):
    item = await audio.evidence(DATA)
    gate = asyncio.Event()

    async def after_turn():
        await gate.wait()
        return item.media

    with pytest.raises(asyncio.CancelledError):
        async with audio.audio_turn():
            item.deliver(native=True)
            assert item.media == DATA
            task = asyncio.create_task(after_turn())
            raise asyncio.CancelledError
    gate.set()
    assert not await task and not item.media


async def test_optional_store_failure_does_not_stop_housekeeping(monkeypatch):
    manager = SimpleNamespace(maybe_cleanup=lambda: None)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()]))
    with pytest.raises(asyncio.CancelledError):
        await Housekeeping._run_timer(manager, 1)


def test_gateway_rejects_stale_client_and_retention_is_optional(monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("unavailable")

    monkeypatch.setattr(store, "configure_audio_store", fail)
    fake = FakeLLM([])
    fake.audio_enabled = lambda: True
    fake.auth = SimpleNamespace(is_configured=lambda: True)
    bot = make_bot(fake_llm=fake, config_overrides={"openai_codex": {"enabled": True}})
    bot.llm_gateway.wire_callbacks()
    assert fake.audio_enabled()
    fake.auth.is_configured = lambda: False
    assert not fake.audio_enabled()
    fake.auth.is_configured = lambda: True
    bot.llm_gateway.codex_client = FakeLLM([])
    assert not fake.audio_enabled()
