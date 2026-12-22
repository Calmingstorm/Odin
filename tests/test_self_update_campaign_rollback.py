"""All updater side effects mocked; only disposable operator bytes are written."""
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.web.api import self_update
from src.web.api.self_update import register_self_update


@pytest.fixture(autouse=True)
def project(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nversion = '1.0.0'\n")


async def _report(client) -> dict:
    await self_update.drain_update_jobs()
    return (await (await client.get("/api/update/status")).json())["update"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["config", "fetch", "merge", "pip"])
@pytest.mark.parametrize("rollback_raises", [False, True, "nonzero"])
@pytest.mark.parametrize("failure_kind", ["exception", "nonzero"])
async def test_update_exceptions_restore_bytes_even_if_rollback_fails(
    tmp_path, monkeypatch, stage, rollback_raises, failure_kind,
):
    config = tmp_path / "config.yml"
    env = tmp_path / ".env"
    config.write_bytes(b"operator config\xff")
    env.write_bytes(b"operator env\xfe")
    pip = tmp_path / ".venv" / "bin" / "pip"
    pip.parent.mkdir(parents=True)
    pip.touch()
    calls = []
    head = "previous-ref"

    def run(cmd, **kwargs):
        nonlocal head
        calls.append(cmd)
        if "--is-inside-work-tree" in cmd:
            return SimpleNamespace(returncode=0, stdout="true", stderr="")
        if "symbolic-ref" in cmd:
            return SimpleNamespace(returncode=0, stdout="refs/heads/master", stderr="")
        if "rev-parse" in cmd:
            ref = "release" if cmd[-1].startswith("refs/tags/") else head
            return SimpleNamespace(returncode=0, stdout=ref, stderr="")
        if "--" in cmd and "checkout" in cmd:
            config.write_bytes(b"tracked template")
            env.write_bytes(b"tracked env")
            if stage == "config":
                if failure_kind == "nonzero":
                    return SimpleNamespace(returncode=1, stdout="", stderr="mocked failure")
                raise subprocess.TimeoutExpired("mocked", 10)
        if (stage == "fetch" and "fetch" in cmd or stage == "merge" and "merge" in cmd
                or stage == "pip" and "install" in cmd):
            if failure_kind == "nonzero":
                return SimpleNamespace(returncode=1, stdout="", stderr="mocked failure")
            raise subprocess.TimeoutExpired("mocked", 10)
        if "merge" in cmd:
            head = "release"
        if "update-ref" in cmd and rollback_raises:
            if rollback_raises == "nonzero":
                return SimpleNamespace(returncode=1, stdout="", stderr="rollback refused")
            raise OSError("mocked rollback failure")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("src.web.api.self_update._repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        "src.web.api.self_update._ensure_local_workspace_for_update", lambda *_: None,
    )
    monkeypatch.setattr("src.web.api.self_update.subprocess.run", run)
    monkeypatch.setattr("shutil.rmtree", Mock(side_effect=AssertionError("no deletion")))
    monkeypatch.setattr(
        "src.web.api.self_update.os.kill", Mock(side_effect=AssertionError("no signals")),
    )
    monkeypatch.setattr(
        "src.web.api.self_update.restart.request_restart",
        Mock(side_effect=AssertionError("no restart")),
    )
    app = web.Application()
    routes = web.RouteTableDef()
    register_self_update(routes, SimpleNamespace())
    app.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/api/update/apply", json={"version": "v1.2.3"})
        assert response.status == 202
        report = await _report(client)
        assert report["state"] == "failed"
        # A rejected merge on master made no move. Only a successful merge
        # followed by pip failure now requires a conditional ref rollback.
        assert not any("reset" in cmd for cmd in calls)
        if stage == "pip":
            assert any(cmd[-4:] == ["update-ref", "refs/heads/master", "previous-ref", "release"]
                       for cmd in calls)
            if rollback_raises:
                assert "rollback" in report["message"]
        else:
            assert not any("update-ref" in cmd for cmd in calls)
    assert config.read_bytes() == b"operator config\xff"
    assert env.read_bytes() == b"operator env\xfe"
    assert not (tmp_path / ".config.yml.odin-update-backup").exists()


async def test_a_file_that_cannot_be_moved_back_stays_saved_and_is_named(tmp_path, monkeypatch):
    """If moving the operator file back fails, it stays saved beside the original,
    the recovery manifest stays for the next start, and the report names both."""
    from src.updates import git_update

    config = tmp_path / "config.yml"
    config.write_bytes(b"operator configuration")
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if "symbolic-ref" in cmd:
            return SimpleNamespace(returncode=0, stdout="refs/heads/master", stderr="")
        stdout = (
            "true" if "--is-inside-work-tree" in cmd
            else "old-ref" if "rev-parse" in cmd else ""
        )
        if "ls-files" in cmd:
            code = 0 if cmd[-1] == "config.yml" else 1
            return SimpleNamespace(returncode=code, stdout=b"H config.yml\n", stderr=b"")
        return SimpleNamespace(returncode=1 if "merge" in cmd else 0, stdout=stdout,
                               stderr="mock failure")

    real_replace = git_update.os.replace

    def refuse_move_back(src, dst):
        if str(src).endswith(git_update.BACKUP_SUFFIX):
            raise OSError("moving back denied")
        return real_replace(src, dst)

    monkeypatch.setattr("src.web.api.self_update._repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        "src.web.api.self_update._ensure_local_workspace_for_update", lambda *_: None,
    )
    monkeypatch.setattr("src.web.api.self_update.subprocess.run", run)
    monkeypatch.setattr(git_update.os, "replace", refuse_move_back)
    restart = Mock(side_effect=AssertionError("no restart"))
    monkeypatch.setattr("src.web.api.self_update.restart.request_restart", restart)
    monkeypatch.setattr(
        "src.web.api.self_update.os.kill", Mock(side_effect=AssertionError("no signal")),
    )
    app = web.Application()
    routes = web.RouteTableDef()
    register_self_update(routes, SimpleNamespace())
    app.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/api/update/apply", json={"version": "v1.2.3"})
        assert response.status == 202
        report = await _report(client)
    monkeypatch.undo()
    assert report["state"] == "failed"
    assert ("restoring config.yml failed (it is saved as .config.yml.odin-update-backup)"
            in report["message"])
    assert (tmp_path / ".config.yml.odin-update-backup").read_bytes() == b"operator configuration"
    assert (tmp_path / "data" / "update-recovery.json").exists(), "the next start restores it"
    assert not any("reset" in cmd or "update-ref" in cmd for cmd in calls)
    restart.assert_not_called()


async def test_update_requires_rollback_ref_before_first_mutation(tmp_path, monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if "--is-inside-work-tree" in cmd:
            return SimpleNamespace(returncode=0, stdout="true", stderr="")
        return SimpleNamespace(returncode=1 if "rev-parse" in cmd else 0, stdout="", stderr="")

    monkeypatch.setattr("src.web.api.self_update._repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        "src.web.api.self_update._ensure_local_workspace_for_update", lambda *_: None,
    )
    monkeypatch.setattr("src.web.api.self_update.subprocess.run", run)
    monkeypatch.setattr(
        "src.web.api.self_update.os.kill", Mock(side_effect=AssertionError("no signal")),
    )
    monkeypatch.setattr(
        "src.web.api.self_update.restart.request_restart",
        Mock(side_effect=AssertionError("no restart")),
    )
    routes = web.RouteTableDef()
    register_self_update(routes, SimpleNamespace())
    app = web.Application()
    app.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/api/update/apply", json={"version": "v1.2.3"})
        assert response.status == 500
        assert (await response.json())["error"] == "Cannot capture current ref for rollback"
    assert not any(
        any(action in cmd for action in ("checkout", "fetch", "reset", "merge")) for cmd in calls
    )


def test_repo_root_fallback_when_install_markers_are_absent(monkeypatch):
    from src.web.api import self_update
    monkeypatch.setattr(self_update, "__file__", "/fixture/src/web/api/self_update.py")
    monkeypatch.setattr(self_update.os.path, "isfile", lambda _: False)
    assert self_update._repo_root() == "/fixture"


async def test_successful_update_only_requests_fake_cleanup_and_fake_restart(tmp_path, monkeypatch):
    import asyncio

    from src.web.api import self_update
    config = tmp_path / "config.yml"
    config.write_bytes(b"operator configuration")

    def run(cmd, **kwargs):
        if "symbolic-ref" in cmd:
            return SimpleNamespace(returncode=0, stdout="refs/heads/master", stderr="")
        stdout = (
            "true" if "--is-inside-work-tree" in cmd
            else "old-ref" if "rev-parse" in cmd else ""
        )
        if "--" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr=b"pathspec: untracked file")
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(self_update, "_repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
    monkeypatch.setattr(self_update.subprocess, "run", run)
    monkeypatch.setattr(self_update.os, "walk", lambda _: [(str(tmp_path), ["__pycache__"], [])])
    cleanup = Mock()
    monkeypatch.setattr("shutil.rmtree", cleanup)
    restart = Mock()
    monkeypatch.setattr(self_update.restart, "request_restart", restart)
    kill = Mock(side_effect=AssertionError("no signal"))
    monkeypatch.setattr(self_update.os, "kill", kill)
    loop = asyncio.get_running_loop()
    real_call_later = loop.call_later
    captured = []

    def call_later(delay, callback, *args, **kwargs):
        if delay == 2 and getattr(callback, "__name__", "") == "<lambda>":
            captured.append(callback)
            return Mock()
        return real_call_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", call_later)
    routes = web.RouteTableDef()
    register_self_update(routes, SimpleNamespace())
    app = web.Application()
    app.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/api/update/apply", json={"version": "v1.2.3"})
        assert response.status == 202
        assert (await response.json())["status"] == "started"
        assert (await _report(client))["state"] == "restarting"
    cleanup.assert_called_once_with(str(tmp_path / "__pycache__"), ignore_errors=True)
    restart.assert_called_once_with()
    assert len(captured) == 1
    kill.assert_not_called()
    assert config.read_bytes() == b"operator configuration"
