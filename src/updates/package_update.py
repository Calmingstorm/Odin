"""One-click updates for .deb installs: Odin asks, a root job installs.

Odin runs as the unprivileged ``odin`` account, and the package's upgrade stops
odin.service, so Odin cannot install a package himself. Instead he writes a
request naming one release version into REQUEST_DIR. The package ships
odin-update.path, which starts odin-update.service: a root job outside
odin.service (packaging/odin-update). It downloads that release's package from
GitHub, checks GitHub's SHA-256, installs it with apt, confirms Odin stays up
and rolls back if not. It reports progress in STATUS_PATH, read here.

Every function blocks briefly (files and systemctl): call them off the event
loop.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import subprocess
import time
from pathlib import Path

REQUEST_DIR = Path("/var/lib/odin/update")
STATUS_PATH = Path("/var/lib/odin-update/status.json")
PATH_UNIT = "odin-update.path"
JOB_UNIT = "odin-update.service"
ACK_TIMEOUT = 20.0
ACK_POLL_SECONDS = 0.25
MAX_STATUS_BYTES = 256 * 1024
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})")
ACTIVE_STATES = frozenset({"checking", "downloading", "installing", "restarting",
                           "rolling_back"})
FINAL_STATES = frozenset({"done", "failed", "rolled_back", "interrupted"})


class PackageUpdateError(Exception):
    """The request could not be handed to the update job; shown to the operator."""


class UncertainHandoffError(Exception):
    """No acknowledgement, but the job can still take this request."""

    def __init__(self, request_id: str) -> None:
        super().__init__("Could not confirm or withdraw the update request. Checking its status.")
        self.request_id = request_id


def _unit_state(unit: str) -> str:
    try:
        result = subprocess.run(["systemctl", "is-active", unit],
                                capture_output=True, text=True, timeout=10)
    except Exception:
        return ""
    return str(result.stdout).strip()


def job_ready() -> tuple[bool, str | None]:
    """Whether a request written now would reach the update job."""
    if _unit_state(PATH_UNIT) != "active":
        return False, ("One-click updates are turned off on this machine "
                       f"({PATH_UNIT} is not running).")
    try:
        info = os.lstat(REQUEST_DIR)
    except FileNotFoundError:
        return False, (f"The update request folder {REQUEST_DIR} is missing; installing the "
                       "package once by hand restores it.")
    except OSError as exc:
        return False, f"The update request folder cannot be read ({exc.strerror})."
    if not stat.S_ISDIR(info.st_mode) or not os.access(REQUEST_DIR, os.W_OK | os.X_OK):
        return False, f"Odin cannot write the update request folder {REQUEST_DIR}."
    return True, None


def read_status() -> dict | None:
    """The update job's last report, or None when it never reported."""
    try:
        fd = os.open(STATUS_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, MAX_STATUS_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_STATUS_BYTES:
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def job_running() -> bool:
    return _unit_state(JOB_UNIT) in {"activating", "active", "deactivating", "reloading"}


def effective_status() -> dict | None:
    """The job's report, marking an unfinished one whose job is gone as interrupted."""
    record = read_status()
    if not record or record.get("state") not in ACTIVE_STATES or job_running():
        return record
    # The job may have written its final report between the read and the check.
    record = read_status()
    if not record or record.get("state") not in ACTIVE_STATES:
        return record
    return {
        **record,
        "state": "interrupted",
        "message": "The update job stopped before it reported a result (for example, "
                   "the machine restarted during the update).",
        "finished_at": record.get("finished_at") or record.get("updated_at"),
    }


def request_update(version: str, *, ack_timeout: float = ACK_TIMEOUT) -> str:
    """Write a request for `version` and wait until the job takes it.

    Returns the request id. If the job does not acknowledge it in time and the
    request is still unclaimed, the request is withdrawn and the call fails.
    """
    if not VERSION.fullmatch(version):
        raise PackageUpdateError(f"Not a release version: {version}")
    request_id = secrets.token_hex(16)
    payload = json.dumps({"id": request_id, "version": version}).encode()
    target = REQUEST_DIR / "request"
    temporary = REQUEST_DIR / f".request-{request_id}.tmp"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                     | os.O_CLOEXEC, 0o600)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, target)
    except OSError as exc:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise PackageUpdateError(
            f"Odin could not write the update request ({exc.strerror}).") from exc
    deadline = time.monotonic() + ack_timeout
    while True:
        record = read_status()
        if record is not None and record.get("id") == request_id:
            return request_id
        if time.monotonic() >= deadline:
            break
        time.sleep(ACK_POLL_SECONDS)
    try:
        os.unlink(target)
    except FileNotFoundError:
        return request_id  # the job claimed it; its first report is on the way
    except OSError as exc:
        raise UncertainHandoffError(request_id) from exc
    raise PackageUpdateError(
        f"The update job did not start within {int(ack_timeout)} seconds, so the request "
        "was withdrawn.")
