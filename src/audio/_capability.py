"""Process-local readiness of the actual Linux audio sandbox."""

import asyncio
import os
import re
import struct
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from tempfile import TemporaryFile
from threading import Event, Lock
from time import monotonic

from ..odin_log import get_logger
from . import _worker

log = get_logger("audio")

_TTL = 300.0
_PROBE_SECONDS = 1.5
_WAIT_SECONDS = _PROBE_SECONDS + 0.25
_MIN_VERSION = (6, 1)

# Eight samples of mono, 8 kHz PCM. Only built-in bytes reach the probe.
_PCM = b"\x01\x00\xff\xff" * 4
_WAV = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(_PCM), b"WAVE",
                   b"fmt ", 16, 1, 1, 8000, 16000, 2, 16, b"data", len(_PCM)) + _PCM
_INPUT = ["-v", "error", "-protocol_whitelist", "fd", "-format_whitelist", "wav",
          "-fd", "0", "-i", "fd:"]


def _probe() -> str | None:
    """Return a safe dependency diagnosis, or None after a proven decode."""
    if sys.platform != "linux":
        return "the audio sandbox requires Linux"
    for binary in ("bwrap", "prlimit", "ffprobe", "ffmpeg"):
        path = _worker._BIN + binary
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            return f"{binary} is missing or not executable at {path}"

    deadline = monotonic() + _PROBE_SECONDS
    program = "ffprobe"
    try:
        with TemporaryFile() as source, TemporaryFile() as output, TemporaryFile() as diagnostics:
            source.write(_WAV)
            stop = Event()

            def run(program: str, args: list[str]) -> bytes:
                _worker._run(program, args, source=source, output=output,
                             diagnostics=diagnostics, output_limit=16 * 1024, stop=stop,
                             probe_deadline=deadline)
                return output.read()

            for program in ("ffprobe", "ffmpeg"):
                banner = run(program, ["-version"])
                version = re.match(rb"\w+ version (?:\d+:)?n?(\d+)\.(\d+)", banner)
                if version is None:
                    return f"could not verify {program} version 6.1 or newer"
                if tuple(map(int, version.groups())) < _MIN_VERSION:
                    detected = version[1].decode() + "." + version[2].decode()
                    return f"{program} {detected} is too old; FFmpeg 6.1 or newer is required"

            program = "ffprobe"
            codec = run(program, [*_INPUT, "-show_entries", "stream=codec_name", "-of", "csv=p=0"])
            if codec.strip() != b"pcm_s16le":
                return "ffprobe did not recognize the built-in WAV in the sandbox"
            program = "ffmpeg"
            decoded = run(program, ["-nostdin", *_INPUT, "-map", "0:a:0", "-threads", "1", "-c:a",
                                    "pcm_s16le", "-f", "s16le", "pipe:1"])
            if decoded != _PCM:
                return "ffmpeg did not decode the built-in WAV in the sandbox"
    except _worker._StartError as exc:
        return exc.reason
    except ValueError:
        return f"{program} sandbox probe failed or timed out"
    except OSError:
        return "private temporary storage for the audio sandbox is unavailable"
    return None


class _Capability:
    def __init__(self) -> None:
        self._lock = Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audio-capability")
        self._pending: Future[bool] | None = None
        self._ready: bool | None = None
        self._expires = 0.0
        self._revision = 0
        self._warned: str | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._revision += 1
            self._ready = False
            self._expires = 0.0

    def _refresh(self, revision: int) -> bool:
        try:
            reason = _probe()
        except Exception:
            # Fail closed without logging an arbitrary exception or subprocess output.
            reason = "unexpected error checking the audio sandbox"
        with self._lock:
            self._pending = None
            if revision != self._revision:
                return False  # A real worker failed since this probe started.
            self._ready = reason is None
            self._expires = monotonic() + _TTL
            warn = reason is not None and reason != self._warned
            self._warned = reason
        if warn:
            log.warning("Audio input unavailable: %s.", reason)
        return reason is None

    def lookup(self, *, wait_for_refresh: bool = False) -> bool | Future[bool]:
        with self._lock:
            ready = self._ready
            if ready is not None and monotonic() < self._expires:
                return ready
            if self._pending is None:
                self._pending = self._pool.submit(self._refresh, self._revision)
            # Synchronous callers only wait on a cold process. After a worker
            # failure, they see False until the recheck has proved readiness.
            return self._pending if ready is None or wait_for_refresh else ready


_cache = _Capability()


def invalidate() -> None:
    _cache.invalidate()


def available() -> bool:
    state = _cache.lookup()
    if isinstance(state, bool):
        return state
    try:
        return state.result(timeout=_WAIT_SECONDS)
    except TimeoutError:
        return False


async def available_async() -> bool:
    state = _cache.lookup(wait_for_refresh=True)
    if isinstance(state, bool):
        return state
    try:
        return await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(state)), _WAIT_SECONDS)
    except TimeoutError:
        return False
