"""Execute actual hook logic with relocated paths and inert system interfaces.

No package operation, service operation, account change or live path is used.
Only absolute filesystem roots are relocated; shell control flow is unchanged.
"""
import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def sandbox(tmp_path):
    root = tmp_path / "root"
    bins = tmp_path / "bin"
    bins.mkdir()
    trace = tmp_path / "trace"
    state = tmp_path / "active"
    app = root / "opt/odin"
    (app / ".venv/bin").mkdir(parents=True)
    (app / ".ssh").mkdir()
    (app / ".ssh/id_ed25519").write_text("inert fixture")
    (app / ".ssh/id_ed25519.pub").write_text("inert public fixture")
    (app / "pyproject.toml").write_text('[project]\nname = "fixture"\nversion = "4.5.0"\n')
    (app / "config.yml.default").write_text("web: {}\n")
    (app / ".env.example").write_text("DISCORD_TOKEN=\n")
    (root / "etc/sudoers.d").mkdir(parents=True)
    (root / "usr/lib/systemd/system").mkdir(parents=True)
    (root / "usr/lib/systemd/system/odin.service").touch()

    def executable(path, content):
        path.write_text("#!/bin/bash\nset -e\n" + content)
        path.chmod(0o755)

    executable(bins / "systemctl", '''
echo "systemctl $*" >> "$TRACE"
case "$1" in
  is-active) test -f "$ACTIVE" ;;
  enable)
    if [[ " $* " == *" odin-update.path "* && "${FAIL_UPDATE_UNIT:-0}" == 1 ]]; then exit 1; fi
    if [[ " $* " == *" --now "* && " $* " == *" odin.service "* ]]; then touch "$ACTIVE"; fi ;;
  stop) rm -f "$ACTIVE" ;;
  restart) test "${FAIL_RESTART:-0}" != 1; touch "$ACTIVE" ;;
esac
''')
    for command in ("getent", "id", "chown", "groupadd", "useradd"):
        executable(bins / command, f'echo "{command} $*" >> "$TRACE"\n')
    # The harness stubs chown instead of changing real host ownership. Model
    # that one effect when the hook verifies its newly tightened config files;
    # still ask the real stat for the file mode so a missing chmod fails.
    executable(bins / "stat", '''
args=("$@")
path="${args[${#args[@]}-1]}"
if [[ "$path" == "$CONFIG_FIXTURE_ROOT/etc/odin/config.yml"* ]]; then
    echo "stat $*" >> "$TRACE"
    mode="$(/usr/bin/stat "${args[@]:0:${#args[@]}-1}" -c %a "$path")" || exit $?
    printf '%s:odin:odin\\n' "$mode"
else
    exec /usr/bin/stat "$@"
fi
''')
    executable(bins / "runuser", '''
echo "runuser $*" >> "$TRACE"
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
  if [ "${args[$i]}" = "--" ]; then
    "${args[@]:$((i+1))}"
    exit $?
  fi
done
exit 2
''')
    executable(app / ".venv/bin/pip", '''
echo "pip $*" >> "$TRACE"
test "${FAIL_PIP:-0}" != 1
''')
    executable(app / ".venv/bin/python", '''
echo "python $*" >> "$TRACE"
test "${FAIL_IMPORT:-0}" != 1
''')
    (app / "scripts").mkdir()
    (app / "scripts/install-browser-runtime.sh").write_text(
        (ROOT / "scripts/install-browser-runtime.sh").read_text()
    )
    scripts = {}
    for name in ("preremove", "postinstall"):
        script = (ROOT / f"packaging/{name}.sh").read_text()
        for prefix in ("/opt/odin", "/etc/odin", "/var/lib/odin", "/var/log/odin",
                       "/etc/sudoers.d", "/usr/lib/systemd/system"):
            script = script.replace(prefix, str(root) + prefix)
        scripts[name] = tmp_path / f"{name}.sh"
        scripts[name].write_text(script)

    def invoke(name, *args, **extra):
        env = {**os.environ, "PATH": f"{bins}:/usr/bin:/bin", "TRACE": str(trace),
               "ACTIVE": str(state), "CONFIG_FIXTURE_ROOT": str(root), **extra}
        return subprocess.run(["bash", str(scripts[name]), *args], env=env,
                              capture_output=True, text=True, timeout=15)

    return root, trace, state, invoke


def configured(root):
    config = root / "etc/odin"
    config.mkdir(exist_ok=True)
    (config / "config.yml").write_text("existing config\n")


@pytest.mark.parametrize("active", [True, False])
def test_upgrade_preserves_prior_active_state_and_enablement(sandbox, active):
    root, trace, state, invoke = sandbox
    configured(root)
    if active:
        state.touch()
    assert invoke("preremove", "upgrade", "next").returncode == 0
    assert not state.exists()
    assert invoke("postinstall", "configure", "previous").returncode == 0
    assert state.exists() == active
    calls = trace.read_text()
    assert "systemctl disable" not in calls
    assert "systemctl enable --now odin.service" not in calls
    # The first upgrade that ships one-click updates enables them, once.
    assert calls.count("systemctl enable --now odin-update.path") == 1
    assert ("systemctl restart" in calls) == active
    assert "import src.__main__" in calls
    assert not (root / "var/lib/odin/.package-service-state").exists()


def test_fresh_install_enables_and_starts_loopback_bootstrap(sandbox):
    _, trace, state, invoke = sandbox
    assert invoke("postinstall", "configure").returncode == 0
    assert "systemctl enable --now odin.service" in trace.read_text()
    assert "systemctl restart" not in trace.read_text()
    # The fake systemctl models --now as activation. No real system service is
    # touched by this relocated installer harness.
    assert state.exists()


def test_fresh_install_provisions_pending_initialization_record_as_service_user(sandbox):
    _, trace, _, invoke = sandbox
    assert invoke("postinstall", "configure").returncode == 0
    calls = trace.read_text()
    assert "runuser -u odin" in calls
    assert "--provision-fresh-initialization" in calls
    assert "systemctl enable --now odin.service" in calls


def test_fresh_install_onboarding_message_preserves_public_key_not_private_key(sandbox):
    root, _, _, invoke = sandbox
    (root / "opt/odin/.ssh/id_ed25519").write_text("DO-NOT-PRINT-PRIVATE-KEY")
    (root / "opt/odin/.ssh/id_ed25519.pub").write_text("PUBLIC-KEY-FIXTURE")
    result = invoke("postinstall", "configure")
    assert result.returncode == 0, result.stderr
    assert "http://127.0.0.1:3000" in result.stdout
    assert "loopback-only bootstrap context" in result.stdout
    assert "DO-NOT-PRINT-PRIVATE-KEY" not in result.stdout
    assert "PUBLIC-KEY-FIXTURE" in result.stdout
    assert "sudo systemctl start odin" not in result.stdout


@pytest.mark.parametrize("failure", ["FAIL_PIP", "FAIL_IMPORT"])
def test_failed_first_install_retries_as_a_fresh_install(sandbox, failure):
    # #698: the template is copied before dependency provisioning. A failure
    # there used to make the retry an upgrade: no pending record, no start.
    root, trace, state, invoke = sandbox
    assert invoke("postinstall", "configure", **{failure: "1"}).returncode != 0
    assert (root / "etc/odin/config.yml").exists()
    assert (root / "etc/odin/.fresh-install-pending").exists()
    trace.write_text("")
    retry = invoke("postinstall", "configure")
    assert retry.returncode == 0, retry.stderr
    calls = trace.read_text()
    assert "--provision-fresh-initialization" in calls
    assert "systemctl enable --now odin.service" in calls and state.exists()
    assert "First-time setup" in retry.stdout
    assert not (root / "etc/odin/.fresh-install-pending").exists()
    assert not list((root / "etc/odin").glob("config.yml.new-*"))  # no upgrade proposal


def test_retry_keeps_a_pending_record_an_earlier_attempt_provisioned(sandbox):
    root, trace, state, invoke = sandbox
    assert invoke("postinstall", "configure", FAIL_RESTART="1").returncode == 0
    # Model a first attempt that provisioned, then failed while starting.
    marker = root / "etc/odin/.fresh-install-pending"
    marker.touch()
    record = root / "var/lib/odin/initialization/state.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text('{"mode": "pending"}')
    state.unlink(missing_ok=True)
    trace.write_text("")
    assert invoke("postinstall", "configure").returncode == 0
    calls = trace.read_text()
    assert "--provision-fresh-initialization" not in calls  # it would refuse an existing record
    assert "systemctl enable --now odin.service" in calls and state.exists()
    assert not marker.exists()


def test_a_completed_install_leaves_no_fresh_marker_for_later_upgrades(sandbox):
    root, trace, state, invoke = sandbox
    assert invoke("postinstall", "configure").returncode == 0
    assert not (root / "etc/odin/.fresh-install-pending").exists()
    trace.write_text("")
    assert invoke("postinstall", "configure", "previous").returncode == 0
    calls = trace.read_text()
    assert "--provision-fresh-initialization" not in calls
    assert "systemctl enable" not in calls


@pytest.mark.parametrize("failure", ["FAIL_PIP", "FAIL_IMPORT", "FAIL_RESTART"])
def test_failed_upgrade_retains_restart_intent_for_retry(sandbox, failure):
    root, _, state, invoke = sandbox
    configured(root)
    state.touch()
    assert invoke("preremove", "upgrade", "next").returncode == 0
    assert invoke("postinstall", "configure", "previous", **{failure: "1"}).returncode != 0
    assert (root / "var/lib/odin/.package-service-state").read_text() == "active\n"
    assert not state.exists()
    assert invoke("preremove", "failed-upgrade", "next").returncode == 0
    assert invoke("postinstall", "configure", "previous").returncode == 0
    assert state.exists()


def test_remove_stops_disables_and_preserves_data(sandbox):
    root, trace, state, invoke = sandbox
    configured(root)
    state.touch()
    assert invoke("preremove", "remove").returncode == 0
    assert "systemctl disable" in trace.read_text()
    assert not state.exists()
    assert (root / "etc/odin/config.yml").read_text() == "existing config\n"


def test_unhandled_postinstall_argument_has_no_effect(sandbox):
    _, trace, _, invoke = sandbox
    assert invoke("postinstall", "unrecognized").returncode == 0
    assert not trace.exists()


def test_removal_after_failed_upgrade_cannot_replay_restart_intent(sandbox):
    root, trace, state, invoke = sandbox
    configured(root)
    state.touch()
    assert invoke("preremove", "upgrade", "next").returncode == 0
    assert invoke("postinstall", "configure", "previous", FAIL_IMPORT="1").returncode != 0
    marker = root / "var/lib/odin/.package-service-state"
    assert marker.read_text() == "active\n"
    assert invoke("preremove", "remove").returncode == 0
    assert not marker.exists()
    assert invoke("postinstall", "configure").returncode == 0
    assert not state.exists()
    # Removal preserved configuration, so the later configure is an upgrade-like
    # install. It must not replay the stale failed-upgrade restart intent.
    calls = trace.read_text()
    assert "systemctl restart odin.service" not in calls
    assert "systemctl enable --now odin.service" not in calls


@pytest.mark.parametrize("upgrade", [False, True])
def test_computer_runtime_and_private_state_provisioned_without_enabling(sandbox, upgrade):
    root, trace, _, invoke = sandbox
    data = root / "var/lib/odin/computer"
    if upgrade:
        configured(root)
        data.mkdir(parents=True)
        data.chmod(0o755)
        (data / "receipt").write_text("retained evidence")
    result = invoke("postinstall", "configure")
    assert result.returncode == 0, result.stderr
    assert data.is_dir() and not data.is_symlink()
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    calls = trace.read_text()
    assert f"pip install --quiet {root}/opt/odin[pdf,computer,browser]" in calls
    assert "python -m playwright install chromium" in calls
    assert "p.chromium.launch(headless=True" in calls
    assert "python -m src.config.package_migrations" in calls
    assert "import PIL; import Xlib; import dbus_next" in calls
    assert f"chown -R odin:odin {root}/opt/odin {root}/var/lib/odin" in calls
    assert "gnome-extensions" not in calls
    assert "gsettings" not in calls
    if upgrade:
        assert (data / "receipt").read_text() == "retained evidence"
        assert (root / "etc/odin/config.yml").read_text() == "existing config\n"
    else:
        assert (root / "etc/odin/config.yml").read_text() == "web: {}\n"
    assert "Screen access" in result.stdout


def test_upgrade_preserves_config_symlink_and_secures_its_target(sandbox):
    root, trace, _, invoke = sandbox
    config_dir = root / "etc/odin"
    config_dir.mkdir(parents=True)
    target = root / "operator-config/config.yml"
    target.parent.mkdir()
    target.write_text("operator config\n")
    target.chmod(0o644)
    link = config_dir / "config.yml"
    link.symlink_to(target)

    result = invoke("postinstall", "configure")
    assert result.returncode == 0, result.stderr
    assert link.is_symlink()
    assert link.resolve() == target
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.read_text() == "operator config\n"
    calls = trace.read_text()
    assert f"chown odin:odin {link}" in calls
    assert f"stat -L -c %a:%U:%G {link}" in calls


def test_upgrade_cleans_stale_regular_config_proposals_but_keeps_current_and_symlinks(sandbox):
    root, _, _, invoke = sandbox
    configured(root)
    config_dir = root / "etc/odin"
    old = config_dir / "config.yml.new-4.4.0"
    old.write_text("stale proposal\n")
    current = config_dir / "config.yml.new-4.5.0"
    current.write_text("operator-edited current proposal\n")
    unrelated = config_dir / "config.yml.new-not-a-file"
    unrelated.symlink_to(root / "missing-target")

    result = invoke("postinstall", "configure")
    assert result.returncode == 0, result.stderr
    assert not old.exists()
    assert current.exists() and current.read_text() == "operator-edited current proposal\n"
    assert unrelated.is_symlink()


@pytest.mark.parametrize("component", ["computer", "data", "update"])
def test_computer_state_symlink_is_refused_before_ownership_changes(sandbox, component):
    root, trace, _, invoke = sandbox
    target = root / "unrelated"
    target.mkdir()
    (target / "keep").write_text("untouched")
    path = root / "var/lib/odin"
    path.parent.mkdir(parents=True)
    if component in ("computer", "update"):
        path.mkdir()
        path /= component
    path.symlink_to(target, target_is_directory=True)
    before = target.stat()
    result = invoke("postinstall", "configure")
    assert result.returncode != 0
    assert "unsafe state directory" in result.stderr
    assert "chown" not in trace.read_text()
    assert "systemctl" not in trace.read_text()
    assert "pip" not in trace.read_text()
    assert (target / "keep").read_text() == "untouched"
    assert target.stat().st_mode == before.st_mode


def test_computer_state_file_is_not_replaced(sandbox):
    root, _, _, invoke = sandbox
    path = root / "var/lib/odin/computer"
    path.parent.mkdir(parents=True)
    path.write_text("do not replace")
    result = invoke("postinstall", "configure")
    assert result.returncode != 0
    assert path.read_text() == "do not replace"


UPDATE_MARKER = "var/lib/odin-update/.path-unit-enabled"


def test_fresh_install_enables_one_click_updates_once(sandbox):
    root, trace, _, invoke = sandbox
    assert invoke("postinstall", "configure").returncode == 0
    calls = trace.read_text()
    assert calls.count("systemctl enable --now odin-update.path") == 1
    assert (root / UPDATE_MARKER).exists()
    request_dir = root / "var/lib/odin/update"
    assert stat.S_IMODE(request_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "var/lib/odin-update").stat().st_mode) == 0o755
    assert "chown root:root " + str(root / "var/lib/odin-update") in calls
    # Later upgrades keep whatever an administrator chose since.
    trace.write_text("")
    assert invoke("postinstall", "configure", "previous").returncode == 0
    assert "enable --now odin-update.path" not in trace.read_text()


def test_failing_to_enable_one_click_updates_never_fails_the_install(sandbox):
    root, trace, state, invoke = sandbox
    result = invoke("postinstall", "configure", FAIL_UPDATE_UNIT="1")
    assert result.returncode == 0
    assert "manual upgrade commands" in result.stderr
    assert state.exists(), "Odin itself still starts"
    assert not (root / UPDATE_MARKER).exists(), "the next upgrade tries again"
    trace.write_text("")
    assert invoke("postinstall", "configure", "previous").returncode == 0
    assert trace.read_text().count("systemctl enable --now odin-update.path") == 1
    assert (root / UPDATE_MARKER).exists()


def test_removal_turns_one_click_updates_off_and_a_reinstall_on_again(sandbox):
    root, trace, _, invoke = sandbox
    assert invoke("postinstall", "configure").returncode == 0
    assert invoke("preremove", "remove").returncode == 0
    assert "systemctl disable --now odin-update.path" in trace.read_text()
    assert not (root / UPDATE_MARKER).exists()
    trace.write_text("")
    assert invoke("postinstall", "configure").returncode == 0
    assert trace.read_text().count("systemctl enable --now odin-update.path") == 1


def test_an_upgrade_never_stops_the_update_job(sandbox):
    """The job may be the upgrade: the pre-removal hook must leave it running."""
    root, trace, state, invoke = sandbox
    configured(root)
    state.touch()
    assert invoke("preremove", "upgrade", "next").returncode == 0
    assert "odin-update" not in trace.read_text()
