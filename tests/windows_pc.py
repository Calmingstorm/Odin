"""A stand-in for a Windows PC behind ssh, for tests on Linux.

Only the process start is replaced. ``ssh`` becomes a relay that behaves as ssh does, and the
PC's Python is this interpreter: the line Odin sends, what it reads from its input and how it
loads its programs all happen for real. The programs themselves need Windows, so ``_PROGRAM``
stands in for them. It runs a command's text with ``sh`` or says what the test gave, reads files
of this computer, and gives a job or a patch the test's own answer.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import shlex
import sys
from pathlib import Path

from src.config.schema import ToolHost, ToolsConfig
from src.tools.executor import ToolExecutor
from src.tools.hosts import HostRegistry
from src.tools.windows_host import calls, transport

PYTHON = r"C:\Program Files\Python314\python.exe"

# Ends with its remote command, whose input it closes when it is itself ended.
_SSH = """
import os, subprocess, sys, threading
os.write(1, sys.argv[1].encode())
remote = subprocess.Popen(sys.argv[2:], stdin=subprocess.PIPE, start_new_session=True)
def feed():
    try:
        while data := os.read(0, 65536):
            remote.stdin.write(data)
            remote.stdin.flush()
        remote.stdin.close()
    except OSError:
        pass
threading.Thread(target=feed, daemon=True).start()
code = remote.wait()
os._exit(code if code >= 0 else 255)
"""

_PROGRAM = """
import base64, json, os, re, signal, subprocess, sys, threading

def read(text):
    # What the PowerShell text of windows_read.py does, for a file of this computer.
    path = FILES.get(re.match(r"\\$p='((?:''|[^'])*)'", text)[1].replace("''", "'"))
    skip, limit = map(int, re.search(r"\\$skip=(\\d+)-1;\\$left=(\\d+)", text).groups())
    if path is None:
        os.write(1, b"odin-file 2 read_file: cannot open it: Could not find file.\\n")
        os._exit(0)
    data = open(path, "rb").read()
    for _ in range(skip - 1):
        data = data.partition(b"\\n")[2]
    data = b"odin-file 0\\n" + data[:limit]
    while data:
        data = data[os.write(1, data):]
    os._exit(0)

def main(request, again):
    os.write(1, b"\\n" + request["marker"].encode() + b"\\n")
    kind = request.get("operation") or ("patch" if "plan" in request else "")
    if kind:
        code, said = ANSWERS[kind]
        typed = len(base64.b64decode(request.get("payload", "")))
        said = said.replace("<token>", request.get("token", "")).replace('"<typed>"', str(typed))
        os.write(1, said.encode())
        os._exit(code)
    if request["text"].startswith("$p="):
        read(request["text"])
    for wanted, code, said in SAYS:
        if re.search(wanted, request["text"]):
            os.write(1, said.encode())
            os._exit(code)
    command = subprocess.Popen(
        ["sh", "-c", request["text"]], stdin=subprocess.DEVNULL, start_new_session=True)
    def watch():
        while os.read(0, 4096):
            pass
        os.killpg(command.pid, signal.SIGKILL)
        os._exit(129)
    if request["watch"]:
        threading.Thread(target=watch, daemon=True).start()
    os._exit(command.wait() % 256)
"""


class WindowsPc:
    """What the PC has and says, and what it was sent."""

    def __init__(self, monkeypatch, *, python: str = PYTHON, opens: str = ""):
        self.python, self.opens = python, opens
        self.banner = ""  # what ssh prints before anything else
        self.looks: list[tuple[int, str]] = []  # scripted answers to "what is there?"
        self.runs: list[tuple[int, str]] = []  # and to the other calls
        self.files: dict[str, str] = {}  # a path on the PC -> the file here
        self.answers: dict[str, tuple[int, str]] = {}  # of a job's step or a patch
        self.says: list[tuple[str, int, str]] = []  # (pattern, code, text) instead of running it
        self.argv: list[list[str]] = []
        self.sent: list[bytearray] = []
        self.masters: list[asyncio.subprocess.Process] = []
        self._start = asyncio.create_subprocess_exec
        monkeypatch.setattr(asyncio, "create_subprocess_exec", self.start)
        monkeypatch.setattr(calls, "program", lambda _name: self.program())
        monkeypatch.setattr(transport, "_known", {})

    def program(self) -> str:
        given = {"FILES": self.files, "ANSWERS": self.answers, "SAYS": self.says}
        return "".join(f"{name} = {value!r}\n" for name, value in given.items()) + _PROGRAM

    @property
    def lines(self) -> list[str]:
        """The command lines ssh was given, without the questions about what the PC has."""
        return [argv[-1] for argv in self.argv if argv[-1] != transport.LOOK_LINE]

    @property
    def looked(self) -> int:
        return len(self.argv) - len(self.lines)

    @property
    def requests(self) -> list[dict]:
        """What the PC's Python was asked to do."""
        found = []
        for data in self.sent:
            if data:
                rest = bytes(data[8 + int(data[:8]):])
                found.append(json.loads(rest[8:])["request"])
        return found

    async def start(self, *argv, **options):
        if argv[0] != "ssh":
            return await self._start(*argv, **options)
        if "ControlMaster=yes" in argv:
            socket = next(a for a in argv if a.startswith("ControlPath=")).split("=", 1)[1]
            Path(socket).parent.mkdir(parents=True, exist_ok=True)
            Path(socket).touch()
            self.masters.append(await self._start("sleep", "60", **options))
            return self.masters[-1]
        if "-O" in argv:
            return await self._start("true", **options)
        self.argv.append(list(argv))
        remote = self._remote(argv[-1])
        process = await self._start(
            sys.executable, "-I", "-S", "-c", _SSH, self.banner, *remote, **options)
        sent = bytearray()
        self.sent.append(sent)
        if process.stdin is None:
            return process
        write = process.stdin.write

        def recorded(data):
            sent.extend(data)
            write(data)

        process.stdin.write = recorded
        return process

    def _remote(self, line: str) -> list[str]:
        def say(code, text):
            return ["sh", "-c", 'printf "%s" "$1"; exit "$2"', "sh", text, str(code)]

        if line == transport.LOOK_LINE:
            if self.looks:
                return say(*self.looks.pop(0))
            facts = json.dumps({"python": self.python, "version": "3.14.2" if self.python else "",
                                "powershell": "5.1", "opens": self.opens})
            return say(0, f"\nodin-host-test windows {facts}\n")
        marker = re.search(r"odin-reply-[0-9a-f]{32}", line)
        if self.runs:
            code, text = self.runs.pop(0)
            return say(code, f"\n{marker[0]}\n{text}" if marker else text)
        if self.opens:
            line, asked, _ = line.partition(";exit $LASTEXITCODE")
            if not asked:  # PowerShell itself answers 1, whatever a program's exit code was
                return ["sh", "-c", '"$@" || exit 1', "sh", *self._program_for(line, marker)]
        return self._program_for(line, marker)

    def _program_for(self, line: str, marker: re.Match[str] | None) -> list[str]:
        if line.startswith("powershell.exe "):  # no Python there
            text = base64.b64decode(re.search(r"FromBase64String\('+([^']+)'", line)[1]).decode()
            request = {"marker": marker[0], "text": text, "watch": False}
            return [sys.executable, "-I", "-S", "-c", f"{self.program()}\nmain({request!r}, None)"]
        words = shlex.split(line.removeprefix("& "))
        assert words[0] == self.python
        return [sys.executable, *words[1:]]


def host(**fields) -> ToolHost:
    return ToolHost(**{"address": "pc.test", "ssh_user": "ops", "os": "windows", **fields})


def registry(folder: Path, **hosts: ToolHost) -> HostRegistry:
    return HostRegistry(
        hosts or {"pc": host()}, key_path="/keys/id", legacy_known_hosts_path="/keys/known_hosts",
        default_host=next(iter(hosts), "pc"), trust_dir=folder / "trust")


def executor(folder: Path, *, hosts: dict[str, ToolHost] | None = None, **tools) -> ToolExecutor:
    (folder / "work").mkdir(mode=0o700, parents=True, exist_ok=True)
    config = ToolsConfig(**{
        "ssh_key_path": "/keys/id", "ssh_known_hosts_path": "/keys/known_hosts",
        "ssh_pool": {"enabled": False}, "ssh_retry": {"max_retries": 2, "base_delay": 0.01},
        "local_working_dir": str(folder / "work"),
        "audit_log_path": str(folder / "state" / "audit.log"),
        **tools})
    return ToolExecutor(config, host_registry=registry(folder, **(hosts or {})))
