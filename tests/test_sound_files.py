"""Joining and raising OpenAI Sound's audio, with small synthetic clips."""

from __future__ import annotations

import io
import os
import stat
import struct
import threading
import wave
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from src.tools.sound.files import Wav, WavError, join, read_unchanged, read_wav, write_wav


def tone(peak: float, frames: int = 4800) -> Wav:
    wave_form = np.sin(np.arange(frames) * 0.05) * peak * 32767
    samples = np.repeat(np.rint(wave_form).astype("<i2"), 2)
    return Wav(48000, 2, samples.tobytes())


def peak(audio: Wav | bytes) -> float:
    pcm = audio.pcm if isinstance(audio, Wav) else audio
    return float(np.abs(np.frombuffer(pcm, "<i2").astype(int)).max()) / 32768


def float_wav(samples: np.ndarray, *, extensible: bool = False) -> bytes:
    body = samples.astype("<f4").tobytes()
    form = struct.pack("<HHIIHH", 0xFFFE if extensible else 3, 1, 24000, 96000, 4, 32)
    if extensible:
        form += struct.pack("<HHIH", 22, 32, 0, 3) + b"\0" * 14
    chunks = b"fmt " + struct.pack("<I", len(form)) + form
    chunks += b"LIST" + struct.pack("<I", 3) + b"odd\0"  # an odd chunk is padded
    chunks += b"data" + struct.pack("<I", len(body)) + body
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks


def test_a_quiet_clip_is_raised_to_just_below_full():
    raised, gain = join(tone(0.05))
    assert peak(raised) == pytest.approx(10 ** (-1.5 / 20), abs=0.001)
    assert gain == pytest.approx(16.8, abs=0.1)
    assert raised.seconds == pytest.approx(0.1)


def test_a_loud_clip_is_left_alone_and_near_silence_is_not_blown_up():
    loud = tone(0.95)
    assert join(loud) == (loud, 1.0)
    _, gain = join(tone(0.0005))
    assert gain == pytest.approx(10 ** 1.5)
    assert join(Wav(48000, 2, b"\0" * 400))[0].pcm == b"\0" * 400


def test_the_new_part_gets_the_clips_volume_and_the_old_part_stays_as_it_was():
    base, gain = join(tone(0.05))
    whole, level = join(tone(0.02), base, gain)
    assert level == gain
    assert whole.pcm.startswith(base.pcm)
    assert peak(whole.pcm[len(base.pcm):]) == pytest.approx(0.02 * gain, abs=0.001)


def test_a_louder_new_part_lowers_the_whole_clip_instead_of_distorting():
    base, gain = join(tone(0.05))
    whole, level = join(tone(0.5), base, gain)
    assert level < gain
    assert peak(whole) == pytest.approx(10 ** (-1.5 / 20), abs=0.001)
    assert peak(whole.pcm[:len(base.pcm)]) == pytest.approx(0.05 * level, abs=0.001)


def test_parts_of_another_format_are_not_joined():
    with pytest.raises(WavError, match="another WAV format"):
        join(Wav(24000, 1, b"\1\0"), tone(0.1), 1.0)


@pytest.mark.parametrize("extensible", [False, True])
def test_a_float_sample_is_raised_before_it_is_rounded(extensible):
    quiet = np.sin(np.arange(2400) * 0.05) * 0.002
    audio = read_wav(float_wav(np.append(quiet, np.nan), extensible=extensible))
    assert (audio.rate, audio.channels) == (24000, 1)
    # Rounded first, a peak of 65 steps would be left: the detail would be lost.
    assert len(set(np.frombuffer(audio.pcm, "<i2").tolist())) > 1000


def test_reading_what_was_written_gives_the_same_audio(tmp_path):
    audio, target = tone(0.4), tmp_path / "sound" / "clip.wav"
    digest = write_wav(target, audio)
    assert read_unchanged(target, digest) == audio
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert [item.name for item in target.parent.iterdir()] == ["clip.wav"]
    with wave.open(str(target)) as other:  # any other program can read it
        assert (other.getframerate(), other.getnchannels()) == (48000, 2)
        assert other.readframes(other.getnframes()) == audio.pcm


def test_an_edited_or_missing_copy_is_not_ours(tmp_path):
    target = tmp_path / "clip.wav"
    digest = write_wav(target, tone(0.4))
    write_wav(target, tone(0.3))
    assert read_unchanged(target, digest) is None
    assert read_unchanged(tmp_path / "none.wav", digest) is None


def test_two_writers_of_one_clip_do_not_disturb_each_other(tmp_path, monkeypatch):
    both, replace = threading.Barrier(2, timeout=5), os.replace

    def together(source, target):
        both.wait()
        replace(source, target)

    monkeypatch.setattr("src.tools.sound.files.os.replace", together)
    with ThreadPoolExecutor(2) as pool:
        written = [pool.submit(write_wav, tmp_path / "clip.wav", tone(0.4)) for _ in range(2)]
        [digest] = {item.result() for item in written}
    assert read_unchanged(tmp_path / "clip.wav", digest) == tone(0.4)
    assert [item.name for item in tmp_path.iterdir()] == ["clip.wav"]


def test_a_failed_write_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr("src.tools.sound.files.os.replace", _full_disk)
    with pytest.raises(OSError):
        write_wav(tmp_path / "clip.wav", tone(0.4))
    assert not list(tmp_path.iterdir())


def _full_disk(*_args):
    raise OSError(28, "No space left on device")


def _pcm_wav(width: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setparams((1, width, 48000, 0, "NONE", ""))
        out.writeframes(b"\0" * width * 10)
    return buffer.getvalue()


@pytest.mark.parametrize("data", [
    b"", b"<html>expired</html>", b"RIFF\0\0\0\0WAVE", _pcm_wav(3), _pcm_wav(2)[:44],
])
def test_anything_else_is_refused(data):
    with pytest.raises(WavError):
        read_wav(data)
