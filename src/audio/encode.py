"""MP3 copies of WAV files Odin made, in the same sandbox as every other media job."""

import asyncio
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event

from . import _capability
from ._worker import _run, _StoppedError
from .prepare import _COMMON, _SLOTS

_ARGS = [*_COMMON, "-nostdin", "-xerror", "-protocol_whitelist", "fd", "-format_whitelist", "wav",
         "-fd", "0", "-i", "fd:", "-map", "0:a:0", "-map_metadata", "-1", "-threads", "1",
         "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3", "-fd", "1", "fd:"]


async def wav_to_mp3(path: Path, *, max_bytes: int) -> bytes | None:
    """The MP3, or None when this machine cannot make one that small.

    Needs what listening to recordings needs: Linux, bubblewrap, FFmpeg 6.1 or newer.
    """
    if not await _capability.available_async():
        return None
    while not _SLOTS.acquire(blocking=False):
        await asyncio.sleep(0.025)
    stop = Event()

    def work() -> bytes | None:
        try:
            with open(path, "rb") as source, TemporaryFile() as output, TemporaryFile() as log:
                _run("ffmpeg", _ARGS, source=source, output=output, diagnostics=log,
                     output_limit=max_bytes, stop=stop)
                return output.read()
        except (OSError, ValueError):
            return None
        finally:
            _SLOTS.release()

    pending = asyncio.create_task(asyncio.to_thread(work))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        stop.set()
        try:
            await asyncio.shield(pending)
        except _StoppedError:
            pass
        raise
