"""Runs one PowerShell text on a Windows PC, and ends it when the connection closes.

Not part of Odin's own process: ``transport.py`` sends this text to the PC, whose own Python
runs it from memory. It is to Windows what ``remote_foreground.py`` is to Linux and macOS:

- The command starts suspended inside a job object, a group Windows itself keeps and no child
  can leave, and only then runs. Ending the job ends everything in it at once.
- The command is owned until it has exited and its output is closed. Before that, a closed
  connection (this program's input ends), a broken output or an error ends the whole job, and
  so does the end of this program itself. After a normal end the job lets go: a program that
  was started on purpose keeps running, as background work does on Linux.
- Exit codes 0-254 are passed on. ``ssh`` would cut a larger one to its last 8 bits (256 would
  read as success) and answers 255 itself, so those come back as 1 and a line that names them
  (a failed last command's is handled by the text around it already, see ``calls.py``).

Python 3.9 and later, standard library only.
"""

from __future__ import annotations

import sys

if sys.platform != "win32":
    raise ImportError("this program runs on the Windows PC, not in Odin")

import contextlib
import ctypes
import os
import shutil
import subprocess
import tempfile
import threading
import time
from ctypes import wintypes

CREATE_SUSPENDED = 0x4
CREATE_BREAKAWAY_FROM_JOB = 0x1000000
KILL_ON_JOB_CLOSE = 0x2000

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_kernel32.QueryInformationJobObject.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
_kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
_resume = ctypes.WinDLL("ntdll").NtResumeProcess
_resume.argtypes = [wintypes.HANDLE]


class _Limits(ctypes.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION; only the flags are used."""

    _fields_ = [
        ("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD), ("sets", ctypes.c_size_t * 2),
        ("processes", wintypes.DWORD), ("affinity", ctypes.c_size_t),
        ("classes", wintypes.DWORD * 2), ("io", ctypes.c_uint64 * 6),
        ("memory", ctypes.c_size_t * 4),
    ]


class _Counts(ctypes.Structure):
    """JOBOBJECT_BASIC_ACCOUNTING_INFORMATION; only the running processes are used."""

    _fields_ = [("times", ctypes.c_int64 * 4), ("faults", wintypes.DWORD),
                ("total", wintypes.DWORD), ("running", wintypes.DWORD),
                ("terminated", wintypes.DWORD)]


def _check(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


def powershell() -> str:
    """Windows PowerShell 5.1 by its full path, the 64-bit one also from a 32-bit Python."""
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    for folder in ("Sysnative", "System32"):
        path = os.path.join(root, folder, "WindowsPowerShell", "v1.0", "powershell.exe")
        if os.path.exists(path):
            return path
    raise FileNotFoundError("Windows PowerShell was not found on this PC")


class Job:
    """One command and everything it starts. While held, its end is ours: when this program
    ends, however it ends, Windows ends the job with it."""

    def __init__(self, name: str | None = None) -> None:
        self._handle = _check(_kernel32.CreateJobObjectW(None, name))
        self._limit(KILL_ON_JOB_CLOSE)

    def _limit(self, flags: int) -> None:
        limits = _Limits(flags=flags)
        _check(_kernel32.SetInformationJobObject(
            self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)))

    def start(self, argv: list[str], **options) -> subprocess.Popen:
        """Start ``argv`` in the job; none of its children can begin outside it."""
        flags = CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW
        try:
            # Out of the SSH server's own job, which ends with the connection.
            process = subprocess.Popen(
                argv, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **options)
        except PermissionError:
            process = subprocess.Popen(argv, creationflags=flags, **options)
        try:
            _check(_kernel32.AssignProcessToJobObject(self._handle, int(process._handle)))
            if _resume(int(process._handle)) < 0:
                raise OSError("Windows did not let the new process run")
        except BaseException:
            process.kill()
            raise
        return process

    def running(self) -> int:
        counts = _Counts()
        _check(_kernel32.QueryInformationJobObject(
            self._handle, 1, ctypes.byref(counts), ctypes.sizeof(counts), None))
        return counts.running

    def end(self, code: int = 1, seconds: float = 5.0) -> bool:
        """End everything in the job; True once nothing in it runs any more."""
        _kernel32.TerminateJobObject(self._handle, code)
        deadline = time.monotonic() + seconds
        while self.running():
            if time.monotonic() > deadline:
                return False
            time.sleep(0.02)
        return True

    def let_go(self) -> None:
        """A normal end: what still runs was started on purpose and keeps running."""
        self._limit(0)


def write_all(data: bytes) -> None:
    while data:
        data = data[os.write(1, data):]


def powershell_argv(request: dict, folder: str, *, typed: bool = False) -> list[str]:
    """``typed``: a job's questions are answered through its input, so it may ask them."""
    here, python = ("'" + path.replace("'", "''") + "'" for path in (folder, sys.executable))
    return [
        powershell(), "-NoLogo", "-NoProfile", *([] if typed else ["-NonInteractive"]),
        "-ExecutionPolicy", "Bypass", "-Command",
        request["opening"] + f"$__odin={here};$__odin_python={python};"
        "$__odin_text=[IO.File]::ReadAllText($__odin+'\\command');" + request["run"],
    ]


def write_files(folder: str, request: dict) -> None:
    for name, content in {"command": request["text"], **request["files"]}.items():
        # Windows PowerShell reads a script file without a BOM in the PC's old code page.
        encoding = "utf-8-sig" if name.endswith(".ps1") else "utf-8"
        with open(os.path.join(folder, name), "wb") as file:
            file.write(content.encode(encoding, "surrogatepass"))


class Run:
    def __init__(self, request: dict) -> None:
        self.request = request
        self.folder = ""
        self.job: Job | None = None
        self.settled = False
        self.lock = threading.Lock()

    def leave(self, code: int) -> None:
        if self.folder:
            shutil.rmtree(self.folder, ignore_errors=True)
        os._exit(code)

    def cut(self) -> None:
        """The connection is gone. End the command, unless it has already ended normally."""
        with self.lock:
            if not self.settled:
                self.settled = True
                if self.job is not None:
                    self.job.end()
                self.leave(129)

    def watch(self) -> None:
        with contextlib.suppress(OSError):
            while os.read(0, 4096):
                pass
        self.cut()

    def start(self) -> subprocess.Popen:
        with self.lock:
            self.folder = tempfile.mkdtemp(prefix="odin-run-")
            write_files(self.folder, self.request)
            self.job = Job()
            return self.job.start(
                powershell_argv(self.request, self.folder),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def run(self) -> None:
        try:
            process = self.start()
        except Exception as error:  # nothing runs: say so, once
            write_all(f"odin: the command could not be started: {error}\n".encode())
            self.leave(126)
        try:
            last = b"\n"
            while data := os.read(process.stdout.fileno(), 65536):
                write_all(data)
                last = data[-1:]
        except OSError:
            self.cut()
        code = process.wait()
        with self.lock:
            self.settled = True
            with contextlib.suppress(OSError):
                self.job.let_go()
        if not 0 <= code < 255:
            signed = code - (1 << 32) if code >= 1 << 31 else code
            with contextlib.suppress(OSError):
                line_end = b"" if last == b"\n" else b"\n"
                write_all(line_end + f"[Windows exit code {signed} (0x{code:08X})]\n".encode())
            code = 1
        self.leave(code)


def main(request: dict, _again) -> None:
    write_all(b"\n" + request["marker"].encode("ascii") + b"\n")
    run = Run(request)
    if request["watch"]:
        threading.Thread(target=run.watch, daemon=True).start()
    run.run()
