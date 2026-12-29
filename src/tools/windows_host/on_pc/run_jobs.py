"""Keeps a background job on a Windows PC, and answers for it.

Not part of Odin's own process (see ``run_once.py``). It is to Windows what the two programs in
``process_manager.py`` are to Linux and macOS, with the same files in the job's folder and the
same answers. Reading a job (``status``, ``expire``) is that very program, sent along; only what
Windows does differently is here:

- ``start`` starts this program once more, out of the SSH server's reach, as the job's keeper.
- The keeper holds the command in a job object with the job's name, so whatever the command
  starts belongs to it. When the command has ended, or its hour is over, the rest ends too.
- ``kill`` ends that job object. Nobody has to trust a process number.
- ``write`` puts the text into the folder ``in``, where the keeper takes it from.
- A keeper that ends without a record was ended from outside (a restart of the PC), and Windows
  has ended the job with it. That is said, instead of a job that seems to run for ever.

Python 3.9 and later, standard library only.
"""

from __future__ import annotations

import sys

if sys.platform != "win32":
    raise ImportError("this program runs on the Windows PC, not in Odin")

import _winapi
import base64
import contextlib
import ctypes
import functools
import json
import msvcrt
import os
import shutil
import subprocess
import tempfile
import threading
import time
from ctypes import wintypes

from . import apart
from .run_once import Job, powershell_argv, write_files

KEPT_BYTES = 4194304
TAIL_BYTES = 12000
PIPE_BYTES = 65536  # what a program that doesn't read yet can be sent, as on Linux
START_SECONDS = 15
STOPPED, OUT_OF_TIME = 143, 124
LOST = (b"\n[odin: this job was ended from outside. The PC was restarted, or the program that "
        b"keeps the job was ended.]\n")

_open_job = ctypes.WinDLL("kernel32", use_last_error=True).OpenJobObjectW
_open_job.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_open_job.restype = wintypes.HANDLE


def patiently(action, *args, **options):
    """Windows refuses a file that another program has open for a moment, such as the keeper
    or a virus scanner."""
    for _ in range(50):
        try:
            return action(*args, **options)
        except PermissionError:
            time.sleep(0.02)
    return action(*args, **options)


class Folder:
    """The job's own folder in the user's %TEMP%, which other users can't read."""

    def __init__(self, name: str) -> None:
        self.path = os.path.join(tempfile.gettempdir(), name)

    def __call__(self, name: str) -> str:
        return os.path.join(self.path, name)

    def load(self, name: str):
        try:
            with patiently(open, self(name), encoding="utf-8") as file:
                return json.load(file)
        except (OSError, ValueError):
            return None

    def save(self, name: str, value: dict) -> None:
        with open(self(name + ".tmp"), "w", encoding="utf-8") as file:
            json.dump(value, file)
        patiently(os.replace, self(name + ".tmp"), self(name))


def job_name(token: str) -> str:
    return "Global\\odin-job-" + token


def held_job(token: str) -> Job | None:
    """The job object while its keeper lives, then None."""
    handle = _open_job(0xC, False, job_name(token))  # to ask about it and to end it
    if not handle:
        if ctypes.get_last_error() == 2:
            return None
        raise ctypes.WinError(ctypes.get_last_error())
    job = Job.__new__(Job)
    job._handle = handle
    return job


def answer(**value) -> None:
    print(json.dumps(value, separators=(",", ":")), flush=True)


def start(request: dict, again, folder: Folder) -> None:
    """Answers when the command runs, or when nothing does (any more). ``started`` is then false
    only if the command never began: ending it doesn't undo what it has done."""
    keeper, reason = None, "the job did not start in time"
    try:
        os.mkdir(folder.path)
        os.mkdir(folder("in"))
        write_files(folder.path, request)
        with open(folder("error"), "wb") as errors:
            keeper = apart.start(*again({**request, "operation": "keep"}),
                                 stdout=subprocess.DEVNULL, stderr=errors)
        deadline = time.monotonic() + START_SECONDS
        while True:
            over = keeper.poll() is not None or time.monotonic() > deadline
            ready = folder.load("ready.json")
            if ready is not None:
                answer(**ready)
                return
            if over:
                break
            time.sleep(0.05)
    except OSError as error:
        reason = str(error)
    if keeper is not None:
        keeper.kill()  # and with it whatever it had started
        keeper.wait()
        with contextlib.suppress(OSError), open(
                folder("error"), encoding="utf-8", errors="replace") as errors:
            reason = (errors.read().strip().splitlines() or [reason])[-1]
    began = os.path.exists(folder("began"))
    shutil.rmtree(folder.path, ignore_errors=True)
    answer(started=None if began else False, error=reason)
    sys.exit(1)


class Output:
    """What the job prints: the first 4 MiB in ``out``, and the newest 12,000 bytes."""

    def __init__(self, folder: Folder, source: int) -> None:
        self.folder, self.source = folder, source
        self.emitted = self.saved = 0
        self.tail = b""
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self) -> None:
        """Lines end as on Linux, in what is kept and in what is counted."""
        with open(self.folder("out"), "ab", buffering=0) as kept:
            rest, more = b"", True
            while more:
                chunk = os.read(self.source, 65536)
                more, chunk = bool(chunk), rest + chunk
                rest = b"\r" if more and chunk.endswith(b"\r") else b""  # half a line end?
                chunk = chunk[:len(chunk) - len(rest)].replace(b"\r\n", b"\n")
                kept.write(chunk[:max(0, KEPT_BYTES - self.emitted)])
                self.tail = (self.tail + chunk)[-TAIL_BYTES:]
                self.emitted += len(chunk)

    def save_tail(self, mask=None) -> None:
        """Up to 4 MiB ``out`` has the newest bytes too, and no second file is needed."""
        emitted, tail = self.emitted, self.tail
        if emitted > KEPT_BYTES and (mask or emitted != self.saved):
            self.saved = emitted
            tail = mask(tail, emitted) if mask else tail
            self.folder.save("tail.json", {
                "emitted": emitted, "tail": base64.b64encode(tail).decode("ascii"),
                "masked": bool(mask)})

    def finish(self) -> bool:
        """Masks secrets in what stays, as on Linux. True when that is done."""
        from .scrub import (  # type: ignore[import-not-found]  # there on the PC (job_call)
            _scrub_process_tail,
            scrub,
        )

        self.reader.join(2)
        self.save_tail(_scrub_process_tail)
        with patiently(open, self.folder("out"), "r+b") as file:
            masked = scrub(file.read(KEPT_BYTES))
            file.seek(0)
            file.write(masked)
        return True


def feed(folder: Folder, stdin: int) -> None:
    """Hands typed text to the job, piece by piece in the order it came."""
    while True:
        for name in sorted(os.listdir(folder("in"))):
            if name.endswith(".txt"):
                taken = folder(os.path.join("in", name[:-4]))
                try:
                    os.replace(taken + ".txt", taken)
                    with open(taken, "rb") as file:
                        data = file.read()
                except OSError:
                    continue  # taken back, or open elsewhere for a moment
                while data:
                    data = data[os.write(stdin, data):]
                patiently(os.remove, taken)
        time.sleep(0.05)


def keep(request: dict, folder: Folder) -> None:
    read, write = _winapi.CreatePipe(None, PIPE_BYTES)
    stdin = msvcrt.open_osfhandle(read, os.O_RDONLY)  # stays open here: typing never fails
    job = Job(job_name(request["token"]))
    with open(folder("began"), "wb"):
        pass  # from here on the command may have done something, whatever fails next
    try:
        process = job.start(powershell_argv(request, folder.path, typed=True), stdin=stdin,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError:
        with contextlib.suppress(OSError):
            patiently(os.remove, folder("began"))  # Windows did not let it run
        raise
    began = time.monotonic()
    output = Output(folder, process.stdout.fileno())
    threading.Thread(target=feed, daemon=True, args=(
        folder, msvcrt.open_osfhandle(write, os.O_WRONLY))).start()
    folder.save("ready.json", {
        "token": request["token"], "supervisor_pid": os.getpid(), "pid": process.pid,
        "pgid": process.pid, "sid": process.pid, "start_id": f"job:{process.pid}"})
    timed_out = False
    while not timed_out:
        try:
            process.wait(0.2)
            break
        except subprocess.TimeoutExpired:
            output.save_tail()
            timed_out = time.monotonic() - began > request["lifetime"]
    empty = job.end(OUT_OF_TIME, seconds=10)
    code = process.wait()
    record = {
        "exit_code": OUT_OF_TIME if timed_out else code - (1 << 32) if code >> 31 else code,
        "empty": empty, "group_empty": empty, "containment": "owned_descendants",
        "timed_out": timed_out, "duration": round(time.monotonic() - began, 3)}
    try:
        record["output_masked"] = output.finish()
    except OSError:
        record["output_masked"] = False
    folder.save("exit.json", {
        **record, "output_truncated": output.emitted > KEPT_BYTES, "emitted": output.emitted,
        "finished_at": time.time()})
    os._exit(0)


def settled(folder: Folder, token: str) -> dict | None:
    """The record of a job that has ended."""
    record = folder.load("exit.json")
    if record is None and held_job(token) is None:
        record = folder.load("exit.json")  # the keeper writes it before it goes
        if record is None:
            with patiently(open, folder("out"), "ab") as file:
                file.write(LOST)
            record = {"exit_code": 1, "empty": True, "group_empty": True,
                      "containment": "owned_descendants", "timed_out": False,
                      "output_truncated": False, "emitted": os.path.getsize(folder("out")),
                      "finished_at": time.time(), "output_masked": False}
            folder.save("exit.json", record)
    return record


def write(request: dict, folder: Folder, ready: dict) -> int:
    if settled(folder, request["token"]) is not None:
        answer(ok=False, error="process is not running")
        return 5
    data = base64.b64decode(request["payload"])
    path = folder(os.path.join("in", f"{time.time_ns():020d}"))
    with open(path + ".part", "wb") as file:
        file.write(data)
    patiently(os.replace, path + ".part", path + ".txt")
    deadline = time.monotonic() + 2
    while os.path.exists(path + ".txt") or os.path.exists(path):
        if time.monotonic() > deadline:
            accepted = None
            try:
                os.remove(path + ".txt")
                accepted = 0
            except OSError:
                pass  # the program has taken a part of it, or none yet
            answer(ok=False, unknown=True, written=accepted,
                   error="the program does not read its input")
            return 7
        time.sleep(0.02)
    answer(ok=True, written=len(data), ready=ready)
    return 0


def kill(request: dict, folder: Folder, ready: dict) -> int:
    token = request["token"]
    record = settled(folder, token)
    already_exited = record is not None
    if not already_exited:
        job = held_job(token)
        ended = job is None or job.end(STOPPED)
        deadline = time.monotonic() + 5
        while record is None and time.monotonic() < deadline:
            time.sleep(0.05)
            record = settled(folder, token)
        if record is None and ended:
            record = {"empty": True}  # Windows says so, whatever holds the keeper up
    if not (record or {}).get("empty"):
        answer(ok=False, unknown=True, error="something in this job still runs", ready=ready)
        return 9
    answer(ok=True, killed=not already_exited, already_exited=already_exited, empty=True,
           group_empty=True, containment="owned_descendants",
           exit=record if "exit_code" in record else None, ready=ready)
    return 0


def read(request: dict, folder: Folder) -> None:
    settled(folder, request["token"])
    # It also compares process groups, which Windows doesn't have; nobody reads that part.
    os.getpgid = lambda _pid: 0
    sys.argv = ["", folder.path, request["token"], request["operation"], request["payload"],
                str(request["wait"])]
    exec(compile(request["controller"], "<odin-remote-controller>", "exec"),
         {"__name__": "__main__", "open": functools.partial(patiently, open)})


def main(request: dict, again) -> None:
    folder = Folder(request["root"])
    if request["operation"] == "keep":
        return keep(request, folder)
    os.write(1, b"\n" + request["marker"].encode("ascii") + b"\n")
    if request["operation"] == "start":
        return start(request, again, folder)
    ready = folder.load("ready.json")
    if not isinstance(ready, dict) or ready.get("token") != request["token"]:
        answer(ok=False, unknown=True, error="remote process identity is unavailable")
        sys.exit(3)
    if request["operation"] in ("write", "kill"):
        sys.exit((write if request["operation"] == "write" else kill)(request, folder, ready))
    return read(request, folder)
