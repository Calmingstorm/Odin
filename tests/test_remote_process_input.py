"""A write is one SSH command, not one command per chunk of input."""
from __future__ import annotations

import asyncio
import errno
import getpass
import shlex
import shutil
import sys
from pathlib import Path

import pytest

from src.tools import process_manager
from src.tools.process_manager import ProcessRegistry
from src.tools.ssh import run_ssh_command
from tests.test_remote_processes import _Lease, _remote_info
from tests.test_remote_processes import no_lifetime_tasks as no_lifetime_tasks
from tests.test_ssh_known_hosts_options import private_ssh_server as private_ssh_server


@pytest.fixture
def remote(private_ssh_server, tmp_path, monkeypatch, no_lifetime_tasks):
    port, key, host_key = private_ssh_server
    trust = tmp_path / "known_hosts"
    trust.write_text(f"[127.0.0.1]:{port} {host_key}")
    monkeypatch.setattr(process_manager, "MAX_LIFETIME_SECONDS", 30)
    calls = []

    async def execute(_target, command, timeout):
        calls.append(command)
        return await run_ssh_command(
            "127.0.0.1", command, str(key), str(trust), timeout, ssh_user=getpass.getuser(),
            port=port, max_retries=0, multiplex=False, machine_reply=True,
        )

    return ProcessRegistry(remote_exec=execute, retention_dir=tmp_path / "jobs"), calls


async def test_one_write_per_input_over_ssh(remote, tmp_path):
    reg, calls = remote
    received = tmp_path / "received"
    command = f"exec cat > {shlex.quote(str(received))}"
    assert "Process started" in await reg.start_remote(_Lease(), command)
    info = reg._processes[-1]
    expected = b""
    try:
        for size in (4096, 8192, 20480):
            text = "é'\n" * (size // 4)
            before = len(calls)
            assert await reg.write(-1, text) == f"Wrote {size} bytes to PID -1."
            assert len(calls) == before + 1
            expected += text.encode()
            async with asyncio.timeout(5):
                while not received.exists() or received.stat().st_size < len(expected):
                    await asyncio.sleep(0.02)
            assert received.read_bytes() == expected
        # Reserve room for the machine-reply marker, client options, paths and quoting.
        assert len(calls[2]) < 32767 - 2048
    finally:
        await reg.kill(-1)
        shutil.rmtree(info.remote_dir)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux exec argument limit")
async def test_local_argv_refusal_does_not_dispatch_or_taint_the_job(remote):
    reg, calls = remote
    oversized = "x" * 200_000
    lease = _Lease()
    result = await reg.start_remote(lease, oversized)
    assert "Nothing was sent" in result and "unknown" not in result
    assert len(calls) == lease.release_count == 1  # no teardown attempt
    assert not reg._processes
    assert "Process started" in await reg.start_remote(_Lease(), "exec cat")
    info = reg._processes[-1]
    root = Path(info.remote_dir)
    try:
        result = await reg.write(-1, oversized)
        assert "Nothing was sent" in result and "unknown" not in result
        assert not info.transport_unknown and "status=running" in await reg.poll(-1)
        assert await reg.write(-1, "ok\n") == "Wrote 3 bytes to PID -1."
        async with asyncio.timeout(5):
            while not (root / "out").stat().st_size:
                await asyncio.sleep(0.02)
        assert (root / "out").read_bytes() == b"ok\n"
        assert "killed" in await reg.kill(-1)
    finally:
        if not info.session_confirmed_empty:
            await reg.kill(-1)
        shutil.rmtree(root)


@pytest.mark.parametrize("action", ["poll", "kill", "write"])
async def test_only_local_spawn_failure_is_proof_of_non_dispatch(monkeypatch, action):
    async def refuse(*argv, **options):
        raise OSError(errno.E2BIG, "argument list too long")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)

    async def execute(_target, command, timeout):
        return await run_ssh_command("host.test", command, "key", "trust", timeout)

    reg = ProcessRegistry(remote_exec=execute)
    info = reg._processes[-1] = _remote_info(_Lease())
    args = (-1, "input") if action == "write" else (-1,)
    result = await getattr(reg, action)(*args)
    assert "Nothing was sent" in result and "unknown" not in result
    assert not info.transport_unknown

    async def imitation(*args):
        return 1, str(result)

    reg._remote_exec = imitation
    assert "outcome_unknown=true" in await getattr(reg, action)(*args)
    assert info.transport_unknown
