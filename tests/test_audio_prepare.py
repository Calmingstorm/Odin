"""Synthetic fixtures for the isolated preparation layer (never real recordings)."""

import asyncio
import importlib
import io
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import wave
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from threading import Event, Lock
from time import monotonic, sleep
from typing import BinaryIO
from unittest.mock import Mock, call

import pytest

from src.audio import _worker, evidence
from src.audio.prepare import Prepared, prepare

media = importlib.import_module("src.audio.prepare")


def _wav(frames: int = 800, rate: int = 8000, channels: int = 1, width: int = 2) -> bytes:
    buf = io.BytesIO()
    # Unique positive integer values expose skipped/duplicated samples at joins.
    samples = b"".join((i % 127).to_bytes(width, "little") for i in range(frames * channels))
    with wave.open(buf, "wb") as wav:
        wav.setparams((channels, width, rate, 0, "NONE", "not-compressed"))
        wav.writeframes(samples)
    return buf.getvalue()


def _readwav(data: bytes) -> tuple[int, int, bytes]:
    with wave.open(io.BytesIO(data), "rb") as wav:
        return wav.getframerate(), wav.getnchannels(), wav.readframes(wav.getnframes())


@pytest.fixture(scope="module")
def real_worker() -> None:
    try:
        asyncio.run(prepare(_wav()))
    except ValueError as exc:
        # Do not mask codec/implementation errors when sandbox startup works.
        if "isolated audio worker" not in str(exc) or os.environ.get("ODIN_REQUIRE_AUDIO_WORKER"):
            pytest.fail(str(exc))
        pytest.skip("Linux bubblewrap/FFmpeg audio worker unavailable on this test host")


def _encode(tmp: Path, suffix: str, *args: str, source: bytes | None = None) -> bytes:
    input_path = tmp / "input.wav"
    input_path.write_bytes(source if source is not None else _wav(8000))
    dest = tmp / f"output.{suffix}"
    subprocess.run(["/usr/bin/ffmpeg", "-hide_banner", "-v", "error", "-y", "-i",
                    str(input_path), *args, str(dest)], check=True, capture_output=True)
    return dest.read_bytes()


def _run(**kwargs: object) -> Prepared:
    data = kwargs.pop("data", _wav())
    return asyncio.run(prepare(data, **kwargs))  # type: ignore[arg-type]


def _format_duration(tmp_path: Path, data: bytes) -> float:
    path = tmp_path / "prepared"
    path.write_bytes(data)
    return float(subprocess.check_output([
        "/usr/bin/ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(path),
    ]))


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"data": b""}, "nonempty"), ({"data": bytearray(5)}, "nonempty"),
    ({"max_bytes": 0}, "byte limit"), ({"max_bytes": True}, "byte limit"),
    ({"track": -1}, "zero-based"), ({"track": True}, "zero-based"),
    ({"start_s": -1}, "finite"), ({"start_s": float("nan")}, "finite"),
    ({"start_s": True}, "finite"), ({"start_s": 10 ** 1000}, "finite"),
    ({"end_s": 0}, "finite"), ({"end_s": float("inf")}, "finite"),
    ({"end_s": "0.2"}, "finite"), ({"start_s": 0.2, "end_s": 0.1}, "finite"),
    ({"data": b"aa", "filename": "raw.pcm"}, "explicit sample_rate_hz"),
    ({"data": b"aa", "media_type": "audio/pcm", "sample_rate_hz": 47999.0}, "explicit"),
    ({"data": b"aa", "media_type": "audio/pcm", "sample_rate_hz": 7999}, "explicit"),
    ({"data": b"aa", "media_type": "audio/pcm", "sample_rate_hz": 48001}, "explicit"),
    ({"data": b"a", "sample_rate_hz": 16000}, "incomplete"),
    ({"data": b"aa", "media_type": "audio/pcm;channels=2", "sample_rate_hz": 16000}, "mono"),
    ({"data": b"aa", "media_type": "audio/pcm;format=s16be", "sample_rate_hz": 16000}, "mono"),
    ({"data": b"aa", "media_type": "audio/pcm;rate=8000", "sample_rate_hz": 16000}, "mono"),
])
def test_argument_validation(kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _run(**kwargs)


def test_source_cap_is_checked_before_decoding(monkeypatch: pytest.MonkeyPatch) -> None:
    assert media._MAX_SOURCE == 256 * 1024 * 1024
    monkeypatch.setattr(media, "_MAX_SOURCE", 256)
    with pytest.raises(ValueError, match="256 MiB"):
        _run(data=b"x" * 257)


def test_wav_passes_byte_for_byte_despite_hints(real_worker: None) -> None:
    data = _wav()
    part = _run(data=data, media_type="audio/pcm", filename="../test.m4a",
                sample_rate_hz=16000, max_bytes=len(data))
    assert part == Prepared(data, "audio/wav", 0, 0.1, 0.1, "unchanged")
    assert "data=" not in repr(part)
    with pytest.raises(FrozenInstanceError):
        setattr(part, "end_s", 3)


@pytest.mark.parametrize(("extension", "codec", "mime"), [
    ("mp3", "libmp3lame", "audio/mpeg"), ("ogg", "libopus", "audio/ogg"),
    ("webm", "libopus", "audio/webm"), ("m4a", "aac", "audio/mp4"),
    ("m4a", "alac", "audio/mp4"),
])
def test_supported_codecs_and_generic_filenames(
    tmp_path: Path, real_worker: None, extension: str, codec: str, mime: str,
) -> None:
    data = _encode(tmp_path, extension, "-c:a", codec)
    part = _run(data=data, filename="recording", media_type="audio/ogg; codecs=opus")
    assert part.data == data and part.media_type == mime and part.conversion == "unchanged"
    assert 1 <= part.total_s < 1.2


@pytest.mark.parametrize(("rate", "channels", "bitrate"), [(44100, 2, "128k"), (16000, 1, "16k")])
def test_long_mp3_covers_25_minutes_in_two_parts(
    tmp_path: Path, real_worker: None, rate: int, channels: int, bitrate: str,
) -> None:
    path = tmp_path / "podcast.mp3"
    layout = "stereo" if channels == 2 else "mono"
    subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    f"anullsrc=r={rate}:cl={layout}:d=1500", "-c:a", "libmp3lame",
                    "-b:a", bitrate, str(path)], check=True, capture_output=True)
    data = path.read_bytes()
    item = asyncio.run(evidence(data))
    first = item.prepared
    assert 1198.8 < _format_duration(tmp_path, first.data) <= 1199
    assert first.start_s == 0 and 1198.8 < first.end_s <= 1199
    assert f"deferred to 1500.0s, continue with start_s={first.end_s} and sha256" in item.receipt
    tail = asyncio.run(evidence(data, start_s=first.end_s, expected_sha256=item["sha256"]))
    assert "deferred" not in tail.receipt and "continue" not in tail.receipt
    last = tail.prepared
    assert first.end_s == last.start_s and last.end_s == last.total_s == first.total_s == 1500
    for part in (first, last):
        assert part.media_type == "audio/mpeg" and part.conversion == "mp3 stream copy"
        assert len(part.data) < 36 * 1024 * 1024
    if channels == 2:
        selected = asyncio.run(evidence(data, start_s=300, end_s=600))
        excerpt = selected.prepared
        assert excerpt.media_type == "audio/mpeg"
        assert 300 <= excerpt.start_s < 300.03 and 599.97 < excerpt.end_s < 600
        assert "deferred" not in selected.receipt and "continue" not in selected.receipt
        assert "covered to 600s" in selected.receipt
        assert len(excerpt.data) < 5 * 1024 * 1024


@pytest.mark.parametrize(("extension", "codec", "mime"), [
    ("mp3", "libmp3lame", "audio/mpeg"), ("ogg", "libopus", "audio/ogg"),
    ("ogg", "libvorbis", "audio/ogg"), ("webm", "libopus", "audio/webm"),
    ("m4a", "aac", "audio/mp4"),
])
def test_compressed_cuts_match_decoded_window(
    tmp_path: Path, real_worker: None, extension: str, codec: str, mime: str,
) -> None:
    encoded = _encode(tmp_path, extension, "-c:a", codec, source=_wav(44100, 44100))
    item = asyncio.run(evidence(encoded, start_s=0.21, end_s=0.91))
    part = item.prepared
    assert part.media_type == mime and "stream copy" in part.conversion
    assert 0.21 <= part.start_s < 0.28 and 0.84 < part.end_s <= 0.91
    assert "deferred" not in item.receipt and "continue" not in item.receipt
    assert _run(data=part.data).total_s == pytest.approx(part.end_s - part.start_s)
    # Checkpoint restoration re-prepares by reported times, not by packet ID.
    restored = _run(data=encoded, start_s=part.start_s, end_s=part.end_s)
    assert (restored.start_s, restored.end_s) == (part.start_s, part.end_s)


def test_passthrough_checks_container_padding_even_when_samples_fit(
    tmp_path: Path, real_worker: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _encode(tmp_path, "mp3", "-c:a", "libmp3lame", source=_wav(16000, 16000))
    assert _format_duration(tmp_path, data) > 1
    monkeypatch.setattr(media, "_MAX_SECONDS", 1)
    item = asyncio.run(evidence(data))
    part = item.prepared
    assert part.total_s == 1 and part.conversion == "mp3 stream copy"
    assert 0.85 < _format_duration(tmp_path, part.data) <= 1
    assert f"continue with start_s={part.end_s}" in item.receipt


@pytest.mark.parametrize(("duration", "attempts"), [(0.0, 1), (1199.01, 2)])
def test_copy_falls_back_to_verified_wav_if_duration_cannot_be_bounded(
    tmp_path: Path, real_worker: None, monkeypatch: pytest.MonkeyPatch,
    duration: float, attempts: int,
) -> None:
    data = _encode(tmp_path, "mp3", "-c:a", "libmp3lame")
    remux = media._remux
    ends = []

    def unverified(*args, **kwargs):
        ends.append(kwargs["cut"].last)
        return replace(remux(*args, **kwargs), duration_s=duration)

    monkeypatch.setattr(media, "_remux", unverified)
    part = _run(data=data, end_s=0.75)
    assert len(ends) == attempts and (attempts == 1 or ends[1] < ends[0])
    assert part.media_type == "audio/wav" and _format_duration(tmp_path, part.data) == 0.75
    assert not part.deferred


@pytest.mark.parametrize("missing_samples", [1, 3000])
def test_copy_at_eof_only_counts_one_frame_of_rounding_as_covered(
    tmp_path: Path, real_worker: None, monkeypatch: pytest.MonkeyPatch, missing_samples: int,
) -> None:
    data = _encode(tmp_path, "mp3", "-c:a", "libmp3lame", source=_wav(44100, 44100))
    packet_window = media._packet_window

    def short_report(*args, **kwargs):
        # Simulate a packet report ending before the source's decoded EOF.
        kwargs["end"] -= missing_samples
        return packet_window(*args, **kwargs)

    monkeypatch.setattr(media, "_packet_window", short_report)
    item = asyncio.run(evidence(data, start_s=0.21))
    assert "deferred" not in item.receipt and "continue" not in item.receipt
    if missing_samples == 1:
        assert item.prepared.media_type == "audio/mpeg"
        assert item.prepared.end_s < 1 and "covered to 1.0s within one frame" in item.receipt
    else:
        assert item.prepared.media_type == "audio/wav" and item.prepared.end_s == 1


def test_mp3_copy_obeys_byte_limit_and_short_cut_uses_s16(
    tmp_path: Path, real_worker: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _encode(tmp_path, "mp3", "-c:a", "libmp3lame", "-b:a", "128k",
                   source=_wav(44100, 44100))
    monkeypatch.setattr(media, "_MAX_PART", 12000)
    item = asyncio.run(evidence(data))
    cut = item.prepared
    assert cut.media_type == "audio/mpeg" and 0 < len(cut.data) <= 12000
    assert 0 < cut.end_s < cut.total_s
    assert f"continue with start_s={cut.end_s}" in item.receipt
    # The very same packet would be excluded by this request even without
    # the byte budget. A few rounded samples must not prompt another read.
    rounded = asyncio.run(evidence(data, end_s=cut.end_s + 0.001))
    assert rounded.prepared.end_s == cut.end_s and "deferred" not in rounded.receipt
    short = _run(data=data, start_s=0.1, end_s=0.101)
    assert short.media_type == "audio/wav" and "pcm_s16le" in short.conversion
    assert len(_readwav(short.data)[2]) == 45 * 2


@pytest.mark.parametrize("codec", ["pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_f64le"])
def test_high_precision_wav_cuts_never_write_float(
    tmp_path: Path, real_worker: None, codec: str,
) -> None:
    encoded = _encode(tmp_path, "wav", "-c:a", codec)
    part = _run(data=encoded, start_s=0.1, end_s=0.2)
    with wave.open(io.BytesIO(part.data), "rb") as wav:
        assert wav.getsampwidth() == 3 and wav.getnframes() == 800
    assert "to pcm_s24le WAV" in part.conversion
    assert ("lossy" in part.conversion) == (codec != "pcm_s24le")


@pytest.mark.parametrize(("extension", "codec"), [("flac", "flac"), ("aiff", "pcm_s16be")])
def test_lossless_music_wav(tmp_path: Path, real_worker: None, extension: str, codec: str) -> None:
    original = _wav(819, 44100, 2)
    encoded = _encode(tmp_path, extension, "-c:a", codec, source=original)
    part = _run(data=encoded)
    assert part.media_type == "audio/wav" and "lossy" not in part.conversion
    assert _readwav(part.data) == _readwav(original)


def test_lossless_raw_pcm_wrapped_and_trimmed(real_worker: None) -> None:
    raw = struct.pack("<800h", *range(-400, 400))
    part = _run(data=raw, media_type='audio/pcm; format=s16le; channels=1; rate="8000"',
                sample_rate_hz=8000, start_s=0.01, end_s=0.03)
    assert part.media_type == "audio/wav" and part.end_s == 0.03 and part.total_s == 0.1
    assert _readwav(part.data) == (8000, 1, raw[160:480])


def test_byte_windows_continue_without_sample_gaps(real_worker: None) -> None:
    original = _wav(89, 44100, 2)
    first = _run(data=original, start_s=0.00002, max_bytes=87)
    assert len(first.data) == 84  # 44 + 10 stereo samples
    assert (first.start_s, first.end_s, first.total_s) == (1 / 44100, 11 / 44100, 89 / 44100)
    last = _run(data=original, start_s=first.end_s, end_s=41 / 44100)
    assert _readwav(first.data)[2] + _readwav(last.data)[2] == _readwav(original)[2][4:41 * 4]
    with pytest.raises(ValueError, match="too small"):
        _run(data=original, max_bytes=47)


def test_time_window_exact_cap_and_over(tmp_path: Path, real_worker: None) -> None:
    # Highly compressible synthetic silence: 20 minutes plus one decoded sample.
    rate = 8000
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", ""))
        wav.writeframes(bytes((1200 * rate + 1) * 2))
    encoded = _encode(tmp_path, "flac", "-c:a", "flac", source=buf.getvalue())
    assert len(encoded) < 300_000
    part = _run(data=encoded)
    assert part.end_s == 1199 and part.total_s == 1200 + 1 / rate
    assert _format_duration(tmp_path, part.data) == 1199
    assert len(part.data) == 1199 * rate * 2 + 44
    last = _run(data=encoded, start_s=part.end_s)
    assert last.end_s == last.total_s == part.total_s
    assert len(last.data) == 46 + rate * 2


def test_voice_conversion_is_disclosed(real_worker: None) -> None:
    part = _run(data=_wav(4410, 44100, 2), voice=True, start_s=0.01, end_s=0.09)
    assert (part.start_s, part.end_s) == (0.01, 0.09)
    assert _readwav(part.data)[:2] == (16000, 1)
    assert len(_readwav(part.data)[2]) == 1280 * 2
    assert "lossy" in part.conversion and "mono 16 kHz" in part.conversion


def test_very_short_speech_window_still_has_a_sample(real_worker: None) -> None:
    part = _run(data=bytes(2), sample_rate_hz=48000, voice=True, max_bytes=46)
    assert part.start_s == 0 and part.end_s == part.total_s == 1 / 48000
    assert _readwav(part.data) == (16000, 1, bytes(2))


@pytest.mark.parametrize(("extension", "codec", "message"), [
    ("ogg", "libopus", "incomplete pages"), ("m4a", "aac", "incomplete boxes"),
    ("mp3", "libmp3lame", "advertised byte count"),
])
def test_container_truncation_beyond_decoder_diagnostics(
    tmp_path: Path, real_worker: None, extension: str, codec: str, message: str,
) -> None:
    encoded = _encode(tmp_path, extension, "-c:a", codec)
    with pytest.raises(ValueError, match=message):
        _run(data=encoded[:-1])


def test_encrypted_audio_rejected(tmp_path: Path, real_worker: None) -> None:
    encoded = _encode(tmp_path, "m4a", "-c:a", "aac", "-encryption_scheme", "cenc-aes-ctr",
                      "-encryption_key", "00" * 16, "-encryption_kid", "01" * 16)
    with pytest.raises(ValueError):
        _run(data=encoded)


@pytest.mark.parametrize(("start", "end", "message"), [
    (0.1, None, "outside"), (0.0, 0.10001, "outside"), (0.000001, 0.000002, "no playable"),
])
def test_ranges_outside_recording_or_between_samples(
    real_worker: None, start: float, end: float | None, message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _run(start_s=start, end_s=end)


@pytest.mark.parametrize("source", [
    b"not a sound", b"RIFF\x00\x00\x00\x00WAVE", _wav()[:-1], _wav(0),
    b"#EXTM3U\n#EXTINF:100,\nhttp://127.0.0.1/test.wav\n",
    b"ffconcat version 1.0\nfile '/etc/passwd'\n",
])
def test_corrupt_and_indirect_media_rejected(real_worker: None, source: bytes) -> None:
    with pytest.raises(ValueError) as exc:
        _run(data=source, filename="secret-host-path/test.wav", media_type="audio/wav")
    assert "secret-host-path" not in str(exc.value)
    assert "127.0.0.1" not in str(exc.value) and "/etc/passwd" not in str(exc.value)


def test_video_and_zero_based_audio_tracks(tmp_path: Path, real_worker: None) -> None:
    video_args = ("-f", "lavfi", "-i", "color=c=black:s=32x32:r=10:d=1")
    video = _encode(tmp_path, "mkv", *video_args, "-map", "1:v", "-map", "0:a", "-map", "0:a",
                    "-c:v", "mpeg4", "-c:a", "flac", "-sample_fmt", "s16",
                    "-filter:a:1", "volume=0")
    with pytest.raises(ValueError, match="explicit extraction.*extract_audio=true"):
        _run(data=video, track=1)
    with pytest.raises(ValueError, match="Multiple audio tracks"):
        _run(data=video, extract_audio=True)
    with pytest.raises(ValueError, match="does not exist"):
        _run(data=video, extract_audio=True, track=2)
    part = _run(data=video, extract_audio=True, track=1)
    assert part.media_type == "audio/wav" and "track 1" in part.conversion
    assert _readwav(part.data) == (8000, 1, bytes(16000))
    silent_video = _encode(tmp_path, "mkv", *video_args, "-map", "1:v", "-c:v", "mpeg4")
    with pytest.raises(ValueError, match="no audio track"):
        _run(data=silent_video, extract_audio=True)


def test_attached_cover_is_dropped_without_video_flag(tmp_path: Path, real_worker: None) -> None:
    encoded = _encode(tmp_path, "mp3", "-f", "lavfi", "-i", "color=red:s=32x32:d=0.04",
                      "-map", "0:a", "-map", "1:v", "-c:a", "libmp3lame", "-c:v", "mjpeg",
                      "-disposition:v:0", "attached_pic")
    part = _run(data=encoded)
    assert part.media_type == "audio/wav" and part.data.startswith(b"RIFF")
    assert "track" not in part.conversion


@pytest.fixture
def fake_worker(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bytes, list[str]]]:
    """A deterministic parser boundary fixture, independent of system packages."""
    calls: list[tuple[str, bytes, list[str]]] = []

    def execute(program: str, args: list[str], *, source: BinaryIO, output: BinaryIO,
                diagnostics: BinaryIO, output_limit: int, stop: Event) -> None:
        assert not stop.is_set()
        source.seek(0)
        content = source.read()
        calls.append((program, content, args))
        output.seek(0)
        output.truncate()
        diagnostics.seek(0)
        diagnostics.truncate()
        if content.startswith(b"RIFF"):
            rate, channels, payload = _readwav(content)
            kind = "wav"
        else:
            rate, channels, payload = int(args[args.index("-sample_rate") + 1]), 1, content
            kind = "s16le"
        if program == "ffprobe":
            assert "format=format_name,duration" in args[args.index("-show_entries") + 1]
            duration = len(payload) / (2 * channels * rate)
            result = {"streams": [{"index": 0, "codec_type": "audio", "channels": channels,
                      "sample_rate": rate, "codec_name": "pcm_s16le", "sample_fmt": "s16"}],
                      "format": {"format_name": kind, "duration": str(duration)}}
            output.write(json.dumps(result).encode())
        elif "framecrc" in args:
            frames = len(payload) // (2 * channels)
            output.write(f"#sample_rate 0: {rate}\n0, 0, 0, {frames}, {len(payload)}, 0\n".encode())
        else:
            filters = args[args.index("-af") + 1]
            window = filters.split(",")[0].removeprefix("atrim=").split(":")
            first, last = (int(value.split("=")[1]) for value in window)
            excerpt = payload[first * channels * 2:last * channels * 2]
            buf = io.BytesIO()
            with wave.open(buf, "wb") as out:
                out.setparams((channels, 2, rate, 0, "NONE", ""))
                out.writeframes(excerpt)
            output.write(buf.getvalue())
        assert output.tell() <= output_limit
        output.seek(0)

    monkeypatch.setattr(media, "_run", execute)
    return calls


def test_probe_and_sample_count_before_and_after_conversion(
    fake_worker: list[tuple[str, bytes, list[str]]],
) -> None:
    payload = _wav(512)
    part = _run(data=payload, start_s=0.002, end_s=0.009, filename="%unsafe?private")
    assert (part.start_s, part.end_s, part.total_s) == (0.002, 0.009, 0.064)
    assert len(fake_worker) == 5
    assert [program for program, _, _ in fake_worker] == [
        "ffprobe", "ffmpeg", "ffmpeg", "ffprobe", "ffmpeg",
    ]
    assert [data for _, data, _ in fake_worker] == [payload] * 3 + [part.data] * 2
    for _, _, args in fake_worker:
        assert args[args.index("-protocol_whitelist") + 1] == "fd"
        assert "%unsafe?private" not in str(args)


def test_duration_and_byte_limits_without_native_dependencies(
    monkeypatch: pytest.MonkeyPatch, fake_worker: list[tuple[str, bytes, list[str]]],
) -> None:
    assert media._MAX_PART == 36 * 1024 * 1024 and media._MAX_SECONDS == 1199
    monkeypatch.setattr(media, "_MAX_SECONDS", 1)
    monkeypatch.setattr(media, "_MAX_PART", 16044)
    exact = _wav(8000)
    assert _run(data=exact).data == exact
    long = _wav(8001)
    first = _run(data=long, max_bytes=100_000_000)
    assert (first.end_s, first.total_s, len(first.data)) == (1.0, 1.000125, 16044)
    assert first.deferred  # A real limit, even with only one sample left.
    last = _run(data=long, start_s=first.end_s)
    assert len(last.data) == 46 and last.end_s == last.total_s
    assert fake_worker


@pytest.mark.parametrize("duration", [1.125, 0.0, float("inf")])
def test_recut_wav_or_refuse_unverifiable_output(
    duration: float, monkeypatch: pytest.MonkeyPatch, fake_worker: list,
) -> None:
    monkeypatch.setattr(media, "_MAX_SECONDS", 1)
    probe = media._probe

    def padded(*args, **kwargs):
        result = probe(*args, **kwargs)
        return replace(result, duration_s=duration) if len(fake_worker) == 4 else result

    monkeypatch.setattr(media, "_probe", padded)
    if duration == 1.125:
        part = _run(data=_wav(16000))
        assert part.end_s == 0.875 and part.deferred
        assert len(_readwav(part.data)[2]) == 14000
        assert len(fake_worker) == 7  # Reconverted, reprobed and decoded the new cut.
    else:
        with pytest.raises(ValueError, match="WAV duration"):
            _run(data=_wav(16000))


def test_files_closed_and_slots_held_until_cancel_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    files: list[BinaryIO] = []
    entered, lock = Event(), Lock()
    count = 0

    def hang(*args: object, **kwargs: object) -> None:
        nonlocal count
        with lock:
            count += 1
            assert count <= 2
            for name in ("source", "output", "diagnostics"):
                files.append(kwargs[name])  # type: ignore[arg-type]
            if count == 2:
                entered.set()
        stop = kwargs["stop"]
        assert isinstance(stop, Event)
        assert stop.wait(3)
        sleep(0.05)  # Hold the slot through cleanup.
        with lock:
            count -= 1
        raise _worker._StoppedError

    monkeypatch.setattr(media, "_run", hang)

    async def scenario() -> None:
        jobs = [asyncio.create_task(prepare(_wav())) for _ in range(3)]
        assert await asyncio.to_thread(entered.wait, 2)
        jobs[2].cancel()  # queued, no worker or temporary files
        jobs[0].cancel()
        jobs[1].cancel()
        assert all(isinstance(r, asyncio.CancelledError)
                   for r in await asyncio.gather(*jobs, return_exceptions=True))

    asyncio.run(scenario())
    assert count == 0 and len(files) == 6 and all(file.closed for file in files)


def test_sandbox_dependencies_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_worker, "_BIN", "/missing-native-programs/")
    with pytest.raises(ValueError, match="isolated audio worker.*unavailable"):
        _run()


@pytest.mark.parametrize(("exit_code", "log", "out", "limit", "message"), [
    (1, b"bwrap: denied", b"", 128, "could not start"),
    (1, b"Unrecognized option 'fd'.", b"", 128, "could not start"),
    (1, b"error: private detail", b"", 128, "unsupported"),
    (0, b"z" * (256 * 1024 + 1), b"", 128, "diagnostic limit"),
    (0, b"", b"123", 2, "output limit"),
])
def test_worker_uses_safe_bounded_errors(
    monkeypatch: pytest.MonkeyPatch, exit_code: int, log: bytes, out: bytes, limit: int,
    message: str, tmp_path: Path,
) -> None:
    class Process:
        pid = 2**23

        def wait(self, timeout: float) -> int:
            return exit_code

        def poll(self) -> int:
            return exit_code

    def spawn(argv: list[str], *, stdin: BinaryIO, stdout: BinaryIO, stderr: BinaryIO,
              **options: object) -> Process:
        assert stdin.read() == b"private audio"
        assert not stdin.writable()
        assert options == {"env": {}, "cwd": "/", "close_fds": True}
        assert "--clearenv" in argv and "--unshare-all" in argv
        assert "--die-with-parent" in argv and "--disable-userns" in argv
        assert "--as-pid-1" in argv[:argv.index("--")]
        assert "--remount-ro" in argv and "--core=0" in argv
        stderr.write(log)
        stderr.flush()
        stdout.write(out)
        stdout.flush()
        return Process()

    monkeypatch.setattr(_worker.subprocess, "Popen", spawn)
    with ((tmp_path / "source").open("w+b") as source,
          (tmp_path / "scratch").open("w+b") as scratch,
          (tmp_path / "diagnostics").open("w+b") as diagnostics):
        source.write(b"private audio")
        with pytest.raises(ValueError, match=message) as exc:
            _worker._run("ffprobe", [], source=source, output=scratch, diagnostics=diagnostics,
                         output_limit=limit, stop=Event())
    assert "private detail" not in str(exc.value)


@pytest.mark.skipif(not shutil.which("sleep"), reason="requires a process to supervise")
def test_worker_kills_child_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_worker, "_argv", lambda *a: ["sleep", "20"])
    monkeypatch.setattr(_worker, "_WALL_SECONDS", 0.1)
    start = monotonic()
    with pytest.raises(ValueError, match="worker time limit"):
        _run()
    assert monotonic() - start < 2


def test_sandbox_leaves_no_children_under_subreaper(real_worker: None) -> None:
    result = subprocess.run([sys.executable, "-m", "tests.audio_subreaper"],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True,
                            text=True, timeout=25)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("after", [None, (99, 42), (11, 43), (11, 42)])
def test_worker_pin_rechecks_parent_and_start_time(
    monkeypatch: pytest.MonkeyPatch, after: tuple[int, int] | None,
) -> None:
    def stat(parent: int, start: int) -> bytes:
        return b"22 (name ) \xff) S %d " % parent + b"0 " * 17 + str(start).encode()

    files = Mock()
    files.return_value.read_bytes.side_effect = [
        b"22 ", stat(11, 42), stat(*after) if after else b"bad stat",
    ]
    kernel = Mock()
    kernel.pidfd_open.return_value = 55
    monkeypatch.setattr(_worker, "Path", files)
    monkeypatch.setattr(_worker, "os", kernel)
    fd = _worker._pin_worker(11)
    assert files.call_args_list == [call("/proc/11/task/11/children"),
                                    call("/proc/22/stat"), call("/proc/22/stat")]
    kernel.pidfd_open.assert_called_once_with(22)
    if after == (11, 42):
        assert fd == 55
        kernel.close.assert_not_called()
    else:
        assert fd is None
        kernel.close.assert_called_once_with(55)


def test_cleanup_does_not_pin_a_foreign_child_or_kill_an_exited_outer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files, kernel, outer = Mock(), Mock(), Mock(pid=11)
    files.return_value.read_bytes.side_effect = [b"22 ", b"22 (worker) S 99 " + b"0 " * 18]
    monkeypatch.setattr(_worker, "Path", files)
    monkeypatch.setattr(_worker, "os", kernel)
    _worker._stop_sandbox(outer)
    kernel.pidfd_open.assert_not_called()
    outer.wait.assert_called_once()
    outer.kill.assert_not_called()


@pytest.mark.parametrize("escalate", [False, True])
def test_cleanup_retries_early_cancel_and_targets_only_the_pinned_child(
    monkeypatch: pytest.MonkeyPatch, escalate: bool,
) -> None:
    events = Mock()
    events.outer.pid = 11
    events.pin.side_effect = [None, 55]  # cancelled before fork
    expired = subprocess.TimeoutExpired("bwrap", 0.01)
    events.outer.wait.side_effect = [expired, expired if escalate else 137, -signal.SIGKILL]
    events.kernel.waitid.side_effect = ChildProcessError  # reaped just before escalation
    monkeypatch.setattr(_worker, "monotonic", lambda: 1.0)
    monkeypatch.setattr(_worker, "_pin_worker", events.pin)
    monkeypatch.setattr(_worker, "os", events.kernel)
    monkeypatch.setattr(_worker, "signal", events.signals)
    events.signals.SIGKILL = signal.SIGKILL
    _worker._stop_sandbox(events.outer)
    expected = [call.pin(11), call.outer.wait(timeout=0.01), call.pin(11),
                call.signals.pidfd_send_signal(55, signal.SIGKILL),
                call.outer.wait(timeout=_worker._STOP_GRACE)]
    if escalate:
        expected.extend([call.outer.kill(), call.outer.wait(),
                         call.kernel.waitid(events.kernel.P_PIDFD, 55, events.kernel.WEXITED)])
    assert events.mock_calls == [*expected, call.kernel.close(55)]
