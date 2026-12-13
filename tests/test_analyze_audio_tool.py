"""Exercise audio source dispatch with synthetic bytes, never real media."""

import asyncio
import hashlib
import os
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from src import audio
from src.audio import store
from src.config.schema import Config, ToolsConfig
from src.discord.tool_catalog import ToolCatalog
from src.discord.tool_loop_helpers import _scrub_tool_input_for_storage
from src.tools import output_authorization as auth
from src.tools.executor import ToolExecutor
from src.tools.handlers import audio_source, binary_regular
from src.tools.output_retention import RetentionError
from src.tools.runtime_delivery import execution_delivery_scope
from src.tools.safe_fetch import BlockedAddressError, ResponseTooLargeError, SafeFetchResponse

TOOL = "analyze_audio"
HOST = {"host": "managed", "path": "/recordings/test.wav"}
URL = {"url": "https://media.example/test.ogg?marker=private"}
DATA = b"synthetic test recording"


@contextmanager
def bind(variable, value):
    token = variable.set(value)
    try:
        yield
    finally:
        variable.reset(token)


@pytest.fixture
def executor():
    executor = ToolExecutor(config=ToolsConfig())
    executor.audio_provider = lambda: "codex"
    return executor


@pytest.fixture
def prepare(monkeypatch):
    part = MagicMock(start_s=0.0, end_s=1.0)
    fake = AsyncMock(return_value=audio.AudioEvidence(part, "[test receipt]", owner="caller"))
    monkeypatch.setattr(audio, "evidence", fake)
    return fake


def test_catalog_live_gate_and_reservation_even_with_warm_cache():
    config = Config(discord={"token": ""})
    get_route = Mock(return_value="compat")
    collision = {"name": TOOL, "description": "shadow"}
    catalog = ToolCatalog(
        get_config=lambda: config,
        skill_manager=Mock(get_tool_definitions=Mock(return_value=[collision])),
        get_mcp_definitions=lambda: [collision], get_audio_provider=get_route,
    )

    def entries():
        return [tool for tool in catalog.merged_definitions() if tool["name"] == TOOL]

    assert entries() == [] and TOOL in catalog.backend_hidden_names()
    get_route.return_value = "codex"
    assert len(entries()) == 1 and entries()[0] != collision
    assert TOOL not in catalog.backend_hidden_names()
    with bind(audio.consumer_provider, "compat"):
        assert entries() == []
    assert len(entries()) == 1
    get_route.return_value = None
    assert entries() == []
    get_route.return_value = "codex"
    config.tools.disabled_tools = [TOOL]
    catalog.invalidate()
    assert entries() == []


@pytest.mark.parametrize("inp", [
    {}, {"host": "one"}, {"path": "/one"}, {**HOST, **URL}, {**URL, "clip": None},
    {"clip": "ref", "attachment": "blob:0"}, {"attachment": "blob:1"},
    {"clip": "\0"}, {"clip": 99}, {"clip": " "}, {**HOST, "path": "relative.wav"},
    {**HOST, "path": "/"}, {"url": "http://example.org/file.wav"},
    {"url": "https://user:pass@example.org/file.wav"},
    {"url": "https://example.org/file.wav#frag"}, {"url": "https:///file.wav"},
    {"url": "https://[bad/file.wav"}, {"url": "https://example.org:0/file.wav"},
    {"url": "https://example.org\\foo/file.wav"},
    {"url": "https://example.org/file name.wav"},
    {**URL, "question": "x" * 2001}, {**URL, "question": 1},
    {**URL, "start_s": True}, {**URL, "start_s": float("nan")},
    {**URL, "start_s": -1}, {**URL, "start_s": 10**400}, {**URL, "end_s": float("inf")},
    {**URL, "end_s": 0}, {**URL, "start_s": 2, "end_s": 2},
    {**URL, "sample_rate_hz": 48001}, {**URL, "sample_rate_hz": 8000.1},
    {**URL, "extract_audio": 1}, {**URL, "track": 0},
    {**URL, "extract_audio": True, "track": -1}, {**URL, "extract_audio": True, "track": True},
    {**URL, "sha256": "g" * 64}, {**URL, "sha256": 1}, {**URL, "payload": "extra"},
])
@pytest.mark.asyncio
async def test_invalid_arguments_fail_before_io(executor, monkeypatch, inp):
    read = AsyncMock()
    monkeypatch.setattr(audio_source, "read_audio_source", read)
    acquire = Mock()
    monkeypatch.setattr(executor, "acquire_host_for_user", acquire)
    result = await executor.execute(TOOL, inp, user_id="caller")
    assert not result.ok and not result.audio_blocks
    read.assert_not_awaited()
    acquire.assert_not_called()


@pytest.mark.asyncio
async def test_stale_or_unauthorized_dispatch_fails_before_io(executor, monkeypatch):
    read = AsyncMock()
    monkeypatch.setattr(audio_source, "read_audio_source", read)
    for provider in (None, "compat", "ollama"):
        executor.audio_provider = Mock(return_value=provider)
        assert (await executor.execute(TOOL, HOST, user_id="caller")).error == "audio_disabled"
    executor.audio_provider = lambda: "codex"
    with bind(audio.consumer_provider, "compat"):
        assert (await executor.execute(TOOL, HOST, user_id="caller")).error == "audio_disabled"
    with bind(auth.request_tool_scope, frozenset()):
        assert (await executor.execute(TOOL, HOST, user_id="caller")).error == "permission_denied"
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_https_returns_receipt_and_typed_evidence(executor, monkeypatch, prepare):
    fetch = AsyncMock(return_value=SafeFetchResponse(
        200, {}, DATA, "audio/ogg; codecs=opus", URL["url"],
    ))
    monkeypatch.setattr(audio_source, "safe_fetch", fetch)
    digest = hashlib.sha256(DATA).hexdigest()
    result = await executor.execute(TOOL, {
        **URL, "question": "What can you hear?", "start_s": 2, "end_s": 4,
        "sha256": digest.upper(), "extract_audio": True, "track": 0,
    }, user_id="caller")
    assert result.ok and result.tool_name == TOOL
    assert result.output == "[test receipt]" and result.audio_blocks == (prepare.return_value,)
    assert "audio_blocks" not in result.as_dict()
    fetch.assert_awaited_once_with(
        URL["url"], max_bytes=50 * 1024 * 1024, follow_redirects=False,
        headers={"Accept-Encoding": "identity"}, auto_decompress=False,
        resolve_dns_preflight=False,
    )
    prepare.assert_awaited_once_with(
        DATA, filename="test.ogg", media_type="audio/ogg", label="public recording",
        question="What can you hear?", start_s=2, end_s=4, sample_rate_hz=None,
        extract_audio=True, track=0, expected_sha256=digest, owner="caller", clip="",
    )


@pytest.mark.parametrize(("status", "mime", "headers", "body"), [
    (302, "audio/ogg", {}, DATA), (200, "text/html", {}, DATA),
    (200, "application/vnd.apple.mpegurl", {}, DATA),
    (200, "audio/ogg", {"Content-Encoding": "gzip"}, DATA), (200, "audio/ogg", {}, b""),
])
@pytest.mark.asyncio
async def test_url_bad_response(executor, monkeypatch, prepare, status, mime, headers, body):
    monkeypatch.setattr(audio_source, "safe_fetch", AsyncMock(return_value=SafeFetchResponse(
        status, headers, body, mime, URL["url"],
    )))
    assert not (await executor.execute(TOOL, URL, user_id="caller")).ok
    prepare.assert_not_awaited()


@pytest.mark.parametrize("error", [BlockedAddressError, ResponseTooLargeError, TimeoutError])
@pytest.mark.asyncio
async def test_url_safe_errors_do_not_echo_source(executor, monkeypatch, prepare, error):
    monkeypatch.setattr(audio_source, "safe_fetch", AsyncMock(side_effect=error(URL["url"])))
    result = await executor.execute(TOOL, URL, user_id="caller")
    assert not result.ok and URL["url"] not in str(result)
    prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_scoped_clip_and_retained_reads(executor, monkeypatch, prepare):
    read_clip = Mock(return_value=(DATA, "test.ogg", "audio/ogg"))
    monkeypatch.setattr(store, "read_clip", read_clip)
    read_retained = Mock(return_value=SimpleNamespace(
        data=DATA, result_id="abc01234", content_index=1, media_type="audio/ogg",
    ))
    monkeypatch.setattr(audio_source, "read_retained_file", read_retained)
    with execution_delivery_scope("caller", "room"), bind(auth.request_scope_id, "scope"):
        assert (await executor.execute(TOOL, {"clip": "upload-ref"}, user_id="caller")).ok
        assert prepare.call_args.kwargs["clip"] == "upload-ref"
        assert (await executor.execute(TOOL, {"attachment": "file:0"}, user_id="caller")).ok
        assert prepare.call_args.kwargs["clip"] == ""
    read_clip.assert_called_once_with(
        "upload-ref", user_id="caller", channel_id="room", credential="scope",
    )
    read_retained.assert_called_once_with(executor, "file:0")


@pytest.mark.asyncio
async def test_scoped_errors_and_live_gate_after_read(executor, monkeypatch, prepare):
    cursor = "private-ref:0"
    read = Mock(side_effect=RetentionError(cursor))
    monkeypatch.setattr(audio_source, "read_retained_file", read)
    result = await executor.execute(TOOL, {"attachment": cursor}, user_id="caller")
    assert not result.ok and cursor not in str(result)
    read_clip = Mock(side_effect=ValueError(cursor))
    monkeypatch.setattr(store, "read_clip", read_clip)
    assert not (await executor.execute(TOOL, {"clip": cursor}, user_id="caller")).ok
    read_clip.assert_not_called()
    with execution_delivery_scope("caller", "room"):
        result = await executor.execute(TOOL, {"clip": cursor}, user_id="caller")
    assert not result.ok and cursor not in str(result)
    executor.audio_provider = Mock(side_effect=["codex", "compat"])
    monkeypatch.setattr(audio_source, "read_audio_source", AsyncMock(return_value=(DATA, "s", "")))
    assert not (await executor.execute(TOOL, URL, user_id="caller")).ok
    prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_host_uses_requester_lease_and_live_host_scope(executor, monkeypatch, prepare):
    lease = MagicMock(revoked=False)

    async def run(factory):
        return await factory()

    lease.run = AsyncMock(side_effect=run)
    acquire = Mock(return_value=lease)
    read = AsyncMock(return_value=DATA)
    monkeypatch.setattr(executor, "acquire_host_for_user", acquire)
    monkeypatch.setattr(audio_source, "read_regular_binary", read)
    with bind(auth.request_host_authorizer, lambda alias: alias == "another"):
        assert not (await executor.execute(TOOL, HOST, user_id="caller")).ok
    acquire.assert_not_called()
    assert (await executor.execute(TOOL, HOST, user_id="caller")).ok
    acquire.assert_called_once_with("managed", "caller")
    read.assert_awaited_once_with(lease.target, HOST["path"])
    lease.__exit__.assert_called_once()
    assert prepare.call_args.kwargs["filename"] == "test.wav"
    with bind(auth.request_host_authorizer, Mock(side_effect=[True, True, False])):
        result = await executor.execute(TOOL, HOST, user_id="caller")
        assert not result.ok and not result.audio_blocks
    acquire.return_value = None
    assert not (await executor.execute(TOOL, HOST, user_id="caller")).ok


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="O_PATH is Linux-only")
async def test_local_host_regular_inode_checks(tmp_path):
    host = SimpleNamespace(local=True)
    regular = tmp_path / "sample.wav"
    regular.write_bytes(DATA)
    assert await binary_regular.read_regular_binary(host, str(regular), max_bytes=len(DATA)) == DATA
    with pytest.raises(ValueError, match="byte limit"):
        await binary_regular.read_regular_binary(host, str(regular), max_bytes=len(DATA) - 1)
    link = tmp_path / "link"
    link.symlink_to(regular)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    empty = tmp_path / "empty"
    empty.touch()
    for path in (tmp_path, link, fifo, empty, "/dev/null", tmp_path / "missing"):
        with pytest.raises(ValueError):
            await asyncio.wait_for(binary_regular.read_regular_binary(host, str(path)), 1)


@pytest.mark.asyncio
async def test_remote_host_streams_bytes_with_cap_and_trusted_ssh(monkeypatch):
    target = SimpleNamespace(
        local=False, address="media.example", ssh_user="reader", key_path="/key",
        known_hosts_path="/known-hosts", port=4711, host_key_alias="pinned",
    )
    process = SimpleNamespace(
        pid=42, returncode=None, wait=AsyncMock(return_value=0),
        stdout=SimpleNamespace(read=AsyncMock(side_effect=[DATA, b""])),
    )

    async def wait():
        process.returncode = 0
        return 0

    process.wait.side_effect = wait
    spawn = AsyncMock(return_value=process)
    terminate = AsyncMock()
    monkeypatch.setattr(binary_regular.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(binary_regular, "terminate_process_tree", terminate)
    assert await binary_regular.read_regular_binary(target, "/path with spaces/s.wav") == DATA
    argv = spawn.call_args.args
    assert "StrictHostKeyChecking=yes" in argv and "HostKeyAlias=pinned" in argv
    assert "reader@media.example" in argv and "4711" in argv
    assert spawn.call_args.kwargs["start_new_session"]
    terminate.assert_not_awaited()
    process.returncode = None
    process.stdout.read.side_effect = [DATA]
    with pytest.raises(ValueError, match="byte limit"):
        await binary_regular.read_regular_binary(target, "/s.wav", max_bytes=1)
    terminate.assert_awaited_once_with(process, owned_pgid=42)


def test_storage_scrubs_source_identity_without_mutating_live_args():
    source = {**URL, "clip": "ref", "attachment": "file:0", "question": "private",
              "host": "private", "path": "/private", "start_s": 2, "unknown": "private"}
    scrubbed = _scrub_tool_input_for_storage(TOOL, source)
    assert scrubbed == {key: 2 if key == "start_s" else "[redacted]" for key in source}
    assert source["url"] == URL["url"] and source["question"] == "private"
