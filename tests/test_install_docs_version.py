"""The install commands download `releases/latest/download/<file>`.

A file name of an older release is a 404 for everyone who follows them.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


@pytest.mark.parametrize("document", ["README.md", "docs/install.md"])
def test_the_package_command_names_the_newest_release(document):
    # A release's pull request names the new package before the version itself is raised:
    # newer is fine, older is not.
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    text = (ROOT / document).read_text(encoding="utf-8")
    named = set(re.findall(r"odin_(\d+\.\d+\.\d+)_amd64\.deb", text))
    assert len(named) == 1, f"{document} should name one package, it names {sorted(named)}"
    (package,) = named
    current = project["version"]
    assert _numbers(package) >= _numbers(current), (
        f"{document} still names {package}, this is {current}"
    )
