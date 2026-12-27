"""Adding a Windows PC as a host: its details, the connection test and Odin's key."""

from __future__ import annotations

import base64
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.config.schema import ToolHost
from src.health.startup import check_host_inventory_compat
from src.tools.hosts import HostEnrollmentManager, HostRegistry, HostTrustError, control
from src.tools.hosts.control import validate_host_details
from src.tools.hosts.trust import fingerprint_public_key
from src.tools.windows_host.transport import INSTALL_PYTHON, LOOK_LINE

KEY = "ssh-ed25519 " + base64.b64encode(b"windows-host-key").decode()
PC = {"address": "pc.test", "ssh_user": "ops", "os": "windows"}


@pytest.mark.parametrize("user", ["ops", "Zoë Müller", "OFFICE/ops", "a.b-c_1", "用户"])
def test_windows_account_names(user):
    assert validate_host_details("pc", {**PC, "ssh_user": user})["ssh_user"] == user
    if user != "ops" and user != "a.b-c_1":
        with pytest.raises(HostTrustError, match="ssh_user is invalid"):
            validate_host_details("pc", {**PC, "ssh_user": user, "os": "linux"})


@pytest.mark.parametrize("wrong", [
    {"ssh_user": "-oProxyCommand"}, {"ssh_user": "a\\b\\c"}, {"ssh_user": "a;b"},
    {"ssh_user": "/ops"}, {"ssh_user": "-a/ops"},
    {"ssh_user": "a\nb"}, {"ssh_user": "a@b"}, {"os": "win"},
    {"address": "127.0.0.1"}, {"address": "localhost"},
])
def test_details_that_are_refused(wrong):
    with pytest.raises(HostTrustError):
        validate_host_details("pc", {**PC, **wrong})


def test_a_domain_account_is_written_as_ssh_takes_it():
    user = validate_host_details("pc", {**PC, "ssh_user": "OFFICE\\ops"})["ssh_user"]
    asked = subprocess.run(["ssh", "-F", "none", "-G", f"{user}@pc.test"],
                           capture_output=True, text=True, timeout=10)
    assert {"user OFFICE/ops", "hostname pc.test"} <= set(asked.stdout.splitlines())


async def _tested(monkeypatch, tmp_path, code, output):
    manager = HostEnrollmentManager(HostRegistry({}, trust_dir=tmp_path))
    monkeypatch.setattr(manager, "scan", AsyncMock(return_value=(KEY,)))
    candidate = await manager.prepare("pc", {
        **PC, "trust_mode": "pinned", "expected_fingerprints": [fingerprint_public_key(KEY)],
    }, allow_tofu=False)
    probe = AsyncMock(return_value=(code, output))
    monkeypatch.setattr(control, "_run_argv", probe)
    result = (await manager.test(candidate.token)).test_result
    (argv, limit), _ = probe.await_args
    assert argv[-2:] == ["ops@pc.test", LOOK_LINE] and limit == 30
    return result["ok"], result["platform"], result["detail"]


def _facts(**said) -> bytes:
    facts = {"python": "", "version": "", "powershell": "5.1", "opens": "", **said}
    return b"Authorized use only.\r\n\nodin-host-test windows " + json.dumps(facts).encode() + b"\n"


async def test_the_test_says_whether_python_is_there(monkeypatch, tmp_path):
    ok, platform, detail = await _tested(monkeypatch, tmp_path, 0, _facts(
        python="C:\\Python314\\python.exe", version="3.14.2"))
    assert (ok, platform) == (True, "windows")
    assert detail == "authentication and platform verified: PowerShell 5.1, Python 3.14.2"

    ok, platform, detail = await _tested(monkeypatch, tmp_path, 0, _facts())
    assert (ok, platform) == (True, "windows")
    assert "no Python was found" in detail and detail.endswith(INSTALL_PYTHON)


@pytest.mark.parametrize(("code", "output", "said"), [
    (255, b"ops@pc.test: Permission denied (publickey).", "Permission denied"),
    (127, b"sh: 1: powershell.exe: not found", "Windows PowerShell did not answer"),
    (0, b"", "Windows PowerShell did not answer"),
    (0, b"\nodin-host-test linux\n", "Windows PowerShell did not answer"),
    (0, b"\nodin-host-test windows\n", "Windows PowerShell did not answer"),
    (1, _facts(), "Windows PowerShell did not answer"),
])
async def test_a_pc_that_doesnt_pass(monkeypatch, tmp_path, code, output, said):
    ok, _platform, detail = await _tested(monkeypatch, tmp_path, code, output)
    assert not ok and said in detail


async def test_the_key_command_for_each_system(monkeypatch, tmp_path):
    (tmp_path / "id").touch()
    monkeypatch.setattr(control, "_run_argv", AsyncMock(return_value=(0, KEY.encode())))
    info = await control.public_key_info(str(tmp_path / "id"))
    ours, theirs = info["windows_authorized_keys_command"], info["authorized_keys_command"]
    assert f"'{KEY}'" in ours and "administrators_authorized_keys" in ours
    assert "\n" not in ours and "chmod" in theirs and "ProgramData" not in theirs
    assert "administrator" in info["windows_permissions"]


def test_a_windows_host_is_no_longer_reported_at_startup():
    def reported(**hosts):
        inventory = {name: ToolHost(address="x.test", os=os) for name, os in hosts.items()}
        return check_host_inventory_compat(SimpleNamespace(hosts=inventory))

    assert "legacy-only" not in str(reported(pc="windows"))
    assert "legacy-only" in str(reported(pc="Windows"))
