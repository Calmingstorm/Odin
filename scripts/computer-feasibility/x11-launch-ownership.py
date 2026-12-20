"""Opt-in only: run from the repo root inside a disposable X11 VM, never on a host.

Use a fresh non-root logind X11 login, systemd >= 254, XRes, an EWMH WM, x11-apps,
python-xlib, and noninteractive sudo for systemd-run. Install a root-owned 0644
/usr/share/applications/odin-proof.desktop with these four lines in that VM:

    [Desktop Entry]
    Type=Application
    Name=Ownership proof
    Exec=/usr/bin/xedit

With DISPLAY and XAUTHORITY set in the VM, run:
python scripts/computer-feasibility/x11-launch-ownership.py --disposable-vm
Discard the VM afterwards. The proof deliberately leaves the blank editor open.
"""

import json
import os
import secrets
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def controller(unit, display, authority):
    from src.computer.runtime.x11_app_scope import _process_identity
    from src.computer.runtime.x11_launcher import in_launch_session, launch

    group = f"/system.slice/{unit}"
    assert Path("/proc/self/cgroup").read_text().strip() == f"0::{group}"
    # A worker in a separate POSIX session must still die with the controller.
    worker = subprocess.Popen(["/usr/bin/sleep", "60"], start_new_session=True)
    assert Path(f"/proc/{worker.pid}/cgroup").read_text().strip() == f"0::{group}"
    result = launch(
        {"display_name": display, "xauthority": authority},
        "odin-proof.desktop",
        expected_uid=os.getuid(),
        before_effect=lambda: None,
    )
    pids = Path("/sys/fs/cgroup" + result.cgroup, "cgroup.procs").read_text().split()
    (pid,) = map(int, pids)
    editor = _process_identity(pid)
    assert editor["exe"] == "/usr/bin/xedit" and editor["uid"] == os.getuid()
    assert in_launch_session(result, editor) and worker.poll() is None
    print(json.dumps([worker.pid, editor, asdict(result)]), flush=True)
    # Returning ends this transient system service and its entire control group.


def proof():
    from Xlib import X, display

    from src.computer.runtime.x11_app_scope import AppScope, _process_identity
    from src.computer.runtime.x11_launcher import Launch, in_launch_session

    unit = f"odin-proof-{secrets.token_hex(12)}.service"
    command = [
        "/usr/bin/sudo",
        "-n",
        "/usr/bin/systemd-run",
        "--quiet",
        "--pipe",
        "--wait",
        "--collect",
        f"--unit={unit}",
        f"--uid={os.getuid()}",
        f"--gid={os.getgid()}",
        "--property=KillMode=control-group",
        "--property=RuntimeMaxSec=15s",
        "--expand-environment=no",
        "--",
        sys.executable,
        str(Path(__file__).resolve()),
        "--controller",
        unit,
        os.environ["DISPLAY"],
        os.environ["XAUTHORITY"],
    ]
    worker, editor, launch = json.loads(subprocess.check_output(command, timeout=25))
    assert not Path(f"/proc/{worker}").exists()
    old_group = Path(f"/sys/fs/cgroup/system.slice/{unit}")
    if old_group.exists():
        assert "populated 0" in (old_group / "cgroup.events").read_text().splitlines()
    connection = display.Display(os.environ["DISPLAY"])
    try:
        scope = AppScope(connection)
        for _ in range(50):
            time.sleep(0.1)
            for wid in scope._values(connection.screen().root, "_NET_CLIENT_LIST"):
                window = scope._window(wid)
                if scope._pid(window) != editor["pid"]:
                    continue
                if window.get_attributes().map_state == X.IsViewable:
                    assert _process_identity(editor["pid"]) == editor
                    assert in_launch_session(Launch(**launch), editor)
                    print("PASS: controller and worker gone, same xedit process and window alive")
                    return
        raise AssertionError("No surviving visible editor")
    finally:
        connection.close()


if __name__ == "__main__":
    if (
        not __debug__
        or not os.getuid()
        or sys.argv[1:2] not in (["--disposable-vm"], ["--controller"])
    ):
        raise SystemExit("Requires explicit --disposable-vm and a non-root lab login")
    subprocess.run(["/usr/bin/systemd-detect-virt", "--vm", "--quiet"], check=True)
    if sys.argv[1] == "--controller":
        controller(*sys.argv[2:])
    else:
        proof()
