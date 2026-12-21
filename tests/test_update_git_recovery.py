"""Startup recovery after a git self-update that died with files moved aside.

Everything happens in tmp_path; no git checkout is needed except where a
skip-worktree flag is set again (that call is stubbed).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from src.updates import git_recovery
from src.updates.git_update import backup_name


def _manifest(root, files):
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "update-recovery.json").write_text(json.dumps({
        "purpose": "update to v9.9.9", "start": {"head": "abc", "branch": None, "master": None},
        "files": files}))


@pytest.fixture
def no_git(monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(git_recovery.subprocess, "run", run)
    return calls


def test_without_a_manifest_nothing_happens(tmp_path, no_git):
    assert git_recovery.recover_interrupted_update(tmp_path) is None
    assert no_git == []


def test_help_does_not_run_startup_recovery(tmp_path, monkeypatch):
    from src import __main__

    _manifest(tmp_path, [{"name": "config.yml", "skip_worktree": False}])
    backup = tmp_path / backup_name("config.yml")
    backup.write_text("saved")
    monkeypatch.setattr(git_recovery, "_install_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["odin", "--help"])
    with pytest.raises(SystemExit) as exit_info:
        __main__.main()
    assert exit_info.value.code == 0
    assert backup.read_text() == "saved"


def test_failed_update_index_retains_the_manifest_for_retry(tmp_path, monkeypatch):
    _manifest(tmp_path, [{"name": "config.yml", "skip_worktree": True}])
    (tmp_path / backup_name("config.yml")).write_text("saved")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1))
    assert "skip-worktree" in git_recovery.recover_interrupted_update(tmp_path)
    assert (tmp_path / "config.yml").read_text() == "saved"
    assert (tmp_path / "data/update-recovery.json").exists()
    assert not (tmp_path / "data/update-status.json").exists()


def test_the_default_root_is_this_install(no_git):
    root = git_recovery._install_root()
    assert (root / "pyproject.toml").is_file() and (root / "src").is_dir()


def test_saved_files_are_moved_back_and_flags_set_again(tmp_path, no_git):
    (tmp_path / "config.yml").write_text("template\n")
    (tmp_path / backup_name("config.yml")).write_text("operator\n")
    os.chmod(tmp_path / backup_name("config.yml"), 0o600)
    (tmp_path / backup_name(".env")).write_text("SECRET=1\n")
    _manifest(tmp_path, [{"name": "config.yml", "skip_worktree": True},
                         {"name": ".env", "skip_worktree": False},
                         {"name": "../../etc/passwd", "skip_worktree": True}])
    note = git_recovery.recover_interrupted_update(tmp_path)
    assert note == ("Odin restarted in the middle of an update; config.yml and .env were "
                    "put back")
    assert (tmp_path / "config.yml").read_text() == "operator\n"
    assert oct((tmp_path / "config.yml").stat().st_mode & 0o777) == "0o600"
    assert (tmp_path / ".env").read_text() == "SECRET=1\n"
    assert no_git == [["git", "-C", str(tmp_path), "update-index", "--skip-worktree", "--",
                       "config.yml"]], "only known names are touched"
    assert not (tmp_path / "data" / "update-recovery.json").exists()
    record = json.loads((tmp_path / "data" / "update-status.json").read_text())
    assert record["state"] == "interrupted" and record["install_type"] == "git"
    assert oct((tmp_path / "data" / "update-status.json").stat().st_mode & 0o777) == "0o600"


def test_an_unreadable_manifest_is_left_in_place(tmp_path, no_git):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "update-recovery.json").write_text("{not json")
    note = git_recovery.recover_interrupted_update(tmp_path)
    assert "unreadable" in note
    assert (tmp_path / "data" / "update-recovery.json").exists()


def test_a_file_that_cannot_be_put_back_keeps_the_manifest(tmp_path, no_git):
    (tmp_path / backup_name("config.yml")).write_text("operator\n")
    (tmp_path / "config.yml").mkdir()  # replacing a non-empty folder fails
    (tmp_path / "config.yml" / "x").write_text("x")
    _manifest(tmp_path, [{"name": "config.yml", "skip_worktree": False}])
    note = git_recovery.recover_interrupted_update(tmp_path)
    assert "could not be restored" in note and "config.yml" in note
    assert (tmp_path / backup_name("config.yml")).read_text() == "operator\n"
    assert (tmp_path / "data" / "update-recovery.json").exists()


def test_an_earlier_status_record_is_kept_and_marked(tmp_path, no_git):
    _manifest(tmp_path, [])
    (tmp_path / "data" / "update-status.json").write_text(json.dumps(
        {"id": "abc", "target": "v9.9.9", "state": "installing"}))
    git_recovery.recover_interrupted_update(tmp_path)
    record = json.loads((tmp_path / "data" / "update-status.json").read_text())
    assert (record["id"], record["target"], record["state"]) == ("abc", "v9.9.9", "interrupted")


@pytest.mark.parametrize("content", ["[1, 2]", "{broken"])
def test_an_unusable_status_record_is_replaced(tmp_path, no_git, content):
    _manifest(tmp_path, [])
    (tmp_path / "data" / "update-status.json").write_text(content)
    git_recovery.recover_interrupted_update(tmp_path)
    assert json.loads((tmp_path / "data" / "update-status.json").read_text())["state"] == (
        "interrupted")


def test_an_unwritable_status_record_does_not_stop_the_recovery(tmp_path, no_git):
    _manifest(tmp_path, [])
    (tmp_path / "data" / "update-status.json").mkdir()
    assert git_recovery.recover_interrupted_update(tmp_path).startswith("Odin restarted")
    assert not (tmp_path / "data" / "update-recovery.json").exists()
