"""WAV to MP3 in the audio sandbox."""

from __future__ import annotations

import asyncio
import os
import wave

import pytest

from src.audio import _capability, encode


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "clip.wav"
    with wave.open(str(path), "wb") as out:
        out.setparams((2, 2, 48000, 0, "NONE", ""))
        out.writeframes(b"\x10\x00\x20\x00" * 48000)
    return path


async def test_a_real_mp3_within_the_limit(clip):
    if not await _capability.available_async():
        if os.environ.get("ODIN_REQUIRE_AUDIO_WORKER"):
            pytest.fail("the audio worker is required here")
        pytest.skip("Linux bubblewrap/FFmpeg audio worker unavailable on this test host")
    mp3 = await encode.wav_to_mp3(clip, max_bytes=100_000)
    assert mp3 is not None and 15_000 < len(mp3) < 40_000
    assert mp3[:3] == b"ID3" or mp3[0] == 0xFF
    assert await encode.wav_to_mp3(clip, max_bytes=5_000) is None
    assert await encode.wav_to_mp3(clip.with_name("none.wav"), max_bytes=100_000) is None


async def test_none_where_the_sandbox_is_missing(clip, monkeypatch):
    async def missing():
        return False

    monkeypatch.setattr(_capability, "available_async", missing)
    monkeypatch.setattr(encode, "_run", lambda *a, **k: pytest.fail("nothing may run"))
    assert await encode.wav_to_mp3(clip, max_bytes=100_000) is None


async def test_a_cancelled_job_is_stopped_and_frees_its_place(
    clip, audio_worker_available, monkeypatch,
):
    started, places = asyncio.Event(), encode._SLOTS
    loop = asyncio.get_running_loop()

    def slow(*_args, stop, **_kwargs):
        loop.call_soon_threadsafe(started.set)
        assert stop.wait(10)
        raise encode._StoppedError

    monkeypatch.setattr(encode, "_run", slow)
    job = asyncio.create_task(encode.wav_to_mp3(clip, max_bytes=100_000))
    await started.wait()
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert places.acquire(blocking=False)
    places.release()
