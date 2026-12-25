"""The audio in OpenAI Sound's files: joining, loudness, and plain 16-bit WAV files."""

from __future__ import annotations

import hashlib
import os
import secrets
import struct
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

_CEILING = 10 ** (-1.5 / 20)  # loudest moment of a raised clip: 1.5 dB below full
_MAX_GAIN = 10 ** (30 / 20)  # never lift near silence to a roar of noise
_BLOCK = 1 << 20


class WavError(ValueError):
    """Not a WAV this module can read."""


@dataclass(frozen=True, slots=True)
class Wav:
    rate: int
    channels: int
    pcm: bytes = field(repr=False)  # signed 16-bit little-endian

    @property
    def seconds(self) -> float:
        return len(self.pcm) / (self.rate * self.channels * 2)


def _chunks(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise WavError("not a WAV file")
    at = 12
    while at + 8 <= len(data):
        size = int.from_bytes(data[at + 4:at + 8], "little")
        yield data[at:at + 4], data[at + 8:at + 8 + size]
        at += 8 + size + size % 2


def _to_int16(samples, gain: float) -> bytes:
    import numpy as np

    out = bytearray()
    for start in range(0, len(samples), _BLOCK):
        block = samples[start:start + _BLOCK].astype(np.float32) * gain
        out += np.rint(block).clip(-32768, 32767).astype("<i2").tobytes()
    return bytes(out)


def read_wav(data: bytes) -> Wav:
    """16-bit audio as it is. 32-bit float audio is raised first, then rounded:
    voice samples come as quiet floats and would lose detail the other way round."""
    import numpy as np

    parts: dict[bytes, bytes] = {}
    for name, body in _chunks(data):
        parts.setdefault(name, body)
    form, body = parts.get(b"fmt ", b""), parts.get(b"data", b"")
    if len(form) < 16 or not body:
        raise WavError("incomplete WAV file")
    tag, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", form)
    if tag == 0xFFFE and len(form) >= 26:
        tag = int.from_bytes(form[24:26], "little")
    if (tag, bits) not in ((1, 16), (3, 32)) or channels not in (1, 2) or not rate:
        raise WavError("unsupported WAV format")
    frame = channels * bits // 8
    body = body[:len(body) // frame * frame]
    if tag == 3:
        samples = np.nan_to_num(np.frombuffer(body, "<f4"), posinf=0.0, neginf=0.0)
        peak = float(np.abs(samples).max(initial=0.0))
        body = _to_int16(samples, min(_CEILING / peak if peak else 1.0, _MAX_GAIN) * 32768)
    return Wav(rate, channels, body)


def join(part: Wav, base: Wav | None = None, gain: float = 1.0) -> tuple[Wav, float]:
    """(the earlier audio followed by the new part, the volume applied to all of it).

    The service's speech and quiet ambience arrive some 20 dB below normal, so a
    clip is raised until its loudest moment is just below full. ``base`` already
    has ``gain`` applied: the new part gets the same volume, so the voice does not
    jump, and both are lowered together when the new part would distort.
    """
    import numpy as np

    new = np.frombuffer(part.pcm, "<i2")
    peak = max(int(new.max(initial=0)), -int(new.min(initial=0)))
    best = min(max(1.0, _CEILING * 32768 / peak), _MAX_GAIN) if peak else _MAX_GAIN
    if base is None:
        return Wav(part.rate, part.channels, _to_int16(new, best)), best
    if (base.rate, base.channels) != (part.rate, part.channels):
        raise WavError("the new part has another WAV format than the clip")
    level = min(gain, best)
    before = base.pcm
    if level < gain:
        before = _to_int16(np.frombuffer(before, "<i2"), level / gain)
    return Wav(part.rate, part.channels, before + _to_int16(new, level)), level


def write_wav(path: Path, wav: Wav) -> str:
    """Write the file in one step and return its SHA-256."""
    stride = wav.channels * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(wav.pcm), b"WAVE", b"fmt ", 16, 1, wav.channels,
        wav.rate, wav.rate * stride, stride, 16, b"data", len(wav.pcm))
    path.parent.mkdir(mode=0o700, exist_ok=True)
    # Its own temporary file: the same clip may be fetched twice at once.
    part = path.with_name(f".{path.name}.{secrets.token_hex(4)}.part")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with open(fd, "wb") as out:
            out.write(header)
            out.write(wav.pcm)
        os.replace(part, path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    digest = hashlib.sha256(header)
    digest.update(wav.pcm)
    return digest.hexdigest()


def read_unchanged(path: Path, digest: str) -> Wav | None:
    """Our own copy, or None when it is gone or somebody edited it."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return read_wav(data) if hashlib.sha256(data).hexdigest() == digest else None
