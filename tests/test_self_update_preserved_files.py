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
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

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
        if "rev-parse" in cmd:
            return SimpleNamespace(returncode=0, stdout="previous-ref\n", stderr="")
        if "diff" in cmd:
            return SimpleNamespace(returncode=0, stdout="config.yml\n", stderr="")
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
    (seed / "pyproject.toml").write_text("[project]\nname = 'fixture'\n")
    (seed / "config.yml").write_text("template: 1\n")
    (seed / ".gitignore").write_text(".env\n")
    (seed / "app.py").write_text("VERSION = '1.0.0'\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "v1.0.0")
    _git(seed, "tag", "v1.0.0")
    _git(seed, "push", "-q", str(origin), "master", "--tags")
    _git(tmp_path, "clone", "-q", str(origin), str(install))
    (seed / "app.py").write_text("VERSION = '1.0.1'\n")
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
    (reset --hard) must leave the bytes, the mode and the skip-worktree flag as found."""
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
async def test_skip_worktree_flag_failures_roll_back_with_the_reason(
    tmp_path, monkeypatch, update_index, message,
):
    _operator_files(tmp_path)
    calls = []
    run = _fake_git(calls, probe={".env": (1, b""), "config.yml": (0, b"S config.yml\n")},
                    update_index=update_index)
    monkeypatch.setattr(self_update.subprocess, "run", run)

    status, report, restart, scheduled = await _apply(monkeypatch, tmp_path)

    assert status == 202 and report["state"] == "failed", report
    assert message in report["message"]
    assert (tmp_path / "config.yml").read_bytes() == OPERATOR_CONFIG
    restart.assert_not_called()
    assert scheduled == []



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
    from src.updates import git_recovery, git_update

    install, _release = _release_fixture(tmp_path, monkeypatch, template_change=True)
    _git(install, "update-index", "--skip-worktree", "config.yml")
    (install / "config.yml").write_bytes(OPERATOR_CONFIG)
    os.chmod(install / "config.yml", 0o600)
    start = git_update.capture_start(str(install), _git(install, "rev-parse", "HEAD"))
    entries = git_update.tracked_preserved(str(install))
    # The update dies after moving the operator file aside (git wrote its template).
    git_update._write_manifest(str(install), "update to v1.0.1", start, entries)
    git_update._swap_out(str(install), entries, [])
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
    import threading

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
