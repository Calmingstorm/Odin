"""Odin's side of a .deb update: the request he writes and the status he reads.

Paths point into tmp_path and systemctl is stubbed; no unit is queried or started.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import threading
import time

import pytest

from src.updates import package_update as pkg


@pytest.fixture
def layout(tmp_path, monkeypatch):
    request_dir = tmp_path / "update"
    request_dir.mkdir(mode=0o700)
    status = tmp_path / "state" / "status.json"
    status.parent.mkdir()
    monkeypatch.setattr(pkg, "REQUEST_DIR", request_dir)
    monkeypatch.setattr(pkg, "STATUS_PATH", status)
    units = {pkg.PATH_UNIT: "active", pkg.JOB_UNIT: "inactive"}

    def run(cmd, **kwargs):
        assert cmd[:2] == ["systemctl", "is-active"], cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=units[cmd[2]] + "\n", stderr="")

    monkeypatch.setattr(pkg.subprocess, "run", run)
    return request_dir, status, units


def _write_status(status, **record):
    status.write_text(json.dumps(record))


def test_ready_when_the_path_unit_runs_and_the_folder_is_writable(layout):
    assert pkg.job_ready() == (True, None)


def test_not_ready_when_the_job_is_turned_off(layout):
    _, _, units = layout
    units[pkg.PATH_UNIT] = "inactive"
    ready, why = pkg.job_ready()
    assert not ready and "turned off" in why


def test_not_ready_without_the_request_folder(layout):
    request_dir, _, _ = layout
    request_dir.rmdir()
    ready, why = pkg.job_ready()
    assert not ready and "missing" in why


def test_not_ready_when_the_folder_is_a_symlink(layout, tmp_path):
    request_dir, _, _ = layout
    request_dir.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, request_dir)
    ready, why = pkg.job_ready()
    assert not ready and "cannot write" in why


def test_unreadable_systemctl_is_not_ready(layout, monkeypatch):
    def broken(cmd, **kwargs):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(pkg.subprocess, "run", broken)
    assert pkg.job_ready()[0] is False


@pytest.mark.parametrize("content", [b"not json", b"[1, 2]", b"\xff\xfe"])
def test_unusable_status_reads_as_none(layout, content):
    _, status, _ = layout
    status.write_bytes(content)
    assert pkg.read_status() is None


def test_oversized_or_symlinked_status_reads_as_none(layout, tmp_path, monkeypatch):
    _, status, _ = layout
    monkeypatch.setattr(pkg, "MAX_STATUS_BYTES", 10)
    _write_status(status, state="done", message="x" * 50)
    assert pkg.read_status() is None
    monkeypatch.setattr(pkg, "MAX_STATUS_BYTES", 256 * 1024)
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"state": "done"}))
    status.unlink()
    os.symlink(real, status)
    assert pkg.read_status() is None


def test_an_unfinished_report_without_a_running_job_is_interrupted(layout):
    _, status, units = layout
    _write_status(status, id="abc", state="installing", message="Installing",
                  updated_at="2026-12-21T22:00:00Z", finished_at=None)
    record = pkg.effective_status()
    assert record["state"] == "interrupted" and "stopped before" in record["message"]
    assert record["finished_at"] == "2026-12-21T22:00:00Z", "a fresh page visit must still see it"
    units[pkg.JOB_UNIT] = "activating"
    assert pkg.effective_status()["state"] == "installing"
    _write_status(status, id="abc", state="done", message="Updated")
    units[pkg.JOB_UNIT] = "inactive"
    assert pkg.effective_status()["state"] == "done"


def test_request_is_written_atomically_and_returns_when_the_job_claims_it(layout):
    request_dir, status, _ = layout
    seen = {}

    def job():
        target = request_dir / "request"
        for _ in range(200):
            if target.exists():
                seen["mode"] = stat.S_IMODE(os.stat(target).st_mode)
                seen["payload"] = json.loads(target.read_text())
                target.unlink()
                _write_status(status, id=seen["payload"]["id"], state="checking")
                return
            time.sleep(0.01)

    worker = threading.Thread(target=job)
    worker.start()
    request_id = pkg.request_update("4.40.1", ack_timeout=5)
    worker.join()
    assert seen["payload"] == {"id": request_id, "version": "4.40.1"}
    assert seen["mode"] == 0o600
    assert len(request_id) == 32
    assert [p.name for p in request_dir.iterdir()] == []


def test_an_unclaimed_request_is_withdrawn(layout):
    request_dir, _, _ = layout
    with pytest.raises(pkg.PackageUpdateError, match="did not start"):
        pkg.request_update("4.40.1", ack_timeout=0.3)
    assert list(request_dir.iterdir()) == []


def test_failed_withdrawal_keeps_the_id_of_the_pending_request(layout, monkeypatch):
    request_dir, _, _ = layout
    target = request_dir / "request"

    def deny(path):
        assert path == target
        raise PermissionError("cannot unlink")

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", deny)
        with pytest.raises(pkg.UncertainHandoffError) as error:
            pkg.request_update("4.40.1", ack_timeout=0)
    assert json.loads(target.read_text()) == {"id": error.value.request_id, "version": "4.40.1"}


def test_a_claimed_request_without_a_report_yet_still_counts(layout):
    request_dir, _, _ = layout
    target = request_dir / "request"

    def claim_silently():
        for _ in range(300):
            if target.exists():
                # The job claims by renaming, as packaging/odin-update does, and
                # has not reported yet.
                os.rename(target, request_dir / ".claimed-1")
                return
            time.sleep(0.005)

    worker = threading.Thread(target=claim_silently)
    worker.start()
    request_id = pkg.request_update("4.40.1", ack_timeout=0.5)
    worker.join()
    assert len(request_id) == 32


@pytest.mark.parametrize("version", ["v4.40.1", "4.40", "4.40.1; reboot", "../4.40.1"])
def test_only_release_versions_are_requested(layout, version):
    request_dir, _, _ = layout
    with pytest.raises(pkg.PackageUpdateError, match="Not a release version"):
        pkg.request_update(version, ack_timeout=0.1)
    assert list(request_dir.iterdir()) == []


def test_unwritable_folder_is_a_plain_error(layout):
    request_dir, _, _ = layout
    if os.geteuid() == 0:
        pytest.skip("root ignores folder permissions")
    request_dir.chmod(0o500)
    try:
        with pytest.raises(pkg.PackageUpdateError, match="could not write the update request"):
            pkg.request_update("4.40.1", ack_timeout=0.1)
    finally:
        request_dir.chmod(0o700)
    assert list(request_dir.iterdir()) == []


def test_a_report_finished_between_the_read_and_the_unit_check_is_not_interrupted(
        layout, monkeypatch):
    """Odin's review: the job can finish after the first read; read again before
    calling it interrupted."""
    _, status, units = layout
    _write_status(status, id="abc", state="restarting", message="checking")

    def finishing_check():
        _write_status(status, id="abc", state="done", message="Updated to Odin 4.40.1.")
        return False

    monkeypatch.setattr(pkg, "job_running", finishing_check)
    assert pkg.effective_status()["state"] == "done"
