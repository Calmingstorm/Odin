"""Execute real remote command lines locally. No sshd, network or login files."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from unittest.mock import Mock

import pytest

from src.config.schema import ToolHost, ToolsConfig
from src.tools import ssh
from src.tools.executor import ToolExecutor


def _program(path, body):
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o700)


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # The login shell prints on both streams, before the outer command and
    # again before the foreground coordinator's child (or its fallback).
    shell = tmp_path / "login"
    _program(shell, r'''
printf 'LOG_READ_OK\nOPEN\nPRESENT\nWelcome'
printf 'stty: no terminal' >&2
exec "$TEST_SHELL" "$@"''')
    # Hold the first shell's stderr back until *after* stdout, deliberately
    # reversing SSH delivery order without a sleep or a scheduling race.
    client = tmp_path / "client"
    _program(client, r'''
printf 'Authorized use only.' >&2
if [ -n "$NO_DISPATCH" ]; then printf 'OPEN\n'; exit "$NO_DISPATCH"; fi
"$SHELL" -c "$1" 2>"$TMPDIR/err.$$"
rc=$?
/bin/cat "$TMPDIR/err.$$" >&2
exit "$rc"''')
    spawn = asyncio.create_subprocess_exec

    async def local_client(*args, **kwargs):
        assert args[0] == "ssh"
        # Substitute only macOS's absolute log reader on the test host.
        cmd = args[-1].replace('/usr/bin/log "$@"', 'fixture-log "$@"')
        # Keep all simulated remote job artifacts under this test's directory.
        cmd = cmd.replace("/tmp/odin-process-", str(tmp_path / "odin-process-"))
        return await spawn(str(client), cmd, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", local_client)
    monkeypatch.setenv("SHELL", str(shell))
    monkeypatch.setenv("TEST_SHELL", "/bin/bash")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return ToolExecutor(ToolsConfig(
        hosts={os_name: ToolHost(address="remote.test", os=os_name)
               for os_name in ("linux", "macos")},
        ssh_pool={"enabled": False}, audit_log_path=str(tmp_path / "audit.log"),
    ))


async def _check(box, host, kind, target, **options):
    result = await box.execute("validate_action", {
        "format": "json", "checks": [dict(type=kind, target=target, host=host, **options)],
    })
    return json.loads(result.output)["checks"][0]


@pytest.mark.parametrize("python", [True, False])
@pytest.mark.parametrize("host", ["linux", "macos"])
async def test_every_probe_reports_only_its_own_output(box, tmp_path, monkeypatch, host, python):
    if host == "macos" and shutil.which("zsh"):
        monkeypatch.setenv("TEST_SHELL", shutil.which("zsh"))
    if not python:
        for name in "sh bash sed head tail grep mktemp rm cut".split():
            (tmp_path / name).symlink_to(shutil.which(name))
        monkeypatch.setenv("PATH", str(tmp_path))
    for name, script in {
        "curl": "printf 200", "systemctl": "echo active", "launchctl": "echo 'state = running'",
        "timeout": "exit 1", "perl": "exit 0", "pgrep": "exit 1",
        "journalctl": "echo 'worker started'",
        "fixture-log": '''echo '{"eventMessage":"worker started"}'
echo '{"count":1,"finished":1}' ''',
    }.items():
        _program(tmp_path / name, script)
    for kind, target, status, observed in [
        ("http", "http://127.0.0.1/", "pass", "200"),
        ("service", "demo", "pass", "running" if host == "macos" else "active"),
        ("process", "missing", "fail", "ABSENT"),
        ("log_absent", "panic", "pass", ""),
        ("log_present", "panic", "fail", ""),
        ("log_present", "started", "pass", "worker started"),
        ("log_absent", "started", "fail", "worker started"),
    ]:
        check = await _check(box, host, kind, target)
        assert (check["status"], check["observed"]) == (status, observed), check
    port = await _check(box, host, "port", "8000")
    expected = ("fail", "CLOSED") if host == "linux" else ("pass", "OPEN")
    assert (port["status"], port["observed"]) == expected


@pytest.mark.parametrize("python", [True, False])
async def test_command_checks_keep_shell_stderr_and_exit(box, monkeypatch, tmp_path, python):
    if not python:
        monkeypatch.setenv("PATH", str(tmp_path))
    for compare, target, expected, observed in [
        ("exit_zero", "true", None, ""),
        ("exit_nonzero", "exit 17", None, ""),
        ("equals", "[[ -n $BASH_VERSION ]] && printf 'a;b' >&2", "a;b", "a;b"),
        ("contains", "echo Welcome", "Welcome", "Welcome"),
        ("not_contains", "printf clear", "stty", "clear"),
        ("regex_match", "printf 'one\\n'; printf two >&2", "^one\\ntwo$", "one\ntwo"),
    ]:
        opts = {"expected": expected} if expected else {}
        check = await _check(box, "linux", "command", target, compare=compare, **opts)
        assert (check["status"], check["observed"]) == ("pass", observed), check
    failure = await _check(box, "linux", "command", "printf 'oops' >&2; exit 17")
    assert failure["error"] == "exit 17: oops"


@pytest.mark.parametrize("code", [0, 7])
async def test_no_probe_reply_is_an_error_even_if_the_host_prints_open(box, monkeypatch, code):
    monkeypatch.setenv("NO_DISPATCH", str(code))
    for kind, target in [("port", "8000"), ("command", "true"), ("http", "http://127.0.0.1/")]:
        check = await _check(box, "linux", kind, target)
        assert check["status"] == "error"
        assert "Authorized use only." in check["error"] and "OPEN" in check["error"]


async def test_uncertain_exit_keeps_both_streams_but_not_the_boundary(box):
    result = await _check(box, "linux", "command", "echo ran; exit 255", compare="exit_nonzero")
    assert result["status"] == "error"
    assert "ran" in result["error"] and "stty: no terminal" in result["error"]
    assert "odin-reply-" not in result["observed"]


@pytest.mark.parametrize("kind,program", [("http", "curl"), ("service", "systemctl")])
async def test_an_empty_probe_has_no_status_to_compare(box, tmp_path, kind, program):
    _program(tmp_path / program, "exit 0")
    result = await _check(box, "linux", kind, "http://127.0.0.1/" if kind == "http" else "demo")
    assert result["status"] == "error" and "no result" in result["error"]


async def test_boundary_does_not_consume_output_budget_or_change_admission(box, monkeypatch):
    target = "printf '%16000s' x; exit 7"
    box.command_governor = Mock()
    box.command_governor.check.return_value.allowed = True
    display = Mock(return_value="fixture")
    monkeypatch.setattr("src.observability.diagnostics.command_display", display)
    monkeypatch.setattr(ssh, "capture_active", lambda: False)
    result = await _check(box, "linux", "command", target, compare="regex_match", expected="^ +x$")
    assert result["observed"] == "x"
    assert box.command_governor.check.call_args.args[0] == target
    assert display.call_args.args[0] == target


@pytest.mark.parametrize("tool", ["run_command", "run_script", "run_command_multi"])
async def test_raw_tools_still_include_both_logins_and_diagnostics(box, tool):
    inp = {"hosts": ["linux"]} if tool == "run_command_multi" else {"host": "linux"}
    inp["script" if tool == "run_script" else "command"] = "printf payload"
    result = await box.execute(tool, inp)
    assert result.ok and result.output.count("Welcome") == 2
    assert result.output.count("stty: no terminal") == 2
    assert "Authorized use only." in result.output and "payload" in result.output


@pytest.mark.parametrize("raw", [False, True])
async def test_file_range_and_oversize_error_survive_both_streams(box, tmp_path, raw):
    target = tmp_path / "notes.txt"
    target.write_text("alpha\nβeta")
    args = {"host": "linux", "path": str(target), "raw": raw}
    result = await box.execute("read_file", args)
    assert result.ok, result.output
    if raw:
        assert result.output.startswith("<<<ODIN_READ_FILE_RAW_V1 ")
        assert "CONTENT_V1>>>\nalpha\nβeta<<<ODIN_READ_FILE_RAW_END_V1>>>" in result.output
    else:
        assert result.output == "1: alpha\n2: βeta\n\n[returned 1-2]"
    target.write_text("x" * 20000)
    error = await box.execute("read_file", args)
    assert not error.ok and error.output.startswith("Error: source line 1 exceeds")


async def test_patch_reply_is_not_corrupted_by_late_stderr(box, tmp_path):
    result = await box.execute("apply_patch", {
        "host": "linux", "root": str(tmp_path),
        "patch_text": "*** Begin Patch\n*** Add File: sample\n+content\n*** End Patch\n",
    })
    assert (tmp_path / "sample").read_text() == "content\n"
    assert result.ok and result.output == "Applied patch successfully:\n- sample"


async def test_git_replies_not_user_output_are_framed(box, tmp_path):
    _program(tmp_path / "git", '''case "$*" in
*'--abbrev-ref HEAD'*) echo topic;;
rev-parse*) echo origin/topic;;
rev-list*) echo 3;;
fetch*) exit 0;;
esac''')
    _program(tmp_path / "pytest", "echo '3 failed, 10 passed'; exit 1")
    result = await box.execute("run_command", {"host": "linux", "command": "pytest -q"})
    assert "Welcome" in result.output
    assert "[STALE BRANCH] topic is 3 commit(s) behind origin/topic." in result.output


async def test_detached_job_survives_login_and_controller_replies(box):
    async def job(action, **args):
        result = await box.execute("manage_process", {"action": action, **args})
        assert result.ok, result.output
        return result.output

    # One bounded process; the alarm also protects failed test runs.
    command = ("exec python3 -u -c 'import signal, sys; signal.alarm(30); "
               "print(123); print(sys.stdin.readline()); signal.pause()'")
    try:
        started = await job("start", host="linux", command=command)
        pid = int(re.search(r"\(PID (-?\d+)\)", started)[1])
        first = await job("poll", pid=pid, wait_seconds=0.1)
        assert "status=running" in first and "123" in first
        assert "Wrote 5 bytes" in await job("write", pid=pid, input_text="ping\n")
        assert "ping" in await job("poll", pid=pid, wait_seconds=0.2)
        assert "killed." in await job("kill", pid=pid)
        assert "ping" in await job("poll", pid=pid)
    finally:
        await box._process_registry.shutdown()


async def test_a_login_alone_is_not_a_successful_file_read(box, monkeypatch):
    monkeypatch.setenv("NO_DISPATCH", "0")
    result = await box.execute("read_file", {"host": "linux", "path": "/missing"})
    assert not result.ok and "Authorized use only." in result.output
