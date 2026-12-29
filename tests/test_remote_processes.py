"""Hermetic contracts for ProcessRegistry's remote-process lifecycle."""

from __future__ import annotations

import ast
import asyncio
import base64
import getpass
import json
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.tools import process_manager
from src.tools.process_manager import (
    MAX_CONCURRENT,
    MAX_LIFETIME_SECONDS,
    ProcessInfo,
    ProcessRegistry,
)
from src.tools.ssh import run_ssh_command
from tests.test_ssh_known_hosts_options import private_ssh_server as private_ssh_server


class _Lease:
    """In-memory generation lease; never opens an SSH connection."""

    def __init__(self, alias: str = "remote") -> None:
        self.target = SimpleNamespace(alias=alias)
        self.release_count = 0
        self.run_count = 0

    async def run(self, factory):
        assert self.release_count == 0, "a released lease must never be reused"
        self.run_count += 1
        return await factory()

    def release(self) -> None:
        self.release_count += 1


def _remote_info(
    lease: _Lease | None,
    *,
    pid: int = -1,
    host: str = "remote",
    status: str = "running",
    remote_dir: str = "/tmp/odin-process-test",
) -> ProcessInfo:
    return ProcessInfo(
        pid=pid,
        command="sleep 100",
        host=host,
        start_time=time.time() - 2,
        status=status,
        session_confirmed_empty=status in {"completed", "failed", "killed"},
        remote=True,
        remote_dir=remote_dir,
        remote_pid=101,
        remote_pgid=101,
        remote_sid=99,
        remote_start_id="77",
        remote_token="test-token",
        remote_lease=lease,
    )


def _start_token(command: str) -> str:
    match = re.search(r'\$d" ([^ ]+) ', command)
    assert match is not None
    return match.group(1)


def _reply(**values: object) -> tuple[int, str]:
    if values.get("empty") is True:
        values["containment"] = "owned_descendants"
    if values.get("status") == "exited":
        values["exit"] = {**values["exit"], "empty": True, "containment": "owned_descendants"}
    return 0, json.dumps({"ok": True, **values})


@pytest.fixture
def no_lifetime_tasks(monkeypatch):
    """Close auto-lifetime coroutines instead of leaving detached test tasks."""

    def close(coro, **_kwargs):
        coro.close()

    monkeypatch.setattr("src.async_utils.fire_and_forget", close)


@pytest.mark.asyncio
async def test_remote_start_releases_lease_for_capacity_and_unavailable_executor():
    lease = _Lease()
    registry = ProcessRegistry()
    registry._processes = {
        number: ProcessInfo(number, "sleep", "remote", time.time())
        for number in range(MAX_CONCURRENT)
    }

    result = await registry.start_remote(lease, "sleep 1")
    assert "Cannot start" in result
    assert lease.release_count == 1

    unavailable = _Lease()
    result = await ProcessRegistry().start_remote(unavailable, "sleep 1")
    assert result == "Failed to start process: remote execution is unavailable"
    assert unavailable.release_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ((1, "remote refused"), "remote refused"),
        ((0, "not-json"), "not-json"),
    ],
)
async def test_remote_start_unsettled_reply_is_unknown(result, expected):
    calls = []

    async def remote_exec(_target, _command, _timeout):
        calls.append(_command)
        return result if len(calls) == 1 else (0, "cleanup attempted")

    lease = _Lease()
    response = await ProcessRegistry(remote_exec=remote_exec).start_remote(lease, "sleep 1")
    assert "outcome_unknown=true" in response
    assert expected in response
    assert lease.release_count == 1
    assert len(calls) == 2
    assert calls[1].endswith("kill '' 0")


@pytest.mark.asyncio
async def test_remote_start_transport_loss_is_unknown_and_releases():
    calls = 0

    async def remote_exec(_target, _command, _timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("link vanished")
        return 0, "cleanup attempted"

    lease = _Lease()
    response = await ProcessRegistry(remote_exec=remote_exec).start_remote(lease, "sleep 1")
    assert "SSH transport failed after dispatch" in response
    assert "outcome_unknown=true" in response
    assert lease.release_count == 1
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_ok", [True, False])
async def test_remote_start_crossing_revoke_is_cleaned_before_publish(cleanup_ok):
    import asyncio

    entered = asyncio.Event()
    resume = asyncio.Event()
    calls = []

    async def remote_exec(_target, command, _timeout):
        calls.append(command)
        if len(calls) == 1:
            entered.set()
            await resume.wait()
            token = _start_token(command)
            return _reply(token=token, pid=101, pgid=101, sid=99, start_id="77")
        assert command.endswith(" kill '' 0")
        return (0 if cleanup_ok else 1), json.dumps({
            "ok": cleanup_ok, "empty": cleanup_ok, "containment": "owned_descendants",
        })

    lease = _Lease("prod")
    registry = ProcessRegistry(remote_exec=remote_exec)
    starting = asyncio.create_task(registry.start_remote(lease, "sleep 300", host_alias="prod"))
    await entered.wait()

    # The start is absent from the registry snapshot, so the revoke cannot
    # kill it directly. Its epoch fence must catch it when dispatch settles.
    assert await registry.force_revoke_host("prod") == {
        "attempted": 0, "killed": 0, "unknown": 0,
    }
    resume.set()
    result = await starting

    assert "Process started" not in result
    assert "PID -1" not in result
    if cleanup_ok:
        assert "terminated" in result
        assert "outcome_unknown=true" not in result
    else:
        assert "outcome_unknown=true" in result
    assert len(calls) == 2
    assert registry._processes == {}
    assert registry._pending_remote_reservations == 0
    assert lease.release_count == 1


@pytest.mark.asyncio
async def test_remote_start_during_revoke_is_refused_before_dispatch():
    calls = []

    async def remote_exec(*args):
        calls.append(args)
        return 1, "unexpected dispatch"

    lease = _Lease("prod")
    registry = ProcessRegistry(remote_exec=remote_exec)
    registry._revoking_aliases["prod"] = 1
    result = await registry.start_remote(lease, "sleep 300", host_alias="prod")

    assert "force-revoked" in result
    assert not calls
    assert lease.release_count == 1
    assert registry._pending_remote_reservations == 0


@pytest.mark.asyncio
async def test_remote_start_success_tracks_negative_handle_and_identity(no_lifetime_tasks):
    async def remote_exec(_target, command, _timeout):
        token = _start_token(command)
        return 0, json.dumps({"token": token, "pid": 101, "pgid": 101, "sid": 99, "start_id": "77"})

    lease = _Lease()
    registry = ProcessRegistry(remote_exec=remote_exec)
    response = await registry.start_remote(lease, "printf ready")
    assert response == "Process started (PID -1): printf ready"
    info = registry._processes[-1]
    assert info.command == "printf ready"
    assert (info.remote_pid, info.remote_pgid, info.remote_sid, info.remote_start_id) == (
        101,
        101,
        99,
        "77",
    )
    assert info.remote_lease is lease


def test_remote_scripts_have_cross_platform_identity_and_no_base64_binary_dependency():
    from src.tools.process_manager import _REMOTE_CONTROLLER, _REMOTE_SUPERVISOR

    assert 'check_output(["ps","-o","lstart="' in _REMOTE_SUPERVISOR
    assert 'check_output(["ps","-o","lstart="' in _REMOTE_CONTROLLER
    registry = ProcessRegistry()
    info = _remote_info(_Lease())
    controller = registry._remote_controller_command(info, "status")
    assert "python3 -c" in controller
    assert "base64 -d" not in controller


@pytest.mark.asyncio
async def test_remote_polls_are_serialized_per_handle():
    active = 0
    peak = 0

    async def remote_exec(_target, _command, _timeout):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await __import__("asyncio").sleep(0)
        active -= 1
        return _reply(status="running", output="", cursor=0, size=0)

    registry = ProcessRegistry(remote_exec=remote_exec)
    registry._processes[-1] = _remote_info(_Lease())
    await __import__("asyncio").gather(registry.poll(-1), registry.poll(-1))
    assert peak == 1


@pytest.mark.asyncio
async def test_remote_poll_running_then_exited_updates_cursor_output_and_lease():
    replies = iter(
        [
            _reply(
                status="running",
                output=base64.b64encode(b"one\n").decode(),
                cursor=4,
                size=4,
            ),
            _reply(
                status="exited",
                exit={"exit_code": 0},
                output=base64.b64encode(b"two\n").decode(),
                cursor=8,
                size=8,
            ),
        ]
    )

    async def remote_exec(_target, _command, _timeout):
        return next(replies)

    lease = _Lease()
    registry = ProcessRegistry(remote_exec=remote_exec)
    registry._processes[-1] = _remote_info(lease)

    running = await registry.poll(-1, wait_seconds=999)
    assert "status=running" in running
    assert "one\n" in running
    assert registry._processes[-1].remote_cursor == 4

    exited = await registry.poll(-1)
    assert "status=completed exit_code=0" in exited
    assert "two\n" in exited
    assert registry._processes[-1].status == "completed"
    assert lease.release_count == 1
    assert registry._processes[-1].remote_lease is None
    assert registry._processes[-1].output_lease is None


@pytest.mark.asyncio
async def test_remote_poll_reports_unknown_for_controller_failure_and_invalid_output():
    async def failed(_target, _command, _timeout):
        return 4, json.dumps({"ok": False, "error": "identity unavailable"})

    registry = ProcessRegistry(remote_exec=failed)
    registry._processes[-1] = _remote_info(_Lease())
    response = await registry.poll(-1)
    assert "status=unknown outcome_unknown=true" in response
    assert "identity unavailable" in response
    assert registry._processes[-1].transport_unknown is True

    async def invalid(_target, _command, _timeout):
        return _reply(status="running", output="not-base64!", cursor=0, size=0)

    registry = ProcessRegistry(remote_exec=invalid)
    registry._processes[-1] = _remote_info(_Lease())
    response = await registry.poll(-1)
    assert response.endswith("invalid reply")
    assert registry._processes[-1].transport_unknown is True


@pytest.mark.asyncio
async def test_remote_poll_transport_loss_and_cached_terminal_result():
    async def lost(_target, _command, _timeout):
        raise OSError("network down")

    registry = ProcessRegistry(remote_exec=lost)
    registry._processes[-1] = _remote_info(_Lease())
    response = await registry.poll(-1)
    assert "status=unknown outcome_unknown=true" in response
    assert "network down" in response

    terminal = _remote_info(None, status="failed")
    terminal.exit_code = 19
    terminal.output_buffer.append("final\n")
    terminal.total_output_bytes = 6
    registry._processes[-2] = terminal
    response = await registry.poll(-2)
    assert "lease is unavailable or revoked" in response
    assert "final" not in response


@pytest.mark.asyncio
async def test_remote_write_success_failure_and_transport_loss():
    async def success(_target, _command, _timeout):
        return _reply(written=3)

    lease = _Lease()
    registry = ProcessRegistry(remote_exec=success)
    registry._processes[-1] = _remote_info(lease)
    assert await registry.write(-1, "abc") == "Wrote 3 bytes to PID -1."

    async def failed(_target, _command, _timeout):
        return 7, json.dumps({"ok": False, "error": "stdin changed"})

    registry = ProcessRegistry(remote_exec=failed)
    registry._processes[-1] = _remote_info(_Lease())
    response = await registry.write(-1, "abc")
    assert json.loads(response.split("outcome_unknown=true: ")[1])["message"] == "stdin changed"
    assert registry._processes[-1].transport_unknown is True

    async def lost(_target, _command, _timeout):
        raise ConnectionError("dropped")

    registry = ProcessRegistry(remote_exec=lost)
    registry._processes[-1] = _remote_info(_Lease())
    assert "SSH transport failed" in await registry.write(-1, "abc")


@pytest.mark.asyncio
async def test_remote_kill_success_failure_and_transport_loss():
    async def success(_target, _command, _timeout):
        return _reply(killed=True, empty=True)

    lease = _Lease()
    registry = ProcessRegistry(remote_exec=success)
    registry._processes[-1] = _remote_info(lease)
    assert await registry.kill(-1) == "Process -1 killed."
    assert registry._processes[-1].status == "killed"
    assert registry._processes[-1].exit_code is None  # acknowledgement supplied no exit code
    assert lease.release_count == 1
    assert registry._processes[-1].remote_lease is None
    assert registry._processes[-1].output_lease is None

    async def failed(_target, _command, _timeout):
        return 9, json.dumps({"ok": False, "error": "still alive"})

    registry = ProcessRegistry(remote_exec=failed)
    registry._processes[-1] = _remote_info(_Lease())
    response = await registry.kill(-1)
    assert json.loads(response.split("outcome_unknown=true: ")[1])["message"] == "still alive"
    assert registry._processes[-1].transport_unknown is True

    async def lost(_target, _command, _timeout):
        raise ConnectionError("vanished")

    registry = ProcessRegistry(remote_exec=lost)
    registry._processes[-1] = _remote_info(_Lease())
    assert "SSH transport failed" in await registry.kill(-1)


@pytest.mark.asyncio
async def test_force_revoke_host_counts_only_running_matching_remote_processes():
    async def remote_exec(_target, command, _timeout):
        if "/one" in command:
            return _reply(killed=True, empty=True)
        return 9, json.dumps({"ok": False, "error": "identity changed"})

    registry = ProcessRegistry(remote_exec=remote_exec)
    registry._processes = {
        -1: _remote_info(_Lease(), remote_dir="/one"),
        -2: _remote_info(_Lease(), remote_dir="/two"),
        -3: _remote_info(_Lease(), host="other", remote_dir="/three"),
        -4: _remote_info(_Lease(), status="completed", remote_dir="/four"),
    }

    assert await registry.force_revoke_host("remote") == {
        "attempted": 2,
        "killed": 1,
        "unknown": 1,
    }


@pytest.mark.asyncio
async def test_remote_shutdown_kills_running_jobs_and_cleanup_removes_old_terminal(monkeypatch):
    async def remote_exec(_target, _command, _timeout):
        return _reply(killed=True, empty=True)

    registry = ProcessRegistry(remote_exec=remote_exec)
    registry._processes[-1] = _remote_info(_Lease())
    assert await registry.shutdown() == 1
    assert registry._processes[-1].status == "killed"

    old = _remote_info(None, pid=-2, status="completed")
    old.start_time -= MAX_LIFETIME_SECONDS + 1
    old.finished_at = time.time() - 86401
    fresh = _remote_info(None, pid=-3, status="failed")
    registry._processes[-2] = old
    registry._processes[-3] = fresh
    monkeypatch.setattr("src.tools.process_manager.reap_adopted_zombies", lambda _pids: 0)
    assert registry.cleanup() == 1
    assert -2 not in registry._processes
    assert -3 in registry._processes


def test_remote_controller_builder_and_parser_are_shell_safe():
    registry = ProcessRegistry()
    info = _remote_info(None, remote_dir="/tmp/a path", pid=-9)
    info.remote_token = "token; not-a-command"
    command = registry._remote_controller_command(info, "write", "a b", 1.25)
    argv = shlex.split(command)
    assert argv[-5:] == ["/tmp/a path", "token; not-a-command", "write", "a b", "1.25"]
    assert registry._parse_remote_reply('noise\n{"ok": true}') == {"ok": True}
    assert registry._parse_remote_reply("[]") is None
    assert registry._parse_remote_reply("not json") is None


@pytest.mark.asyncio
async def test_remote_lifetime_expiry_kills_the_tracked_job(monkeypatch):
    registry = ProcessRegistry()
    registry._processes[-1] = _remote_info(_Lease())
    killed = []

    async def no_wait(_seconds):
        return None

    async def kill(pid):
        killed.append(pid)
        registry._processes[pid].status = "failed"
        return f"Process {pid} killed."

    monkeypatch.setattr("src.tools.process_manager.asyncio.sleep", no_wait)
    monkeypatch.setattr(registry, "kill", kill)

    await registry._enforce_lifetime(registry._processes[-1], 1)

    assert killed == [-1]


async def _wait_for_record(path):
    async with asyncio.timeout(5):
        while not path.exists():
            await asyncio.sleep(0.02)
    return json.loads(path.read_text())


async def _finish_job(root):
    # Open both ends so teardown never blocks if a faulty kill already ran.
    with (root / "in").open("r+b", buffering=0) as fifo:
        fifo.write(b"finish\n")
    return await _wait_for_record(root / "exit.json")


@pytest.fixture
async def reboot_job(private_ssh_server, tmp_path, monkeypatch, no_lifetime_tasks):
    port, key, host_key = private_ssh_server
    trust = tmp_path / "known_hosts"
    trust.write_text(f"[127.0.0.1]:{port} {host_key}")
    boot = tmp_path / "boot_id"
    boot.write_text(f"{uuid4()}\n")
    machine = tmp_path / "machine-id"
    machine.write_text(uuid4().hex + "\n")
    for name in ("_REMOTE_SUPERVISOR", "_REMOTE_CONTROLLER"):
        source = getattr(process_manager, name)
        source = source.replace("/proc/sys/kernel/random/boot_id", str(boot))
        source = source.replace("/etc/machine-id", str(machine))
        monkeypatch.setattr(process_manager, name, source)
    monkeypatch.setattr(process_manager, "MAX_LIFETIME_SECONDS", 30)

    async def execute(_target, command, timeout):
        return await run_ssh_command(
            "127.0.0.1", command, str(key), str(trust), timeout, ssh_user=getpass.getuser(),
            port=port, max_retries=0, multiplex=False, machine_reply=True,
        )

    reg = ProcessRegistry(remote_exec=execute)
    lease = _Lease()
    command = 'echo before-reboot; read -r line; test "$line" = finish && exit 17; exit 23'
    started = await reg.start_remote(lease, command)
    assert "Process started" in started, started
    info = reg._processes[-1]
    root = Path(info.remote_dir)
    try:
        await _wait_for_record(root / "tail.json")
        yield reg, info, lease, boot, root
    finally:
        if root.exists():
            if not (root / "exit.json").exists():
                await _finish_job(root)
            shutil.rmtree(root)


@pytest.mark.parametrize("action", ["poll", "wait", "kill", "write", "lifetime"])
async def test_remote_reboot_with_surviving_folder(reboot_job, action):
    reg, info, lease, boot, root = reboot_job
    assert "before-reboot\n" in await reg.poll(-1)
    boot.write_text(f"{uuid4()}\n")
    if action == "lifetime":
        await reg._enforce_lifetime(info, 0)
        result = info.termination_reason
    elif action == "write":
        result = await reg.write(-1, "unexpected\n")
    elif action == "kill":
        result = await reg.kill(-1)
    else:
        result = await asyncio.wait_for(reg.poll(-1, wait_seconds=20 if action == "wait" else 0), 5)
        assert "status=failed" in result
    assert "remote machine was restarted" in result
    assert info.status == "failed" and "failed" in reg.list_all()
    assert info.session_confirmed_empty and not info.transport_unknown
    assert info.remote_lease is None and reg._active_count() == 0
    assert await reg.shutdown() == 0
    read = _Lease()
    page = json.loads(await reg.poll(-1, cursor=info.generation + ":0", output_lease=read))
    assert read.run_count == 1 and lease.release_count == 1
    assert page["status"] == "failed" and page["text"] == "before-reboot\n"
    # The still-matching PID stands in for a reused one. Neither a signal nor
    # an unexpected stdin write would let it take the normal finish path.
    assert (await _finish_job(root))["exit_code"] == 17


async def test_remote_failover_is_not_a_reboot(reboot_job):
    reg, info, lease, boot, root = reboot_job
    machine = boot.with_name("machine-id")
    original_machine, original_boot = machine.read_text(), boot.read_text()
    boot.write_text(str(uuid4()))
    machine.write_text(uuid4().hex)
    # B has no job folder. A's supervisor is still running.
    hidden = root.with_suffix(".hidden")
    root.rename(hidden)
    try:
        assert "status=unknown outcome_unknown=true" in await reg.poll(-1)
    finally:
        hidden.rename(root)
    # Even a shared folder is not proof of a restart or a safe target.
    assert "outcome_unknown=true" in await reg.write(-1, "unexpected\n")
    machine.unlink()
    assert "outcome_unknown=true" in await reg.kill(-1)
    assert info.status == "running" and lease.release_count == 0 and reg._active_count() == 1
    machine.write_text(original_machine)
    boot.write_text(original_boot)
    assert original_machine.strip() not in (root / "ready.json").read_text()
    assert "before-reboot" in await reg.poll(-1)
    assert (await _finish_job(root))["exit_code"] == 17


async def test_remote_exit_survives_missing_machine_id(reboot_job):
    reg, info, lease, boot, root = reboot_job
    record = await _finish_job(root)
    boot.write_text(str(uuid4()))
    boot.with_name("machine-id").unlink()
    result = await reg.poll(-1)
    assert "status=failed exit_code=17" in result and "before-reboot\n" in result
    assert lease.release_count == 1 and reg._active_count() == 0
    boot.with_name("machine-id").write_text(uuid4().hex)
    page = await reg.poll(-1, cursor=info.generation + ":0", output_lease=_Lease())
    assert json.loads(page)["text"] == "before-reboot\n"
    record["finished_at"] -= process_manager.OUTPUT_RETENTION_SECONDS + 1
    (root / "exit.json").write_text(json.dumps(record))
    info.finished_at = record["finished_at"]
    reg._acquire_output_lease = lambda _: _Lease()
    await reg._expire_output_at_deadline(info)
    assert not root.exists()


async def test_remote_reboot_deleted_folder_needs_positive_proof(reboot_job):
    reg, info, lease, boot, root = reboot_job
    assert "before-reboot\n" in await reg.poll(-1)
    await _finish_job(root)
    shutil.rmtree(root)
    for value in (boot.read_text(), "invalid", None):
        if value is None:
            boot.unlink()
        else:
            boot.write_text(value)
        assert "status=unknown outcome_unknown=true" in await reg.poll(-1)
        assert info.status == "running" and lease.release_count == 0 and reg._active_count() == 1
    boot.write_text(f"{uuid4()}\n")
    result = await reg.poll(-1)
    assert "status=failed" in result and "remote machine was restarted" in result
    assert "output is gone" in result and "before-reboot" not in result
    assert info.status == "failed" and not info.transport_unknown
    assert lease.release_count == 1 and reg._active_count() == 0


@pytest.mark.parametrize("action", ["poll", "write", "kill", "lifetime"])
async def test_remote_reboot_keeps_unpolled_real_exit(reboot_job, action):
    reg, info, lease, boot, root = reboot_job
    await _finish_job(root)
    boot.write_text(f"{uuid4()}\n")
    if action == "write":
        assert "process is not running" in await reg.write(-1, "late")
    elif action == "kill":
        result = await reg.kill(-1)
        assert "already exited" in result and "containment=process_group_only" in result
    elif action == "lifetime":
        await reg._enforce_lifetime(info, 0)
    result = await reg.poll(-1, output_lease=_Lease())
    assert "status=failed exit_code=17" in result and "before-reboot\n" in result
    assert info.retained_bytes == len(b"before-reboot\n") and info.exit_code == 17
    assert info.termination_reason == ("timeout" if action == "lifetime" else None)
    assert lease.release_count == 1


async def test_reboot_darwin_restored_evidence(tmp_path, monkeypatch, no_lifetime_tasks):
    from tests.test_process_api_provenance import entries

    boot = tmp_path / "boot"
    boot.write_text(str(uuid4()).upper() + "\n")
    sysctl = tmp_path / "sysctl"
    sysctl.write_text(f'#!/bin/sh\ntest "$*" = "-n kern.bootsessionuuid" && cat {boot}\n')
    sysctl.chmod(0o700)
    platform_uuid = str(uuid4()).upper()
    ioreg = tmp_path / "ioreg"
    ioreg.write_text(f'''#!/bin/sh
echo '    "IOPlatformUUID" = "{platform_uuid}"'
''')
    ioreg.chmod(0o700)
    for name in ("_REMOTE_SUPERVISOR", "_REMOTE_CONTROLLER"):
        source = getattr(process_manager, name)
        ast.parse(source, feature_version=(3, 9))
        source = source.replace('sys.platform', '"darwin"')
        source = source.replace('/usr/sbin/sysctl', str(sysctl))
        source = source.replace('/usr/sbin/ioreg', str(ioreg))
        monkeypatch.setattr(process_manager, name, source)

    async def execute(_target, command, timeout):
        result = await asyncio.to_thread(
            subprocess.run, command, shell=True, capture_output=True, text=True, timeout=timeout,
        )
        return result.returncode, result.stdout

    evidence = tmp_path / "evidence"
    reg = ProcessRegistry(remote_exec=execute, retention_dir=evidence)
    lease = _Lease()
    assert "Process started" in await reg.start_remote(lease, "printf retained")
    root = Path(reg._processes[-1].remote_dir)
    try:
        await _wait_for_record(root / "exit.json")
        (root / "exit.json").unlink()
        manifest, = evidence.glob("*.json")
        record = json.loads(manifest.read_text())
        assert platform_uuid.lower() not in manifest.read_text().lower()
        assert "remote_machine_digest" not in record and "remote_boot_id" not in record
        assert re.fullmatch(r"boot:[0-9a-f-]{36}:[0-9a-f]{64}", record["remote_start_id"])
        restored = ProcessRegistry(remote_exec=execute, retention_dir=evidence)
        assert "read-only" in await restored.kill(-1)
        assert "status=unknown" in await restored.poll(-1, output_lease=_Lease())
        boot.write_text(f"{uuid4()}\n")
        preview = await restored.poll(-1, output_lease=_Lease())
        assert "status=failed" in preview and "retained" in preview
        entry, = await entries(restored)
        assert entry["status"] == "failed" and entry["exit_code"] is None
        assert entry["termination_reason"] == "remote machine was restarted"
        assert await restored.shutdown() == 0
        again = ProcessRegistry(remote_exec=execute, retention_dir=evidence)
        boot.unlink()
        cursor = again._processes[-1].generation + ":0"
        page = await again.poll(-1, cursor=cursor, output_lease=_Lease())
        assert json.loads(page)["text"] == "retained"
        assert "not running" in await again.write(-1, "no")
        assert "already failed" in await again.kill(-1)
        info = again._processes[-1]
        expire = again._remote_controller_command(info, "expire")
        assert (await execute(None, expire, 5))[0] == 10
        info.finished_at = time.time() - process_manager.OUTPUT_RETENTION_SECONDS - 1
        again._acquire_output_lease = lambda _: _Lease()
        await again._expire_output_at_deadline(info)
        assert not root.exists() and info.output_revoked
    finally:
        if root.exists():
            shutil.rmtree(root)


async def test_reboot_racing_effects_and_partial_output(reboot_job):
    reg, info, lease, boot, root = reboot_job
    boot.write_text(f"{uuid4()}\n")
    (root / "out").unlink()
    preview, write, kill = await asyncio.gather(
        reg.poll(-1), reg.write(-1, "late"), reg.kill(-1),
    )
    assert "before-reboot" in preview and "capture incomplete" in preview
    assert "already failed" in write and "already failed" in kill
    assert lease.release_count == 1
    (root / "tail.json").unlink()
    assert "output is gone" in await reg.poll(-1, output_lease=_Lease())
    (root / "out").write_bytes(b"found again")
    assert "found again" in await reg.poll(-1, output_lease=_Lease())


async def test_reboot_delete_reports_already_stopped(reboot_job):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from src.web.api.agents_loops import register_processes

    reg, info, lease, boot, root = reboot_job
    await _finish_job(root)
    shutil.rmtree(root)
    boot.write_text(f"{uuid4()}\n")
    routes = web.RouteTableDef()
    executor = SimpleNamespace(_process_registry=reg)
    register_processes(routes, SimpleNamespace(tool_executor=executor))
    app = web.Application()
    app.router.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        response = await client.delete("/api/processes/-1")
        assert response.status == 200 and (await response.json())["outcome"] == "already_stopped"
    assert lease.release_count == 1 and "remote machine was restarted" in reg.list_all()
    result = await reg.poll(-1, offset=12, output_lease=_Lease())
    assert "output is gone" in json.loads(result)["capture_error"]


async def test_reboot_settles_unverified_group_at_lifetime_limit(reboot_job):
    reg, info, lease, boot, root = reboot_job
    record = await _finish_job(root)
    record.update(empty=False, group_empty=False)
    (root / "exit.json").write_text(json.dumps(record))
    assert "status=unknown" in await reg.poll(-1)
    assert not info.session_confirmed_empty and not lease.release_count
    boot.write_text(f"{uuid4()}\n")
    assert "status=unknown" in await reg.poll(-1)
    (root / "exit.json").unlink()
    await reg._enforce_lifetime(info, 0)
    assert info.session_confirmed_empty and lease.release_count == 1
    assert info.status == "failed" and info.exit_code == 17
    assert info.termination_reason is None
    (root / "exit.json").write_text(json.dumps(record))


async def test_reboot_rejects_incomplete_or_contradictory_evidence(no_lifetime_tasks):
    original = str(uuid4())

    async def execute(_target, command, timeout):
        if "nohup" in command:
            return _reply(token=_start_token(command), pid=101, pgid=101, sid=99,
                          start_id="77", boot_id=original, machine_digest="a" * 64)
        return code, json.dumps(reply)

    lease = _Lease()
    reg = ProcessRegistry(remote_exec=execute)
    await reg.start_remote(lease, "fixture")
    info = reg._processes[-1]
    proof = dict(ok=True, status="restarted", token=info.remote_token, boot_id=str(uuid4()),
                 machine_digest="a" * 64)
    for code, fields in [(1, {}), (0, {"boot_id": original.upper()}), (0, {"boot_id": None}),
                         (0, {"machine_digest": None}), (0, {"machine_digest": "b" * 64}),
                         (0, {"token": "another job"}), (0, {"unknown": True}),
                         (0, {"exit": {"exit_code": 0}}), (0, {"size": -1})]:
        reply = {**proof, **fields}
        for result in (await reg.poll(-1), await reg.kill(-1), await reg.write(-1, "x")):
            assert "outcome_unknown=true" in result
        assert info.status == "running" and info.exit_code is None and lease.release_count == 0
    reply = {**proof, "gone": True}
    assert await reg.shutdown() == 1
    assert info.status == "failed" and lease.release_count == 1
