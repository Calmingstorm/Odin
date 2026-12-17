"""Compare Debian's two startup paths without starting a service."""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from src.__main__ import main
from src.config.initialization import InitializationMode
from src.config.startup_context import provision_initialization_parent, resolve_startup_context

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def debian(tmp_path, monkeypatch):
    app, conf, data = (tmp_path / name for name in ("app", "conf", "package-data"))
    for directory in (app, conf, data):
        directory.mkdir()
    (conf / "config.yml").write_text("web: {}\n")
    (app / "config.yml").symlink_to(conf / "config.yml")
    (app / "data").symlink_to(data)

    def relocate(text):
        return (text.replace("/opt/odin", str(app))
                .replace("/etc/odin", str(conf)).replace("/var/lib/odin", str(data)))

    wrapper = tmp_path / "odin-server"
    wrapper.write_text(relocate((ROOT / "scripts/odin-server").read_text()))
    unit = (ROOT / "packaging/odin.service").read_text()
    command = next(line.removeprefix("ExecStart=") for line in unit.splitlines()
                   if line.startswith("ExecStart="))
    # Capture the real wrapper's exec inputs. Run the Python startup path in
    # process so we can stop it at resolution, before even provisioning a parent.
    python = app / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\nprintf "%s\\0" "$PWD" "${ODIN_INITIALIZATION_STATE-}" '
                      '"${ODIN_ENV_FILE-}" "$@"\n')
    python.chmod(0o755)
    monkeypatch.delenv("ODIN_INITIALIZATION_STATE", raising=False)
    monkeypatch.delenv("ODIN_ENV_FILE", raising=False)
    monkeypatch.setattr("src.config.startup_context._machine_identity", lambda: "fixture")

    class ContextResolvedError(Exception):
        pass

    def stop_at_context(*args, **kwargs):
        raise ContextResolvedError(resolve_startup_context(*args, **kwargs))

    monkeypatch.setattr("src.config.startup_context.resolve_startup_context", stop_at_context)

    def startup(cwd, state, env_file, *argv):
        assert argv[:2] == ("-m", "src")
        with monkeypatch.context() as launch:
            launch.chdir(cwd)
            launch.setattr(sys, "argv", list(argv[1:]))
            if state:
                launch.setenv("ODIN_INITIALIZATION_STATE", state)
            if env_file:
                launch.setenv("ODIN_ENV_FILE", env_file)
            with pytest.raises(ContextResolvedError) as stopped:
                main()
            return stopped.value.args[0]

    def manual(*args, **env):
        result = subprocess.run(["sh", str(wrapper), *args], cwd=tmp_path, env=os.environ | env,
                                check=True, capture_output=True, text=True, timeout=10)
        return startup(*result.stdout.removesuffix("\0").split("\0"))

    unit_context = startup(app, None, None, *map(relocate, shlex.split(command)[1:]))
    assert unit_context.initialization_state_path == data / "initialization/state.json"
    return manual, unit_context


@pytest.mark.parametrize("records", ["fresh", "package-pending", "package-complete"])
def test_manual_server_reads_unit_state_without_reconciling_records(debian, records):
    manual, unit = debian
    provision_initialization_parent(unit.initialization_state_path)
    store = unit.onboarding_store()
    assert store.provision_fresh().mode is InitializationMode.PENDING
    old = resolve_startup_context(unit.config_path)
    if records != "fresh":
        provision_initialization_parent(old.initialization_state_path)
        old_store = old.onboarding_store()
        old_store.provision_fresh()
        complete = store if records == "package-complete" else old_store
        complete.complete(lambda: None)
        assert old_store.state().mode != store.state().mode
    def records_on_disk():
        paths = (old.initialization_state_path, unit.initialization_state_path)
        return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                for p in paths if p.exists()}

    before = records_on_disk()
    context = manual()
    assert context.config_path == unit.config_path
    assert context.initialization_state_path == unit.initialization_state_path
    assert context.onboarding_store().state() == store.state()
    assert records_on_disk() == before


def test_package_aliases_and_environment_file_still_use_unit_state(debian, tmp_path):
    manual, unit = debian
    for args in [(unit.config_path,), ("-c", "./config.yml"),
                 (f"--config={unit.config_path}",), ("--env-file", "other.env")]:
        context = manual(*args)
        assert context.initialization_state_path == unit.initialization_state_path
    assert context.environment_path == tmp_path / "app/other.env"


def test_packaged_config_can_itself_be_an_operator_symlink(debian, tmp_path):
    manual, unit = debian
    target = tmp_path / "operator.yml"
    unit.config_path.rename(target)
    unit.config_path.symlink_to(target)
    context = manual()
    assert context.config_launch_path == tmp_path / "app/config.yml"
    assert context.config_path == target
    assert context.initialization_state_path == unit.initialization_state_path


def test_manual_state_override_precedence(debian, tmp_path):
    manual, _ = debian
    env = {"ODIN_INITIALIZATION_STATE": "env.json", "ODIN_ENV_FILE": "override.env"}
    context = manual(**env)
    assert context.initialization_state_path == tmp_path / "app/env.json"
    assert context.environment_path == tmp_path / "app/override.env"
    explicit = manual("--initialization-state=cli.json", **env)
    assert explicit.initialization_state_path == tmp_path / "app/cli.json"
    state_link = tmp_path / "state-link"
    state_link.symlink_to(tmp_path / "other.json")
    assert manual("--initialization-state", state_link).initialization_state_path == state_link


def test_custom_config_keeps_its_own_default_even_if_app_alias_changes(debian, tmp_path):
    manual, unit = debian
    custom = tmp_path / "custom config/config.yml"
    custom.parent.mkdir()
    custom.write_text("web: {}\n")
    expected = resolve_startup_context(custom).initialization_state_path
    for args in [(custom,), ("-c", custom), (f"--config={custom}",),
                 (unit.config_path, "--config", custom), ("--", custom)]:
        assert manual(*args).initialization_state_path == expected
    alias = tmp_path / "app/config.yml"
    alias.unlink()
    alias.symlink_to(custom)
    assert manual().initialization_state_path == expected
    # A broken package alias must not block an unrelated custom configuration.
    unit.config_path.unlink()
    unit.config_path.symlink_to(unit.config_path)
    assert manual(custom).initialization_state_path == expected
