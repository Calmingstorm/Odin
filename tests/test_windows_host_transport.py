"""How a command reaches a Windows PC and comes back (``windows_host/transport.py``).

A real relay stands in for ssh, and this interpreter for the PC's Python; see ``windows_pc``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time

import pytest

from src.tools.command_shell import CommandUnavailable
from src.tools.execution_outcome import DispatchEvidence, dispatch_evidence
from src.tools.result_capture import result_capture
from src.tools.ssh_pool import SSHConnectionPool
from src.tools.windows_host import calls, transport
from src.tools.windows_host.calls import NothingStarted, WindowsCall, WindowsRead
from tests import windows_pc
from tests.windows_pc import PYTHON, WindowsPc

REFUSED = (255, "ssh: connect to host pc.test port 22: Connection refused\r\n")


@pytest.fixture
def pc(monkeypatch):
    return WindowsPc(monkeypatch)


@pytest.fixture
def target(tmp_path):
    return windows_pc.registry(tmp_path).get("pc")


@pytest.fixture
def evidence():
    token = dispatch_evidence.set(DispatchEvidence())
    yield dispatch_evidence.get()
    dispatch_evidence.reset(token)


async def run(target, command, **options):
    return await transport.run_windows_command(
        target, command, **{"timeout": 20, "base_delay": 0.01, **options})


async def gone(pid: int) -> bool:
    for _ in range(100):
        try:
            with open(f"/proc/{pid}/stat") as stat:
                if stat.read().rsplit(")", 1)[1].split()[0] == "Z":
                    return True
        except OSError:
            return True
        await asyncio.sleep(0.05)
    return False


# --- One command ------------------------------------------------------------------------------

async def test_an_answer_is_the_commands_own_output_and_exit_code(pc, target, evidence):
    pc.banner = "** WARNING: connection is not using a post-quantum key exchange algorithm.\r\n"
    assert await run(target, r"printf 'one\r\n\ttwo\n'; exit 3") == (3, "one\n\ttwo\n")
    assert await run(target, "printf 'no line end'") == (0, "no line end")
    assert await run(target, "true") == (0, "")
    assert (pc.looked, len(pc.lines)) == (1, 3)  # what the PC has is asked once
    assert pc.lines[0].startswith(f'"{PYTHON}" -I -S -B -c "') and len(pc.lines[0]) < 400
    assert not evidence.uncertain


async def test_the_command_is_never_on_the_command_line(pc, target):
    text = 'echo "it\'s 100% $HOME & <ok>" # ' + "Zoë 日本 " * 3000
    code, output = await run(target, text)
    assert (code, output) == (0, f"it's 100% {os.environ['HOME']} & <ok>\n")
    assert pc.requests[0]["text"] == text and "echo" not in pc.lines[0]


async def test_ssh_is_called_exactly_as_for_other_hosts(pc, tmp_path):
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 43
    pinned = dict(port=2222, trust_mode="pinned", host_keys=[key],
                  host_id="11111111-2222-4333-8444-555555555555")
    for trust in ({}, pinned):
        ours, theirs = (
            windows_pc.executor(tmp_path / name, hosts={"pc": windows_pc.host(os=name, **trust)})
            for name in ("windows", "linux"))
        pc.argv.clear()
        assert (await ours.execute("run_command", {"command": "true"})).ok
        pc.runs = [(0, "")]
        await theirs.execute("run_command", {"command": "true"})
        looked, on_windows, on_linux = (
            [word.replace("/linux/", "/windows/") for word in argv[:-1]] for argv in pc.argv)
        never_shared = ["-o", "ControlMaster=no", "-o", "ControlPath=none"]
        assert looked == on_windows == ["ssh", *never_shared, *on_linux[1:]]
        assert "StrictHostKeyChecking=yes" in on_windows


async def test_lines_arrive_while_the_command_runs(pc, target):
    pc.banner = "Welcome\n"
    seen = []

    async def on_output(text):
        seen.append((text, time.monotonic()))

    await run(target, r"printf 'one\r\n'; sleep 1; echo two", on_output=on_output)
    assert [text for text, _ in seen] == ["one\n", "two\n"]
    assert seen[1][1] - seen[0][1] > 0.3


@pytest.mark.parametrize("python", [PYTHON, ""])
async def test_a_ssh_server_that_opens_powershell(monkeypatch, target, python):
    pc = WindowsPc(
        monkeypatch, python=python,
        opens=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    assert await run(target, "echo ok") == (0, "ok\n")
    assert await run(target, "echo no; exit 7") == (7, "no\n")
    begins = f"& '{PYTHON}' -I -S -B -c '" if python else "powershell.exe -NoLogo "
    assert pc.lines[0].startswith(begins) and '"' not in pc.lines[0]


# --- An end that isn't the command's own ------------------------------------------------------

@pytest.mark.parametrize("ending", ["timeout", "cancel"])
async def test_a_command_that_is_stopped_ends_on_the_pc(pc, target, evidence, tmp_path, ending):
    told = tmp_path / "pid"
    text = f"echo begun; sleep 60 & echo $! > {told}.part; mv {told}.part {told}; wait"
    if ending == "timeout":
        code, output = await run(target, text, timeout=5)
        assert code == 1 and isinstance(output, CommandUnavailable)
        assert "begun" in output and "timed out after 5 seconds" in output
        assert "odin-reply" not in output and evidence.uncertain
    else:
        task = asyncio.create_task(run(target, text))
        while not told.exists():
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await gone(int(told.read_text()))


async def test_a_lost_connection_may_have_run_the_command_and_is_not_repeated(
    pc, target, evidence
):
    code, output = await run(target, "echo begun; exit 255", attempts=3)
    assert (code, output) == (255, "begun\n") and isinstance(output, CommandUnavailable)
    assert not isinstance(output, NothingStarted)
    assert evidence.uncertain and len(pc.lines) == 1


@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize(("ending", "code"), [
    ("", 0), ("exit 3", 3), ("exit 255", 255), ("sleep 30", 1)])
async def test_a_long_greeting_and_a_long_answer(
    pc, target, tmp_path, evidence, ending, code, whole
):
    """Their middle, where the answer begins, is cut out of a long output."""
    pc.banner = "".join(f"line {number} of the greeting\n" for number in range(400))
    seen = []

    async def on_output(text):
        seen.append(text)

    text = f"echo ran >> {tmp_path}/runs; seq 1 4000; {ending}"
    with result_capture() if whole else contextlib.nullcontext():
        got, output = await run(target, text, on_output=on_output, attempts=3,
                                timeout=2 if ending == "sleep 30" else 20)
    assert (tmp_path / "runs").read_text() == "ran\n" and len(pc.lines) == 1
    assert got == code and not isinstance(output, NothingStarted)
    assert evidence.uncertain is (code in (255, 1))
    assert output.startswith("1\n2\n") and "greeting" not in output
    assert seen == [f"{number}\n" for number in range(1, 4001)]
    assert ("(output truncated)" in output) is not whole
    assert ("timed out" in output) is (ending == "sleep 30")


async def test_a_connection_cut_before_the_first_answer_is_not_repeated(pc, target, evidence):
    pc.runs = [(255, "Connection to pc.test closed by remote host.\r\n")]
    code, output = await run(target, "echo hi", attempts=3)
    assert code == 255 and not isinstance(output, NothingStarted)
    assert evidence.uncertain and len(pc.lines) == 1


@pytest.mark.parametrize("said", [
    REFUSED[1], "ssh: Could not resolve hostname pc.test: Name or service not known\r\n",
    "kex_exchange_identification: Connection closed by remote host\r\n"
    "Connection closed by 192.0.2.7 port 22\r\n",
])
async def test_a_pc_that_was_never_reached_is_tried_again(pc, target, evidence, said):
    pc.looks = [(255, said)]
    pc.runs = [(255, said)]
    assert await run(target, "echo hi", attempts=3) == (0, "hi\n")
    pc.runs = [(255, said)] * 3
    code, output = await run(target, "echo hi", attempts=2)
    assert code == 255 and output == said.replace("\r\n", "\n")
    assert isinstance(output, NothingStarted) and len(pc.runs) == 1
    assert not evidence.uncertain


async def test_a_refused_login_is_said_once(pc, target):
    pc.looks = [(255, "ops@pc.test: Permission denied (publickey).\r\n")] * 2
    code, output = await run(target, "echo hi", attempts=3)
    assert code == 255 and "Permission denied" in output and isinstance(output, NothingStarted)
    assert len(pc.looks) == 1 and pc.lines == []


async def test_something_unexpected_here_is_an_answer_too(pc, target, monkeypatch):
    async def broken(*_argv, **_options):
        raise FileNotFoundError("ssh")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", broken)
    code, output = await run(target, "echo hi")
    assert code == 1 and isinstance(output, CommandUnavailable) and "SSH error" in output


# --- What the PC has --------------------------------------------------------------------------

async def test_a_python_that_has_moved_is_looked_for_once(pc, target):
    await run(target, "true")
    pc.runs = [(1, "'C:\\old\\python.exe' is not recognized as an internal command\r\n")]
    assert await run(target, "echo hi") == (0, "hi\n") and pc.looked == 2
    pc.runs = [(1, "is not recognized\r\n")] * 3
    code, output = await run(target, "echo hi")
    assert (code, output) == (1, "is not recognized\n") and isinstance(output, NothingStarted)
    assert (pc.looked, len(pc.runs)) == (3, 1)


async def test_without_python_a_short_command_still_runs(monkeypatch, target):
    pc = WindowsPc(monkeypatch, python="")
    assert await run(target, r"printf 'it\r\n'; exit 4") == (4, "it\n")
    assert pc.lines[0].startswith("powershell.exe -NoLogo -NoProfile -NonInteractive ")
    assert pc.sent[-1] == b""

    for command in ("echo " + "x" * 6000, calls.patch_call("C:\\app", "{}"),
                    calls.script_call("python", "x = 1")):
        code, output = await run(target, command)
        assert code == 1 and isinstance(output, NothingStarted)
        assert "needs Python on that PC" in output and transport.INSTALL_PYTHON in output
    assert len(pc.lines) == 1


async def test_a_python_installed_since_is_found(monkeypatch, target):
    pc = WindowsPc(monkeypatch, python="")
    await run(target, "true")
    pc.python = PYTHON
    await run(target, "true")
    assert pc.looked == 1
    later = time.monotonic() + transport._LOOK_AGAIN_SECONDS + 1
    monkeypatch.setattr(transport, "time", type("Later", (), {"monotonic": lambda: later}))
    await run(target, "true")
    await run(target, "true")
    assert pc.looked == 2 and pc.lines[-1].startswith(f'"{PYTHON}"')


async def test_an_edited_host_is_asked_again(pc, tmp_path):
    hosts = windows_pc.registry(tmp_path)
    await run(hosts.get("pc"), "true")
    hosts.publish({"pc": windows_pc.host(address="other.test")})
    await run(hosts.get("pc"), "true")
    assert pc.looked == 2 and pc.argv[-1][-2] == "ops@other.test"


@pytest.mark.parametrize("said", [
    "\nodin-host-test linux\n", "", "Last login: today\n", "\nodin-host-test windows {broken}\n",
    "\nodin-host-test windows [1]\n",
])
async def test_a_host_that_isnt_windows_gets_no_command(pc, target, said):
    pc.looks = [(0, said)]
    code, output = await run(target, "echo hi", attempts=3)
    assert code == 1 and isinstance(output, NothingStarted) and pc.lines == []
    assert output.startswith("This host is set up as Windows, but its answer isn't")


async def test_a_pc_that_doesnt_say_what_it_has(pc, target, monkeypatch):
    monkeypatch.setattr(transport, "_LOOK_SECONDS", 0.3)
    # It holds nothing of ssh's output: a real PC is not on this computer.
    monkeypatch.setattr(pc, "_remote", lambda _line: ["sh", "-c", "exec sleep 9 >&- 2>&-"])
    code, output = await run(target, "echo hi")
    assert code == 1 and isinstance(output, NothingStarted) and "did not answer" in output


# --- Reading bytes ----------------------------------------------------------------------------

async def test_bytes_arrive_unchanged(pc, target, tmp_path):
    data = bytes(range(256)) * 300 + b"\r\n\xff\xfe\n"
    (tmp_path / "f").write_bytes(data)
    pc.files["C:\\f"] = str(tmp_path / "f")
    text = "$p='C:\\f';$skip=1-1;$left=100000"
    request = WindowsRead(text, 100_000)
    assert await run(target, request) == (0, "")
    assert request.data == b"odin-file 0\n" + data

    small = WindowsRead(text, 100)
    code, output = await run(target, small)
    assert code == 1 and "more than it was asked for" in output and small.data == b""


async def test_a_read_that_takes_too_long(pc, target):
    code, output = await run(target, WindowsRead("sleep 20", 10), timeout=1)
    assert code == 1 and output == "Command timed out after 1 seconds"


# --- A shared connection ----------------------------------------------------------------------

async def test_a_shared_connection_is_used_and_its_loss_is_said(pc, target, tmp_path, evidence):
    pool = SSHConnectionPool(socket_dir=str(tmp_path / "s"))
    try:
        assert await run(target, "echo one", pool=pool) == (0, "one\n")
        assert await run(target, "echo two", pool=pool) == (0, "two\n")
        assert len(pc.masters) == 1
        assert all("ControlMaster=auto" in argv for argv in pc.argv)
        assert not evidence.uncertain
        pc.masters[0].kill()
        code, output = await run(target, "echo three; exit 255", pool=pool)
        assert code == 255 and evidence.uncertain
        assert output.startswith("three\n") and "its outcome is unknown" in output
    finally:
        await pool.close_all()
        await asyncio.gather(*(master.wait() for master in pc.masters))


# --- What is sent is really loaded ------------------------------------------------------------

_AGAIN = """
import subprocess
from .part import VALUE

def main(request, again):
    if request.get("second"):
        print(VALUE, request["n"], __package__)
        return
    argv, data = again({**request, "second": True})
    print(subprocess.run(argv, input=data, capture_output=True, text=False).stdout.decode())
"""


def _boot(call: WindowsCall) -> tuple[list[str], bytes]:
    line, data = transport._line(transport.PcFacts(python="python"), call, "odin-reply-x")
    boot = line.split(' -c "', 1)[1][:-1]
    return [sys.executable, "-I", "-S", "-B", "-c", boot], data


def test_programs_import_each_other_and_start_themselves_again():
    call = WindowsCall("x", (("pack", None), ("pack.part", "VALUE = 'Zoë'"),
                             ("pack.main", _AGAIN)), {"n": 7})
    argv, data = _boot(call)
    done = subprocess.run(argv, input=data, capture_output=True, timeout=20)
    assert (done.returncode, done.stdout.decode().strip()) == (0, "Zoë 7 pack"), done.stderr


@pytest.mark.parametrize("missing", [1, 200])
def test_a_program_that_arrives_in_part_is_not_run(missing):
    argv, data = _boot(WindowsCall("x", (("m", "def main(*_): print('ran')"),), {"n": "y" * 100}))
    done = subprocess.run(argv, input=data[:-missing], capture_output=True, timeout=20)
    assert done.returncode == 1 and done.stdout == b""


def test_what_a_pc_says_about_itself():
    said = {"python": PYTHON, "version": "3.14.2", "powershell": "5.1", "opens": None}
    line = f"Welcome\r\n\r\nodin-host-test windows {json.dumps(said)}\r\n"
    assert transport.parse_facts(line) == transport.PcFacts(PYTHON, "3.14.2", "5.1", False)
    for opens, powershell in ((r"C:\Program Files\PowerShell\7\pwsh.exe", True),
                              (r"C:\Windows\System32\cmd.exe", False), ("", False)):
        facts = transport.parse_facts(line.replace("null", json.dumps(opens)))
        assert facts.opens_powershell is powershell
