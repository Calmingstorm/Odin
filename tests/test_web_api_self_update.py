"""Coverage for src/web/api/self_update.py: the check, one-click apply and status.

SAFETY: apply_update runs real `git switch` / `merge --ff-only`, schedules
`os.kill(getpid(), SIGTERM)` and, on package installs, writes the request the
root update job acts on. Every test stubs ALL exec primitives (`subprocess.run`),
the release lookup, the restart intent and the delayed signal, and points the
repo root into tmp_path, so no real git command, signal, network request or
install ever happens.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src import restart
from src.updates import install_kind as kinds
from src.updates import package_update, releases
from src.web.api import self_update
from src.web.api.self_update import register_self_update

_REAL_REPO_ROOT = self_update._repo_root
RELEASE = releases.Release(tag="v99.0.0", body="## [99.0.0]\nBig changes",
                           html_url="https://github.com/Calmingstorm/Odin/releases/tag/v99.0.0")


def _app(bot=None):
    routes = web.RouteTableDef()
    register_self_update(routes, bot or MagicMock())
    app = web.Application()
    app.router.add_routes(routes)
    return app


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Repo root in tmp_path; restart, signals and the release lookup are fakes."""
    (tmp_path / "pyproject.toml").write_text("[project]\nversion = '1.0.0'\n")
    monkeypatch.setattr(self_update, "_repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(self_update.os, "kill", Mock(side_effect=AssertionError("no signal")))
    lookup = AsyncMock(return_value=RELEASE)
    monkeypatch.setattr(releases, "latest_release", lookup)
    return SimpleNamespace(root=tmp_path, lookup=lookup)


@pytest.fixture
async def restart_calls(monkeypatch):
    """Record the 2-second delayed SIGTERM instead of scheduling it."""
    loop = asyncio.get_running_loop()
    real_call_later = loop.call_later
    scheduled = []

    def call_later(delay, callback, *args, **kwargs):
        if delay == 2 and getattr(callback, "__name__", "") == "<lambda>":
            scheduled.append(callback)
            return MagicMock()
        return real_call_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", call_later)
    return scheduled


def _git(*, merge_code=0, diff="", rev="abc123def456", calls=None, pip_delay=0.0):
    """A fake subprocess.run for a git checkout: nothing executes."""

    def run(cmd, **kw):
        if calls is not None:
            calls.append(list(cmd))
        if "--is-inside-work-tree" in cmd:
            return CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if "ls-files" in cmd:
            return CompletedProcess(cmd, 1, stdout=b"", stderr=b"")  # untracked
        if "symbolic-ref" in cmd:
            return CompletedProcess(cmd, 0, stdout="refs/heads/master", stderr="")
        if "rev-parse" in cmd:
            return CompletedProcess(cmd, 0, stdout=rev + "\n", stderr="")
        if "diff" in cmd:
            return CompletedProcess(cmd, 0, stdout=diff, stderr="")
        if "merge" in cmd and merge_code:
            return CompletedProcess(cmd, merge_code, stdout="", stderr="not fast-forward")
        if cmd and str(cmd[0]).endswith("pip") and pip_delay:
            time.sleep(pip_delay)
        return CompletedProcess(cmd, 0, stdout="", stderr="")

    return run


def _mutations(calls):
    return [c for c in calls if any(word in c for word in ("fetch", "merge", "reset", "checkout"))]


async def _status(client) -> dict:
    response = await client.get("/api/update/status")
    assert response.status == 200
    return await response.json()


class TestCheckUpdate:
    async def test_update_available_on_a_git_checkout(self, sandbox):
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                body = await (await c.get("/api/update/check")).json()
        assert body["latest"] == "v99.0.0" and body["update_available"] is True
        assert body["changelog"].startswith("## [99.0.0]")
        assert body["install_type"] == "git" and body["can_apply"] is True
        assert body["apply_blocker"] is None
        assert body["release_url"].endswith("/v99.0.0")
        assert "git merge --ff-only v99.0.0" in body["manual"]["commands"]
        sandbox.lookup.assert_awaited_once()
        assert sandbox.lookup.await_args.kwargs["force"] is False

    async def test_refresh_forces_a_fresh_lookup(self, sandbox):
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                assert (await c.get("/api/update/check?refresh=1")).status == 200
        assert sandbox.lookup.await_args.kwargs["force"] is True

    async def test_an_older_release_is_not_an_update(self, sandbox):
        sandbox.lookup.return_value = releases.Release("v1.0.0", "", "https://x.invalid")
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                body = await (await c.get("/api/update/check")).json()
        assert body["update_available"] is False

    async def test_lookup_failure_is_502_with_the_reason(self, sandbox):
        sandbox.lookup.side_effect = releases.ReleaseLookupError("GitHub's hourly limit ...")
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                r = await c.get("/api/update/check")
                body = await r.json()
        assert r.status == 502 and "hourly limit" in body["error"]
        assert body["install_type"] == "git" and body["current"]

    async def test_a_package_install_reports_whether_the_job_can_run(self, monkeypatch):
        monkeypatch.setattr(kinds, "detect", lambda base: kinds.InstallKind.PACKAGE)
        monkeypatch.setattr(package_update, "job_ready",
                            lambda: (False, "One-click updates are turned off"))
        async with TestClient(TestServer(_app())) as c:
            body = await (await c.get("/api/update/check")).json()
        assert body["install_type"] == "package" and body["can_apply"] is False
        assert body["apply_blocker"] == "One-click updates are turned off"
        assert body["manual"]["commands"][-1] == "sudo apt install ./odin_99.0.0_amd64.deb"

    async def test_docker_gets_host_commands_instead_of_a_button(self, monkeypatch):
        monkeypatch.setattr(kinds, "detect", lambda base: kinds.InstallKind.DOCKER)
        async with TestClient(TestServer(_app())) as c:
            body = await (await c.get("/api/update/check")).json()
        assert body["can_apply"] is False and "host" in body["apply_blocker"]
        assert body["manual"]["commands"] == ["git pull --ff-only",
                                              "docker compose up -d --build"]


class TestApplyGit:
    async def test_invalid_version_format(self):
        calls = []
        with patch("subprocess.run", side_effect=_git(calls=calls)):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "not-a-version"})
                assert r.status == 400 and "Invalid version format" in (await r.json())["error"]
        assert _mutations(calls) == []
        assert restart.restart_requested() is False

    async def test_resolve_latest_failure(self, sandbox):
        sandbox.lookup.side_effect = releases.ReleaseLookupError("no network")
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "latest"})
                assert r.status == 502 and "no network" in (await r.json())["error"]
        assert restart.restart_requested() is False

    async def test_bad_json_defaults_to_latest(self, sandbox):
        sandbox.lookup.side_effect = releases.ReleaseLookupError("no network")
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                assert (await c.post("/api/update/apply", data="notjson")).status == 502
        assert sandbox.lookup.await_args.kwargs["force"] is True

    async def test_dirty_worktree_409(self):
        calls = []
        with patch("subprocess.run", side_effect=_git(diff="src/foo.py\nsrc/bar.py", calls=calls)):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "v99.0.0"})
                assert r.status == 409 and "unexpected modifications" in (await r.json())["error"]
        assert _mutations(calls) == []
        assert restart.restart_requested() is False

    async def test_refuses_when_the_workspace_cannot_be_provisioned(self, monkeypatch):
        """PR #239 round-4 blocker 1: this updater re-execs IN PLACE, so systemd
        never re-applies StateDirectory=. If the local command workspace cannot be
        provisioned, the update must be REFUSED before the repository is touched."""
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update",
                            lambda *_: ("Create it before updating: sudo install -d -m 0700 "
                                        "-o odin -g odin /var/lib/odin-workspace"))
        calls = []
        with patch("subprocess.run", side_effect=_git(calls=calls)):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "latest"})
                body = await r.json()
        assert r.status == 409 and "update refused" in body["error"]
        assert "install -d -m 0700" in body["error"], "must stay actionable"
        assert _mutations(calls) == []

    async def test_refuses_a_blank_live_workspace_before_touching_the_repo(self):
        """PR #239 round-7 blocker: a blank LIVE workspace, driven through the real
        preflight from a live bot config; only the exec primitives are stubbed."""
        bot = SimpleNamespace(config=SimpleNamespace(tools=SimpleNamespace(
            local_working_dir="   ", audit_log_path=None, trajectory_path=None)))
        calls = []
        with patch("subprocess.run", side_effect=_git(calls=calls)):
            async with TestClient(TestServer(_app(bot))) as c:
                r = await c.post("/api/update/apply", json={"version": "latest"})
                assert r.status == 409 and "update refused" in (await r.json())["error"]
        assert _mutations(calls) == []
        assert restart.restart_requested() is False

    async def test_rollback_ref_is_required_before_any_mutation(self, monkeypatch):
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        calls = []
        with patch("subprocess.run", side_effect=_git(rev="", calls=calls)):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "v99.0.0"})
                assert r.status == 500
                assert (await r.json())["error"] == "Cannot capture current ref for rollback"
        assert _mutations(calls) == []

    async def test_unexpected_preflight_exception_500(self, monkeypatch):
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)

        def boom(cmd, **kw):
            if "--is-inside-work-tree" in cmd:
                return CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            raise RuntimeError("git exploded")

        with patch("subprocess.run", side_effect=boom):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "v99.0.0"})
                assert r.status == 500 and "git exploded" in (await r.json())["error"]
        assert restart.restart_requested() is False

    async def test_success_answers_at_once_then_restarts(self, monkeypatch, restart_calls):
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        calls = []
        with patch("subprocess.run", side_effect=_git(calls=calls)):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "latest"})
                assert r.status == 202
                body = await r.json()
                assert body["status"] == "started" and body["version"] == "v99.0.0"
                assert body["install_type"] == "git" and body["previous"] == "abc123def456"
                await self_update.drain_update_jobs()
                status = await _status(c)
        update = status["update"]
        assert update["state"] == "restarting" and update["target"] == "v99.0.0"
        assert update["previous_ref"] == "abc123def456"
        assert any("refs/tags/v99.0.0^{commit}" in cmd for cmd in calls)
        assert any("merge" in cmd and "--ff-only" in cmd and cmd[-1] == "abc123def456"
                   for cmd in calls)
        assert len(restart_calls) == 1  # the delayed SIGTERM was recorded, never scheduled
        assert restart.restart_requested() is True

    async def test_step_failure_rolls_back_and_reports(self, monkeypatch, restart_calls):
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        calls = []
        with patch("subprocess.run", side_effect=_git(merge_code=1, rev="prevsha123",
                                                       calls=calls)):
            async with TestClient(TestServer(_app())) as c:
                assert (await c.post("/api/update/apply",
                                     json={"version": "v99.0.0"})).status == 202
                await self_update.drain_update_jobs()
                status = await _status(c)
        update = status["update"]
        assert update["state"] == "failed"
        assert update["message"] == "fast-forward to release tag failed: not fast-forward"
        assert not any("reset" in c or "update-ref" in c for c in calls)
        assert status["manual"]["commands"][0] == f"cd {self_update._repo_root()}"
        assert restart_calls == [] and restart.restart_requested() is False

    async def test_a_second_update_while_one_runs_is_refused(self, monkeypatch, restart_calls):
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        gate = threading.Event()
        base = _git()

        def slow_fetch(cmd, **kw):
            if "fetch" in cmd:
                gate.wait(10)
            return base(cmd, **kw)

        with patch("subprocess.run", side_effect=slow_fetch):
            async with TestClient(TestServer(_app())) as c:
                assert (await c.post("/api/update/apply",
                                     json={"version": "v99.0.0"})).status == 202
                second = await c.post("/api/update/apply", json={"version": "v99.0.0"})
                assert second.status == 409
                assert (await second.json())["error"] == "An update is already running."
                running = await _status(c)
                assert running["update"]["state"] == "installing"
                gate.set()
                await self_update.drain_update_jobs()

    async def test_the_event_loop_keeps_running_during_a_slow_dependency_install(
            self, monkeypatch, tmp_path, restart_calls):
        """#863: pip ran on the event loop for up to 120 s, freezing Discord too."""
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        pip = tmp_path / ".venv" / "bin" / "pip"
        pip.parent.mkdir(parents=True)
        pip.touch()
        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        with patch("subprocess.run", side_effect=_git(pip_delay=0.8)):
            async with TestClient(TestServer(_app())) as c:
                beat = asyncio.create_task(heartbeat())
                assert (await c.post("/api/update/apply",
                                     json={"version": "v99.0.0"})).status == 202
                await self_update.drain_update_jobs()
                beat.cancel()
        assert ticks >= 20, f"the loop stalled during pip ({ticks} ticks in ~0.8 s)"


class TestApplyPackage:
    @pytest.fixture(autouse=True)
    def package_install(self, monkeypatch):
        monkeypatch.setattr(kinds, "detect", lambda base: kinds.InstallKind.PACKAGE)
        monkeypatch.setattr(package_update, "job_ready", lambda: (True, None))
        monkeypatch.setattr(package_update, "effective_status", lambda: None)
        requested = []

        def request_update(version):
            requested.append(version)
            return "f" * 32

        monkeypatch.setattr(package_update, "request_update", request_update)
        return requested

    async def test_success_hands_the_version_to_the_job(self, package_install):
        async with TestClient(TestServer(_app())) as c:
            r = await c.post("/api/update/apply", json={"version": "latest"})
            body = await r.json()
        assert r.status == 202 and body["install_type"] == "package"
        assert body["version"] == "v99.0.0" and body["request_id"] == "f" * 32
        assert package_install == ["99.0.0"]
        assert restart.restart_requested() is False

    async def test_an_explicit_version_needs_no_lookup(self, sandbox, package_install):
        async with TestClient(TestServer(_app())) as c:
            assert (await c.post("/api/update/apply",
                                 json={"version": "v99.0.1"})).status == 202
        sandbox.lookup.assert_not_awaited()
        assert package_install == ["99.0.1"]

    async def test_not_newer_is_refused(self, package_install):
        async with TestClient(TestServer(_app())) as c:
            r = await c.post("/api/update/apply", json={"version": "v1.0.0"})
            assert r.status == 409 and "only installs newer" in (await r.json())["error"]
        assert package_install == []

    async def test_job_turned_off_shows_the_commands(self, monkeypatch, package_install):
        monkeypatch.setattr(package_update, "job_ready", lambda: (False, "turned off"))
        async with TestClient(TestServer(_app())) as c:
            r = await c.post("/api/update/apply", json={"version": "latest"})
            body = await r.json()
        assert r.status == 409 and body["error"] == "turned off"
        assert body["manual"]["commands"][1] == "sudo apt install ./odin_99.0.0_amd64.deb"
        assert package_install == []

    async def test_one_update_at_a_time(self, monkeypatch, package_install):
        monkeypatch.setattr(package_update, "effective_status",
                            lambda: {"state": "installing", "id": "x"})
        async with TestClient(TestServer(_app())) as c:
            r = await c.post("/api/update/apply", json={"version": "latest"})
            assert r.status == 409 and "already running" in (await r.json())["error"]
        assert package_install == []

    async def test_uncertain_handoff_keeps_polling_the_same_request(self, monkeypatch):
        def uncertain(version):
            raise package_update.UncertainHandoffError("e" * 32)

        monkeypatch.setattr(package_update, "request_update", uncertain)
        async with TestClient(TestServer(_app())) as c:
            r = await c.post("/api/update/apply", json={"version": "latest"})
            body = await r.json()
        assert r.status == 202 and body["request_id"] == "e" * 32
        assert "Could not confirm or withdraw" in body["message"]

    async def test_a_withdrawn_request_is_503_with_commands(self, monkeypatch):
        def withdrawn(version):
            raise package_update.PackageUpdateError("The update job did not start")

        monkeypatch.setattr(package_update, "request_update", withdrawn)
        async with TestClient(TestServer(_app())) as c:
            r = await c.post("/api/update/apply", json={"version": "latest"})
            body = await r.json()
        assert r.status == 503 and "did not start" in body["error"]
        assert body["manual"]["commands"]


class TestApplyElsewhere:
    async def test_docker_is_refused_with_host_commands(self, monkeypatch):
        monkeypatch.setattr(kinds, "detect", lambda base: kinds.InstallKind.DOCKER)
        async with TestClient(TestServer(_app())) as c:
            r = await c.post("/api/update/apply", json={"version": "latest"})
            body = await r.json()
        assert r.status == 409 and body["install_type"] == "docker"
        assert body["manual"]["commands"][-1] == "docker compose up -d --build"
        assert restart.restart_requested() is False

    async def test_other_installs_run_detection_only(self, monkeypatch, tmp_path):
        monkeypatch.setattr(kinds, "DOCKERENV", tmp_path / "absent")
        commands: list = []

        def not_git(cmd, **kw):
            commands.append(list(cmd))
            if "--is-inside-work-tree" in cmd:
                return CompletedProcess(cmd, 128, stdout="", stderr="fatal: not a git repository")
            return CompletedProcess(cmd, 1, stdout="", stderr="")

        with patch("subprocess.run", side_effect=not_git):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "latest"})
                body = await r.json()
        assert r.status == 409 and "neither a git checkout nor" in body["error"]
        assert [c[0] for c in commands] == ["git", "dpkg-query"]
        assert _mutations(commands) == []
        assert restart.restart_requested() is False

    async def test_git_binary_missing_entirely_409(self, monkeypatch, tmp_path):
        monkeypatch.setattr(kinds, "DOCKERENV", tmp_path / "absent")
        with patch("subprocess.run", side_effect=FileNotFoundError("git")):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "latest"})
                assert r.status == 409
        assert restart.restart_requested() is False

    async def test_rev_parse_false_output_409(self, monkeypatch, tmp_path):
        monkeypatch.setattr(kinds, "DOCKERENV", tmp_path / "absent")

        def false(cmd, **kw):
            if "--is-inside-work-tree" in cmd:
                return CompletedProcess(cmd, 0, stdout="false\n", stderr="")
            return CompletedProcess(cmd, 1, stdout="", stderr="")

        with patch("subprocess.run", side_effect=false):
            async with TestClient(TestServer(_app())) as c:
                assert (await c.post("/api/update/apply",
                                     json={"version": "latest"})).status == 409


class TestUpdateStatus:
    async def test_idle_git_checkout(self):
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                body = await _status(c)
        assert body["install_type"] == "git" and body["update"] == {"state": "idle"}
        assert "manual" not in body

    @pytest.mark.parametrize("target, state", [(None, "done"), ("v1.0.0", "failed")])
    async def test_a_record_from_before_the_restart_is_settled(self, sandbox, target, state):
        from src.version import get_version

        (sandbox.root / "data").mkdir()
        record = {"state": "restarting", "target": target or f"v{get_version()}",
                  "process": "an-earlier-process", "message": "restarting"}
        (sandbox.root / "data" / "update-status.json").write_text(json.dumps(record))
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                body = await _status(c)
        assert body["update"]["state"] == state
        assert body["update"]["finished_at"], "a fresh page visit must still see the result"
        assert ("manual" in body) == (state == "failed")

    async def test_the_restarting_process_itself_does_not_settle_its_record(self, sandbox):
        (sandbox.root / "data").mkdir()
        record = {"state": "restarting", "target": "v1.0.0", "process": self_update._PROCESS}
        (sandbox.root / "data" / "update-status.json").write_text(json.dumps(record))
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                assert (await _status(c))["update"]["state"] == "restarting"

    async def test_package_status_passes_the_job_report_through(self, monkeypatch):
        monkeypatch.setattr(kinds, "detect", lambda base: kinds.InstallKind.PACKAGE)
        monkeypatch.setattr(package_update, "effective_status", lambda: {
            "id": "abc", "state": "rolled_back", "target": "99.0.0", "previous": "4.39.0",
            "message": "apt could not install Odin 99.0.0. Odin 4.39.0 was reinstalled.",
            "log_tail": ["E: boom"]})
        async with TestClient(TestServer(_app())) as c:
            body = await _status(c)
        assert body["install_type"] == "package"
        assert body["update"]["state"] == "rolled_back"
        assert body["manual"]["commands"][1] == "sudo apt install ./odin_99.0.0_amd64.deb"

    async def test_docker_status_is_idle(self, monkeypatch):
        monkeypatch.setattr(kinds, "detect", lambda base: kinds.InstallKind.DOCKER)
        async with TestClient(TestServer(_app())) as c:
            body = await _status(c)
        assert body["install_type"] == "docker" and body["update"] == {"state": "idle"}

    async def test_git_reports_are_saved_for_the_process_that_comes_back(
            self, sandbox, monkeypatch, restart_calls):
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        (sandbox.root / "data").mkdir()
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                assert (await c.post("/api/update/apply",
                                     json={"version": "v99.0.0"})).status == 202
                await self_update.drain_update_jobs()
        saved = sandbox.root / "data" / "update-status.json"
        record = json.loads(saved.read_text())
        assert record["state"] == "restarting" and record["process"] == self_update._PROCESS
        assert oct(os.stat(saved).st_mode & 0o777) == "0o600"


class TestStopAllLoops:
    async def test_stop_all(self):
        bot = MagicMock()
        bot.loop_manager.stop_loop = AsyncMock(return_value="stopped 3 loops")
        async with TestClient(TestServer(_app(bot))) as c:
            body = await (await c.post("/api/loops/stop-all")).json()
            assert body["result"] == "stopped 3 loops"
            bot.loop_manager.stop_loop.assert_called_once_with("all")


class TestRepoRootAndMetadataHygiene:
    """Regressions for the field report of self-update misreporting its version:
    base pointed at <repo>/src after the RFC-003 package split (pip reinstall
    silently skipped) and stale odin_bot.egg-info kept the old version."""

    def test_repo_root_contains_pyproject(self):
        root = _REAL_REPO_ROOT()  # the real derivation, not the sandbox's tmp root
        assert os.path.isfile(os.path.join(root, "pyproject.toml"))
        assert not root.rstrip(os.sep).endswith(os.sep + "src")

    async def test_apply_pip_installs_repo_root_and_clears_egg_info(
            self, monkeypatch, tmp_path, restart_calls):
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        (tmp_path / ".venv" / "bin").mkdir(parents=True)
        (tmp_path / ".venv" / "bin" / "pip").touch()
        (tmp_path / "odin_bot.egg-info").mkdir()
        commands: list = []
        with patch("subprocess.run", side_effect=_git(calls=commands)):
            async with TestClient(TestServer(_app())) as c:
                assert (await c.post("/api/update/apply",
                                     json={"version": "v99.0.0"})).status == 202
                await self_update.drain_update_jobs()
        assert not (tmp_path / "odin_bot.egg-info").exists()
        pip_cmds = [c for c in commands if str(c[0]).endswith(os.path.join(".venv", "bin", "pip"))]
        assert pip_cmds == [[str(tmp_path / ".venv" / "bin" / "pip"), "install", "-q",
                             str(tmp_path)]]


def test_bytecode_cleanup_stays_out_of_the_environment_git_and_data(tmp_path):
    """#863: the walk deleted __pycache__ inside the running .venv too."""
    for folder in ("src/pkg/__pycache__", "tests/__pycache__", ".venv/lib/__pycache__",
                   ".git/hooks/__pycache__", "data/x/__pycache__", "node_modules/m/__pycache__",
                   "logs/__pycache__"):
        (tmp_path / folder).mkdir(parents=True)
    self_update._clear_bytecode(str(tmp_path))
    assert not (tmp_path / "src/pkg/__pycache__").exists()
    assert not (tmp_path / "tests/__pycache__").exists()
    for kept in (".venv/lib/__pycache__", ".git/hooks/__pycache__", "data/x/__pycache__",
                 "node_modules/m/__pycache__", "logs/__pycache__"):
        assert (tmp_path / kept).exists(), kept


class TestRestoreAndRecordEdges:
    def test_an_unwritable_status_record_is_only_a_warning(self, tmp_path, caplog):
        (tmp_path / "data" / "update-status.json").mkdir(parents=True)
        self_update._save_git_record(str(tmp_path), {"state": "installing"})
        assert "Could not record the update status" in caplog.text
        assert self_update._load_git_record(str(tmp_path)) is None

    def test_the_workspace_preflight_uses_the_shipped_default_without_a_live_config(
            self, monkeypatch):
        from src.config.schema import ToolsConfig
        from src.tools import workspace

        seen = {}

        def provision(configured, protected_roots):
            seen["configured"] = configured
            seen["roots"] = protected_roots

        monkeypatch.setattr(workspace, "provision_workspace", provision)
        assert self_update._ensure_local_workspace_for_update(None, "/srv/odin") is None
        assert seen["configured"] == ToolsConfig().local_working_dir
        assert seen["roots"]


class TestApplyPackageEdges:
    async def test_an_invalid_version_is_refused_before_anything_else(self, monkeypatch):
        monkeypatch.setattr(kinds, "detect", lambda base: kinds.InstallKind.PACKAGE)
        monkeypatch.setattr(package_update, "request_update",
                            Mock(side_effect=AssertionError("no request")))
        async with TestClient(TestServer(_app())) as c:
            r = await c.post("/api/update/apply", json={"version": "4.40; reboot"})
            assert r.status == 400 and "Invalid version format" in (await r.json())["error"]



class TestGitAdmission:
    @pytest.mark.parametrize("project", [None, "[project", "[project]\nversion='unknown'",
                                         "[other]\nversion='0.0.1'"])
    async def test_unknown_checkout_version_is_refused(self, sandbox, project):
        path = sandbox.root / "pyproject.toml"
        if project is None:
            path.unlink()
        else:
            path.write_text(project)
        calls = []
        with patch("subprocess.run", side_effect=_git(calls=calls)):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "latest"})
                assert r.status == 409 and "determine" in (await r.json())["error"]
        assert not _mutations(calls)

    async def test_refuses_another_process_lease(self, sandbox, monkeypatch):
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        with self_update.git_update.try_lease(sandbox.root), patch(
                "subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "latest"})
                assert r.status == 409 and "already running" in (await r.json())["error"]

    async def test_two_simultaneous_requests_admit_exactly_one(self, monkeypatch, restart_calls):
        """Odin's review reproduced [202, 202]: both passed the running check
        before either created its task."""
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        base = _git()

        def slow_preflight(cmd, **kw):
            if "diff" in cmd:
                time.sleep(0.3)
            return base(cmd, **kw)

        with patch("subprocess.run", side_effect=slow_preflight):
            async with TestClient(TestServer(_app())) as c:
                first, second = await asyncio.gather(
                    c.post("/api/update/apply", json={"version": "v99.0.0"}),
                    c.post("/api/update/apply", json={"version": "v99.0.0"}))
                await self_update.drain_update_jobs()
        assert sorted([first.status, second.status]) == [202, 409]

    @pytest.mark.parametrize("declared, version, status", [
        ("99.0.0", "v99.0.0", 409), ("99.0.0", "v98.9.9", 409), ("99.0.0", "v99.0.1", 202)])
    async def test_the_checkouts_own_version_must_be_older(
            self, sandbox, monkeypatch, restart_calls, declared, version, status):
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        (sandbox.root / "pyproject.toml").write_text(f'[project]\nversion = "{declared}"\n')
        calls = []
        with patch("subprocess.run", side_effect=_git(calls=calls)):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": version})
                body = await r.json()
                await self_update.drain_update_jobs()
        assert r.status == status
        if status == 409:
            assert "only installs newer releases" in body["error"]
            assert _mutations(calls) == []

    async def test_an_unrecovered_earlier_update_is_refused(self, sandbox, monkeypatch):
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        (sandbox.root / "data").mkdir()
        (sandbox.root / "data" / "update-recovery.json").write_text("{}")
        calls = []
        with patch("subprocess.run", side_effect=_git(calls=calls)):
            async with TestClient(TestServer(_app())) as c:
                r = await c.post("/api/update/apply", json={"version": "v99.0.0"})
                body = await r.json()
        assert r.status == 409 and "did not finish" in body["error"]
        assert _mutations(calls) == []

    async def test_the_report_has_a_state_and_id_the_moment_it_starts(
            self, monkeypatch, restart_calls):
        """Odin's review: the first record had no state, so the page stopped polling."""
        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        gate = threading.Event()
        base = _git()

        def held_fetch(cmd, **kw):
            if "fetch" in cmd:
                gate.wait(10)
            return base(cmd, **kw)

        with patch("subprocess.run", side_effect=held_fetch):
            async with TestClient(TestServer(_app())) as c:
                started = await (await c.post("/api/update/apply",
                                              json={"version": "v99.0.0"})).json()
                update = (await _status(c))["update"]
                gate.set()
                await self_update.drain_update_jobs()
        assert update["state"] == "installing" and update["id"] == started["request_id"]

    async def test_an_unfinished_report_from_an_earlier_process_reads_interrupted(self, sandbox):
        (sandbox.root / "data").mkdir()
        record = {"state": "installing", "target": "v99.0.0", "process": "an-earlier-process",
                  "updated_at": "2026-12-21T22:00:00Z", "message": "Moving to v99.0.0."}
        (sandbox.root / "data" / "update-status.json").write_text(json.dumps(record))
        with patch("subprocess.run", side_effect=_git()):
            async with TestClient(TestServer(_app())) as c:
                body = await _status(c)
        assert body["update"]["state"] == "interrupted"
        assert body["update"]["finished_at"] == "2026-12-21T22:00:00Z"
        assert "manual" in body


class TestGitRollbackEdges:
    async def test_a_rollback_that_raises_is_named_with_the_original_failure(
            self, monkeypatch, tmp_path, restart_calls):
        from src.updates import git_update

        monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
        pip = tmp_path / ".venv" / "bin" / "pip"
        pip.parent.mkdir(parents=True)
        pip.touch()

        def failing_pip(cmd, **kw):
            if str(cmd[0]).endswith("pip"):
                return CompletedProcess(cmd, 1, stdout="", stderr="no wheel")
            return _git()(cmd, **kw)

        monkeypatch.setattr(git_update, "roll_back",
                            Mock(side_effect=RuntimeError("index locked")))
        with patch("subprocess.run", side_effect=failing_pip):
            async with TestClient(TestServer(_app())) as c:
                assert (await c.post("/api/update/apply",
                                     json={"version": "v99.0.0"})).status == 202
                await self_update.drain_update_jobs()
                update = (await _status(c))["update"]
        assert update["state"] == "failed"
        assert update["message"] == ("dependency install failed: no wheel; rollback stopped: "
                                     "index locked")

    def test_a_finished_record_from_an_earlier_process_is_left_as_it_is(self):
        record = {"state": "failed", "process": "an-earlier-process", "message": "x"}
        assert self_update._settle(record, "4.39.0") is record

    def test_bytes_are_decoded_for_reports(self):
        assert self_update._decode(b"fatal: \xff") == "fatal: \ufffd"
