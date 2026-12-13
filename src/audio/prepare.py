"""Validate media bytes and return one bounded packet or PCM sample window."""

import asyncio
import json
import math
import struct
from dataclasses import dataclass, field
from tempfile import TemporaryFile
from threading import BoundedSemaphore, Event
from typing import BinaryIO

from ._worker import _run, _StoppedError

_MAX_SOURCE = 256 * 1024 * 1024
_MAX_PART = 36 * 1024 * 1024
_MAX_SECONDS = 1199  # Leave a second below the service limit, including container padding.
_SLOTS = BoundedSemaphore(2)
_BATCH = 65_536
_FORMATS = "wav,mp3,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,ogg,flac,aiff"
_COMMON = ["-hide_banner", "-max_alloc", "67108864", "-v", "error"]
_WAV = {"pcm_u8", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_f64le"}
_COPY_MUXER = {
    ("audio/mpeg", "mp3"): "mp3", ("audio/mp4", "aac"): "ipod",
    ("audio/ogg", "vorbis"): "ogg", ("audio/ogg", "opus"): "ogg",
    ("audio/webm", "opus"): "webm",
}


@dataclass(frozen=True, slots=True)
class Prepared:
    data: bytes = field(repr=False)
    media_type: str
    start_s: float
    end_s: float
    total_s: float
    conversion: str
    # Keep exact sample boundaries for replay. Packet rounding alone does not
    # leave another window to listen to.
    deferred: bool = False


@dataclass(frozen=True, slots=True)
class _Stream:
    index: int
    codec: str
    channels: int
    rate: int
    sample_format: str
    bits: int
    initial_padding: int = 0


@dataclass(frozen=True, slots=True)
class _Probe:
    stream: _Stream
    mime: str
    passthrough: bool
    extraction_track: int | None
    duration_s: float

    @property
    def fits_duration(self) -> bool:
        return 0 < self.duration_s <= _MAX_SECONDS

    def shorter_end(self, last: int, rate: int) -> int:
        # A missing duration or an overrun of an entire window cannot be
        # repaired by trimming. Never use container metadata to extend a cut.
        if not _MAX_SECONDS < self.duration_s < 2 * _MAX_SECONDS:
            return 0
        return last - math.ceil((self.duration_s - _MAX_SECONDS) * rate)


def _input(rate: int | None) -> list[str]:
    formats = (["-f", "s16le", "-sample_rate", str(rate), "-ch_layout", "mono"]
               if rate is not None else ["-format_whitelist", _FORMATS])
    return ["-threads", "1", "-err_detect", "explode", "-protocol_whitelist", "fd",
            "-max_streams", "32", "-probesize", "8388608", "-analyzeduration", "5000000",
            *formats, "-fd", "0", "-i", "fd:"]


def _webm(data: bytes) -> bool:
    # FFmpeg uses one demuxer for Matroska and WebM; only WebM can pass through.
    def vint(pos: int) -> tuple[int, int]:
        width = 9 - data[pos].bit_length()
        if width > 8 or pos + width > limit:
            raise ValueError
        value = int.from_bytes(data[pos:pos + width]) ^ (1 << (7 * width))
        return value, pos + width

    if not data.startswith(b"\x1a\x45\xdf\xa3"):
        return False
    limit = len(data)
    try:
        length, pos = vint(4)
        limit = min(limit, pos + length)
        while pos < limit:
            _, after_id = vint(pos)
            length, start = vint(after_id)
            if data[pos:after_id] == b"\x42\x82":
                return start + length <= limit and data[start:start + length] == b"webm"
            pos = start + length
    except (IndexError, ValueError):
        pass
    return False


def _check_ogg(data: bytes, stop: Event) -> None:
    # FFmpeg can silently accept an Ogg prefix as EOF, losing the final page.
    # Verify page framing and terminal flags separately (the decoder checks CRCs).
    pos = 0
    active: set[bytes] = set()
    message = "Ogg audio has malformed or incomplete pages."
    while pos < len(data):
        if stop.is_set():
            raise _StoppedError
        if len(data) - pos < 27 or data[pos:pos + 5] != b"OggS\x00":
            raise ValueError(message)
        flags, seg_count = data[pos + 5], data[pos + 26]
        serial = data[pos + 14:pos + 18]
        page_table = pos + 27
        after_table = page_table + seg_count
        if after_table > len(data):
            raise ValueError(message)
        if flags & 2:
            if serial in active or len(active) >= 32:
                raise ValueError(message)
            active.add(serial)
        if serial not in active:
            raise ValueError(message)
        if flags & 4:
            active.remove(serial)
        pos = after_table + sum(data[page_table:after_table])
    if pos != len(data) or active:
        raise ValueError(message)


def _check_mp4(data: bytes, stop: Event) -> None:
    # Reject a truncated top-level box even when its missing tail is only metadata.
    pos = 0
    while pos < len(data):
        if stop.is_set():
            raise _StoppedError
        remaining = len(data) - pos
        if remaining < 8:
            break
        size = struct.unpack_from(">I", data, pos)[0]
        if size == 0:
            return  # An unbounded final box is explicitly defined as extending to EOF.
        minimum = 8
        if size == 1:
            minimum = 16
            if remaining < minimum:
                break
            size = struct.unpack_from(">Q", data, pos + 8)[0]
        if not minimum <= size <= remaining:
            break
        pos += size
    if pos != len(data):
        raise ValueError("MP4 audio has malformed or incomplete boxes.")


def _check_mp3(data: bytes) -> None:
    # An MP3 without an index can legally end at any complete frame. When a
    # Xing/Info header does advertise the byte count, do not accept a shorter file.
    pos = 0
    if data.startswith(b"ID3") and len(data) >= 10 and all(b < 128 for b in data[6:10]):
        size = sum(value << (7 * i) for i, value in enumerate(reversed(data[6:10])))
        pos = 10 + size + (10 if data[3] == 4 and data[5] & 0x10 else 0)
    if pos + 4 > len(data):
        return
    header = int.from_bytes(data[pos:pos + 4], "big")
    version = (header >> 19) & 3
    if header >> 21 != 0x7FF or version == 1 or (header >> 17) & 3 != 1:
        return
    mono = (header >> 6) & 3 == 3
    side_info = (17 if mono else 32) if version == 3 else (9 if mono else 17)
    # FFmpeg reads this offset regardless of the CRC protection bit.
    index = pos + 4 + side_info
    if data[index:index + 4] not in (b"Xing", b"Info") or index + 8 > len(data):
        return
    flags = int.from_bytes(data[index + 4:index + 8], "big")
    if flags & 2:
        size_pos = index + 8 + (4 if flags & 1 else 0)
        expected = int.from_bytes(data[size_pos:size_pos + 4], "big")
        if size_pos + 4 > len(data) or expected > len(data) - pos:
            raise ValueError("MP3 audio ends before its advertised byte count.")


def _probe(
    source: BinaryIO, scratch: BinaryIO, log: BinaryIO, stop: Event, *,
    prefix: bytes, raw_rate: int | None = None, extract: bool = False, track: int | None = None,
) -> _Probe:
    _run(
        "ffprobe", [*_COMMON, *_input(raw_rate), "-of", "json", "-show_entries",
                    "stream=index,codec_type,codec_name,codec_tag_string,sample_fmt,sample_rate,"
                    "channels,bits_per_raw_sample,bits_per_sample,initial_padding:"
                    "stream_disposition=attached_pic:format=format_name,duration"],
        source=source, output=scratch, diagnostics=log, output_limit=64 * 1024, stop=stop,
    )
    if log.read(1):
        raise ValueError("Audio could not be cleanly probed.")
    try:
        metadata = json.load(scratch)
        streams = metadata["streams"]
        audio = [item for item in streams if item["codec_type"] == "audio"]
        video = any(item["codec_type"] == "video" and not item["disposition"].get("attached_pic")
                    for item in streams)
        fmt = metadata["format"]["format_name"].split(",")[0]
        # Streaming sources can lack a duration. Still decode them, but only
        # send a container whose duration the worker can verify.
        duration = float(metadata["format"].get("duration", 0))
    except (KeyError, AttributeError, TypeError, ValueError):
        raise ValueError("Audio metadata could not be verified.") from None
    if not audio:
        raise ValueError("The media has no audio track.")
    if video and not extract:
        raise ValueError(
            "Video audio requires explicit extraction: call again with extract_audio=true."
        )
    if len(audio) > 1 and track is None:
        raise ValueError("Multiple audio tracks are present; select a zero-based audio track.")
    track = 0 if track is None else track
    if track >= len(audio):
        raise ValueError("The selected audio track does not exist.")
    item = audio[track]
    try:
        if item.get("codec_tag_string") in {"enca", "drms"}:
            raise ValueError
        stream = _Stream(int(item["index"]), item["codec_name"], int(item["channels"]),
                         int(item["sample_rate"]), item["sample_fmt"],
                         int(item.get("bits_per_raw_sample") or item.get("bits_per_sample") or 0),
                         int(item.get("initial_padding") or 0))
    except (KeyError, TypeError, ValueError):
        raise ValueError("The audio track has unknown or encrypted encoding parameters.") from None
    if not (1 <= stream.channels <= 8 and 1 <= stream.rate <= 384_000):
        raise ValueError("The audio track has an unsupported channel count or sample rate.")
    mime, verified = {
        "wav": ("audio/wav", stream.codec in _WAV and prefix.startswith(b"RIFF")),
        "mp3": ("audio/mpeg", stream.codec == "mp3"),
        "mov": ("audio/mp4", stream.codec in {"aac", "alac"} and prefix[4:8] == b"ftyp"
                and prefix[8:12] in {b"M4A ", b"isom", b"iso2", b"mp41", b"mp42", b"dash"}),
        "matroska": ("audio/webm", stream.codec in {"opus", "vorbis"} and _webm(prefix)),
        "ogg": ("audio/ogg", stream.codec in {"opus", "vorbis"}),
    }.get(fmt, ("", False))
    extraction = video or extract or len(audio) > 1
    return _Probe(stream, mime, verified and len(streams) == 1 and not extraction,
                  track if extraction else None, duration)


def _samples(
    source: BinaryIO, scratch: BinaryIO, log: BinaryIO, stop: Event,
    stream: _Stream, raw_rate: int | None,
) -> int:
    # Count compact rows for batches of decoded frames, not reported container duration.
    _run(
        "ffmpeg", [*_COMMON, "-nostdin", "-xerror", "-filter_threads", "1", *_input(raw_rate),
                   "-map", f"0:{stream.index}", "-map_metadata", "-1", "-af",
                   f"asetpts=N/SR/TB,asetnsamples=n={_BATCH}:p=0", "-threads", "1",
                   "-c:a", "pcm_s16le", "-f", "framecrc", "pipe:1"],
        source=source, output=scratch, diagnostics=log, output_limit=2 * 1024 * 1024, stop=stop,
    )
    if log.read(1):
        raise ValueError("The audio track could not be fully decoded.")
    count = 0
    rates = []
    try:
        for line in scratch:
            if line.startswith(b"#sample_rate 0:"):
                rates.append(int(line.partition(b":")[2]))
            if line.startswith(b"#"):
                continue
            index, _, _, duration, length, *_ = line.split(b",")
            frames = int(duration)
            if not (int(index) == 0 and 0 < frames <= _BATCH
                    and int(length) == frames * stream.channels * 2):
                raise ValueError
            count += frames
        if rates != [stream.rate] or count <= 0:
            raise ValueError
    except ValueError:
        raise ValueError("Audio has no stable, decodable sample count.") from None
    return count


def _raw_rate(data: bytes, filename: str, media_type: str, rate: int | None) -> int | None:
    mime, _, params = media_type.lower().partition(";")
    mime = mime.strip()
    explicit = mime in {"audio/pcm", "audio/x-pcm", "audio/s16le", "audio/x-raw"}
    generic = mime in {"", "application/octet-stream"}
    named = filename.lower().endswith(".pcm")
    unnamed = not filename or "." not in filename
    recognizable = (
        data.startswith((b"RIFF", b"RF64", b"RIFX", b"FORM", b"ID3", b"fLaC", b"OggS",
                         b"\x1a\x45\xdf\xa3"))
        or data[4:8] in {b"ftyp", b"moov", b"mdat", b"wide"}
    )
    if recognizable or not (explicit or generic and (named or unnamed and rate is not None)):
        return None
    if type(rate) is not int or not 8_000 <= rate <= 48_000:
        raise ValueError("Raw PCM needs an explicit sample_rate_hz from 8000 to 48000.")
    allowed = {"channels": "1", "format": "s16le", "rate": str(rate)}
    if explicit and params and any(
        not sep or allowed.get(key.strip()) != value.strip().strip('"')
        for key, sep, value in (param.partition("=") for param in params.split(";"))
    ):
        raise ValueError("Raw PCM must be mono signed 16-bit little-endian at the given rate.")
    if len(data) % 2:
        raise ValueError("Raw PCM has an incomplete 16-bit sample.")
    return rate


def _ceil_sample(seconds: float, rate: int) -> int:
    # A continuation offset can be one floating-point ULP above its exact sample.
    return math.ceil(math.nextafter(seconds * rate, -math.inf))


def _pcm_codec(stream: _Stream, voice: bool) -> tuple[str, int]:
    # A decoder's floating-point working format is not the source precision.
    lossless = stream.codec.startswith("pcm_") or stream.codec in {"flac", "alac", "wavpack"}
    if not voice and lossless and stream.bits > 16:
        return "pcm_s24le", 3
    return "pcm_s16le", 2


@dataclass(frozen=True, slots=True)
class _Cut:
    skip: int
    packets: int
    first: int
    last: int
    frame_samples: int
    byte_limited: bool


def _packet_window(
    source: BinaryIO, scratch: BinaryIO, log: BinaryIO, stop: Event, *,
    stream: _Stream, start: int, end: int, max_bytes: int,
) -> _Cut | None:
    # Packet timestamps can include encoder delay, edits, or gaps. Count decoded
    # samples beside each packet instead. Keep only the boundaries, not an index
    # proportional to the recording. Bound the side report even for tiny packets.
    _run(
        "ffprobe", [*_COMMON, *_input(None), "-select_streams", str(stream.index),
                    "-read_intervals", "%+#500000", "-show_entries",
                    "packet=size:frame=nb_samples", "-of", "csv"],
        source=source, output=scratch, diagnostics=log, output_limit=16 * 1024 * 1024,
        stop=stop,
    )
    if log.read(1):
        raise ValueError("The recording's packet boundaries could not be verified.")
    position = skip = first = packets = last = 0
    previous_size = frame_samples = 0
    byte_limited = False
    priming = stream.initial_padding if stream.codec == "opus" else 0
    remaining = max_bytes - 4096  # container headers and index
    for line in scratch:
        if stop.is_set():
            raise _StoppedError
        kind, _, fields = line.partition(b",")
        if kind not in (b"packet", b"frame"):
            continue  # Some ffprobe versions print side-data on separate lines.
        number = fields.partition(b",")[0].strip()
        if not number.isdigit() or len(number) > 9:
            return None
        value = int(number)
        if not 0 < value <= _MAX_SOURCE:
            return None
        if kind == b"packet":
            # A fresh Opus stream skips its initial padding again. Vorbis
            # consumes one prior packet to initialize overlap. Account for
            # both so reopening the reported range does not drift forward.
            if position + (priming if skip else 0) < start:
                skip += 1
                previous_size = value
                continue
            if not packets:
                first = position
                if skip and stream.codec == "vorbis":
                    skip -= 1
                    packets += 1
                    remaining -= previous_size + 16
            remaining -= value + 16  # per-packet framing / seek table
            packets += 1
        else:
            frame_samples = value
            position += value
            # An over-budget packet that crosses the requested end would
            # have been dropped anyway. Check its frame before deferring.
            if position > end or remaining < 0:
                byte_limited = position <= end
                packets -= 1
                break
            last = position
            if position == end:
                break
    # Too short to remux reliably, or beyond the bounded report: use exact PCM.
    if packets < 3 or last <= first:
        return None
    return _Cut(skip, packets, first, last, frame_samples, byte_limited)


def _remux(
    source: BinaryIO, part: BinaryIO, scratch: BinaryIO, log: BinaryIO, stop: Event, *,
    info: _Probe, muxer: str, cut: _Cut, max_bytes: int,
) -> _Probe:
    stream = info.stream
    # Drop by ordinal, not by a timestamp seek. The bitstream filter's amount=0
    # leaves packet bytes unchanged. Keep negative priming timestamps on a
    # prefix, except for Vorbis where they would shorten the last page.
    options: list[str] = []
    if cut.skip or stream.codec == "vorbis":
        options = ["-bsf:a", f"noise=amount=0:drop='lt(n,{cut.skip})',"
                   "setts=pts=PTS-STARTPTS:dts=DTS-STARTDTS"]
        if muxer == "mp3":
            # A new Xing header invents encoder delay for a mid-stream start.
            options += ["-write_xing", "0"]
    _run(
        "ffmpeg", [*_COMMON, "-nostdin", "-xerror", *_input(None), "-map", f"0:{stream.index}",
                   "-map_metadata", "-1", "-map_chapters", "-1", "-c:a", "copy", *options,
                   "-frames:a", str(cut.packets), "-f", muxer, "-fd", "1", "fd:"],
        source=source, output=part, diagnostics=log, output_limit=max_bytes, stop=stop,
    )
    if log.read(1):
        raise ValueError("Audio packets could not be copied cleanly.")
    result = _probe(part, scratch, log, stop, prefix=part.read(4096))
    if (not result.passthrough or result.mime != info.mime or result.stream.codec != stream.codec
            or result.stream.channels != stream.channels or result.stream.rate != stream.rate):
        raise ValueError("The copied audio stream did not match the source.")
    return result


def _copy_window(
    source: BinaryIO, part: BinaryIO, scratch: BinaryIO, log: BinaryIO, stop: Event, *,
    info: _Probe, muxer: str, start: int, requested: int, count: int, max_bytes: int,
) -> Prepared | None:
    stream = info.stream
    end = min(requested, start + _MAX_SECONDS * stream.rate)
    # Encoder delay and padding count toward the service's container limit,
    # not the source timeline. Recut once from the original; otherwise use PCM.
    for _ in range(2):
        cut = _packet_window(source, scratch, log, stop, stream=stream, start=start,
                             end=end, max_bytes=max_bytes)
        if cut is None:
            return None
        result = _remux(source, part, scratch, log, stop, info=info, muxer=muxer,
                        cut=cut, max_bytes=max_bytes)
        if result.fits_duration:
            break
        end = result.shorter_end(cut.last, stream.rate)
        if end <= start:
            return None
    else:
        return None
    measured = _samples(part, scratch, log, stop, result.stream, None)
    # Reopening Opus/Vorbis can consume new priming samples. Conversely a raw
    # MP3 cut at EOF may include the final encoder padding. Do not report that
    # padding as source material or allow it to exceed the service limit.
    length = cut.last - cut.first
    padding = muxer == "mp3" and cut.last == count and measured - length <= 2304
    if (measured > stream.rate * _MAX_SECONDS or (measured > length and not padding)
            or length - measured > stream.rate // 2):
        return None
    first = max(cut.first, cut.last - measured) if cut.skip else 0
    last = min(cut.last, first + measured)
    # Frame lengths can vary within a recording. A larger unexplained gap
    # (e.g. an exhausted packet report) needs exact PCM instead.
    if not cut.byte_limited and end - last > cut.frame_samples:
        return None
    part.seek(0)
    conversion = f"{stream.codec} stream copy"
    if info.extraction_track is not None:
        conversion = f"Extracted audio track {info.extraction_track}; {conversion}"
    return Prepared(part.read(), info.mime, first / stream.rate, last / stream.rate,
                    count / stream.rate, conversion, deferred=cut.byte_limited or end < requested)


def _convert(
    source: BinaryIO, output: BinaryIO, log: BinaryIO, stop: Event, *,
    raw_rate: int | None, info: _Probe, start: int, end: int, max_bytes: int, voice: bool,
) -> tuple[int, str]:
    stream = info.stream
    codec, width = _pcm_codec(stream, voice)
    channels, rate = (1, 16_000) if voice else (stream.channels, stream.rate)
    # Bitexact WAV overhead: RIFF/data + basic or extensible fmt.
    header = 44 + (24 if channels > 2 or rate > 48_000 or width > 2 else 0)
    stride = channels * width
    max_frames = ((max_bytes & ~1) - header) // stride  # RIFF word padding
    end = min(end, start + max_frames * stream.rate // rate)
    if end <= start:
        raise ValueError("The audio byte limit is too small for a WAV window.")
    filters = f"atrim=start_sample={start}:end_sample={end},asetpts=N/SR/TB"
    if rate != stream.rate:
        # Very short input may not flush a resampling filter at all. Give it enough
        # trailing context, then cut that padding at exactly the output sample boundary.
        frames = ((end - start) * rate + stream.rate - 1) // stream.rate
        filters += f",apad=pad_len=512,aresample={rate},atrim=end_sample={frames}"
    _run(
        "ffmpeg", [*_COMMON, "-nostdin", "-xerror", "-filter_threads", "1", *_input(raw_rate),
                   "-map", f"0:{stream.index}", "-map_metadata", "-1", "-map_chapters", "-1",
                   "-af", filters, "-ac", str(channels), "-ar", str(rate), "-threads", "1",
                   "-fflags", "+bitexact", "-flags:a", "+bitexact", "-c:a", codec, "-f", "wav",
                   "-fd", "1", "fd:"],
        source=source, output=output, diagnostics=log, output_limit=max_bytes, stop=stop,
    )
    if log.read(1):
        raise ValueError("The selected audio window could not be converted cleanly.")
    change = ("Wrapped mono signed 16-bit little-endian PCM in WAV"
              if raw_rate is not None and not voice else f"{stream.codec} to {codec} WAV")
    if info.extraction_track is not None:
        change = f"Extracted audio track {info.extraction_track}; {change}"
    if voice and (channels != stream.channels or rate != stream.rate
                  or stream.sample_format not in {"s16", "s16p"}):
        change += "; lossy speech conversion to mono 16 kHz"
    elif stream.bits > width * 8:
        change += f"; lossy precision reduction to {width * 8} bits"
    return end, change


def _prepare(
    data: bytes, *, start: float, end: float | None, raw_rate: int | None,
    extract: bool, track: int | None, voice: bool, max_bytes: int, stop: Event,
) -> Prepared:
    # Anonymous temporary files are private and reclaimed even on process exit.
    with TemporaryFile() as source, TemporaryFile() as scratch, TemporaryFile() as log:
        if data.startswith(b"OggS"):
            _check_ogg(data, stop)
        elif data[4:8] == b"ftyp":
            _check_mp4(data, stop)
        view = memoryview(data)
        for offset in range(0, len(data), 1024 * 1024):
            if stop.is_set():
                raise _StoppedError
            source.write(view[offset:offset + 1024 * 1024])
        info = _probe(source, scratch, log, stop, prefix=data[:4096], raw_rate=raw_rate,
                      extract=extract, track=track)
        stream = info.stream
        if info.mime == "audio/mpeg" and stream.codec == "mp3":
            _check_mp3(data)
        count = _samples(source, scratch, log, stop, stream, raw_rate)
        if raw_rate is not None and count != len(data) // 2:
            raise ValueError("Raw PCM length does not match the decoded samples.")
        total = count / stream.rate
        if start >= total or (end is not None and end > total):
            raise ValueError("The requested audio range is outside the recording.")
        first = _ceil_sample(start, stream.rate)
        requested = count if end is None else min(count, _ceil_sample(end, stream.rate))
        last = min(requested, first + _MAX_SECONDS * stream.rate)
        if last <= first:
            raise ValueError("The requested range contains no playable samples.")
        if (info.passthrough and info.fits_duration and first == 0 and last == count
                and len(data) <= max_bytes):
            return Prepared(data, info.mime, 0.0, total, total, "unchanged")

        with TemporaryFile() as part:
            muxer = _COPY_MUXER.get((info.mime, stream.codec))
            if muxer and (first or last < count or len(data) > max_bytes or not info.fits_duration):
                copied = _copy_window(source, part, scratch, log, stop, info=info, muxer=muxer,
                                      start=first, requested=requested, count=count,
                                      max_bytes=max_bytes)
                if copied is not None:
                    return copied
            for _ in range(2):
                last, conversion = _convert(source, part, log, stop, raw_rate=raw_rate, info=info,
                                            start=first, end=last, max_bytes=max_bytes, voice=voice)
                part.seek(0)
                probed = _probe(part, scratch, log, stop, prefix=part.read(4096))
                if probed.fits_duration:
                    break
                last = probed.shorter_end(last, stream.rate)
                if last <= first:
                    break
            if not probed.fits_duration:
                raise ValueError("Could not verify the prepared WAV duration within the limit.")
            result_stream = probed.stream
            measured = _samples(part, scratch, log, stop, result_stream, None)
            rate, channels = (16_000, 1) if voice else (stream.rate, stream.channels)
            if (probed.mime != "audio/wav" or not probed.passthrough
                or (result_stream.rate, result_stream.channels) != (rate, channels)
                or abs(measured * stream.rate - (last - first) * rate) >= stream.rate
                or measured > rate * _MAX_SECONDS):
                raise ValueError("The prepared audio window did not match the selected range.")
            part.seek(0)
            result = part.read(max_bytes + 1)
            if len(result) > max_bytes:
                raise ValueError("The prepared audio exceeds the byte limit.")
        return Prepared(result, "audio/wav", first / stream.rate, last / stream.rate,
                        total, conversion, deferred=last < requested)


async def prepare(
    data: bytes, *, filename: str = "", media_type: str = "", start_s: float = 0.0,
    end_s: float | None = None, sample_rate_hz: int | None = None,
    extract_audio: bool = False, track: int | None = None, voice: bool = False,
    max_bytes: int = 36 * 1024 * 1024,
) -> Prepared:
    """Return one part; use its actual ``end_s`` to continue on the same source.

    Times are relative to the selected track's decoded samples. ``track`` is zero-based
    among audio streams. Source fetching, retention, and aggregate budgets belong to callers.
    """
    if not isinstance(data, bytes) or not data:
        raise ValueError("Provide nonempty audio bytes.")
    if len(data) > _MAX_SOURCE:
        raise ValueError("Audio exceeds the 256 MiB source limit; provide a smaller export.")
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("The audio byte limit must be a positive integer.")
    if track is not None and (type(track) is not int or track < 0):
        raise ValueError("Choose a nonnegative, zero-based audio track.")
    try:
        if (not isinstance(start_s, (int, float)) or isinstance(start_s, bool)
            or not math.isfinite(start_s) or start_s < 0
            or (end_s is not None and (not isinstance(end_s, (int, float))
                or isinstance(end_s, bool) or not math.isfinite(end_s) or end_s <= start_s))):
            raise ValueError
    except (OverflowError, ValueError):
        raise ValueError("Provide a finite, nonnegative start and a later audio end.") from None

    raw_rate = _raw_rate(data, filename, media_type, sample_rate_hz)
    while not _SLOTS.acquire(blocking=False):
        await asyncio.sleep(0.025)
    stop = Event()

    def work() -> Prepared:
        try:
            return _prepare(data, start=start_s, end=end_s, raw_rate=raw_rate,
                            extract=extract_audio, track=track, voice=voice,
                            max_bytes=min(max_bytes, _MAX_PART), stop=stop)
        except OSError:
            raise ValueError("Audio could not be processed in private temporary storage.") from None
        finally:
            _SLOTS.release()

    pending = asyncio.create_task(asyncio.to_thread(work))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        stop.set()
        try:
            await asyncio.shield(pending)
        except (_StoppedError, ValueError):
            pass
        raise
