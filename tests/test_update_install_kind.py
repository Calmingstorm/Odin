"""Install detection decides what the Update button does; commands are stubbed."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.updates import install_kind as kinds

MODULE = str(Path(kinds.__file__).resolve())


def _runner(*, git="false\n", git_code=0, dpkg="", dpkg_code=1, raises=None):
    calls = []

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        if raises is not None:
            raise raises
        if cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, git_code, stdout=git, stderr="")
        if cmd[0] == "dpkg-query":
            return subprocess.CompletedProcess(cmd, dpkg_code, stdout=dpkg, stderr="")
        raise AssertionError(f"unexpected command {cmd}")

    return run, calls


@pytest.fixture
def no_docker(tmp_path, monkeypatch):
    monkeypatch.setattr(kinds, "DOCKERENV", tmp_path / "no-dockerenv")


def test_git_checkout_wins(monkeypatch, no_docker):
    run, calls = _runner(git="true\n")
    monkeypatch.setattr(kinds.subprocess, "run", run)
    assert kinds.detect("/srv/odin") is kinds.InstallKind.GIT
    assert calls == [["git", "-C", "/srv/odin", "rev-parse", "--is-inside-work-tree"]]


@pytest.mark.parametrize("owner_line", [
    f"odin: {MODULE}\n",
    f"odin, odin-extra: {MODULE}\n",
])
def test_package_install_is_the_running_file_owned_by_odin(monkeypatch, no_docker, owner_line):
    run, calls = _runner(dpkg=owner_line, dpkg_code=0)
    monkeypatch.setattr(kinds.subprocess, "run", run)
    assert kinds.detect("/opt/odin") is kinds.InstallKind.PACKAGE
    assert ["dpkg-query", "-S", MODULE] in calls


@pytest.mark.parametrize("owner_line, code", [
    (f"odin-kwin-scope: {MODULE}\n", 0),   # a different package
    ("odin: /opt/odin/src/other.py\n", 0),  # not this file
    (f"diversion by odin from: {MODULE}\n", 0),
    ("dpkg-query: no path found matching pattern\n", 1),
])
def test_other_owners_are_not_the_package(monkeypatch, no_docker, owner_line, code):
    run, _ = _runner(dpkg=owner_line, dpkg_code=code)
    monkeypatch.setattr(kinds.subprocess, "run", run)
    assert kinds.detect("/opt/odin") is kinds.InstallKind.OTHER


def test_docker(monkeypatch, tmp_path):
    marker = tmp_path / ".dockerenv"
    marker.touch()
    monkeypatch.setattr(kinds, "DOCKERENV", marker)
    run, _ = _runner()
    monkeypatch.setattr(kinds.subprocess, "run", run)
    assert kinds.detect("/app") is kinds.InstallKind.DOCKER


def test_missing_tools_mean_other(monkeypatch, no_docker):
    run, calls = _runner(raises=FileNotFoundError("git"))
    monkeypatch.setattr(kinds.subprocess, "run", run)
    assert kinds.detect("/srv/odin") is kinds.InstallKind.OTHER
    assert [call[0] for call in calls] == ["git", "dpkg-query"]


def test_manual_steps_per_install_type():
    package = kinds.manual_steps(kinds.InstallKind.PACKAGE, "v4.40.0", "/opt/odin")
    assert package["commands"] == [
        "curl -LO https://github.com/Calmingstorm/Odin/releases/download/v4.40.0/"
        "odin_4.40.0_amd64.deb",
        "sudo apt install ./odin_4.40.0_amd64.deb",
    ]
    git = kinds.manual_steps(kinds.InstallKind.GIT, "4.40.0", "/srv/odin")
    assert git["commands"][0] == "cd /srv/odin"
    assert "git merge --ff-only v4.40.0" in git["commands"]
    docker = kinds.manual_steps(kinds.InstallKind.DOCKER, "4.40.0", "/app")
    assert docker["commands"] == ["git pull --ff-only", "docker compose up -d --build"]
    assert "host" in docker["note"]
    other = kinds.manual_steps(kinds.InstallKind.OTHER, None, "/x")
    assert other["commands"] == ["https://github.com/Calmingstorm/Odin/releases/tag/vVERSION"]
