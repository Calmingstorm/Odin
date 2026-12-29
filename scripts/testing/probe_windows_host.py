"""Checks Odin's tools on a real Windows PC over SSH.

CI has no Windows machine, and the programs in ``src/tools/windows_host/on_pc`` run nowhere
else. So this drives the same tools a chat uses, from this checkout, against a PC you name:

    .venv/bin/python -m scripts.testing.probe_windows_host user@address --key ~/.ssh/id_ed25519

It needs that key to be accepted there and the PC to be in ``--known-hosts``. Everything it
writes is in one new folder in the PC's temporary folder, which it removes at the end. It uses
no Odin service, no settings and no data of an install. ``--only`` runs some groups.
``--as no-python`` runs them as if the PC had no Python, and ``--as opens-powershell`` as if its
SSH server opened PowerShell instead of cmd.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import dataclasses
import functools
import hashlib
import json
import secrets
import sys
import tempfile
import time
from pathlib import Path

from src.config.schema import ToolHost, ToolsConfig
from src.tools.executor import ToolExecutor
from src.tools.hosts import HostEnrollmentManager, HostRegistry
from src.tools.windows_host import calls, transport
from src.tools.windows_host.calls import ps_quote

PC = "pc"
GROUPS = {}


def group(function):
    GROUPS[function.__name__] = function
    return function


class Checks:
    def __init__(self, executor: ToolExecutor, folder: str, facts: transport.PcFacts):
        self.executor, self.folder, self.facts = executor, folder, facts
        self.failed: list[str] = []
        self.passed = 0

    def check(self, name: str, ok: object, seen: object = "") -> None:
        if ok:
            self.passed += 1
        else:
            self.failed.append(name)
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"\n      {seen!r}"[:1500]),
              flush=True)

    async def tool(self, name: str, **arguments) -> tuple[bool, str]:
        result = await self.executor.execute(name, {"host": PC, **arguments}, user_id="probe")
        return result.ok, result.output

    async def run(self, command: str) -> str:
        ok, output = await self.tool("run_command", command=command)
        if not ok:
            raise RuntimeError(output)
        return output

    async def validate(self, *checks: dict) -> dict[str, str]:
        said = await self.executor.validation_tools._handle_validate_action(
            {"checks": list(checks), "default_host": PC, "format": "json"})
        return {item["name"]: item["status"] for item in json.loads(said)["checks"]}

    async def is_running(self, pattern: str) -> bool:
        said = await self.validate(dict(type="process", target=pattern, name="process"))
        return said["process"] == "pass"

    def path(self, name: str) -> str:
        return f"{self.folder}\\{name}"

    async def write(self, name: str, data: bytes) -> str:
        """Make a file there without the tools under test: through .NET, as base64 text in
        pieces that fit a command line."""
        path = self.path(name)
        for start in range(0, max(len(data), 1), 2100):
            piece = base64.b64encode(data[start:start + 2100]).decode()
            await self.run(
                f"$f=[IO.File]::Open({ps_quote(path)},'Append');"
                f"$b=[Convert]::FromBase64String('{piece}');$f.Write($b,0,$b.Length);$f.Close()")
        return path

    async def content(self, name: str) -> bytes | None:
        target = self.executor.host_registry.get(PC)
        from src.tools.windows_host.windows_read import read_windows_file

        data, _error = await read_windows_file(target, self.path(name), max_bytes=1 << 26)
        return data


@group
async def connection(c: Checks) -> None:
    """The test that Add Host makes before it saves a host."""
    target = c.executor.host_registry.get(PC)
    with tempfile.TemporaryDirectory(prefix="odin-windows-probe-") as trust:
        manager = HostEnrollmentManager(
            HostRegistry({}, key_path=target.key_path, trust_dir=Path(trust)))
        candidate = await manager.prepare(PC, {
            "address": target.address, "port": target.port, "ssh_user": target.ssh_user,
            "os": "windows", "trust_mode": "tofu"}, allow_tofu=True)
        result = (await manager.test(candidate.token)).test_result
    c.check("connection: Add Host's test passes",
            result["ok"] and result["platform"] == "windows", result)
    c.check("connection: it says what the PC has",
            "PowerShell 5" in result["detail"] and "Python" in result["detail"], result)


@group
async def commands(c: Checks) -> None:
    async def one(name, command, wanted_ok, *parts):
        ok, output = await c.tool("run_command", command=command)
        c.check(f"commands: {name}", ok is wanted_ok and all(p in output for p in parts), output)

    await asyncio.gather(
        one("text and accents", "'é ✓ 日本'", True, "é ✓ 日本"),
        one("a program's exit code", "cmd /c exit 7", False, "(exit 7)"),
        one("an exit code over 255", "cmd /c exit 256", False, "(exit 1)", "exit code 256 "),
        one("a cmdlet that fails", "Get-Item C:\\no\\such\\file", False, "no\\such\\file"),
        one("a syntax error names itself only", "1 +", False, "a value expression following"),
        one("a missing bracket is said before it is sent", "if (", False, "a quote or bracket"),
        one("the status is the last command's", "cmd /c exit 3; 'fine'", True, "fine"),
        one("an error message has the command's own line", "1\n2\nGet-Item C:\\nope", False,
            "At line:3 char:1"),
        one("quotes, $ and here-strings", "@'\nit's \"quoted\" $HOME\n'@", True,
            "it's \"quoted\" $HOME"),
        one("a text of named blocks", "param($a = 'one')\nbegin { $a } process { 'two' }\n"
            "end { 'three'; cmd /c exit 7 } # the last", False, "one\ntwo\nthree", "(exit 7)"),
        one("named blocks that end well", "begin { cmd /c exit 7 } process { 'fine' }",
            True, "fine"),
    )


@group
async def files(c: Checks) -> None:
    lines = b"".join(b"line %d\r\n" % n for n in range(1, 1001))
    texts = {
        "crlf.txt": lines,
        "no-end.txt": "één\ntwee ✓".encode(),
        "it's a name.txt": b"quoted\n",
        "utf16.txt": "\ufefffrom PowerShell ✓\r\n".encode("utf-16-le"),
        "empty.txt": b"",
        "long-line.txt": b"x" * 10_600 + b"\nafter\n",
    }
    await asyncio.gather(*(c.write(name, data) for name, data in texts.items()))

    async def read(check, name, wanted, **arguments):
        ok, output = await c.tool("read_file", path=c.path(name), **arguments)
        c.check(f"files: {check}", wanted(ok, output), output)

    await asyncio.gather(
        read("numbered lines", "crlf.txt", lambda ok, o: ok and o.startswith("1: line 1\r\n2: ")
             and o.endswith("[returned 1-3, continue at start_line=4]"), lines=3),
        read("a line far down", "crlf.txt", lambda ok, o: ok and o ==
             "999: line 999\r\n1000: line 1000\r\n\n[returned 999-1000]", start_line=999),
        read("past the end", "crlf.txt", lambda ok, o: ok and o ==
             "[returned empty range starting at start_line=9999]", start_line=9999),
        read("a file without a last line end", "no-end.txt", lambda ok, o: ok and o ==
             "1: één\n2: twee ✓\n\n[returned 1-2]"),
        read("a quote in the name", "it's a name.txt", lambda ok, o: ok and "1: quoted" in o),
        read("UTF-16 text", "utf16.txt", lambda ok, o: ok and "1: from PowerShell ✓" in o),
        read("an empty file", "empty.txt", lambda ok, o: ok and "empty range" in o),
        read("a line over the budget", "long-line.txt", lambda ok, o: not ok
             and "source line 1 exceeds" in o),
        read("raw mode keeps the exact text", "no-end.txt", lambda ok, o: ok
             and '"content_bytes":14' in o and "één\ntwee ✓<<<ODIN" in o, raw=True),
        read("a missing file", "missing.txt", lambda ok, o: not ok and "cannot open" in o),
        read("a folder", "", lambda ok, o: not ok and "is a directory, not a file" in o),
    )
    ok, output = await c.tool("read_file", path="/etc/hosts")
    c.check("files: a Linux path is refused with the reason",
            not ok and "runs Windows" in output, output)

    from src.tools.windows_host.windows_read import read_windows_file

    target = c.executor.host_registry.get(PC)
    big = await c.run(
        "$b=New-Object byte[] 5000001;(New-Object Random 7).NextBytes($b);"
        f"[IO.File]::WriteAllBytes('{c.path('big.bin')}',$b);"
        f"(Get-FileHash '{c.path('big.bin')}').Hash")
    data, error = await read_windows_file(target, c.path("big.bin"), max_bytes=5_000_001)
    c.check("files: 5 MB of bytes arrive unchanged", data is not None
            and hashlib.sha256(data).hexdigest().upper() == big.strip(), error)
    data, error = await read_windows_file(target, c.path("big.bin"), max_bytes=5_000_000)
    c.check("files: one byte over the limit is refused", data is None and "limit" in error, error)


@group
async def patches(c: Checks) -> None:
    if not c.facts.python:
        ok, output = await c.tool(
            "apply_patch", root=c.folder, patch_text=_patch("*** Add File: a.txt", "+a"))
        c.check("patches: refused with how to install Python",
                not ok and "winget install" in output, output)
        return
    await asyncio.gather(c.write("keep.txt", b"alpha\r\nbeta\r\n"), c.write("old.txt", b"one\n"),
                         c.write("gone.txt", b"bye\n"))
    ok, output = await c.tool("apply_patch", root=c.folder, patch_text=_patch(
        "*** Add File: deep/er/new.txt", "+héllo ✓",
        "*** Update File: keep.txt", "@@", " alpha", "-beta", "+gamma",
        "*** Update File: old.txt", "*** Move to: moved/新 folder/New é.txt",
        "@@", "-one", "+three",
        "*** Delete File: gone.txt"))
    c.check("patches: add, update, move and delete", ok and "Applied patch" in output, output)
    seen = await asyncio.gather(*map(c.content, (
        "deep\\er\\new.txt", "keep.txt", "moved\\新 folder\\New é.txt", "gone.txt", "old.txt")))
    c.check("patches: the files hold what they should, line ends kept", seen == [
        "héllo ✓\n".encode(), b"alpha\r\ngamma\r\n", b"three\n", None, None], seen)
    ok, output = await c.tool("apply_patch", root=c.folder, patch_text=_patch(
        "*** Update File: keep.txt", "@@", "-alpha", "+changed",
        "*** Update File: missing.txt", "@@", "-a", "+b"))
    c.check("patches: one bad part changes nothing", not ok
            and await c.content("keep.txt") == b"alpha\r\ngamma\r\n", output)
    # On case-insensitive NTFS both adds validate. The second sees the first
    # only at commit, after the move and the first add have been published.
    await c.write("source.txt", b"original\r\n")
    ok, output = await c.tool("apply_patch", root=c.folder, patch_text=_patch(
        "*** Update File: source.txt", "*** Move to: rollback/deep/moved.txt",
        "@@", "-original", "+changed",
        "*** Add File: rollback/deep/first.txt", "+one",
        "*** Add File: rollback/deep/FIRST.txt", "+two"))
    exists = await c.run(f"Test-Path -LiteralPath {ps_quote(c.path('rollback'))}")
    c.check("patches: a late collision restores the source and removes the new tree",
            not ok and "commit failed; rollback completed" in output
            and "target changed before commit: rollback/deep/FIRST.txt" in output
            and exists.strip() == "False" and await c.content("source.txt") == b"original\r\n",
            (output, exists))
    # A patch normally spots an occupied name before the syscall. Exercise the
    # shipped primitive directly too, with two disposable files in our folder.
    await c.write("from.txt", b"from")
    await c.write("taken.txt", b"taken")
    script = calls.program("win32") + f'''
from pathlib import Path
folder = Path({c.folder!r})
handle = create_file(folder / "from.txt", DELETE | FILE_READ_ATTRIBUTES,
                     FILE_SHARE_READ | FILE_SHARE_WRITE, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL)
try:
    rename_by_handle(handle, folder / "taken.txt", replace=False, same_parent=True)
except FileExistsError as exc:
    print(exc.winerror)
finally:
    close(handle)
'''
    ok, output = await c.tool("run_script", interpreter="python", script=script)
    c.check("patches: native collision raises FileExistsError and keeps both files",
            ok and output.strip() in {"80", "183"} and await c.content("from.txt") == b"from"
            and await c.content("taken.txt") == b"taken", output)
    left = await c.run(f"@(Get-ChildItem '{c.folder}' -Recurse -Force -Filter '.odin-*').Count")
    c.check("patches: nothing of a patch is left behind", left.strip() == "0", left)


@group
async def scripts(c: Checks) -> None:
    async def one(name, wanted, script, **arguments):
        ok, output = await c.tool("run_script", script=script, **arguments)
        c.check(f"scripts: {name}", wanted(ok, output), output)

    if not c.facts.python:
        await one("refused with how to install Python",
                  lambda ok, o: not ok and "winget install" in o, "'x'")
        return
    long = "\n".join(f"$x{n} = 'line {n} of a long script'" for n in range(1500))
    await asyncio.gather(
        one("PowerShell without naming it", lambda ok, o: ok and o.strip() == "é 3",
            "param($n = 3)\n$t = @'\né\n'@\n\"$($t.Trim()) $n\""),
        one("PowerShell, 70 KB", lambda ok, o: ok and o.strip() == "line 1499 of a long script",
            long + "\n$x1499"),
        one("PowerShell, a failing last command", lambda ok, o: not ok and "(exit 6)" in o,
            "'a'\ncmd /c exit 6"),
        one("PowerShell, its own exit code", lambda ok, o: not ok and "(exit 3)" in o,
            "if ($true) { exit 3 }", interpreter="powershell"),
        one("Python", lambda ok, o: ok and o.split() == ["é", "it's", '"b"', "check_me.py"],
            "import os, sys\nprint('é', \"it's\", '\"b\"', os.path.basename(sys.argv[0]))",
            interpreter="python3", filename="check me.py"),
        one("Python, its exit code and its error", lambda ok, o: not ok and "(exit 4)" in o
            and "went wrong" in o, "import sys\nprint('went wrong', file=sys.stderr)\nsys.exit(4)",
            interpreter="python"),
        one("bash is refused with what works", lambda ok, o: not ok and "PowerShell" in o,
            "echo hi", interpreter="bash"),
    )


# Finds processes by a text in their command line, without finding the search itself.
FIND = (
    "@(Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like ('*{0}'+'{1}*') }})"
    ".Count")


async def _left(c: Checks, mark: str) -> int:
    return int(await c.run(FIND.format(mark[:4], mark[4:])))


@group
async def stopping(c: Checks) -> None:
    if not c.facts.python:
        return  # said in the docs: without Python there is no clean stop
    mark = f"1{secrets.randbelow(10**6):06d}"  # PowerShell sleeps 2,147,483 s at most
    sleeper = f"powershell -NoProfile -Command Start-Sleep {mark}"
    task = asyncio.create_task(c.tool("run_command", command=f"'on'; {sleeper}; 'off'"))
    await asyncio.sleep(3)
    there = await _left(c, mark)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(1)
    c.check("stopping: a cancelled command and its program are gone",
            (there, await _left(c, mark)) == (1, 0), there)
    await c.run(
        "Start-Process powershell -WindowStyle Hidden -ArgumentList "
        f"'-Command Start-Sleep {mark}'")
    await asyncio.sleep(1)
    there = await _left(c, mark)
    c.check("stopping: a program started on purpose stays after a normal end", there == 1, there)
    await c.run(
        "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and "
        f"$_.CommandLine -like '*Sleep {mark}*' }} | ForEach-Object {{ "
        "Stop-Process -Id $_.ProcessId -Force }")


@group
async def jobs(c: Checks) -> None:
    async def job(command: str) -> int:
        ok, output = await c.tool("manage_process", action="start", command=command)
        if not ok:
            raise RuntimeError(output)
        return int(output.split("(PID ")[1].split(")")[0])

    async def on(pid: int, action: str, **arguments) -> str:
        return (await c.tool("manage_process", action=action, pid=pid, **arguments))[1]

    if not c.facts.python:
        ok, output = await c.tool("manage_process", action="start", command="'x'")
        c.check("jobs: refused with how to install Python", not ok and "winget install" in output
                and "outcome_unknown" not in output, output)
        return

    async def ends(name, command, *parts):
        output = await on(await job(command), "poll", wait_seconds=60)
        c.check(f"jobs: {name}", all(part in output for part in parts), output)

    async def typed(name, command, text, wanted):
        pid = await job(command)
        await asyncio.sleep(2)
        wrote = await on(pid, "write", input_text=text)
        output = await on(pid, "poll", wait_seconds=20)
        c.check(f"jobs: typed text reaches {name}", "Wrote " in wrote and wanted in output
                and "status=completed" in output, (wrote, output))

    await asyncio.gather(
        ends("output, accents and a good end", "'é ✓'; 'two'", "é ✓\ntwo", "status=completed",
             "exit_code=0", "effective_shell=powershell", '"containment":"owned_descendants"'),
        ends("an exit code", "'a'; cmd /c exit 7", "status=failed", "exit_code=7",
             '"cleanup_verified":true'),
        ends("what it leaves behind ends with it",
             "Start-Process powershell -WindowStyle Hidden -ArgumentList '-Command Start-Sleep 50'"
             "; 'done'", "status=completed", "done"),
        ends("a secret is masked", "'{\"password\": \"not-a-real-one\"}'; 'end'",
             "end", "status=completed"),
    )
    await asyncio.gather(
        typed("a question", "$x = Read-Host 'Name'; \"hello $x\"", "Zoë ✓\n", "hello Zoë ✓"),
        typed("[Console]::In", "'got ' + [Console]::In.ReadLine()", "é one\n", "got é one"),
        typed("a program", "& $__odin_python -c \"print('got', ascii(input()))\"", "é two\n",
              "got '\\xe9 two'"),
        typed("cmd", "cmd /v /c 'set /p x=& echo got !x!'", "three\n", "got three"),
        ends("a pipe adds nothing to the text", "'x' | & $__odin_python -c \"import sys; print("
             "'got', ascii(sys.stdin.buffer.read()))\"", "got b'x\\r\\n'"),
    )

    mark = f"1{secrets.randbelow(10**6):06d}"  # PowerShell sleeps 2,147,483 s at most
    pid = await job(f"'started'; powershell -NoProfile -Command Start-Sleep {mark}; 'never'")
    await asyncio.sleep(3)
    running, there = await on(pid, "poll"), await _left(c, mark)
    c.check("jobs: a process check finds the job's program, and not our own text around it",
            await c.is_running(f"start-sleep {mark}") and await c.is_running("powershell")
            and not await c.is_running("odin_python|-I -S -B -c"))
    said = await on(pid, "kill")
    after = await on(pid, "poll")
    c.check("jobs: a running job shows what it printed", "status=running" in running
            and "\nstarted\n" in running and there == 1, (running, there))
    c.check("jobs: kill ends it and its programs", said == f"Process {pid} killed."
            and "status=killed" in after and "never" not in after and not await _left(c, mark),
            (said, after))

    pid = await job(f"'started'; powershell -NoProfile -Command Start-Sleep {mark}")
    await asyncio.sleep(2)
    started = c.executor._process_registry.output_info
    await c.run(
        "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | Where-Object { "
        f"$_.CommandLine -like '*{started(pid).remote_dir}*' }} | ForEach-Object {{ "
        "Stop-Process -Force -Id $_.ParentProcessId }")
    output = await on(pid, "poll", wait_seconds=5)
    c.check("jobs: one that is ended from outside is not running for ever",
            "status=failed" in output and "ended from outside" in output
            and not await _left(c, mark), output)

    pid = await job("$l = 'x' * 99; for ($i = 1; $i -le 60000; $i++) { \"$i $l\" }")
    output = await on(pid, "poll", wait_seconds=60)
    c.check("jobs: of 6 MB the end is shown and the start is kept",
            "\n60000 xxx" in output and "status=completed" in output
            and '"retained_bytes":4194304' in output, output[-900:])
    first = output.split('"generation":"')[1].split('"')[0] + ":0"
    page = await on(pid, "poll", cursor=first, limit=300)
    c.check("jobs: the start can be read again", '"text":"1 xxx' in page
            and '"shown_intervals":[[0,300]]' in page, page)
    for number in range(-1, pid - 1, -1):
        await c.run(f"Remove-Item -Recurse -Force \"$env:TEMP\\{started(number).remote_dir}\"")


ECHO_SERVER = """$l=[Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback,{port});$l.Start()
for($k=0;$k -lt {count};$k++){{$c=$l.AcceptTcpClient();$c.ReceiveTimeout=3000;$s=$c.GetStream()
$b=New-Object byte[] 65536;$n=0
do{{$r=$s.Read($b,$n,$b.Length-$n);$n+=$r;$t=[Text.Encoding]::GetEncoding(28591).GetString($b,0,$n)
$h=$t.IndexOf("`r`n`r`n");$w=0;if($t -match 'Content-Length: (\\d+)'){{$w=[int]$Matches[1]}}
}}while($r -gt 0 -and ($h -lt 0 -or $n -lt $h+4+$w))
$h="HTTP/1.1 200 OK`r`nContent-Length: $n`r`nConnection: close`r`n`r`n"
$a=[Text.Encoding]::ASCII.GetBytes($h)
$s.Write($a,0,$a.Length);if($t -notmatch '^HEAD'){{$s.Write($b,0,$n)}};$c.Close()}}
$l.Stop()"""


async def unreported_jobs(c: Checks) -> None:
    """A job that can't be reported is ended, and only one whose command ran may have done
    something. Runs alone, because it changes the program the PC gets."""
    real = calls.program
    fails = '    raise OSError(28, "No space left on device")\n'
    try:
        for began, before in (
            (False, '    with open(folder("began"), "wb"):\n'),
            (True, '    folder.save("ready.json", {\n'),
        ):
            text = real("run_jobs").replace(before, "    time.sleep(3)\n" + fails + before)
            calls.program = lambda name, text=text: text if name == "run_jobs" else real(name)
            mark = ps_quote(c.path(f"began-{began}.txt"))
            command = f"'x' | Set-Content {mark}; Start-Sleep 50"
            ok, output = await c.tool("manage_process", action="start", command=command)
            there = (await c.run(f"Test-Path {mark}")).strip() == "True"
            c.check(f"jobs: a start that fails {'after' if began else 'before'} the command began",
                    not ok and "No space left" in output and there is began
                    and ("outcome_unknown=true" in output) is began, (output, there))
    finally:
        calls.program = real


@group
async def web(c: Checks) -> None:
    port = 20000 + secrets.randbelow(20000)
    server = asyncio.create_task(c.run(ECHO_SERVER.format(port=port, count=4)))
    await asyncio.sleep(2)
    url = f"http://127.0.0.1:{port}/a?b=1&c=%20d"
    body = '{"text": "it\'s \\\\ a \\"quote\\" ✓", "n": [1,\n2]}'
    ok, output = await c.tool("http_probe", url=url, method="POST", body=body,
                              headers={"X-Check": 'a "b" \\ $c %d%'})
    c.check("web: method, header and body arrive as they were", ok and "status_code: 200" in output
            and "POST /a?b=1&c=%20d" in output and 'X-Check: a "b" \\ $c %d%' in output
            and body in output, output)
    ok, output = await c.tool("http_probe", url=url, method="HEAD")
    c.check("web: HEAD", ok and "status_code: 200" in output, output)
    ok, output = await c.tool("http_probe", url="http://127.0.0.1:9/", timeout=5)
    c.check("web: a refused connection is a failure", not ok and "curl: (7)" in output, output)

    checks = [
        dict(type="http", target=url, name="http answers"),
        dict(type="http", target="http://127.0.0.1:9/", name="http refused"),
        dict(type="port", target="22", name="port open"),
        dict(type="port", target="127.0.0.1:9", name="port closed", timeout_seconds=5),
        dict(type="service", target="EventLog", name="service active"),
        dict(type="service", target="no-such-service", name="service missing"),
        dict(type="process", target="SvcHost.EXE", name="process present"),
        dict(type="process", target="csrss", name="process with a hidden command line"),
        dict(type="process", target="no-such-process-[0-9]x", name="process absent"),
        dict(type="process", target="-I -S -B -c|NonInteractive|__odin", name="process of our own"),
        dict(type="log_absent", target="unlikely text 7f3a", name="log absent"),
        dict(type="log_present", target="unlikely text 7f3a", name="log present"),
        dict(type="command", target="cmd /c exit 0", name="command"),
    ]
    seen = await c.validate(*checks)
    c.check("web: every kind of check gives the right verdict", seen == {
        "http answers": "pass", "http refused": "fail", "port open": "pass", "port closed": "fail",
        "service active": "pass", "service missing": "fail", "process present": "pass",
        "process with a hidden command line": "pass", "process absent": "fail",
        "process of our own": "fail", "log absent": "pass", "log present": "fail",
        "command": "pass",
    }, seen)
    ok, output = await c.tool("http_probe", url=url)
    c.check("web: GET", ok and "GET /a?b=1" in output, output)
    await server


@group
async def media(c: Checks) -> None:
    from types import SimpleNamespace

    from src.discord.native_tools.media import MediaTools
    from src.discord.scheduled_events import _digest_probes
    from src.tools.handlers.binary_regular import read_regular_binary

    png = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 12
    path = await c.write("a picture ✓.png", png)
    posted = []

    async def send(content=None, file=None):
        posted.append((content, file.filename, file.fp.read()))

    message = SimpleNamespace(author=SimpleNamespace(id="probe"),
                              channel=SimpleNamespace(send=send))
    tools = MediaTools(get_config=lambda: None, browser_manager=None, tool_executor=c.executor,
                       image_selector=None)
    said = await tools._handle_post_file(message, {"host": PC, "path": path, "caption": "Look"})
    c.check("media: post_file sends the file under its own name",
            posted == [("Look", "a picture ✓.png", png)], (said, posted))
    seen = await tools._handle_analyze_image(message, {"host": PC, "path": path})
    c.check("media: analyze_image gets the picture", isinstance(seen, dict) and base64.b64decode(
        seen["__image_block__"]["source"]["data"]) == png, seen)
    target = c.executor.host_registry.get(PC)
    c.check("media: a recording's bytes arrive", await read_regular_binary(target, path) == png)
    try:
        await read_regular_binary(target, c.folder)
        c.check("media: a folder is no recording", False)
    except ValueError as error:
        c.check("media: a folder is no recording", "is a directory" in str(error), error)
    for name, command in zip(("disk", "memory"), _digest_probes("windows"), strict=True):
        ok, output = await c.tool("run_command", command=command)
        c.check(f"media: the digest's {name} line", ok and "GB free" in output, output)


@group
async def freshness(c: Checks) -> None:
    ok, output = await c.tool("run_command", command="git --version")
    if not ok:
        print("SKIP  freshness: there is no git on that PC")
        return
    here = ps_quote(c.folder)
    await c.run(
        f"Set-Location {here}\n"
        "git init -q --bare up.git; git clone -q up.git one 2>$null; Set-Location one\n"
        "git config user.email a@b.c; git config user.name a; 'a' > a.txt; git add .\n"
        "git commit -q -m a 2>$null; git push -q origin HEAD 2>$null; Set-Location ..\n"
        "git clone -q up.git two; Set-Location one; 'b' > b.txt; git add . 2>$null\n"
        "git commit -q -m b; git push -q origin HEAD 2>$null; git status --short")
    ok, output = await c.tool("run_command", command=(
        f"cd {ps_quote(c.path('two'))}; '1 failed'; cmd /c 'exit 1' # pytest"))
    c.check("freshness: a failed test on an old branch says so",
            not ok and "1 commit(s) behind origin/" in output, output)


def _patch(*body: str) -> str:
    return "\n".join(["*** Begin Patch", *body, "*** End Patch"]) + "\n"


async def main() -> int:
    options = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("pc", metavar="user@address")
    options.add_argument("--key", required=True, type=Path)
    options.add_argument("--known-hosts", type=Path, default=Path("~/.ssh/known_hosts"))
    options.add_argument("--only", help=f"comma-separated: {', '.join(GROUPS)}")
    options.add_argument(
        "--as", dest="pretend", choices=("no-python", "opens-powershell"), default="")
    given = options.parse_args()
    user, _, address = given.pc.rpartition("@")
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="odin-windows-probe-") as here:
        config = ToolsConfig(
            hosts={PC: ToolHost(address=address, ssh_user=user, os="windows")},
            ssh_key_path=str(given.key.expanduser()),
            ssh_known_hosts_path=str(given.known_hosts.expanduser()),
            ssh_pool={"socket_dir": str(Path(here) / "ssh")},
        )
        executor = ToolExecutor(config=config, memory_path=str(Path(here) / "memory.json"))
        target = executor.host_registry.get(PC)
        facts = await transport.pc_facts(target)
        if not isinstance(facts, transport.PcFacts):
            print(facts[1])
            return 1
        print(f"PC: Python {facts.version or 'none'}, PowerShell {facts.powershell}, "
              f"SSH opens {'PowerShell' if facts.opens_powershell else 'cmd'}")
        if given.pretend == "no-python":
            facts = dataclasses.replace(facts, python="", version="")
            transport.pc_facts = functools.partial(_always, facts)
        elif given.pretend == "opens-powershell" and not facts.opens_powershell:
            facts = dataclasses.replace(facts, opens_powershell=True)
            transport.pc_facts = functools.partial(_always, facts)
            transport._line = functools.partial(_through_powershell, transport._line)
        checks = Checks(executor, "", facts)
        name = f"odin-check-{secrets.token_hex(4)}"
        checks.folder = (await checks.run(
            f"(New-Item -ItemType Directory (Join-Path $env:TEMP '{name}')).FullName")).strip()
        try:
            wanted = given.only.split(",") if given.only else list(GROUPS)
            for result in await asyncio.gather(
                *(GROUPS[name](checks) for name in wanted), return_exceptions=True
            ):
                if isinstance(result, BaseException):
                    checks.check("a group ended early", False, result)
            if "jobs" in wanted and facts.python:
                await unreported_jobs(checks)
        finally:
            await checks.run(f"Remove-Item -LiteralPath '{checks.folder}' -Recurse -Force")
            if executor.ssh_pool is not None:
                with contextlib.suppress(Exception):
                    await executor.ssh_pool.close_all()
    print(json.dumps({"passed": checks.passed, "failed": checks.failed,
                      "seconds": round(time.monotonic() - began)}))
    return bool(checks.failed)


async def _always(facts, *_args):
    return facts


def _through_powershell(line, *call):
    """What a SSH server that opens PowerShell makes of the line, started from cmd here."""
    made = line(*call)
    return made if isinstance(made, str) else (f'powershell.exe -c "{made[0]}"', made[1])


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
