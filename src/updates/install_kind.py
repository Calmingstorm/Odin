"""How this Odin was installed, which decides what the Update button does.

- ``git``: a checkout of the repository. The button updates it in place.
- ``package``: the Odin .deb. The button asks the root update job.
- ``docker``: the image built from docker-compose.yml. Updating rebuilds the
  image on the host, which the container cannot do for itself.
- ``other``: anything else; the page shows the release and the manual steps.
"""

from __future__ import annotations

import enum
import subprocess
from pathlib import Path

PACKAGE_NAME = "odin"
RELEASES_PAGE = "https://github.com/Calmingstorm/Odin/releases"
DOCKERENV = Path("/.dockerenv")


class InstallKind(enum.StrEnum):
    GIT = "git"
    PACKAGE = "package"
    DOCKER = "docker"
    OTHER = "other"


def is_git_checkout(base: str) -> bool:
    """Ask git itself: a linked worktree's .git is a file, not a directory."""
    try:
        result = subprocess.run(
            ["git", "-C", base, "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return False
    return result.returncode == 0 and str(result.stdout).strip() == "true"


def owned_by_package(path: Path) -> bool:
    """True when dpkg lists `path` as a file of the odin package."""
    try:
        result = subprocess.run(
            ["dpkg-query", "-S", str(path)], capture_output=True, text=True, timeout=20,
        )
    except Exception:
        return False
    if result.returncode != 0:
        return False
    for line in str(result.stdout).splitlines():
        owner, sep, owned = line.partition(": ")
        if sep and owned.strip() == str(path) and PACKAGE_NAME in (
                name.strip() for name in owner.split(",")):
            return True
    return False


def detect(base: str) -> InstallKind:
    """Classify the running install. Blocking: call it off the event loop."""
    if is_git_checkout(base):
        return InstallKind.GIT
    if owned_by_package(Path(__file__).resolve()):
        return InstallKind.PACKAGE
    if DOCKERENV.exists():
        return InstallKind.DOCKER
    return InstallKind.OTHER


def manual_steps(kind: InstallKind, version: str | None, base: str) -> dict:
    """What an operator runs by hand to reach `version` on this install type."""
    v = (version or "").lstrip("v") or "VERSION"
    if kind is InstallKind.PACKAGE:
        deb = f"odin_{v}_amd64.deb"
        return {
            "note": "Run these on the machine Odin runs on:",
            "commands": [f"curl -LO {RELEASES_PAGE}/download/v{v}/{deb}",
                         f"sudo apt install ./{deb}"],
        }
    if kind is InstallKind.GIT:
        return {
            "note": "Run these in Odin's folder, then restart Odin:",
            "commands": [f"cd {base}", "git fetch --tags origin", "git checkout master",
                         f"git merge --ff-only v{v}", ".venv/bin/pip install ."],
        }
    if kind is InstallKind.DOCKER:
        return {
            "note": "Run these on the host, in the folder that holds docker-compose.yml:",
            "commands": ["git pull --ff-only", "docker compose up -d --build"],
        }
    return {
        "note": "Download the release and follow the install guide:",
        "commands": [f"{RELEASES_PAGE}/tag/v{v}"],
    }
