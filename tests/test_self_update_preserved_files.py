"""The updater's reset of preserved files decides by git's exit codes (#844).

git translates its messages, so the updater must never read their wording:
under a German locale every update used to roll back because the message for
the untracked .env no longer contained "pathspec". The fake-git tests feed
translated text everywhere; the real-git tests pin the exit-code and
skip-worktree semantics the handler relies on.
"""

import asyncio
import json
import os
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.updates import git_recovery, git_update
from src.web.api import self_update

OPERATOR_CONFIG = b"operator: live values\n"
OPERATOR_ENV = b"SECRET=keep\n"


def _german_unmatched(fname: str) -> bytes:
    return (
        f"Fehler: Pfadspezifikation '{fname}' stimmt mit keinen Git bekannten "
        "Dateien überein\n"
    ).encode()


async def _apply(monkeypatch, base, version="v1.0.1") -> tuple[int, dict, Mock, list]:
    """POST /api/update/apply against `base`, wait for the background update and
    return (HTTP status, the update's final report, restart mock, delayed signals)."""
    monkeypatch.setattr(self_update, "_repo_root", lambda: str(base))
    monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
    restart = Mock()
    monkeypatch.setattr(self_update.restart, "request_restart", restart)
    monkeypatch.setattr(self_update.os, "kill", Mock(side_effect=AssertionError("no signal")))
    loop = asyncio.get_running_loop()
    real_call_later = loop.call_later
    scheduled = []

    def call_later(delay, callback, *args, **kwargs):
        if delay == 2 and getattr(callback, "__name__", "") == "<lambda>":
            scheduled.append(callback)
            return Mock()
        return real_call_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", call_later)
    routes = web.RouteTableDef()
    self_update.register_self_update(routes, SimpleNamespace())
    app = web.Application()
    app.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/api/update/apply", json={"version": version})
        await self_update.drain_update_jobs()
        report = (await (await client.get("/api/update/status")).json())["update"]
        return response.status, report, restart, scheduled


def _fake_git(calls, probe, checkout=None, update_index=None):
    """Fake git: `probe`/`checkout` map a preserved file to (exit code, output);
    `update_index` maps a skip-worktree flag to an exit code or an exception."""

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        if "update-index" in cmd and update_index and cmd[-3] in update_index:
            outcome = update_index[cmd[-3]]
            if isinstance(outcome, BaseException):
                raise outcome
            return SimpleNamespace(returncode=outcome, stdout=b"", stderr=b"fatal: locked")
        if "--is-inside-work-tree" in cmd:
            return SimpleNamespace(returncode=0, stdout="true\n", stderr="")
        if "symbolic-ref" in cmd:
            return SimpleNamespace(returncode=0, stdout="refs/heads/master", stderr="")
        if "rev-parse" in cmd:
            return SimpleNamespace(returncode=0, stdout="previous-ref\n", stderr="")
        if "diff" in cmd:
            return SimpleNamespace(returncode=0, stdout="config.yml\0", stderr="")
        if "ls-files" in cmd:
            code, out = probe[cmd[-1]]
            err = _german_unmatched(cmd[-1]) if code == 1 else b""
            return SimpleNamespace(returncode=code, stdout=out, stderr=err)
        if "checkout" in cmd and "--" in cmd:
            code, err = (checkout or {}).get(cmd[-1], (0, b""))
            return SimpleNamespace(returncode=code, stdout=b"", stderr=err)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return run


def _checkouts(calls):
    return [cmd[-1] for cmd in calls if "checkout" in cmd and "--" in cmd]


def _operator_files(base):
    (base / "pyproject.toml").write_text("[project]\nversion = '1.0.0'\n")
    (base / "config.yml").write_bytes(OPERATOR_CONFIG)
    (base / ".env").write_bytes(OPERATOR_ENV)


async def test_translated_git_messages_do_not_block_an_update(tmp_path, monkeypatch):
    _operator_files(tmp_path)
    calls = []
    run = _fake_git(
        calls,
        probe={".env": (1, b""), "config.yml": (0, b"H config.yml\n")},
        # What a German git prints for the untracked .env; the handler must not need it.
        checkout={".env": (1, _german_unmatched(".env"))},
    )
    monkeypatch.setattr(self_update.subprocess, "run", run)

    status, report, restart, scheduled = await _apply(monkeypatch, tmp_path)

    assert status == 202, report
    assert report["state"] == "restarting" and report["target"] == "v1.0.1"
    assert _checkouts(calls) == ["config.yml"]  # never .env: untracked needs no reset
    assert any("fetch" in cmd for cmd in calls)
    restart.assert_called_once_with()
    assert len(scheduled) == 1
    assert (tmp_path / "config.yml").read_bytes() == OPERATOR_CONFIG
    assert (tmp_path / ".env").read_bytes() == OPERATOR_ENV


async def test_skip_worktree_config_is_updated_under_the_flag_and_hidden_again(
    tmp_path, monkeypatch,
):
    """#862: the fast-forward failed whenever a release changed the template under a
    skip-worktree config. The flag is cleared for the update and set again after."""
    _operator_files(tmp_path)
    calls = []
    run = _fake_git(calls, probe={".env": (1, b""), "config.yml": (0, b"S config.yml\n")})
    monkeypatch.setattr(self_update.subprocess, "run", run)

    status, report, _restart, _scheduled = await _apply(monkeypatch, tmp_path)

    assert status == 202 and report["state"] == "restarting", report
    flags = [cmd[-3:] for cmd in calls if "update-index" in cmd]
    assert flags == [["--no-skip-worktree", "--", "config.yml"],
                     ["--skip-worktree", "--", "config.yml"]]
    assert _checkouts(calls) == ["config.yml"]
    merge = next(i for i, cmd in enumerate(calls) if "merge" in cmd)
    rehide = max(i for i, cmd in enumerate(calls) if "--skip-worktree" in cmd)
    assert rehide > merge
    assert (tmp_path / "config.yml").read_bytes() == OPERATOR_CONFIG


@pytest.mark.parametrize("code", [128, 129])
async def test_a_failed_tracking_probe_rolls_back(tmp_path, monkeypatch, code):
    _operator_files(tmp_path)
    calls = []
    run = _fake_git(calls, probe={".env": (code, b""), "config.yml": (code, b"")})
    monkeypatch.setattr(self_update.subprocess, "run", run)

    status, report, restart, scheduled = await _apply(monkeypatch, tmp_path)

    assert status == 202
    assert report["state"] == "failed"
    assert report["message"] == "preserved config checkout failed"
    # Nothing was moved or checked out, so there is nothing to reset.
    assert not any("reset" in cmd or "merge" in cmd for cmd in calls)
    assert _checkouts(calls) == []
    restart.assert_not_called()
    assert scheduled == []
    assert (tmp_path / "config.yml").read_bytes() == OPERATOR_CONFIG
    assert (tmp_path / ".env").read_bytes() == OPERATOR_ENV


@pytest.mark.parametrize(
    "stderr",
    [
        b"error: pathspec 'config.yml' did not match any file(s) known to git\n",
        _german_unmatched("config.yml"),
    ],
    ids=["english-pathspec-text", "german-text"],
)
async def test_a_failed_reset_of_a_tracked_file_rolls_back_whatever_its_text(
    tmp_path, monkeypatch, stderr,
):
    _operator_files(tmp_path)
    calls = []
    run = _fake_git(
        calls,
        probe={".env": (1, b""), "config.yml": (0, b"H config.yml\n")},
        checkout={"config.yml": (1, stderr)},
    )
    monkeypatch.setattr(self_update.subprocess, "run", run)

    status, report, restart, _scheduled = await _apply(monkeypatch, tmp_path)

    assert status == 202
    assert report["state"] == "failed"
    assert report["message"] == "preserved config checkout failed"
    assert not any("merge" in cmd for cmd in calls)
    restart.assert_not_called()
    assert (tmp_path / "config.yml").read_bytes() == OPERATOR_CONFIG
    assert not (tmp_path / ".config.yml.odin-update-backup").exists()


# ---------------------------------------------------------------------------
# Real git: an origin with release tags and an install cloned one release back
# ---------------------------------------------------------------------------


def _git(cwd, *args) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def _release_fixture(tmp_path, monkeypatch, template_change=False):
    """Return (install dir, commit of v1.0.1); the install is at v1.0.0."""
    # Git hooks can export a caller's index or worktree. Neither cwd nor
    # git -C overrides those, including for the handler's real git commands.
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    for name, value in {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }.items():
        monkeypatch.setenv(name, value)
    origin, seed, install = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "install"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(origin))
    _git(tmp_path, "init", "-q", "-b", "master", str(seed))
    (seed / "pyproject.toml").write_text("[project]\nname = 'fixture'\nversion = '1.0.0'\n")
    (seed / "config.yml").write_text("template: 1\n")
    (seed / ".gitignore").write_text(".env\n")
    (seed / "app.py").write_text("VERSION = '1.0.0'\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "v1.0.0")
    _git(seed, "tag", "v1.0.0")
    _git(seed, "push", "-q", str(origin), "master", "--tags")
    _git(tmp_path, "clone", "-q", str(origin), str(install))
    (seed / "app.py").write_text("VERSION = '1.0.1'\n")
    (seed / "pyproject.toml").write_text("[project]\nname = 'fixture'\nversion = '1.0.1'\n")
    if template_change:
        (seed / "config.yml").write_text("template: 1\nnew_setting: true\n")
    _git(seed, "commit", "-qam", "v1.0.1")
    _git(seed, "tag", "v1.0.1")
    _git(seed, "push", "-q", str(origin), "master", "--tags")
    return install, _git(seed, "rev-parse", "v1.0.1")


@pytest.mark.parametrize(
    ("env_bytes", "skip_worktree"),
    [(None, False), (OPERATOR_ENV, False), (OPERATOR_ENV, True)],
    ids=["no-env-file", "untracked-env-file", "skip-worktree-config"],
)
async def test_real_git_update_keeps_operator_files(
    tmp_path, monkeypatch, env_bytes, skip_worktree,
):
    install, release = _release_fixture(tmp_path, monkeypatch)
    if skip_worktree:
        _git(install, "update-index", "--skip-worktree", "config.yml")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    if env_bytes is not None:
        (install / ".env").write_bytes(env_bytes)

    status, report, restart, scheduled = await _apply(monkeypatch, install)

    assert status == 202 and report["state"] == "restarting", report
    assert _git(install, "rev-parse", "HEAD") == release
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG
    if env_bytes is None:
        assert not (install / ".env").exists()
    else:
        assert (install / ".env").read_bytes() == env_bytes
    if skip_worktree:
        assert _git(install, "ls-files", "-t", "--", "config.yml").startswith("S ")
    restart.assert_called_once_with()
    assert len(scheduled) == 1


async def test_real_git_untracked_probe_exits_1_and_skip_worktree_is_tagged(
    tmp_path, monkeypatch,
):
    """The exit-code contract the handler relies on, straight from git."""
    caller_index = tmp_path / "caller-index"
    monkeypatch.setenv("GIT_INDEX_FILE", str(caller_index))
    install, _release = _release_fixture(tmp_path, monkeypatch)
    assert not caller_index.exists()
    (install / ".env").write_bytes(OPERATOR_ENV)

    def probe(fname):
        return subprocess.run(
            ["git", "-C", str(install), "ls-files", "--error-unmatch", "-t", "--", fname],
            capture_output=True,
        )

    assert probe(".env").returncode == 1
    tracked = probe("config.yml")
    assert (tracked.returncode, tracked.stdout) == (0, b"H config.yml\n")
    _git(install, "update-index", "--skip-worktree", "config.yml")
    hidden = probe("config.yml")
    assert (hidden.returncode, hidden.stdout) == (0, b"S config.yml\n")


async def test_real_git_skip_worktree_update_when_the_release_changes_the_template(
    tmp_path, monkeypatch,
):
    """#862 part 2, with real git: this used to fail with 'Your local changes to
    the following files would be overwritten by merge: config.yml'."""
    install, release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    _git(install, "update-index", "--skip-worktree", "config.yml")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    os.chmod(install / "config.yml", 0o600)

    status, report, restart, scheduled = await _apply(monkeypatch, install)

    assert status == 202 and report["state"] == "restarting", report
    assert _git(install, "rev-parse", "HEAD") == release
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG
    assert oct(os.stat(install / "config.yml").st_mode & 0o777) == "0o600"
    assert _git(install, "ls-files", "-t", "--", "config.yml").startswith("S ")
    assert _git(install, "show", "HEAD:config.yml") == "template: 1\nnew_setting: true"
    restart.assert_called_once_with()
    assert len(scheduled) == 1


async def test_real_git_update_keeps_a_private_config_private(tmp_path, monkeypatch):
    """#862 part 1: resetting config.yml to the template recreated it 0644, and the
    operator's secrets were written back into that world-readable file."""
    install, release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    os.chmod(install / "config.yml", 0o600)
    (install / ".env").write_bytes(OPERATOR_ENV)
    os.chmod(install / ".env", 0o600)

    status, report, _restart, _scheduled = await _apply(monkeypatch, install)

    assert status == 202 and report["state"] == "restarting", report
    assert _git(install, "rev-parse", "HEAD") == release
    for name, data in (("config.yml", OPERATOR_CONFIG), (".env", OPERATOR_ENV)):
        assert (install / name).read_bytes() == data
        assert oct(os.stat(install / name).st_mode & 0o777) == "0o600", name
    leftovers = [p.name for p in install.iterdir() if ".odin-update-" in p.name]
    assert leftovers == []


async def test_real_git_failed_update_hides_the_config_again(tmp_path, monkeypatch):
    """A failed fast-forward restores the operator bytes, mode and skip-worktree flag."""
    install, _release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    before = _git(install, "rev-parse", "HEAD")
    _git(install, "update-index", "--skip-worktree", "config.yml")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    os.chmod(install / "config.yml", 0o640)
    status, report, restart, scheduled = await _apply(monkeypatch, install, "v9.9.9")

    assert status == 202 and report["state"] == "failed", report
    assert report["message"].startswith("fast-forward to release tag failed")
    assert _git(install, "rev-parse", "HEAD") == before
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG
    assert oct(os.stat(install / "config.yml").st_mode & 0o777) == "0o640"
    assert _git(install, "ls-files", "-t", "--", "config.yml").startswith("S ")
    restart.assert_not_called()
    assert scheduled == []



async def test_real_git_dependency_failure_after_the_update_hides_the_config_again(
    tmp_path, monkeypatch,
):
    """pip fails after the config was already restored and hidden again: the rollback
    must leave the bytes, the mode and the skip-worktree flag as found."""
    install, _release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    before = _git(install, "rev-parse", "HEAD")
    _git(install, "update-index", "--skip-worktree", "config.yml")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    os.chmod(install / "config.yml", 0o600)
    pip = install / ".venv" / "bin" / "pip"
    pip.parent.mkdir(parents=True)
    pip.write_text("#!/bin/sh\necho 'fixture: dependency install failed' >&2\nexit 1\n")
    pip.chmod(0o755)

    status, report, restart, scheduled = await _apply(monkeypatch, install)

    assert status == 202 and report["state"] == "failed", report
    assert report["message"].startswith("dependency install failed")
    assert _git(install, "rev-parse", "HEAD") == before
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG
    assert oct(os.stat(install / "config.yml").st_mode & 0o777) == "0o600"
    assert _git(install, "ls-files", "-t", "--", "config.yml").startswith("S ")
    restart.assert_not_called()
    assert scheduled == []


@pytest.mark.parametrize("update_index, message", [
    ({"--no-skip-worktree": 1}, "preserved config checkout failed"),
    ({"--skip-worktree": 1}, "git update-index --skip-worktree config.yml failed"),
    ({"--skip-worktree": OSError("index locked")},
     "git update-index --skip-worktree config.yml raised"),
])
async def test_skip_worktree_failures_stop_before_merge_or_defer_only_the_flag(
    tmp_path, monkeypatch, update_index, message,
):
    _operator_files(tmp_path)
    calls = []
    run = _fake_git(calls, probe={".env": (1, b""), "config.yml": (0, b"S config.yml\n")},
                    update_index=update_index)
    monkeypatch.setattr(self_update.subprocess, "run", run)

    status, report, restart, scheduled = await _apply(monkeypatch, tmp_path)

    assert (tmp_path / "config.yml").read_bytes() == OPERATOR_CONFIG
    assert status == 202
    if "--no-skip-worktree" in update_index:
        assert report["state"] == "failed" and message in report["message"]
        restart.assert_not_called()
        assert scheduled == []
    else:
        assert report["state"] == "restarting" and message in report["log_tail"]
        assert (tmp_path / "data/update-recovery.json").exists()
        restart.assert_called_once_with()



async def test_real_git_an_older_release_is_refused(tmp_path, monkeypatch):
    """Odin's review: the git path did not enforce the newer-release guard."""
    install, _release = _release_fixture(tmp_path, monkeypatch)
    # The checkout's own pyproject.toml names its version.
    (install / "pyproject.toml").write_text('[project]\nname = "fixture"\nversion = "1.0.1"\n')
    _git(install, "commit", "-qam", "declare 1.0.1")
    before = _git(install, "rev-parse", "HEAD")

    status, report, restart, scheduled = await _apply(monkeypatch, install, "v1.0.0")

    assert status == 409 and report == {"state": "idle"}
    assert _git(install, "rev-parse", "HEAD") == before
    restart.assert_not_called()


async def test_real_git_failed_update_from_a_detached_head_leaves_master_alone(
    tmp_path, monkeypatch,
):
    """Odin's review: the rollback always reset master to the starting commit."""
    install, _release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    (install / "local.txt").write_text("local work\n")
    _git(install, "add", "local.txt")
    _git(install, "commit", "-qm", "local commit on master")
    master_before = _git(install, "rev-parse", "master")
    _git(install, "checkout", "-q", "--detach", "v1.0.0")
    detached = _git(install, "rev-parse", "HEAD")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    _git(install, "update-index", "--skip-worktree", "config.yml")

    status, report, restart, _scheduled = await _apply(monkeypatch, install, "v9.9.9")

    assert status == 202 and report["state"] == "failed", report
    assert _git(install, "rev-parse", "master") == master_before
    assert _git(install, "rev-parse", "HEAD") == detached
    assert subprocess.run(["git", "-C", str(install), "symbolic-ref", "-q", "HEAD"],
                          capture_output=True).returncode == 1, "HEAD is detached again"
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG
    restart.assert_not_called()


@pytest.mark.parametrize("version, expected_state", [("v1.0.1", "restarting"),
                                                     ("v9.9.9", "failed")])
async def test_real_git_a_symlinked_config_stays_a_symlink(
    tmp_path, monkeypatch, version, expected_state,
):
    """Odin's review: checkout replaced an operator's config symlink with a file."""
    install, _release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    real = tmp_path / "secrets" / "config.yml"
    real.parent.mkdir()
    real.write_bytes(OPERATOR_CONFIG)
    (install / "config.yml").unlink()
    (install / "config.yml").symlink_to(real)
    _git(install, "update-index", "--skip-worktree", "config.yml")

    status, report, _restart, _scheduled = await _apply(monkeypatch, install, version)

    assert status == 202 and report["state"] == expected_state, report
    assert (install / "config.yml").is_symlink()
    assert os.readlink(install / "config.yml") == str(real)
    assert real.read_bytes() == OPERATOR_CONFIG
    assert _git(install, "ls-files", "-t", "--", "config.yml").startswith("S ")


async def test_real_git_an_update_killed_mid_swap_is_put_right_at_the_next_start(
    tmp_path, monkeypatch,
):
    """Odin's review: the only backup lived in memory. Now the files are moved aside
    on disk with a manifest, and the next start moves them back."""
    install, _release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    _git(install, "update-index", "--skip-worktree", "config.yml")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    os.chmod(install / "config.yml", 0o600)
    start = git_update.capture_start(str(install))
    entries = git_update.tracked_preserved(str(install))
    tx = git_update.Transaction(start, files=entries)
    # The update dies after moving the operator file aside (git wrote its template).
    git_update._write_manifest(str(install), "update to v1.0.1", tx)
    git_update._swap_out(str(install), tx, entries, [])
    _git(install, "checkout", "--", "config.yml")
    assert (install / "config.yml").read_text() == "template: 1\n"

    note = git_recovery.recover_interrupted_update(install)

    assert note and "config.yml were put back" in note
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG
    assert oct(os.stat(install / "config.yml").st_mode & 0o777) == "0o600"
    assert _git(install, "ls-files", "-t", "--", "config.yml").startswith("S ")
    assert not (install / "data" / "update-recovery.json").exists()
    record = json.loads((install / "data" / "update-status.json").read_text())
    assert record["state"] == "interrupted"
    assert git_recovery.recover_interrupted_update(install) is None, "a second start is a no-op"


async def test_real_git_cancellation_during_the_fetch_changes_nothing(tmp_path, monkeypatch):
    """Odin's review: cancelling during fetch left the template in place and the
    status at installing. Fetch now runs before anything is touched."""
    install, _release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    (install / "data").mkdir()
    _git(install, "update-index", "--skip-worktree", "config.yml")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    monkeypatch.setattr(self_update, "_repo_root", lambda: str(install))
    monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
    monkeypatch.setattr(self_update.restart, "request_restart",
                        Mock(side_effect=AssertionError("no restart")))
    entered, release = threading.Event(), threading.Event()
    real_run = subprocess.run

    def slow_fetch(cmd, **kwargs):
        if "fetch" in cmd:
            entered.set()
            release.wait(10)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(self_update.subprocess, "run", slow_fetch)
    routes = web.RouteTableDef()
    self_update.register_self_update(routes, SimpleNamespace())
    app = web.Application()
    app.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/update/apply", json={"version": "v1.0.1"})).status == 202
        await asyncio.to_thread(entered.wait, 10)
        for task in list(self_update._jobs):
            task.cancel()
        release.set()
        await asyncio.gather(*list(self_update._jobs), return_exceptions=True)
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG
    assert _git(install, "ls-files", "-t", "--", "config.yml").startswith("S ")
    record = json.loads((install / "data" / "update-status.json").read_text())
    assert record["state"] == "interrupted"


def _pip(install, script="exit 1"):
    pip = install / ".venv/bin/pip"
    pip.parent.mkdir(parents=True)
    pip.write_text(f"#!/bin/sh\ncd \"$3\" || exit 2\n{script}\n")
    pip.chmod(0o755)


async def test_live_swap_cannot_be_recovered_by_another_invocation(tmp_path, monkeypatch):
    install, release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    checkout = git_update._checkout_templates
    checked = []

    def during_swap(base, tracked):
        saved = install / git_update.backup_name("config.yml")
        assert saved.read_bytes() == OPERATOR_CONFIG
        subprocess.run([sys.executable, "-c", (
            "from pathlib import Path; import sys; "
            "from src.updates.git_recovery import recover_interrupted_update as recover; "
            "assert recover(Path(sys.argv[1])) is None"), base], check=True, timeout=15)
        assert saved.read_bytes() == OPERATOR_CONFIG
        checked.append(True)
        checkout(base, tracked)

    monkeypatch.setattr(git_update, "_checkout_templates", during_swap)
    _, report, _, _ = await _apply(monkeypatch, install)
    assert checked and report["state"] == "restarting", report
    assert _git(install, "rev-parse", "HEAD") == release
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG


async def test_staged_removal_is_never_an_untracked_template(tmp_path, monkeypatch):
    install, _ = _release_fixture(tmp_path, monkeypatch, template_change=True)
    _git(install, "rm", "--cached", "config.yml")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    status, _, restart, _ = await _apply(monkeypatch, install)
    assert status == 409
    assert _git(install, "diff", "--cached", "--name-status") == "D\tconfig.yml"
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG
    restart.assert_not_called()


@pytest.mark.parametrize("skip", [True, False])
async def test_tracking_changes_do_not_change_the_rollback_plan(tmp_path, monkeypatch, skip):
    install, _ = _release_fixture(tmp_path, monkeypatch)
    seed = tmp_path / "seed"
    _git(seed, "rm", "config.yml")
    (seed / ".env").write_text("TEMPLATE=1\n")
    _git(seed, "add", "-f", ".env")
    _git(seed, "commit", "-qm", "change tracking of both operator files")
    _git(seed, "tag", "v1.0.2")
    _git(seed, "push", "-q", str(tmp_path / "origin.git"), "master", "--tags")
    if skip:
        _git(install, "update-index", "--skip-worktree", "config.yml")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    (install / ".env").write_bytes(OPERATOR_ENV)
    _pip(install, "echo 'saved: during-pip' >>config.yml; exit 1")
    status, report, restart, _ = await _apply(monkeypatch, install, "v1.0.2")
    assert status == 202 and report["message"].startswith("dependency install failed"), report
    assert _git(install, "describe", "--tags", "--exact-match") == "v1.0.0"
    assert _git(install, "ls-files", "-t", "config.yml").startswith("S " if skip else "H ")
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG + b"saved: during-pip\n"
    assert (install / ".env").read_bytes() == OPERATOR_ENV
    restart.assert_not_called()


@pytest.mark.parametrize("change", ["master", "edit", "staged"])
async def test_real_git_revalidates_after_fetch(tmp_path, monkeypatch, change):
    install, release = _release_fixture(tmp_path, monkeypatch)
    _git(install, "switch", "--detach", "HEAD")
    before = _git(install, "rev-parse", "HEAD")
    run = subprocess.run

    def fetch(cmd, **kwargs):
        result = run(cmd, **kwargs)
        if "fetch" in cmd:
            if change == "master":
                _git(install, "update-ref", "refs/heads/master", release)
            elif change == "edit":
                (install / "app.py").write_text("local edit")
            else:
                _git(install, "rm", "--cached", "config.yml")
        return result

    monkeypatch.setattr(subprocess, "run", fetch)
    _, report, restart, _ = await _apply(monkeypatch, install)
    assert report["state"] == "failed", report
    assert _git(install, "rev-parse", "HEAD") == before
    assert _git(install, "rev-parse", "master") == (release if change == "master" else before)
    if change == "edit":
        assert (install / "app.py").read_text() == "local edit"
    if change == "staged":
        assert _git(install, "diff", "--cached", "--name-status") == "D\tconfig.yml"
    restart.assert_not_called()


@pytest.mark.parametrize("failure", ["switch", "cas", "edited", "none"])
async def test_real_git_undo_is_conditional_and_stops_on_failure(tmp_path, monkeypatch, failure):
    install, release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    master = _git(install, "rev-parse", "master")
    _git(install, "switch", "--detach", "HEAD")
    (install / "detached").touch()
    _git(install, "add", "detached")
    _git(install, "commit", "-qm", "detached starting point")
    before = _git(install, "rev-parse", "HEAD")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    _pip(install, "echo changed > app.py; exit 1" if failure == "edited" else "exit 1")
    run = git_update._git
    writes = []

    def inject(base, *args, **kwargs):
        if args[0] == "switch" and "--detach" in args and failure == "switch":
            return subprocess.CompletedProcess(args, 1, "", "cannot detach")
        if args[0] == "update-ref":
            writes.append(args)
            if failure == "cas":
                _git(install, "update-ref", "refs/heads/master", before, release)
        return run(base, *args, **kwargs)

    monkeypatch.setattr(git_update, "_git", inject)
    _, report, restart, _ = await _apply(monkeypatch, install)
    assert report["message"].startswith("dependency install failed"), report
    if failure in ("switch", "edited"):
        assert not writes and _git(install, "rev-parse", "master") == release
        assert _git(install, "symbolic-ref", "HEAD") == "refs/heads/master"
        if failure == "edited":
            assert (install / "app.py").read_text() == "changed\n"
    else:
        assert writes == [("update-ref", "refs/heads/master", master, release)]
        assert _git(install, "rev-parse", "master") == (before if failure == "cas" else master)
        assert _git(install, "rev-parse", "HEAD") == before
        assert _git(install, "branch", "--show-current") == ""
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG
    restart.assert_not_called()


async def test_real_git_missing_local_master_is_not_created(tmp_path, monkeypatch):
    install, _ = _release_fixture(tmp_path, monkeypatch)
    _git(install, "switch", "--detach", "HEAD")
    _git(install, "branch", "-D", "master")
    status, _, restart, _ = await _apply(monkeypatch, install)
    assert status == 409
    assert not _git(install, "branch", "--list", "master")
    restart.assert_not_called()


async def test_real_git_ancestor_is_not_a_successful_update(tmp_path, monkeypatch):
    install, _ = _release_fixture(tmp_path, monkeypatch)
    _git(install, "fetch", "--tags", "origin")
    _git(install, "merge", "--ff-only", "v1.0.1")
    _git(install, "commit", "--allow-empty", "-qm", "later than the target")
    master = _git(install, "rev-parse", "master")
    _git(install, "switch", "--detach", "v1.0.0")
    _, report, restart, scheduled = await _apply(monkeypatch, install)
    assert report["state"] == "failed" and not scheduled
    assert _git(install, "rev-parse", "master") == master
    assert _git(install, "rev-parse", "HEAD") == _git(install, "rev-parse", "v1.0.0")
    restart.assert_not_called()


async def test_real_git_single_quotes_cannot_bypass_the_version_guard(tmp_path, monkeypatch):
    install, _ = _release_fixture(tmp_path, monkeypatch)
    (install / "pyproject.toml").write_text("[project]\nversion = '1.0.4'\n")
    _git(install, "commit", "-qam", "single quoted version")
    status, _, restart, _ = await _apply(monkeypatch, install)
    assert status == 409
    restart.assert_not_called()


async def test_real_index_lock_defers_flags_not_dependencies(tmp_path, monkeypatch):
    install, release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    _git(install, "update-index", "--skip-worktree", "config.yml")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    _pip(install, "touch pip-ran")
    lock = install / ".git/index.lock"
    run = git_update._git

    def lock_after_merge(base, *args, **kwargs):
        result = run(base, *args, **kwargs)
        if args[0] == "merge":
            lock.touch()
        return result

    monkeypatch.setattr(git_update, "_git", lock_after_merge)
    _, report, restart, _ = await _apply(monkeypatch, install)
    assert report["state"] == "restarting" and (install / "pip-ran").exists(), report
    assert _git(install, "rev-parse", "HEAD") == release
    assert (install / "config.yml").read_bytes() == OPERATOR_CONFIG
    restart.assert_called_once_with()
    assert "could not be restored" in git_recovery.recover_interrupted_update(install)
    assert (install / git_update.MANIFEST).exists()
    lock.unlink()
    assert "skip-worktree" in git_recovery.recover_interrupted_update(install)
    assert not (install / git_update.MANIFEST).exists()
    assert _git(install, "ls-files", "-t", "config.yml").startswith("S ")
    saved = json.loads((install / "data/update-status.json").read_text())
    assert saved["state"] == "restarting"  # not an interrupted transaction


async def test_real_git_cancellation_waits_for_swap_and_preserves_a_queued_save(
        tmp_path, monkeypatch):
    from src.config.persistence import config_transaction, persist_config_paths

    install, _ = _release_fixture(tmp_path, monkeypatch, template_change=True)
    before = _git(install, "rev-parse", "HEAD")
    config = install / "config.yml"
    config.write_text("logging:\n  level: WARNING\n")
    _git(install, "update-index", "--skip-worktree", "config.yml")
    entered, release = threading.Event(), threading.Event()
    swap_in = git_update._swap_in

    def pause(base, tx, moved, errors):
        if tx.applied:
            entered.set()
            assert release.wait(10)
        swap_in(base, tx, moved, errors)

    monkeypatch.setattr(git_update, "_swap_in", pause)
    post = asyncio.create_task(_apply(monkeypatch, install))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        update, = self_update._jobs
        update.cancel()
        await asyncio.sleep(0)
        update.cancel()
        save = asyncio.create_task(persist_config_paths([(("logging", "level"), "DEBUG")],
                                                        path=config))
        await asyncio.sleep(0)
        assert config_transaction().locked() and not save.done() and not update.done()
        assert git_update.try_lease(install) is None
    finally:
        release.set()
    _, report, restart, _ = await post
    await save
    assert update.cancelled() and report["state"] == "interrupted", report
    assert _git(install, "rev-parse", "HEAD") == before
    assert _git(install, "ls-files", "-t", "config.yml").startswith("S ")
    assert "DEBUG" in config.read_text()
    assert not (install / git_update.MANIFEST).exists()
    restart.assert_not_called()


async def test_real_git_pending_restart_keeps_admission_closed(tmp_path, monkeypatch):
    install, release = _release_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(self_update, "_repo_root", lambda: str(install))
    monkeypatch.setattr(self_update, "_ensure_local_workspace_for_update", lambda *_: None)
    loop = asyncio.get_running_loop()
    real_later = loop.call_later
    signals = []

    def intercept(delay, callback, *args, **kwargs):
        if delay == 2 and getattr(callback, "__name__", "") == "<lambda>":
            signals.append(callback)
            return Mock()
        return real_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", intercept)
    monkeypatch.setattr(self_update.os, "kill", Mock(side_effect=AssertionError("no signal")))
    routes = web.RouteTableDef()
    self_update.register_self_update(routes, SimpleNamespace())
    app = web.Application()
    app.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        first = await client.post("/api/update/apply", json={"version": "v1.0.1"})
        await self_update.drain_update_jobs()
        assert first.status == 202 and len(signals) == 1 and self_update.restart.restart_requested()
        second = await client.post("/api/update/apply", json={"version": "v1.0.2"})
        await self_update.drain_update_jobs()
        assert second.status == 409
        record = (await (await client.get("/api/update/status")).json())["update"]
        assert record["id"] == (await first.json())["request_id"]
    assert _git(install, "rev-parse", "HEAD") == release and len(signals) == 1
