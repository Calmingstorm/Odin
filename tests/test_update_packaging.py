"""The three sides of a .deb update must agree: Odin, the root job and the units.

Odin writes the request and reads the status (src/updates/package_update.py),
the job reads and writes them (packaging/odin-update), and systemd connects the
two (packaging/odin-update.{path,service}, shipped by packaging/nfpm.yml). A
path or state renamed on one side alone would leave the button silently dead.
"""

from __future__ import annotations

import configparser
import importlib.util
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest
import yaml

from src.updates import package_update

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def job():
    name = "odin_update_job_for_packaging_test"
    loader = SourceFileLoader(name, str(ROOT / "packaging" / "odin-update"))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    yield module
    sys.modules.pop(name, None)


def _unit(name: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read(ROOT / "packaging" / name)
    return parser


@pytest.fixture(scope="module")
def contents():
    package = yaml.safe_load((ROOT / "packaging" / "nfpm.yml").read_text())
    return {row["dst"]: row for row in package["contents"]}


def test_request_and_status_paths_agree(job):
    path_unit = _unit("odin-update.path")
    assert path_unit["Path"]["PathExists"] == job.REQUEST_PATH
    assert job.REQUEST_PATH == str(package_update.REQUEST_DIR / "request")
    assert str(Path(job.STATE_DIR) / "status.json") == str(package_update.STATUS_PATH)


def test_units_connect_the_request_to_the_shipped_job(job, contents):
    path_unit, service = _unit("odin-update.path"), _unit("odin-update.service")
    assert path_unit["Path"]["Unit"] == package_update.JOB_UNIT == "odin-update.service"
    assert path_unit["Install"]["WantedBy"] == "paths.target"
    shipped = contents["/usr/libexec/odin-update"]
    assert (ROOT / shipped["src"]).resolve() == (ROOT / "packaging" / "odin-update").resolve()
    assert shipped["file_info"] == {"owner": "root", "group": "root", "mode": 0o755}
    assert service["Service"]["ExecStart"] == "/usr/bin/python3 -I /usr/libexec/odin-update"
    assert service["Service"]["Type"] == "oneshot"
    for unit in ("odin-update.path", "odin-update.service"):
        row = contents[f"/usr/lib/systemd/system/{unit}"]
        assert (ROOT / row["src"]).resolve() == (ROOT / "packaging" / unit).resolve()
    assert package_update.PATH_UNIT == "odin-update.path"


def test_the_job_is_never_tied_to_odin_service():
    """The package's upgrade stops odin.service; a tie would end the install."""
    service = _unit("odin-update.service")
    for section in service.sections():
        for key in ("PartOf", "BindsTo", "Requisite", "StopPropagatedFrom", "Upholds"):
            assert "odin.service" not in service[section].get(key, ""), (section, key)


def test_job_folders_are_shipped_root_only(job, contents):
    assert contents[job.STATE_DIR + "/"]["file_info"]["mode"] == 0o755
    assert contents[job.CACHE_DIR + "/"]["file_info"]["mode"] == 0o700


def test_job_states_are_the_ones_odin_reads(job):
    assert set(job.ACTIVE_STATES) == set(package_update.ACTIVE_STATES)
    assert set(job.FINAL_STATES) <= set(package_update.FINAL_STATES)
