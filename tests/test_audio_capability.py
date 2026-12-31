"""Offline readiness tests: no system multimedia dependencies or Discord traffic."""

import asyncio
from tempfile import TemporaryFile
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src import audio
from src.audio import _capability, _worker
from src.audio.prepare import Prepared
from tests.characterization.test_intake_gating import FakeClientUser
from tests.fakes import FakeLLM, FakeMessage


@pytest.fixture
def cache(monkeypatch):
    cache = _capability._Capability()
    monkeypatch.setattr(_capability, "_cache", cache)
    yield cache
    cache._pool.shutdown()


@pytest.fixture
def native(monkeypatch):
    monkeypatch.setattr(_capability.sys, "platform", "linux")
    monkeypatch.setattr(_capability.os.path, "isfile", lambda _: True)
    monkeypatch.setattr(_capability.os, "access", lambda *_: True)


@pytest.mark.parametrize("binary", ["bwrap", "prlimit", "ffprobe", "ffmpeg"])
def test_probe_names_missing_binary(binary, native, monkeypatch):
    monkeypatch.setattr(_capability.os.path, "isfile", lambda path: not path.endswith("/" + binary))
    run = Mock()
    monkeypatch.setattr(_worker, "_run", run)
    assert _capability._probe() == f"{binary} is missing or not executable at /usr/bin/{binary}"
    run.assert_not_called()


@pytest.mark.parametrize(("version", "ok"), [("5.1.6-0+deb12u1", False), ("6.0", False),
                                             ("6.1", True), ("n7.1.1", True), ("10.0", True)])
def test_minimum_version_and_synthetic_sandbox_decode(version, ok, native, monkeypatch):
    calls = []

    def run(program, args, *, source, output, **kwargs):
        source.seek(0)
        assert source.read(4) == b"RIFF"
        assert kwargs["probe_deadline"] > 0
        calls.append(program)
        if args == ["-version"]:
            build = "6.1.1-ubuntu" if program == "ffprobe" else version
            data = f"{program} version {build} Copyright".encode()
        else:
            assert ["-fd", "0", "-i", "fd:"] == args[args.index("-fd"):][:4]
            data = b"pcm_s16le\n" if program == "ffprobe" else _capability._PCM
        output.seek(0)
        output.truncate()
        output.write(data)
        output.seek(0)

    monkeypatch.setattr(_worker, "_run", run)
    if ok:
        assert _capability._probe() is None
        assert calls == ["ffprobe", "ffmpeg", "ffprobe", "ffmpeg"]
    else:
        assert "ffmpeg" in (reason := _capability._probe())
        assert "too old" in reason and "6.1" in reason
        assert calls == ["ffprobe", "ffmpeg"]


def test_namespace_refusal_warns_once_until_recovery(cache, native, monkeypatch, caplog):
    now = [10.0]
    monkeypatch.setattr(_capability, "monotonic", lambda: now[0])
    denied = [True]

    class Process:
        pid = 2**23

        def wait(self, timeout):
            return 1

        def poll(self):
            return 1

    def spawn(argv, *, stderr, **kwargs):
        assert "--unshare-user" in argv
        stderr.write(b"bwrap: No permissions to create a new namespace: private detail")
        stderr.flush()
        return Process()

    monkeypatch.setattr(_worker.subprocess, "Popen", spawn)
    real_probe = _capability._probe
    probe = Mock(side_effect=lambda: real_probe() if denied[0] else None)
    monkeypatch.setattr(_capability, "_probe", probe)
    # Keep the test clock and the worker's use of the absolute deadline aligned.
    monkeypatch.setattr(_worker, "monotonic", lambda: now[0])

    async def check():
        return await audio.enabled_async("codex")

    assert not audio.enabled("codex")
    assert not audio.enabled("codex")
    assert probe.call_count == 1
    now[0] += _capability._TTL + 1
    assert not asyncio.run(check())
    assert probe.call_count == 2
    assert caplog.text.count("bubblewrap namespace refused") == 1
    assert "private detail" not in caplog.text
    now[0] += _capability._TTL + 1
    denied[0] = False
    assert asyncio.run(check())
    now[0] += _capability._TTL + 1
    denied[0] = True
    assert not asyncio.run(check())
    assert caplog.text.count("bubblewrap namespace refused") == 2


async def test_probe_is_off_loop_single_flight_and_skips_other_routes(cache, monkeypatch):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    finish = Event()

    def blocked_probe():
        loop.call_soon_threadsafe(started.set)
        assert finish.wait(5)
        return None

    probe = Mock(side_effect=blocked_probe)
    monkeypatch.setattr(_capability, "_probe", probe)
    assert not audio.enabled("ollama")
    assert not await audio.enabled_async("compat")
    token = audio.consumer_provider.set("ollama")
    try:
        assert not audio.enabled("codex")
        assert not await audio.enabled_async("codex")
    finally:
        audio.consumer_provider.reset(token)
    probe.assert_not_called()

    pending = [asyncio.create_task(audio.enabled_async("codex")) for _ in range(3)]
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert all(not task.done() for task in pending)
    finally:
        finish.set()
    assert await asyncio.gather(*pending) == [True] * 3
    assert audio.enabled("codex")
    probe.assert_called_once_with()


async def test_expired_cache_refresh_does_not_block_synchronous_catalogue_gate(cache, monkeypatch):
    expires = [0.0]
    monkeypatch.setattr(_capability, "monotonic", lambda: expires[0])
    monkeypatch.setattr(_capability, "_probe", lambda: None)
    assert await audio.enabled_async("codex")

    finish = Event()

    def blocked_probe():
        finish.wait(5)
        return "prlimit is missing"

    monkeypatch.setattr(_capability, "_probe", blocked_probe)
    expires[0] = _capability._TTL + 1
    try:
        # If the synchronous caller waits here, the negative result or timeout
        # would be observed rather than the prior positive snapshot.
        assert audio.enabled("codex")
    finally:
        finish.set()
    assert not await audio.enabled_async("codex")
    assert not audio.enabled("codex")


async def test_start_failure_invalidates_success_but_bad_media_does_not(cache, monkeypatch):
    probe = Mock(side_effect=[None, "bwrap is missing"])
    monkeypatch.setattr(_capability, "_probe", probe)
    assert audio.enabled("codex")

    class Process:
        pid = 2**23

        def wait(self, timeout):
            return 1

        def poll(self):
            return 1

    def spawn(argv, *, stderr, **kwargs):
        stderr.write(b"private media is unsupported")
        stderr.flush()
        return Process()

    def run():
        with TemporaryFile() as source, TemporaryFile() as output, TemporaryFile() as diagnostics:
            _worker._run("ffprobe", [], source=source, output=output, diagnostics=diagnostics,
                         output_limit=128, stop=Event())

    monkeypatch.setattr(_worker.subprocess, "Popen", spawn)
    with pytest.raises(ValueError, match="unsupported"):
        run()
    assert audio.enabled("codex")
    probe.assert_called_once_with()

    async def prepare(*args, **kwargs):
        run()

    monkeypatch.setattr("src.audio.prepare.prepare", prepare)
    monkeypatch.setattr(_worker.subprocess, "Popen", Mock(side_effect=FileNotFoundError))
    with pytest.raises(ValueError, match=r"^Audio input is unavailable here\.$"):
        await audio.evidence(b"synthetic")
    assert not audio.enabled("codex")
    assert not await audio.enabled_async("codex")
    assert probe.call_count == 2


@pytest.mark.parametrize("supported", [True, False])
async def test_same_gate_drives_startup_catalogue_and_discord_voice(
    supported, cache, tmp_path, monkeypatch,
):
    import src.discord.client as client_module
    from tests.fakes import make_bot

    probe = Mock(return_value=None if supported else "prlimit is missing")
    monkeypatch.setattr(_capability, "_probe", probe)
    monkeypatch.chdir(tmp_path)
    fake = FakeLLM([])
    fake.provider_name = "codex"
    fake.auth = SimpleNamespace(is_configured=lambda: True)
    bot = make_bot(fake_llm=fake, config_overrides={
        "openai_codex": {"enabled": True},
        "attachments": {"temp_directory": str(tmp_path / "workspaces")},
    })
    bot._connection.user = FakeClientUser()
    bot._run_startup_diagnostics = Mock(return_value=SimpleNamespace(results=[]))
    bot.usage_rollup = SimpleNamespace(start=AsyncMock())
    bot.scheduler = SimpleNamespace(start=Mock())
    bot.housekeeping = SimpleNamespace(start=Mock())
    monkeypatch.setattr(bot.computer, "start", AsyncMock())
    monkeypatch.setattr(client_module, "INITIAL_EXTENSIONS", ())
    monkeypatch.setattr(client_module, "start_mcp", AsyncMock())
    await bot.start_application()
    probe.assert_called_once_with()

    assert ("analyze_audio" in {d["name"] for d in bot.tool_catalog.merged_definitions()}) is (
        supported
    )
    assert ("analyze_audio" not in bot.tool_catalog.backend_hidden_names()) is supported
    wav = _capability._WAV
    att = SimpleNamespace(filename="voice.wav", content_type="audio/wav", size=len(wav),
                          read=AsyncMock(return_value=wav))
    decoder = AsyncMock(return_value=Prepared(wav, "audio/wav", 0.0, 0.001, 0.001, "synthetic"))
    monkeypatch.setattr("src.audio.prepare.prepare", decoder)
    bot.tool_loop.run = AsyncMock(return_value=("Heard it.", False, False, [], False))
    msg = FakeMessage("", attachments=[att])
    msg.flags = SimpleNamespace(voice=True)
    await bot.on_message(msg)
    att.read.assert_awaited_once_with()
    bot.tool_loop.run.assert_awaited_once()
    messages = bot.tool_loop.run.await_args.args[1]
    if supported:
        decoder.assert_awaited_once()
        assert [block["type"] for block in messages[-1]["content"]] == ["audio", "text"]
    else:
        decoder.assert_not_awaited()
        assert "[Attachment saved:" in messages[-1]["content"]
        assert "[Audio" not in messages[-1]["content"]
    probe.assert_called_once_with()
