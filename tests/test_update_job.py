"""The root update job (packaging/odin-update) with every outside effect faked.

SAFETY: the job runs apt, dpkg and systemctl as root in production. Here its
`System` is replaced by a fake that records commands and answers from a script;
an unexpected command raises. Nothing is installed, restarted or downloaded.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import http.client
import importlib.util
import io
import json
import os
import stat
import sys
import urllib.error
from email.message import Message
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JOB_PATH = ROOT / "packaging" / "odin-update"
SOURCE = "https://api.example.test/repos/Calmingstorm/Odin"
NEW = b"new odin package bytes" * 50
OLD = b"old odin package bytes" * 40


@pytest.fixture(scope="module")
def job_module():
    name = "odin_update_job_under_test"
    loader = SourceFileLoader(name, str(JOB_PATH))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    yield module
    sys.modules.pop(name, None)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _release(version: str, data: bytes, *, digest: str | None = None, arch: str = "amd64",
             **extra) -> bytes:
    asset = {
        "name": f"odin_{version}_{arch}.deb",
        "size": len(data),
        "digest": digest if digest is not None else f"sha256:{_sha(data)}",
        "browser_download_url": f"https://github.example.test/download/{version}.deb",
        "state": "uploaded",
    }
    return json.dumps({"tag_name": f"v{version}", "draft": False, "prerelease": False,
                       "assets": [asset], **extra}).encode()


class _Done:
    def __init__(self, argv, returncode=0, stdout=""):
        self.args, self.returncode, self.stdout = argv, returncode, stdout


def _vt(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


class FakeSystem:
    """Scripted stand-in for apt, dpkg, systemctl and GitHub."""

    def __init__(self, *, installed=("ii", "4.40.0"), arch="amd64", active=True):
        self.installed = installed
        self.arch = arch
        self.active = active
        self.calls: list[list[str]] = []
        self.urls: list[str] = []
        self.now = 1000.0
        self.responses: dict[str, bytes] = {
            f"{SOURCE}/releases/tags/v4.40.1": _release("4.40.1", NEW),
            f"{SOURCE}/releases/tags/v4.40.0": _release("4.40.0", OLD),
            "https://github.example.test/download/4.40.1.deb": NEW,
            "https://github.example.test/download/4.40.0.deb": OLD,
        }
        self.http_errors: dict[str, tuple[int, dict]] = {}
        self.deb_fields = {"odin_4.40.1_amd64.deb": ("odin", "4.40.1", "amd64"),
                           "odin_4.40.0_amd64.deb": ("odin", "4.40.0", "amd64")}
        # Install outcome per package version: (returncode, new dpkg state)
        self.install_results = {"4.40.1": (0, ("ii", "4.40.1")),
                                "4.40.0": (0, ("ii", "4.40.0"))}
        self.props = lambda fake: (
            {"ActiveState": "active", "MainPID": "4242", "NRestarts": "0"} if fake.active
            else {"ActiveState": "inactive", "MainPID": "0", "NRestarts": "0"})
        self.on_install = None

    # -- System interface ------------------------------------------------------
    def run(self, argv, *, timeout, env=None):
        argv = list(argv)
        self.calls.append(argv)
        if argv[:2] == ["dpkg-query", "-W"]:
            if self.installed is None:
                return _Done(argv, 1, "")
            return _Done(argv, 0, f"{self.installed[0]} |{self.installed[1]}")
        if argv[:2] == ["dpkg", "--compare-versions"]:
            left, op, right = argv[2], argv[3], argv[4]
            outcome = {"eq": _vt(left) == _vt(right), "gt": _vt(left) > _vt(right)}[op]
            return _Done(argv, 0 if outcome else 1)
        if argv == ["dpkg", "--print-architecture"]:
            return _Done(argv, 0, self.arch + "\n")
        if argv[:3] == ["systemctl", "is-active", "--quiet"]:
            return _Done(argv, 0 if self.active else 3)
        if argv[:2] == ["systemctl", "show"]:
            props = self.props(self)
            return _Done(argv, 0, "".join(f"{k}={v}\n" for k, v in props.items()))
        if argv[:3] == ["systemctl", "start", "--no-block"]:
            self.active = True
            return _Done(argv, 0)
        if argv[:2] == ["systemctl", "reset-failed"]:
            return _Done(argv, 0)
        if argv[0] == "dpkg-deb":
            package, version, arch = self.deb_fields[os.path.basename(argv[2])]
            return _Done(argv, 0, f"Package: {package}\nVersion: {version}\nArchitecture: {arch}\n")
        if argv[:2] == ["apt-get", "update"]:
            return _Done(argv, 0, "Hit:1 http://deb.example.test stable InRelease\n")
        if argv[:2] in (["apt-get", "install"], ["dpkg", "--install"]):
            deb = argv[-1]
            assert env and env["DEBIAN_FRONTEND"] == "noninteractive"
            assert env["NEEDRESTART_SUSPEND"] == "1"
            if argv[0] == "dpkg":
                assert env["DPKG_FRONTEND_LOCKED"] == "1"
            else:
                assert "DPKG_FRONTEND_LOCKED" not in env
            version = os.path.basename(deb).split("_")[1]
            if self.on_install is not None:
                self.on_install(self, version)
            code, state = self.install_results[version]
            if state is not None:
                self.installed = state
            output = f"Unpacking odin ({version}) ...\nSetting up odin ({version})\n"
            return _Done(argv, code, output)
        raise AssertionError(f"unexpected command: {argv}")

    def urlopen(self, url, *, accept, timeout):
        self.urls.append(url)
        if url in self.http_errors:
            code, headers = self.http_errors[url]
            message = Message()
            for key, value in headers.items():
                message[key] = value
            raise urllib.error.HTTPError(url, code, "error", message, None)
        return io.BytesIO(self.responses[url])

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now

    # -- helpers -----------------------------------------------------------------
    def installs(self) -> list[list[str]]:
        return [call for call in self.calls
                if call[:2] in (["apt-get", "install"], ["dpkg", "--install"])]


@pytest.fixture(autouse=True)
def frontend_lock(job_module, tmp_path, monkeypatch):
    """Never touch the host's dpkg frontend lock, even when running as root."""
    path = tmp_path / "lock-frontend"
    path.touch()
    monkeypatch.setattr(job_module, "DPKG_FRONTEND_LOCK", str(path), raising=False)
    return path


@pytest.fixture
def paths(tmp_path):
    state, cache, requests = tmp_path / "state", tmp_path / "cache", tmp_path / "update"
    state.mkdir()
    requests.mkdir(mode=0o700)
    return {"request_dir": str(requests), "state_dir": str(state), "cache_dir": str(cache)}


def _request_path(paths) -> str:
    return os.path.join(paths["request_dir"], "request")


def _job(module, fake, paths):
    return module.Job(fake, source=SOURCE, **paths)


def _status(paths) -> dict:
    return json.loads(Path(paths["state_dir"], "status.json").read_text())


def _request(paths, version="4.40.1", request_id="a1b2c3d4e5f60718"):
    Path(_request_path(paths)).write_text(json.dumps({"id": request_id, "version": version}))


# -- requests ---------------------------------------------------------------------


def test_no_request_is_a_quiet_no_op(job_module, paths):
    fake = FakeSystem()
    assert _job(job_module, fake, paths).run() == 0
    assert fake.calls == [] and fake.urls == []
    assert not Path(paths["state_dir"], "status.json").exists()


@pytest.mark.parametrize("content, problem", [
    (b"not json", "not valid JSON"),
    (json.dumps({"id": "a1b2c3d4", "version": "4.40.1", "url": "x"}).encode(),
     "unexpected fields"),
    (json.dumps({"id": "NOT-HEX!", "version": "4.40.1"}).encode(), "invalid id"),
    (json.dumps({"id": "a1b2c3d4", "version": "4.40.1; rm"}).encode(), "release version"),
    (json.dumps({"id": "a1b2c3d4", "version": "v4.40.1"}).encode(), "release version"),
    (json.dumps({"id": "a1b2c3d4", "version": "4.40"}).encode(), "release version"),
    (b"{" + b" " * 2000 + b"}", "too large"),
])
def test_bad_requests_are_refused_removed_and_reported(job_module, paths, content, problem):
    Path(_request_path(paths)).write_bytes(content)
    fake = FakeSystem()
    assert _job(job_module, fake, paths).run() == 1
    assert os.listdir(paths["request_dir"]) == [], "the claimed request was not removed"
    status = _status(paths)
    assert status["state"] == "failed" and problem in status["message"]
    assert fake.calls == [] and fake.urls == []


def test_symlinked_request_is_never_followed(job_module, paths, tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text(json.dumps({"id": "a1b2c3d4", "version": "4.40.1"}))
    os.symlink(target, _request_path(paths))
    fake = FakeSystem()
    assert _job(job_module, fake, paths).run() == 1
    assert os.listdir(paths["request_dir"]) == []
    assert target.exists(), "the link target must be untouched"
    assert _status(paths)["state"] == "failed"
    assert fake.calls == []


def test_directory_request_is_refused_without_recursive_deletion(job_module, paths):
    os.mkdir(_request_path(paths))
    Path(_request_path(paths), "inner").write_text("x")
    fake = FakeSystem()
    assert _job(job_module, fake, paths).run() == 1
    assert not os.path.lexists(_request_path(paths)), "it would trigger the job again"
    left = [name for name in os.listdir(paths["request_dir"]) if name.startswith(".claimed-")]
    assert len(left) == 1 and Path(paths["request_dir"], left[0], "inner").read_text() == "x"
    assert "regular file" in _status(paths)["message"]


def test_an_empty_directory_request_is_removed(job_module, paths):
    os.mkdir(_request_path(paths))
    assert _job(job_module, FakeSystem(), paths).run() == 1
    assert os.listdir(paths["request_dir"]) == []


def test_a_symlinked_request_folder_is_refused(job_module, paths, tmp_path):
    """Odin's account owns the folder's parent: a swapped-in link must not be followed."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "request").write_text(json.dumps({"id": "a1b2c3d4", "version": "4.40.1"}))
    os.rmdir(paths["request_dir"])
    os.symlink(elsewhere, paths["request_dir"])
    fake = FakeSystem()
    assert _job(job_module, fake, paths).run() == 1
    assert "folder is unusable" in _status(paths)["message"]
    assert (elsewhere / "request").exists(), "nothing behind the link was touched"
    assert fake.calls == []


def test_a_busy_lock_leaves_the_request_queued(job_module, paths):
    _request(paths)
    fd = os.open(os.path.join(paths["state_dir"], ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        fake = FakeSystem()
        assert _job(job_module, fake, paths).run() == 0
        assert os.path.exists(_request_path(paths))
        assert fake.calls == []
    finally:
        os.close(fd)


# -- the update -----------------------------------------------------------------------


def test_update_installs_verified_package_and_confirms_odin_stays_up(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    assert _job(job_module, fake, paths).run() == 0
    status = _status(paths)
    assert status["state"] == "done" and status["message"] == "Updated to Odin 4.40.1."
    assert (status["id"], status["target"], status["previous"]) == (
        "a1b2c3d4e5f60718", "4.40.1", "4.40.0")
    assert status["rollback_available"] is True and status["finished_at"]
    assert [call[-1].rsplit("/", 1)[-1] for call in fake.installs()] == ["odin_4.40.1_amd64.deb"]
    install = fake.installs()[0]
    assert "-y" in install and "--allow-downgrades" not in install
    assert "DPkg::Lock::Timeout=600" in install
    assert ["apt-get", "update", "-q", "-o", "DPkg::Lock::Timeout=600"] in fake.calls
    # "Stays up" means one unchanged main process for the whole window.
    checks = [call for call in fake.calls if call[:2] == ["systemctl", "show"]]
    assert len(checks) > job_module.STABLE_SECONDS // job_module.POLL_SECONDS
    # Downloads and the work folder are gone; the status file is world-readable.
    assert os.listdir(paths["cache_dir"]) == []
    mode = stat.S_IMODE(os.stat(Path(paths["state_dir"], "status.json")).st_mode)
    assert mode == 0o644
    assert [name for name in os.listdir(paths["state_dir"]) if name.endswith(".tmp")] == []


def test_same_version_reports_done_without_touching_anything(job_module, paths):
    _request(paths, version="4.40.0")
    fake = FakeSystem()
    assert _job(job_module, fake, paths).run() == 0
    assert _status(paths)["state"] == "done"
    assert "already installed" in _status(paths)["message"]
    assert fake.urls == [] and fake.installs() == []


def test_an_older_version_is_refused(job_module, paths):
    _request(paths, version="4.39.0")
    fake = FakeSystem()
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "failed" and "only installs newer versions" in status["message"]
    assert fake.urls == [] and fake.installs() == []


def test_a_half_configured_package_is_refused_with_the_repair_command(job_module, paths):
    _request(paths)
    fake = FakeSystem(installed=("iF", "4.40.0"))
    assert _job(job_module, fake, paths).run() == 1
    assert "sudo dpkg --configure -a" in _status(paths)["message"]
    assert fake.urls == [] and fake.installs() == []


def test_package_not_installed_is_refused(job_module, paths):
    _request(paths)
    fake = FakeSystem(installed=None)
    assert _job(job_module, fake, paths).run() == 1
    assert "not installed" in _status(paths)["message"]


def test_checksum_mismatch_installs_nothing(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    fake.responses[f"{SOURCE}/releases/tags/v4.40.1"] = _release(
        "4.40.1", NEW, digest=f"sha256:{_sha(b'something else')}")
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "failed"
    assert "did not match GitHub's SHA-256" in status["message"]
    assert fake.installs() == []
    assert os.listdir(paths["cache_dir"]) == []


def test_a_download_longer_than_listed_is_refused(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    fake.responses["https://github.example.test/download/4.40.1.deb"] = NEW + b"extra"
    assert _job(job_module, fake, paths).run() == 1
    assert "larger than GitHub listed" in _status(paths)["message"]
    assert fake.installs() == []


def test_a_short_download_is_refused(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    fake.responses["https://github.example.test/download/4.40.1.deb"] = NEW[:-10]
    assert _job(job_module, fake, paths).run() == 1
    assert "incompletely" in _status(paths)["message"]
    assert fake.installs() == []


def test_a_file_that_is_not_the_named_odin_package_is_refused(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    fake.deb_fields["odin_4.40.1_amd64.deb"] = ("not-odin", "4.40.1", "amd64")
    assert _job(job_module, fake, paths).run() == 1
    assert "not the odin 4.40.1 package" in _status(paths)["message"]
    assert fake.installs() == []


@pytest.mark.parametrize("change", [
    {"digest": ""},
    {"digest": "md5:abc"},
])
def test_a_release_without_a_sha256_is_refused(job_module, paths, change):
    _request(paths)
    fake = FakeSystem()
    fake.responses[f"{SOURCE}/releases/tags/v4.40.1"] = _release("4.40.1", NEW, **change)
    assert _job(job_module, fake, paths).run() == 1
    assert "no SHA-256" in _status(paths)["message"]
    assert fake.installs() == []


def test_a_prerelease_is_refused(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    fake.responses[f"{SOURCE}/releases/tags/v4.40.1"] = _release("4.40.1", NEW, prerelease=True)
    assert _job(job_module, fake, paths).run() == 1
    assert "not a published release" in _status(paths)["message"]


def test_no_package_for_this_architecture(job_module, paths):
    _request(paths)
    fake = FakeSystem(arch="arm64")
    assert _job(job_module, fake, paths).run() == 1
    assert "no package for this machine (arm64)" in _status(paths)["message"]
    assert fake.installs() == []


def test_github_hourly_limit_is_reported_plainly(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    fake.http_errors[f"{SOURCE}/releases/tags/v4.40.1"] = (403, {"X-RateLimit-Remaining": "0"})
    assert _job(job_module, fake, paths).run() == 1
    assert "hourly limit" in _status(paths)["message"]


def test_apt_failing_before_any_change_reports_nothing_changed(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    fake.install_results["4.40.1"] = (100, None)  # dpkg state untouched
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "failed"
    assert "Nothing was changed; Odin 4.40.0 is still installed." in status["message"]
    assert len(fake.installs()) == 1, "no rollback install for an unchanged package"
    assert any("Setting up odin (4.40.1)" in line for line in status["log_tail"])


def test_a_failed_install_rolls_back_to_the_previous_release(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    fake.install_results["4.40.1"] = (100, ("iF", "4.40.1"))
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "rolled_back"
    assert status["message"] == ("apt could not install Odin 4.40.1. Odin 4.40.0 was "
                                 "reinstalled and is running.")
    installs = fake.installs()
    assert [call[-1].rsplit("/", 1)[-1] for call in installs] == [
        "odin_4.40.1_amd64.deb", "odin_4.40.0_amd64.deb"]
    assert installs[1][:-1] == ["dpkg", "--install", "--force-confdef", "--force-confold"]
    assert fake.installed == ("ii", "4.40.0")


def test_a_new_version_that_keeps_restarting_is_rolled_back(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    counter = {"restarts": 0}

    def props(fake_system):
        if fake_system.installed[1] == "4.40.1":
            counter["restarts"] += 1
            return {"ActiveState": "activating", "MainPID": "0",
                    "NRestarts": str(counter["restarts"])}
        return {"ActiveState": "active", "MainPID": "5151", "NRestarts": "0"}

    fake.props = props
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "rolled_back"
    assert "did not stay up: it kept restarting" in status["message"]
    assert fake.installed == ("ii", "4.40.0")
    # A crash loop is recognised within a few checks, not at the 4-minute limit.
    assert counter["restarts"] <= 3


def test_a_rollback_that_leaves_odin_stopped_starts_him_again(job_module, paths):
    """Found by the container e2e: the package's pre-removal hook saw the
    crash-looping new version as inactive, so the rollback's reinstall did not
    restart Odin, and the job then reported that he did not stay up."""
    _request(paths)
    fake = FakeSystem()
    restarts = {"n": 0}

    def props(fake_system):
        if not fake_system.active:
            return {"ActiveState": "inactive", "MainPID": "0", "NRestarts": "0"}
        if fake_system.installed[1] == "4.40.1":
            restarts["n"] += 1
            return {"ActiveState": "activating", "MainPID": "0", "NRestarts": str(restarts["n"])}
        return {"ActiveState": "active", "MainPID": "5151", "NRestarts": "0"}

    def package_hooks(fake_system, version):
        # 4.40.1's postinst restarts Odin; the reinstall of 4.40.0 leaves him stopped.
        fake_system.active = version == "4.40.1"

    fake.props = props
    fake.on_install = package_hooks
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "rolled_back", status["message"]
    assert "Odin 4.40.0 was reinstalled and is running." in status["message"]
    assert ["systemctl", "reset-failed", "odin.service"] in fake.calls
    assert ["systemctl", "start", "--no-block", "odin.service"] in fake.calls
    assert fake.active


def test_a_new_version_that_never_settles_is_rolled_back(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    pids = iter(range(100, 10_000))

    def props(fake_system):
        if fake_system.installed[1] == "4.40.1":  # a new main process every poll
            return {"ActiveState": "active", "MainPID": str(next(pids)), "NRestarts": "0"}
        return {"ActiveState": "active", "MainPID": "5151", "NRestarts": "0"}

    fake.props = props
    assert _job(job_module, fake, paths).run() == 1
    assert "not running steadily within 4 minutes" in _status(paths)["message"]
    assert _status(paths)["state"] == "rolled_back"


def test_rollback_failure_is_reported_and_odin_is_started(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    fake.install_results["4.40.1"] = (100, ("iF", "4.40.1"))
    fake.install_results["4.40.0"] = (100, ("iF", "4.40.1"))

    def stop_odin(fake_system, version):
        fake_system.active = False

    fake.on_install = stop_odin
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "failed"
    assert "Reinstalling Odin 4.40.0 also failed." in status["message"]
    assert ["systemctl", "start", "--no-block", "odin.service"] in fake.calls


@pytest.mark.parametrize(("problem", "diagnostic"), [
    ("missing release", "GitHub has no such release file"),
    ("missing download", "GitHub has no such release file"),
    ("truncated stream", "IncompleteRead"),
    ("bad digest", "did not match GitHub's SHA-256"),
    ("bad package", "not the odin 4.40.0 package"),
])
def test_without_a_verified_rollback_package_nothing_is_installed(
        job_module, paths, problem, diagnostic):
    _request(paths)
    fake = FakeSystem()
    release_url = f"{SOURCE}/releases/tags/v4.40.0"
    download_url = "https://github.example.test/download/4.40.0.deb"
    if problem == "missing release":
        fake.http_errors[release_url] = (404, {})
    elif problem == "missing download":
        fake.http_errors[download_url] = (404, {})
    elif problem == "truncated stream":
        class Truncated(io.BytesIO):
            def read(self, _size):
                raise http.client.IncompleteRead(b"partial", len(OLD))

        open_response = fake.urlopen

        def urlopen(url, **kwargs):
            return Truncated() if url == download_url else open_response(url, **kwargs)

        fake.urlopen = urlopen
    elif problem == "bad digest":
        fake.responses[download_url] = b"x" * len(OLD)
    else:
        fake.deb_fields["odin_4.40.0_amd64.deb"] = ("odin", "4.39.9", "amd64")

    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "failed"
    assert "Could not prepare the rollback package for Odin 4.40.0" in status["message"]
    assert "Nothing was installed; try again later, or update by hand." in status["message"]
    assert any(diagnostic in line for line in status["log_tail"])
    assert status["rollback_available"] is False
    assert not any(call[0] == "apt-get" for call in fake.calls)
    assert fake.installs() == [] and fake.installed == ("ii", "4.40.0")
    assert os.listdir(paths["cache_dir"]) == []


def test_odin_not_running_before_is_installed_without_a_start_check(job_module, paths):
    _request(paths)
    fake = FakeSystem(active=False)
    assert _job(job_module, fake, paths).run() == 0
    status = _status(paths)
    assert status["state"] == "done" and "sudo systemctl start odin" in status["message"]
    assert not any(call[:2] == ["systemctl", "show"] for call in fake.calls)


def test_a_stop_signal_mid_update_is_reported(job_module, paths):
    _request(paths)
    fake = FakeSystem()

    def stopped(fake_system, version):
        raise job_module._Stopped()

    fake.on_install = stopped
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "failed" and "stopped before it finished" in status["message"]
    assert os.listdir(paths["cache_dir"]) == []


def test_an_internal_error_still_reaches_the_status_file(job_module, paths):
    _request(paths)
    fake = FakeSystem()

    def broken(fake_system, version):
        raise KeyError("surprise")

    fake.on_install = broken
    assert _job(job_module, fake, paths).run() == 1
    assert "internal error: KeyError" in _status(paths)["message"]


def test_command_timeouts_become_reported_failures(job_module, paths):
    import subprocess

    _request(paths)
    fake = FakeSystem()

    def slow(fake_system, version):
        raise subprocess.TimeoutExpired(["apt-get"], 1800, output="Unpacking odin ...\n")

    fake.on_install = slow
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "failed"
    assert any("sudo dpkg --configure -a" in line for line in status["log_tail"])


def test_status_reports_progress_states_in_order(job_module, paths, monkeypatch):
    _request(paths)
    fake = FakeSystem()
    job = _job(job_module, fake, paths)
    seen = []
    real = job.report

    def record(state, message, **extra):
        seen.append(state)
        real(state, message, **extra)

    monkeypatch.setattr(job, "report", record)
    assert job.run() == 0
    assert seen == ["checking", "downloading", "installing", "restarting", "done"]


# -- small parts ------------------------------------------------------------------------


def test_tail_lines_strips_terminal_control_and_bounds_output(job_module):
    text = "\x1b[31mred\x1b[0m\r\nprogress 10%\rprogress 100%\n\n" + "x" * 500 + "\n" + "\x07bell"
    lines = job_module.tail_lines(text)
    assert lines[:3] == ["red", "progress 10%", "progress 100%"]
    assert lines[3] == "x" * job_module.LOG_LINE_CHARS
    assert lines[4] == "bell"
    many = "\n".join(f"line {n}" for n in range(100))
    assert job_module.tail_lines(many) == [f"line {n}" for n in range(60, 100)]


def test_real_system_refuses_http_before_any_network(job_module):
    with pytest.raises(job_module.UpdateError, match="non-https"):
        job_module.System().urlopen("http://example.invalid/x.deb", accept="*/*", timeout=1)


def test_redirects_away_from_https_are_refused(job_module):
    import urllib.request

    handler = job_module._HttpsRedirects()
    request = urllib.request.Request("https://github.example.test/a")
    with pytest.raises(urllib.error.HTTPError, match="away from https"):
        handler.redirect_request(request, None, 302, "Found", Message(),
                                 "http://insecure.example.test/b")
    allowed = handler.redirect_request(request, None, 302, "Found", Message(),
                                       "https://objects.example.test/b")
    assert allowed.full_url == "https://objects.example.test/b"


def test_main_refuses_to_run_without_root(job_module, monkeypatch, capsys):
    monkeypatch.setattr(job_module.os, "geteuid", lambda: 1000)
    assert job_module.main() == 2
    assert "must run as root" in capsys.readouterr().err


def test_the_job_parses_on_python_3_11():
    import ast

    ast.parse(JOB_PATH.read_text(), feature_version=(3, 11))
    assert os.access(JOB_PATH, os.X_OK), "the packaged job must stay executable"


def test_another_installation_during_the_update_is_never_rolled_back(job_module, paths):
    """Odin's review: rollback must not undo a version this update did not install."""
    _request(paths)
    fake = FakeSystem()
    fake.install_results["4.40.1"] = (100, None)

    def someone_else(fake_system, version):
        fake_system.installed = ("ii", "4.40.2")  # an administrator's own apt run

    fake.on_install = someone_else
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "failed"
    assert "changed the odin package to 4.40.2" in status["message"]
    assert "nothing was rolled back" in status["message"]
    assert len(fake.installs()) == 1 and fake.installed == ("ii", "4.40.2")


def test_rollback_holds_the_frontend_lock_from_ownership_check_through_install(
        job_module, paths, frontend_lock, monkeypatch):
    _request(paths)
    fake = FakeSystem()
    fake.install_results["4.40.1"] = (100, ("iF", "4.40.1"))
    job = _job(job_module, fake, paths)
    real_lockf = fcntl.lockf
    lock_fd = None
    rollback_queries = []

    def lockf(fd, flags):
        nonlocal lock_fd
        assert flags == fcntl.LOCK_EX | fcntl.LOCK_NB
        assert os.path.samestat(os.fstat(fd), frontend_lock.stat())
        real_lockf(fd, flags)
        lock_fd = fd

    def lock_is_held():
        try:
            return lock_fd is not None and os.path.samestat(os.fstat(lock_fd), frontend_lock.stat())
        except OSError:
            return False

    run = fake.run

    def run_checked(argv, **kwargs):
        if argv[:2] == ["dpkg-query", "-W"] and fake.installed == ("iF", "4.40.1"):
            rollback_queries.append(lock_is_held())
        if argv[:2] == ["dpkg", "--install"]:
            assert lock_is_held()
        return run(argv, **kwargs)

    report = job.report

    def report_with_competing_apt(state, message, **extra):
        if state == "rolling_back" and not lock_is_held():
            # This competing apt run would win between the check and downgrade.
            fake.installed = ("ii", "4.40.2")
        report(state, message, **extra)

    monkeypatch.setattr(fcntl, "lockf", lockf)
    monkeypatch.setattr(fake, "run", run_checked)
    monkeypatch.setattr(job, "report", report_with_competing_apt)
    assert job.run() == 1
    assert _status(paths)["state"] == "rolled_back"
    assert fake.installed == ("ii", "4.40.0")
    assert rollback_queries == [True]
    assert not lock_is_held()


@pytest.mark.parametrize("other_upgrade", [False, True])
def test_rollback_waits_for_the_frontend_lock_before_checking_ownership(
        job_module, paths, monkeypatch, other_upgrade):
    _request(paths)
    fake = FakeSystem(active=False)
    fake.install_results["4.40.1"] = (100, ("iF", "4.40.1"))
    release_at = fake.monotonic() + 3 * job_module.POLL_SECONDS
    real_lockf = fcntl.lockf
    advance = fake.sleep
    waits = []

    def contended(fd, flags):
        assert flags == fcntl.LOCK_EX | fcntl.LOCK_NB
        if fake.monotonic() < release_at:
            raise OSError(errno.EAGAIN, "busy")
        real_lockf(fd, flags)

    def sleep(seconds):
        waits.append(_status(paths))
        advance(seconds)
        if other_upgrade and fake.monotonic() >= release_at:
            fake.installed = ("ii", "4.40.2")

    monkeypatch.setattr(fcntl, "lockf", contended)
    monkeypatch.setattr(fake, "sleep", sleep)
    assert _job(job_module, fake, paths).run() == 1
    assert len(waits) == 3
    for progress in waits:
        assert progress["state"] == "rolling_back" and progress["finished_at"] is None
        assert "waiting for another package installation to finish" in progress["message"].lower()
    status = _status(paths)
    if other_upgrade:
        assert status["state"] == "failed"
        assert "changed the odin package to 4.40.2" in status["message"]
        assert len(fake.installs()) == 1 and fake.installed == ("ii", "4.40.2")
    else:
        assert status["state"] == "rolled_back"
        assert len(fake.installs()) == 2 and fake.installed == ("ii", "4.40.0")


@pytest.mark.parametrize("lock_error", [errno.EAGAIN, errno.EACCES])
def test_a_busy_frontend_lock_refuses_rollback_at_deadline(
        job_module, paths, monkeypatch, lock_error):
    _request(paths)
    fake = FakeSystem()
    fake.install_results["4.40.1"] = (100, ("iF", "4.40.1"))
    deadline = fake.monotonic() + job_module.APT_LOCK_TIMEOUT
    monkeypatch.setattr(job_module, "POLL_SECONDS", 7)  # last sleep must be shorter

    def busy(fd, _flags):
        assert fake.monotonic() <= deadline
        raise OSError(lock_error, os.strerror(lock_error))

    monkeypatch.setattr(fcntl, "lockf", busy)
    assert _job(job_module, fake, paths).run() == 1
    assert fake.monotonic() == deadline
    status = _status(paths)
    assert status["state"] == "failed"
    assert "Could not lock dpkg" in status["message"]
    assert "nothing was rolled back" in status["message"]
    assert len(fake.installs()) == 1 and fake.installed == ("iF", "4.40.1")


def test_a_missing_frontend_lock_refuses_rollback(job_module, paths, frontend_lock):
    frontend_lock.unlink()
    _request(paths)
    fake = FakeSystem()
    fake.install_results["4.40.1"] = (100, ("iF", "4.40.1"))
    start = fake.monotonic()
    assert _job(job_module, fake, paths).run() == 1
    assert fake.monotonic() == start
    status = _status(paths)
    assert status["state"] == "failed" and "Could not lock dpkg" in status["message"]
    assert len(fake.installs()) == 1 and fake.installed == ("iF", "4.40.1")
    assert not frontend_lock.exists()


def test_rollback_refuses_a_frontend_lock_replaced_while_waiting(
        job_module, paths, frontend_lock, monkeypatch):
    _request(paths)
    fake = FakeSystem()
    fake.install_results["4.40.1"] = (100, ("iF", "4.40.1"))
    real_lockf = fcntl.lockf

    def replace_lock(fd, flags):
        monkeypatch.setattr(fcntl, "lockf", real_lockf)
        frontend_lock.unlink()
        frontend_lock.touch()
        raise OSError(errno.EAGAIN, "busy")

    monkeypatch.setattr(fcntl, "lockf", replace_lock)
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "failed" and "Could not lock dpkg" in status["message"]
    assert len(fake.installs()) == 1 and fake.installed == ("iF", "4.40.1")


def test_a_removed_target_is_not_automatically_reinstalled(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    fake.install_results["4.40.1"] = (100, ("rc", "4.40.1"))
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "failed" and "nothing was rolled back" in status["message"]
    assert len(fake.installs()) == 1 and fake.installed == ("rc", "4.40.1")


def test_a_package_change_during_the_download_installs_nothing(job_module, paths):
    _request(paths)
    fake = FakeSystem()
    real_run = fake.run

    def run(argv, **kwargs):
        if argv[:2] == ["apt-get", "update"]:
            fake.installed = ("ii", "4.40.5")
        return real_run(argv, **kwargs)

    fake.run = run
    assert _job(job_module, fake, paths).run() == 1
    assert "changed while Odin 4.40.1 was being downloaded" in _status(paths)["message"]
    assert fake.installs() == []


def test_a_rollback_while_odin_was_stopped_says_so(job_module, paths):
    _request(paths)
    fake = FakeSystem(active=False)
    fake.install_results["4.40.1"] = (100, ("iF", "4.40.1"))
    assert _job(job_module, fake, paths).run() == 1
    status = _status(paths)
    assert status["state"] == "rolled_back"
    assert status["message"].endswith("Odin was not running before the update.")
    assert "is running" not in status["message"]
