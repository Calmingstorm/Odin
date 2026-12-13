"""Real sandbox lifecycle checks in a dedicated Linux subreaper, never pytest itself."""

import asyncio
import ctypes
import os
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event
from time import monotonic
from unittest.mock import patch

import pytest

from src.audio import _capability, _worker, evidence, prepare

# Pace repeated reads of the built-in WAV. Progress proves the worker reached
# FFmpeg, not just that the outer bwrap started. Bound the fixture even on failure.
_PACED = ["-re", "-stream_loop", "-1", *_capability._INPUT, "-t", "15", "-threads", "1",
          "-f", "null", "-", "-progress", "pipe:1"]


def assert_empty(stage: str) -> None:
    # evidence() launches from a pool thread. Check every task, not just the leader.
    children = {p: ids for p in Path("/proc/self/task").iterdir()
                if (ids := (p / "children").read_text().split())}
    assert not children, (stage, children)


def normal_and_timeout() -> None:
    with TemporaryFile() as source, TemporaryFile() as out, TemporaryFile() as log:
        source.write(_capability._WAV)
        _worker._run("ffprobe", ["-version"], source=source, output=out, diagnostics=log,
                     output_limit=65536, stop=Event())
        assert out.read().startswith(b"ffprobe version")
        assert_empty("normal")
        with pytest.raises(ValueError, match="worker time limit"):
            _worker._run("ffmpeg", _PACED, source=source, output=out, diagnostics=log,
                         output_limit=65536, stop=Event(), probe_deadline=monotonic() + 1.5)
        out.seek(0)
        assert b"progress=continue" in out.read()
        assert_empty("timeout")


async def cancel(*, stall_outer: bool) -> None:
    outputs = []

    def paced(program, args, **kwargs):
        outputs.append(kwargs["output"])
        _worker._run("ffmpeg", _PACED, **kwargs)

    cleanup = _worker._stop_sandbox
    statuses = []

    def stop(process: subprocess.Popen[bytes]) -> None:
        if stall_outer:
            # Force the fallback: bwrap cannot reap its child while stopped.
            process.send_signal(signal.SIGSTOP)
            os.waitid(os.P_PID, process.pid, os.WSTOPPED)
        cleanup(process)
        statuses.append(process.returncode)

    with patch.object(prepare, "_run", paced), patch.object(_worker, "_stop_sandbox", stop):
        task = asyncio.create_task(evidence(_capability._WAV))
        while not task.done() and (not outputs or not os.fstat(outputs[0].fileno()).st_size):
            await asyncio.sleep(0.01)
        assert task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(statuses) == 1 and statuses[0] is not None
    assert (statuses[0] == -signal.SIGKILL) == stall_outer
    assert_empty("forced adoption" if stall_outer else "cancel")


async def exercise() -> None:
    await cancel(stall_outer=False)
    await cancel(stall_outer=True)
    for _ in range(5):
        item = await evidence(_capability._WAV)
        assert item.prepared.data == _capability._WAV
    assert_empty("repeated evidence")


if __name__ == "__main__":
    assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
    normal_and_timeout()
    assert _capability._probe() is None
    assert_empty("capability probe")
    asyncio.run(exercise())
    assert_empty("thread pool shutdown")
