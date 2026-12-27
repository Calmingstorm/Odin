"""Sends work to a Windows PC over SSH.

A Windows PC has no POSIX shell to talk to. Its SSH server opens cmd (or PowerShell) with a
command line of about 8,000 characters, closing the connection doesn't end what was started,
and ``ssh`` keeps only the last 8 bits of an exit code. So a call starts one short fixed line,

    "C:\\...\\python.exe" -I -S -B -c "<reads the rest from its input>"

and everything else travels on the connection's input: the programs in ``on_pc``, the command
and its files. The first thing printed there is this call's marker, before anything is
started, so an ordinary answer without the marker proves that nothing ran.

A PC without Python still runs short commands and file reads: PowerShell gets them on its own
command line. Closing the connection doesn't stop those.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ...llm.backoff import compute_backoff
from ...odin_log import get_logger
from ..command_shell import CommandUnavailable
from ..execution_outcome import mark_dispatch_uncertain
from ..result_capture import result_capture
from ..ssh import (
    _KEEPALIVE_TIMEOUT_LINE,
    OutputCallback,
    _cleanup_settled,
    _lost_connection_note,
    _read_lines_with_callback,
    _truncate_output,
    is_connect_stage_failure,
)
from ..ssh_options import KEEPALIVE_OPTIONS, known_hosts_option
from .calls import (
    OPENING,
    RUN,
    NothingStarted,
    WindowsCall,
    WindowsRead,
    powershell_call,
    ps_quote,
)

if TYPE_CHECKING:
    from ..hosts import HostTarget
    from ..ssh_pool import SSHConnectionPool

log = get_logger("windows_host")

INSTALL_PYTHON = "winget install -e --id Python.Python.3.14"
_LOOK_SECONDS = 20
_LOOK_AGAIN_SECONDS = 30  # how long "no Python there" is believed
_LINE_LIMIT = 8000  # cmd refuses a longer line (8,191 characters with its own part)

# Reads "00001234" and that many bytes, and runs them. Not one quote, $, % or ` in it, so cmd
# and PowerShell both hand it on as it is.
_BOOT = (
    "import os;r=lambda n:(lambda b:b if len(b)==n or not b else b+r(n-len(b)))(os.read(0,n));"
    "s=r(int(r(8)));exec(s)"
)
# What that runs: it takes the modules as they come and starts the last one.
_LOADER = f"boot = {_BOOT!r}" + """
import json, os, sys, types
size, sent = int(r(8)), bytearray()
while len(sent) < size:
    part = os.read(0, size - len(sent))
    if not part:
        os._exit(1)
    sent += part
sent = json.loads(bytes(sent))
def again(request):
    # The command line and the input that start this same program once more.
    data = json.dumps({"modules": sent["modules"], "request": request}).encode("ascii")
    argv = [sys.executable, "-I", "-S", "-B", "-c", boot]
    return argv, b"%08d%s%08d%s" % (len(s), s, len(data), data)
for name, source in sent["modules"]:
    module = types.ModuleType(name)
    parent, _, child = name.rpartition(".")
    module.__package__ = parent
    if source is None:
        module.__package__, module.__path__ = name, []
    sys.modules[name] = module
    if parent:
        setattr(sys.modules[parent], child, module)
    if source is not None:
        exec(compile(source, name, "exec"), module.__dict__)
module.main(sent["request"], again)
"""

# Which Python can run our programs: python.org's first, the newest first, and only one that
# starts and has what they import. Registered ones (PEP 514), then PATH. Never one from the
# Microsoft Store: its programs see a private copy of the user's AppData.
_TRY = "import ctypes,json,subprocess,sys;print(*sys.version_info[:3],sep=chr(46))"
_LOOK = r"""$ProgressPreference='SilentlyContinue'
$ErrorActionPreference='SilentlyContinue'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$roots='HKCU:\Software\Python','HKLM:\Software\Python','HKLM:\Software\WOW6432Node\Python'
$all=foreach($root in $roots){
foreach($key in Get-ItemProperty "$root\*\*\InstallPath"){
$exe=$key.ExecutablePath
if(-not $exe -and $key.'(default)'){$exe=Join-Path $key.'(default)' 'python.exe'}
$age=0
if($key.PSParentPath -match '(\d+)\.(\d+)[^\\]*$'){$age=-([int]$Matches[1]*1000+[int]$Matches[2])}
$other=$key.PSParentPath -notmatch '\\PythonCore\\'
if($exe){[pscustomobject]@{exe=$exe;age=$age;other=$other}}}}
$exes=@($all|Sort-Object other,age|ForEach-Object exe)
$exes+=@(Get-Command python.exe,python3.exe -All -CommandType Application|ForEach-Object Source)
$test='""" + _TRY + r"""'
$python='';$version=''
$exes=$exes|Where-Object{$_ -notlike '*\WindowsApps\*' -and (Test-Path -LiteralPath $_)}
foreach($exe in @($exes|Select-Object -Unique -First 8)){
$said="$(& $exe -I -S -B -c $test 2>$null)"
if($LASTEXITCODE -eq 0 -and $said -match '^3\.(\d+)\.' -and [int]$Matches[1] -ge 9){
$python=$exe;$version=$said;break}}
$opens=[string](Get-ItemProperty 'HKLM:\SOFTWARE\OpenSSH').DefaultShell
$v=$PSVersionTable.PSVersion;$v="$($v.Major).$($v.Minor)"
$facts=ConvertTo-Json -Compress @{python=$python;version=$version;opens=$opens;powershell=$v}
[Console]::Out.Write("`nodin-host-test windows $facts`n")
"""
LOOK_LINE = (
    "powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand "
    + base64.b64encode(_LOOK.encode("utf-16-le")).decode("ascii")
)
_FACTS_LINE = re.compile(r"^odin-host-test windows (\{.*\})\s*$", re.MULTILINE)


@dataclass(frozen=True)
class PcFacts:
    """What a PC has. Asked once, and kept until its host entry is edited."""

    python: str = ""  # the full path of the Python that runs our programs; "" without one
    version: str = ""
    powershell: str = ""
    opens_powershell: bool = False  # what its SSH server starts for a command, cmd otherwise


def parse_facts(output: str) -> PcFacts | None:
    """The PC's own answer to ``LOOK_LINE``, or None when it isn't one."""
    found = _FACTS_LINE.search(output)
    if not found:
        return None
    try:
        said = json.loads(found[1])
        python, version, powershell, opens = (
            str(said.get(key) or "") for key in ("python", "version", "powershell", "opens")
        )
    except (ValueError, AttributeError):
        return None
    if not re.fullmatch(r"\d+\.\d+", powershell):
        return None
    shell = re.split(r"[\\/]", opens.lower())[-1]
    return PcFacts(python, version, powershell, shell in {"powershell.exe", "pwsh.exe"})


def needs_python(what: str) -> str:
    return (
        f"Nothing was started: {what} needs Python on that PC, and none was found there (the "
        f"Microsoft Store version can't be used). Install it on the PC with: {INSTALL_PYTHON}"
    )


# host_id -> (its generation, when it was asked, the answer)
_known: dict[str, tuple[int, float, PcFacts]] = {}


def _never_connected(code: int, said: str) -> bool:
    """ssh's own proof that the PC got nothing: no connection, or one dropped before the login
    began (a PC takes only a few unfinished logins at a time)."""
    return is_connect_stage_failure(code, said) or (
        code == 255 and said.lstrip().startswith("kex_exchange_identification:")
    )


def forget(target: HostTarget) -> None:
    _known.pop(target.host_id, None)


def _known_facts(target: HostTarget) -> PcFacts | None:
    if target.host_id not in _known:
        return None
    generation, asked, facts = _known[target.host_id]
    if generation != target.generation:
        return None
    if not facts.python and time.monotonic() - asked > _LOOK_AGAIN_SECONDS:
        return None  # it may have been installed since
    return facts


def _line(facts: PcFacts, call: str, marker: str) -> tuple[str, bytes] | str:
    """The command line and the input for one call, or why it can't be made."""
    # By itself PowerShell answers 1 for every exit code of a program that failed.
    ends = ";exit $LASTEXITCODE" if facts.opens_powershell else ""
    if facts.python:
        if not isinstance(call, WindowsCall):
            call = powershell_call(call)
        sent = json.dumps(
            {"modules": call.modules, "request": {**call.request, "marker": marker,
                                                  "watch": call.watch}},
        ).encode("ascii")
        loader = _LOADER.encode("ascii")
        boot = f"-I -S -B -c '{_BOOT}'" if facts.opens_powershell else f'-I -S -B -c "{_BOOT}"'
        python = f"& {ps_quote(facts.python)}" if facts.opens_powershell else f'"{facts.python}"'
        return (
            f"{python} {boot}{ends}",
            b"%08d%s%08d%s" % (len(loader), loader, len(sent), sent),
        )
    if isinstance(call, WindowsCall):
        return needs_python("this")
    text = base64.b64encode(call.encode("utf-8", "surrogatepass")).decode("ascii")
    words = (
        f"{OPENING}[Console]::Out.Write([string][char]10+'{marker}'+[char]10);$__odin_text="
        f"[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{text}'));{RUN}"
    )
    quoted = ps_quote(words) if facts.opens_powershell else f'"{words}"'
    line = (
        "powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass "
        f"-Command {quoted}{ends}"
    )
    if len(line) > _LINE_LIMIT:
        return needs_python("a command this long")
    return line, b""


@asynccontextmanager
async def _connection(
    target: HostTarget,
    line: str,
    sent: bytes,
    *,
    watch: bool,
    pool: SSHConnectionPool | None,
) -> AsyncIterator[tuple[asyncio.subprocess.Process, asyncio.subprocess.Process | None]]:
    """The ssh client for one call and, over a shared connection, that connection's master.

    Leaving it ends a client that still runs, which closes the channel. With ``watch`` the
    input stays open meanwhile: its end is what tells the PC that the connection is gone.
    """
    alias = target.host_key_alias
    proc = master = None
    shared = False
    try:
        if pool is not None:
            place: dict[str, Any] = {
                "port": target.port, "host_key_alias": alias, "target_id": target.runtime_key,
            }
            was_connected = pool.is_connected(target.address, target.ssh_user, target.runtime_key)
            shared = await pool.acquire(
                target.address, target.key_path, target.known_hosts_path, target.ssh_user, **place
            )
            argv = pool.get_ssh_args(
                target.address, line, target.key_path, target.known_hosts_path, target.ssh_user,
                was_connected=was_connected, **place,
            )
            if shared:
                master = pool.master_process(
                    target.address, target.ssh_user, target.runtime_key
                )
        else:
            argv = [
                "ssh", "-o", "ControlMaster=no", "-o", "ControlPath=none",
                "-i", target.key_path, "-o", known_hosts_option(target.known_hosts_path),
                "-o", "StrictHostKeyChecking=yes", "-o", "IdentitiesOnly=yes",
                "-o", "ConnectTimeout=10", *KEEPALIVE_OPTIONS, "-o", "BatchMode=yes",
                "-p", str(target.port), *(["-o", f"HostKeyAlias={alias}"] if alias else []),
                f"{target.ssh_user}@{target.address}", line,
            ]
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert proc.stdin is not None
        # Buffered and sent while the output is read; close() waits for the buffer.
        proc.stdin.write(sent)
        if not watch:
            proc.stdin.close()
        yield proc, master
    finally:
        try:
            if proc is not None:
                if proc.returncode is None:
                    await _cleanup_settled(proc)
                if proc.stdin is not None:
                    proc.stdin.close()
        finally:
            if pool is not None and shared:
                pool.release(target.address, target.ssh_user, target.runtime_key)


async def pc_facts(
    target: HostTarget, pool: SSHConnectionPool | None = None
) -> PcFacts | tuple[int, str]:
    """What this PC has, or the failure to say so: an exit code and ssh's own words."""
    if (known := _known_facts(target)) is not None:
        return known
    async with _connection(target, LOOK_LINE, b"", watch=False, pool=pool) as (proc, _):
        assert proc.stdout is not None
        try:
            async with asyncio.timeout(_LOOK_SECONDS):
                output = (await proc.stdout.read()).decode("utf-8", "replace")
                code = await proc.wait()
        except TimeoutError:
            return 1, NothingStarted(
                f"The PC did not answer within {_LOOK_SECONDS} seconds; nothing was started."
            )
    facts = parse_facts(output)
    if facts is None:
        if code == 255:
            return code, NothingStarted(_truncate_output(output))
        return code or 1, NothingStarted(
            "This host is set up as Windows, but its answer isn't Windows PowerShell's, so "
            f"nothing was started: {_truncate_output(output.strip()) or f'exit {code}'}"
        )
    _known[target.host_id] = (target.generation, time.monotonic(), facts)
    return facts


class _AfterMarker:
    """Hands on the lines that follow the marker, with their line ends as on Linux."""

    def __init__(self, marker: str, on_output: OutputCallback) -> None:
        self._marker, self._on_output, self._seen = marker, on_output, False

    async def __call__(self, text: str) -> None:
        if self._seen:
            await self._on_output(text.replace("\r\n", "\n"))
        elif text.strip() == self._marker:
            self._seen = True


async def run_windows_command(
    target: HostTarget,
    command: str,
    *,
    timeout: int,
    on_output: OutputCallback | None = None,
    pool: SSHConnectionPool | None = None,
    attempts: int = 1,
    base_delay: float = 0.5,
    max_delay: float = 10.0,
) -> tuple[int, str]:
    """Run PowerShell text, or a :class:`WindowsCall`, on a Windows PC: (exit code, output).

    Never sent twice: tried again only after an answer that proves nothing was started (the
    PC could not be reached, or its Python is no longer where it was). ``timeout`` covers the
    output and the exit; it, a cancel and a lost connection end the command on the PC.
    """
    from ...observability.diagnostics import command_display, safe_error

    log.info("Windows host %s@%s: %s", target.ssh_user, target.address, command_display(command))
    attempt, looked_again = 1, False
    try:
        while True:
            facts = await pc_facts(target, pool)
            if isinstance(facts, PcFacts):
                marker = f"odin-reply-{secrets.token_hex(16)}"
                prepared = _line(facts, command, marker)
                if isinstance(prepared, str):
                    return 1, NothingStarted(prepared)
                code, said, started = await _run(
                    target, *prepared, marker=marker, timeout=timeout, on_output=on_output,
                    pool=pool, watch=bool(facts.python) and getattr(command, "watch", True),
                    read=command if isinstance(command, WindowsRead) else None,
                )
                if started:
                    return code, said
                if 0 <= code < 255:
                    # The line ran and our program never spoke: Python has moved or is gone.
                    forget(target)
                    if not facts.python or looked_again:
                        return code or 1, NothingStarted(said)
                    looked_again = True
                    continue
            else:
                code, said = facts
                if code != 255:
                    return code, said
            if not _never_connected(code, said):
                if not isinstance(facts, PcFacts):
                    return code, said
                # Cut off before the marker came back: it may have been started.
                mark_dispatch_uncertain()
                return code, CommandUnavailable(said)
            if attempt >= attempts:
                return code, NothingStarted(said)
            wait = compute_backoff(attempt - 1, base_delay, max_delay)
            log.warning(
                "Windows host %s could not be reached (attempt %d/%d). Retrying in %.1fs...",
                target.address, attempt, attempts, wait,
            )
            await asyncio.sleep(wait)
            attempt += 1
    except Exception as error:
        log.error("Windows host command failed: %s", safe_error(error))
        return 1, CommandUnavailable(f"SSH error: {safe_error(error)}")


async def _receive(
    proc: asyncio.subprocess.Process, read: WindowsRead, timeout: float, marker: str
) -> tuple[int, str]:
    """The exit code, and as text only what came up to the marker: the rest is ``read.data``."""
    assert proc.stdout is not None
    received = bytearray()
    try:
        async with asyncio.timeout(timeout):
            while chunk := await proc.stdout.read(65536):
                received += chunk
                if len(received) > read.limit + 65536:
                    return 1, CommandUnavailable("The PC sent more than it was asked for.")
            code = await proc.wait()
    except TimeoutError:
        return 1, CommandUnavailable(f"Command timed out after {timeout} seconds")
    before, found, read.data = bytes(received).partition(f"\n{marker}\n".encode("ascii"))
    return code, (before + found).decode("utf-8", "replace")


async def _run(
    target: HostTarget,
    line: str,
    sent: bytes,
    *,
    marker: str,
    timeout: int,
    on_output: OutputCallback | None,
    pool: SSHConnectionPool | None,
    watch: bool,
    read: WindowsRead | None,
) -> tuple[int, str, bool]:
    """One call: its exit code, its output, and whether it was started for certain."""

    async def ignore(_text: str) -> None:
        return None

    async with _connection(target, line, sent, watch=watch, pool=pool) as (proc, master):
        if read is not None:
            code, output = await _receive(proc, read, timeout, marker)
        else:
            # Whole: the middle of a long output is cut out, and the marker could be there.
            with result_capture():
                code, output = await _read_lines_with_callback(
                    proc, timeout, _AfterMarker(marker, on_output or ignore),
                    single_deadline=True, settled_cleanup=True,
                )
        timed_out = isinstance(output, CommandUnavailable)
        before, started, answer = output.partition(f"\n{marker}\n")
        text = _truncate_output((answer if started else before).replace("\r\n", "\n"))
        if timed_out:
            return code, CommandUnavailable(text.lstrip("\n")), True
        if code == 255 and not _KEEPALIVE_TIMEOUT_LINE.search(output) and master is not None:
            if pool is not None and await pool.master_ended(master):
                note = _lost_connection_note(target.address)
                text = text.rstrip("\n") + "\n" + note if text.strip() else note
        if started and (code == 255 or code < 0):
            # The PC never answers 255 itself (run_once), so this is the connection's end.
            mark_dispatch_uncertain()
            return code, CommandUnavailable(text), True
        return code, text, bool(started)
