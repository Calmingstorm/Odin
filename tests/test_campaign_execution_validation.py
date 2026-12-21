"""Execution campaign regressions; transports and governors are inert fakes."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.tools.post_validation import Check, _evaluate, run_bundle
from tests.test_hosts_executor_leases import _executor


@pytest.mark.parametrize("output,status", [("0", "pass"), ("", "fail")])
def test_equals_preserves_numeric_zero(output, status):
    check = Check("command", "fixture", expected=0, compare="equals")
    assert _evaluate(check, 0, output)[0] == status


def test_brace_quantifier_has_real_deadline_in_isolation():
    # A subprocess timeout is the test's backstop, not the production bound.
    code = (
        "import json; from src.tools.post_validation import Check, _evaluate; "
        "print(json.dumps(_evaluate(Check('command', 'fixture', "
        "expected='(a{1,}){1,}b', compare='regex_match'), 0, 'a'*10000)))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=5)
    assert proc.returncode == 0, proc.stderr
    status, error = json.loads(proc.stdout)
    assert status == "error" and "deadline" in error


async def test_regex_evaluation_does_not_block_event_loop():
    ticked = asyncio.Event()

    async def heartbeat():
        await asyncio.sleep(0.005)
        ticked.set()

    task = asyncio.create_task(heartbeat())
    report = await run_bundle(
        [{"type": "command", "target": "fixture", "compare": "regex_match",
          "expected": "(a{1,}){1,}b"}], bundle_name="deadline", default_host=None,
        resolve_host=lambda _: ("localhost", "root", "linux"),
        exec_command=AsyncMock(return_value=(0, "a" * 10000)),
    )
    assert ticked.is_set()
    await task
    assert report.errored == 1


@pytest.mark.parametrize("compare,expected", [("exit_nonzero", None), ("not_contains", "absent")])
@pytest.mark.parametrize("raises", [False, True])
async def test_real_validation_governor_refusal_cannot_pass(tmp_path, compare, expected, raises):
    exe = _executor(tmp_path)

    class Governor:
        def check(self, _command):
            if raises:
                raise RuntimeError("fixture governor unavailable")
            return SimpleNamespace(allowed=False, denial_message=lambda: "fixture denied")

    exe.command_governor = Governor()
    exe._exec_command = AsyncMock(side_effect=AssertionError("must never dispatch"))
    report = json.loads(await exe.validation_tools._handle_validate_action({
        "format": "json", "default_host": "alpha",
        "checks": [{"type": "command", "target": "fixture", "compare": compare,
                    **({"expected": expected} if expected is not None else {})}],
    }))
    assert report["verdict"] == "error"
    assert report["checks"][0]["status"] == "error"
    assert "governor" in report["checks"][0]["error"]
    exe._exec_command.assert_not_awaited()


@pytest.mark.parametrize("host, resource", [("alpha", "subprocess"), ("remote", "ssh")])
async def test_full_bulkhead_cannot_satisfy_command_checks(tmp_path, monkeypatch, host, resource):
    exe = _executor(tmp_path)
    monkeypatch.setattr(exe, "_ensure_local_workspace", lambda: str(tmp_path))
    dispatch = AsyncMock(side_effect=AssertionError("transport must not run"))
    monkeypatch.setattr("src.tools.executor.run_local_command", dispatch)
    monkeypatch.setattr("src.tools.executor.run_ssh_command", dispatch)
    bulkhead = exe.bulkheads.register(resource, max_concurrent=1, max_queued=1)

    async def wait_for_slot():
        async with bulkhead.acquire():
            pass

    async with asyncio.TaskGroup() as tasks, bulkhead.acquire():
        tasks.create_task(wait_for_slot())
        await asyncio.sleep(0)
        assert bulkhead.queued == 1
        checks = [{"type": "command", "target": "fixture", "compare": compare,
                   "expected": "ERROR"} for compare in (
            "exit_nonzero", "not_contains", "exit_zero", "contains", "equals", "regex_match",
        )]
        report = json.loads(await exe.validation_tools._handle_validate_action({
            "format": "json", "default_host": host, "checks": checks,
        }))
    dispatch.assert_not_awaited()
    assert bulkhead.rejected == len(checks)
    assert report["verdict"] == "error"
    assert all(c["status"] == "error" and "bulkhead full" in c["error"] for c in report["checks"])


@pytest.mark.parametrize("local", [False, True])
async def test_transport_launch_error_is_not_a_nonzero_command(monkeypatch, local):
    from src.tools import ssh

    launch = AsyncMock(side_effect=OSError("fixture launch refused"))
    if local:
        monkeypatch.setattr("src.tools.local_supervisor.create_supervised_shell", launch)
        pair = await ssh.run_local_command("fixture")
    else:
        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        pair = await ssh.run_ssh_command(
            "remote.test", "fixture", "key", "known", end_with_channel=True,
        )
    launch.assert_awaited_once()
    assert _evaluate(Check("command", "fixture", compare="exit_nonzero"), *pair)[0] == "error"


@pytest.mark.parametrize("code, text", [
    (1, "Command timed out after 30 seconds"), (7, "Error: SSH bulkhead full"),
    (255, "ssh: connect to host remote.test port 22: Connection refused"),
])
def test_real_command_exit_and_diagnostic_lookalikes_remain_comparable(code, text):
    from src.tools.command_shell import CommandOutput

    for output in (text, CommandOutput(text, shell="bash", returncode=code)):
        check = Check("command", "fixture", compare="exit_nonzero")
        assert _evaluate(check, code, output) == ("pass", "")
        assert _evaluate(Check("command", "fixture", compare="equals", expected=text),
                         code, output) == ("pass", "")


async def test_invalid_probe_never_pins_host_generation(tmp_path):
    exe = _executor(tmp_path)
    exe._exec_command = AsyncMock(side_effect=AssertionError("must never dispatch"))
    raw = await exe.browser_web_tools._handle_http_probe({
        "host": "alpha", "url": "https://example.test", "method": "POST", "body": "x" * 60000,
    })
    assert raw[1] == 1
    assert not exe.host_registry.has_active_leases("alpha")
    exe._exec_command.assert_not_awaited()


# #853: every check type, not only command checks, treats a probe that never ran
# as an error. A full bulkhead or an unreachable transport used to read as a
# closed port, a wrong service state or an unexpected HTTP status.


@pytest.mark.parametrize("check_type, target", [
    ("port", "127.0.0.1:8080"), ("service", "nginx"), ("http", "http://127.0.0.1/"),
    ("process", "nginx"), ("log_absent", "panic"), ("log_present", "ready"),
])
def test_unrun_probe_is_an_error_for_every_check_type(check_type, target):
    from src.tools.command_shell import CommandUnavailable

    unrun = CommandUnavailable("SSH bulkhead full")
    status, message = _evaluate(Check(check_type, target), 1, unrun)
    assert (status, message) == ("error", "SSH bulkhead full")


@pytest.mark.parametrize("host, resource", [("alpha", "subprocess"), ("remote", "ssh")])
async def test_full_bulkhead_cannot_fail_port_service_or_http_checks(
    tmp_path, monkeypatch, host, resource,
):
    exe = _executor(tmp_path)
    monkeypatch.setattr(exe, "_ensure_local_workspace", lambda: str(tmp_path))
    dispatch = AsyncMock(side_effect=AssertionError("transport must not run"))
    monkeypatch.setattr("src.tools.executor.run_local_command", dispatch)
    monkeypatch.setattr("src.tools.executor.run_ssh_command", dispatch)
    bulkhead = exe.bulkheads.register(resource, max_concurrent=1, max_queued=1)

    async def wait_for_slot():
        async with bulkhead.acquire():
            pass

    async with asyncio.TaskGroup() as tasks, bulkhead.acquire():
        tasks.create_task(wait_for_slot())
        await asyncio.sleep(0)
        assert bulkhead.queued == 1
        checks = [{"type": "port", "target": "127.0.0.1:8080"},
                  {"type": "service", "target": "nginx"},
                  {"type": "http", "target": "http://127.0.0.1/"}]
        report = json.loads(await exe.validation_tools._handle_validate_action({
            "format": "json", "default_host": host, "checks": checks,
        }))
    dispatch.assert_not_awaited()
    assert report["verdict"] == "error"
    assert [c["status"] for c in report["checks"]] == ["error", "error", "error"]
    assert all("bulkhead full" in c["error"] for c in report["checks"])


@pytest.mark.parametrize("output, expected", [
    ("OPEN", ("pass", "")),
    ("CLOSED", ("fail", "port closed")),
    ("bash: /dev/tcp/127.0.0.1/8080: Connection refused\nCLOSED", ("fail", "port closed")),
    ("", ("error", "port check produced no result: ")),
    ("_: line 1: /dev/tcp/OPENVPN/443: Connection refused\nCLOSED", ("fail", "port closed")),
])
def test_port_verdict_comes_from_the_probe_marker_not_the_echo_exit(output, expected):
    assert _evaluate(Check("port", "127.0.0.1:8080"), 0, output) == expected
