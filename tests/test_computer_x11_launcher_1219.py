"""Headless X11 launcher coverage: registration bytes are real, effects are not."""

import errno
import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.computer.runtime import x11_launcher as launcher

EDITOR = "org.x.editor.desktop"
KRITA = "org.kde.krita.desktop"
UID, GID = 4123, 4124
SESSION_REFUSAL = "desktop_session_unverified"
USER_REFUSAL = "desktop_session_user_mismatch"
CONFIG = {"display_name": ":918", "xauthority": ""}


def _record(**changes):
    props = {
        "Id": "c2",
        "User": str(UID),
        "Display": CONFIG["display_name"],
        "Seat": "seat0",
        "Type": "x11",
        "Class": "user",
        "Remote": "no",
        "Active": "yes",
    }
    props.update(changes)
    return "\n".join(f"{key}={value}" for key, value in props.items() if value is not None) + "\n"


def _registration(path, exec_line, settings=""):
    path.write_text(f"[Desktop Entry]\nType=Application\nExec={exec_line}\n{settings}")


def _stat(mode, *, uid=0, gid=0, dev=5, ino=7):
    return SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=gid, st_dev=dev, st_ino=ino)


@pytest.fixture(autouse=True)
def subprocess_boundary(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("launcher test crossed the subprocess boundary without a stub")

    api = SimpleNamespace(
        run=Mock(side_effect=forbidden),
        Popen=Mock(side_effect=forbidden),
        DEVNULL=subprocess.DEVNULL,
        PIPE=subprocess.PIPE,
        SubprocessError=subprocess.SubprocessError,
    )
    monkeypatch.setattr(launcher, "subprocess", api)
    return api


@pytest.fixture
def install(tmp_path, monkeypatch):
    """Use real file bytes and dirfd traversal with synthetic native metadata."""
    info, xattrs = {}, {}

    class FixturePath(type(tmp_path)):
        def lstat(self):
            if self in info:
                return info[self]
            if self in tmp_path.parents:
                return _stat(stat.S_IFDIR | 0o755)
            assert self == tmp_path or tmp_path in self.parents, self
            actual = super().lstat()
            return _stat(
                actual.st_mode, uid=UID if self == home else 0, dev=actual.st_dev, ino=actual.st_ino
            )

    home, system, local, binaries = (
        FixturePath(tmp_path / name)
        for name in (
            "home",
            "system",
            "local",
            "binaries",
        )
    )
    for directory in (home, system, local, binaries):
        directory.mkdir(mode=0o755)
    editor, krita, bundle, window, wrapper, logind = (
        binaries / name
        for name in (
            "xed",
            "krita",
            "AppRun",
            "bundle-krita",
            "krita-launcher",
            "loginctl",
        )
    )
    for exe in (editor, krita, bundle, window, logind):
        exe.write_bytes(b"\x7fELFtest fixture, not an executable")
        exe.chmod(0o755)
    wrapper.write_text("not a native program")
    wrapper.chmod(0o755)
    bundle.chmod(0o775)
    apps = {
        EDITOR: replace(launcher._APPS[EDITOR], executable=editor),
        KRITA: replace(launcher._APPS[KRITA], executable=krita),
    }
    local_apps = {
        KRITA: replace(
            launcher._LOCAL_APPS[KRITA],
            executable=bundle,
            window_paths=(window,),
            registered_launcher=wrapper,
        ),
    }
    for desktop_id, app in apps.items():
        _registration(system / desktop_id, app.desktop_exec)
    account = SimpleNamespace(pw_uid=UID, pw_gid=GID, pw_dir=str(home), pw_name="fixture")

    def getxattr(path, name, *, follow_symlinks):
        assert not follow_symlinks
        value = xattrs.get((path, name), OSError(errno.ENODATA, "fixture"))
        if isinstance(value, OSError):
            raise value
        return value

    def getpwuid(uid):
        if uid != UID:
            raise KeyError(uid)
        return account

    monkeypatch.setattr(launcher, "Path", FixturePath)
    monkeypatch.setattr(launcher, "_APPLICATIONS", system)
    monkeypatch.setattr(launcher, "_LOCAL_APPLICATIONS", local)
    monkeypatch.setattr(launcher, "_APPS", apps)
    monkeypatch.setattr(launcher, "_LOCAL_APPS", local_apps)
    monkeypatch.setattr(launcher, "_LOGINCTL", logind)
    api = SimpleNamespace(**vars(os))
    api.getxattr = getxattr
    api.geteuid = lambda: UID
    api.getresuid = lambda: (UID,) * 3
    api.getresgid = lambda: (GID,) * 3
    api.getgroups = lambda: [GID, 49]
    api.getgrouplist = lambda name, gid: [gid, 49]
    api.fstat = lambda fd: _stat(os.fstat(fd).st_mode, uid=UID)
    monkeypatch.setattr(launcher, "os", api)
    monkeypatch.setattr(launcher, "pwd", SimpleNamespace(getpwuid=getpwuid))
    return SimpleNamespace(
        home=home,
        system=system,
        local=local,
        binaries=binaries,
        info=info,
        apps=apps,
        local_apps=local_apps,
        xattrs=xattrs,
        account=account,
        logind=logind,
    )


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"display_name": "remote:918"}, "explicit_local_display_required"),
        ({"display_name": 918}, "explicit_local_display_required"),
        ({"xauthority": None}, "explicit_authority_path_required"),
        ({"xauthority": "relative/auth"}, "explicit_authority_path_required"),
        ({"xauthority": "/path/with\x00control"}, "explicit_authority_path_required"),
    ],
)
def test_catalog_launch_and_session_disallow_implicit_or_remote_attachment(change, error):
    config = {**CONFIG, **change}
    with pytest.raises(launcher.LauncherError, match=f"^{error}$"):
        launcher.available_apps(config)
    with pytest.raises(launcher.LauncherError, match=f"^{error}$"):
        launcher.session_uid(config)
    with pytest.raises(launcher.LauncherError, match=f"^{error}$"):
        launcher.launch(config, EDITOR, before_effect=Mock(side_effect=AssertionError))


def test_filesystem_catalog_honors_shadows_without_reading_user_entries(install, monkeypatch):
    assert launcher.available_apps(CONFIG) == {EDITOR: ("xed",), KRITA: ("krita",)}
    user = install.home / ".local/share/applications"
    user.mkdir(parents=True)
    (user / EDITOR).symlink_to(user / "missing")
    (install.local / KRITA).write_text("unexpected local registration")
    assert launcher.available_apps(CONFIG) == {}
    monkeypatch.setenv("XDG_DATA_HOME", str(install.home / "other-data-location"))
    _registration(
        install.local / KRITA, install.local_apps[KRITA].desktop_exec, "TryExec=krita-launcher\n"
    )
    assert launcher.available_apps(CONFIG) == {KRITA: ("bundle-krita",)}
    launcher.os.geteuid = lambda: 0
    assert launcher.available_apps(CONFIG) == {EDITOR: ("xed",), KRITA: ("bundle-krita",)}
    assert launcher.available_apps({**CONFIG, "session_uid": UID}) == {KRITA: ("bundle-krita",)}


def test_unverifiable_account_or_home_does_not_fall_back_to_system(install):
    for uid in (True, 0, UID + 1, 2**32 - 1):
        assert launcher.available_apps({**CONFIG, "session_uid": uid}) == {}
    launcher.os.geteuid = lambda: 0
    scoped = {**CONFIG, "session_uid": UID}
    assert launcher.available_apps({**scoped, "session_uid": UID + 1}) == {}
    for home in ("relative", f"{install.home}/../home"):
        install.account.pw_dir = home
        assert launcher.available_apps(scoped) == {}
    install.account.pw_dir = str(install.home)
    install.info[install.home] = _stat(stat.S_IFDIR | 0o700)
    assert launcher.available_apps(scoped) == {}
    del install.info[install.home]
    (install.home / ".local").symlink_to(install.system, target_is_directory=True)
    assert launcher.available_apps(scoped) == {}
    (install.home / ".local").unlink()
    launcher.os.fstat = lambda fd: _stat(stat.S_IFDIR | 0o700)
    assert launcher.available_apps(scoped) == {}


def test_unreadable_local_entry_still_masks_system_registration(install, monkeypatch):
    original = launcher.os.stat

    def inaccessible(path, **kwargs):
        if path == install.local / EDITOR:
            raise PermissionError(errno.EACCES, "fixture")
        return original(path, **kwargs)

    monkeypatch.setattr(launcher.os, "stat", inaccessible)
    assert launcher.available_apps(CONFIG) == {KRITA: ("krita",)}


@pytest.mark.parametrize(
    "entry",
    [
        b"\n" * 65537,
        b"[Desktop Entry]\nType=Application\nExec=xed %U\nName=bad\x00name",
        b"[Desktop Entry]\nType=Application\nExec=xed %U\nName=bad\xffname",
        b"[Default]\nExec=xed %U\n",
        b"[DEFAULT]\nExec=xed %U\n[Desktop Entry]\nType=Application\n",
        b"[Desktop Entry]\nType=Link\nExec=xed %U\n",
        b"[Desktop Entry]\nType=Application\nExec=xed %U\nExec=xed %U\n",
        b"[Desktop Entry]\nType=Application\nExec=xed %U; other\n",
        b"[Desktop Entry]\nType=Application\nexec=xed %U\n",
        *(
            f"[Desktop Entry]\nType=Application\nExec=xed %U\n{key}=true\n".encode()
            for key in ("Hidden", "NoDisplay", "Terminal", "DBusActivatable")
        ),
        *(
            f"[Desktop Entry]\nType=Application\nExec=xed %U\n{key}=\n".encode()
            for key in ("Path", "OnlyShowIn", "NotShowIn")
        ),
        b"[Desktop Entry]\nType=Application\nExec=xed %U\nTryExec=another\n",
    ],
)
def test_unapproved_registration_bytes_remove_offer(install, entry):
    (install.system / EDITOR).write_bytes(entry)
    assert launcher.available_apps(CONFIG) == {KRITA: ("krita",)}


@pytest.mark.parametrize(
    "mode",
    [
        stat.S_IFLNK | 0o777,
        stat.S_IFREG | 0o777,
        stat.S_IFREG | 0o744,
        stat.S_IFREG | 0o4755,
        stat.S_IFREG | 0o2755,
    ],
)
def test_untrusted_native_executable_removes_offer(install, mode):
    install.info[install.binaries / "xed"] = _stat(mode)
    assert launcher.available_apps(CONFIG) == {KRITA: ("krita",)}


def test_executable_requires_trusted_ancestor_elf_and_no_file_capabilities(install):
    binary = install.binaries / "xed"
    install.info[install.binaries] = _stat(stat.S_IFDIR | 0o775)
    assert launcher.available_apps(CONFIG) == {}
    del install.info[install.binaries]
    binary.write_bytes(b"no ELF")
    assert launcher.available_apps(CONFIG) == {KRITA: ("krita",)}
    binary.write_bytes(b"\x7fELFfixture")
    key = binary, "security.capability"
    for xattr in (b"capability", PermissionError(errno.EACCES, "fixture")):
        install.xattrs[key] = xattr
        assert launcher.available_apps(CONFIG) == {KRITA: ("krita",)}
    for xattr in (OSError(errno.ENOTSUP, "fixture"), b""):
        install.xattrs[key] = xattr
        assert launcher.available_apps(CONFIG)[EDITOR] == ("xed",)


def test_local_bundle_exception_is_narrow_and_wrapper_is_never_a_window(install):
    app = install.local_apps[KRITA]
    _registration(install.local / KRITA, app.desktop_exec)
    assert launcher.available_apps(CONFIG)[KRITA] == ("bundle-krita",)
    info = app.registered_launcher.stat()
    assert not launcher.matches_window(
        KRITA,
        {
            "exe": str(app.registered_launcher),
            "exe_identity": [info.st_dev, info.st_ino],
            "trusted_executable": True,
        },
    )
    install.xattrs[app.executable, "system.posix_acl_access"] = b"ACL"
    assert KRITA not in launcher.available_apps(CONFIG)
    install.xattrs.clear()
    install.info[app.executable] = _stat(stat.S_IFREG | 0o775, gid=GID)
    assert KRITA not in launcher.available_apps(CONFIG)
    del install.info[app.executable]
    app.window_paths[0].unlink()
    assert KRITA not in launcher.available_apps(CONFIG)


def test_window_match_requires_exact_trusted_native_path_and_inode(install):
    exe = install.binaries / "xed"
    info = exe.stat()
    identity = [info.st_dev, info.st_ino]
    proof = {"exe": str(exe), "exe_identity": identity, "trusted_executable": True}
    assert launcher.matches_window(EDITOR, proof)
    assert launcher.matches_window(EDITOR, {**proof, "exe_identity": tuple(identity)})
    for change in (
        {"exe": "/other/path/xed"},
        {"exe_identity": [info.st_dev, info.st_ino + 1]},
        {"exe_identity": [True, info.st_ino]},
        {"exe_identity": str(identity)},
        {"exe_identity": identity[:1]},
        {"trusted_executable": 1},
        {"script_identity": {}},
    ):
        assert not launcher.matches_window(EDITOR, {**proof, **change})
    assert not launcher.matches_window(EDITOR, None)
    assert not launcher.matches_window("other.desktop", proof)
    (install.local / EDITOR).symlink_to(install.local / "missing")
    assert not launcher.matches_window(EDITOR, proof)
    (install.local / EDITOR).unlink()
    exe.unlink()
    assert not launcher.matches_window(EDITOR, proof)


def test_logind_lists_then_verifies_every_session_with_fixed_environment(
    install, subprocess_boundary
):
    command = subprocess_boundary.run
    command.side_effect = [
        SimpleNamespace(stdout=b"c1 4123 fixture -\nc2 4123 fixture seat0\n"),
        SimpleNamespace(
            stdout=(
                _record(Id="c1", Display=None, Seat=None, Type="tty") + "\n" + _record()
            ).encode()
        ),
    ]
    assert launcher.session_uid(CONFIG) == UID
    first, second = [call.args[0] for call in command.call_args_list]
    prefix = [str(install.logind), "--no-pager", "--no-ask-password"]
    assert first == [*prefix, "--full", "--no-legend", "list-sessions"]
    assert second == [
        *prefix,
        "--all",
        "--property=Id",
        "--property=User",
        "--property=Display",
        "--property=Seat",
        "--property=Type",
        "--property=Class",
        "--property=Remote",
        "--property=Active",
        "show-session",
        "c1",
        "c2",
    ]
    for call in command.call_args_list:
        assert call.kwargs == {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            "check": True,
            "timeout": 1.0,
            "cwd": "/",
            "env": {"PATH": "/usr/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        }


@pytest.mark.parametrize(
    "listing",
    [
        b"\n",
        b"c2\nc2\n",
        b"--help\n",
        b"self\n",
        b"auto\n",
        b"\xff",
        b"x" * 65537,
        b"\n".join(f"c{i}".encode() for i in range(65)),
        subprocess.TimeoutExpired(cmd="private-test-command", timeout=1),
    ],
)
def test_invalid_logind_list_never_reaches_show_session(install, subprocess_boundary, listing):
    command = subprocess_boundary.run
    command.side_effect = [
        listing if isinstance(listing, Exception) else SimpleNamespace(stdout=listing)
    ]
    with pytest.raises(launcher.LauncherError, match=f"^{SESSION_REFUSAL}$"):
        launcher.session_uid(CONFIG)
    assert command.call_count == 1


@pytest.mark.parametrize(
    ("ids", "details"),
    [
        ("c2", _record() + "Private=not-an-expected-field\n"),
        ("c2", _record() + "Active=yes\n"),
        ("c2", _record() + "not-a-property\n"),
        ("c2", _record(User=None)),
        ("c2", _record(User="0001")),
        ("c2", _record(User="0")),
        ("c2", _record(User=str(2**32 - 1))),
        ("c2", _record(Id="c3")),
        ("c2\nc3", _record()),
        ("c2", _record(Display=":919")),
        ("c2\nc3", _record() + "\n" + _record(Id="c3", User="9999")),
        ("c2", _record(Type="wayland")),
        ("c2", _record(Class="greeter")),
        ("c2", _record(Remote="yes")),
        ("c2", _record(Active="no")),
        ("c2", _record(Seat=None)),
        ("c2\nc3", _record() + "\n" + _record(Id="c3", Type="wayland", Display=None)),
        ("c2\nc3", _record() + "\n" + _record(Id="c3", Type="tty", Display=":919")),
    ],
)
def test_session_uid_requires_one_unambiguous_active_local_x11_user(
    install,
    subprocess_boundary,
    ids,
    details,
):
    subprocess_boundary.run.side_effect = [
        SimpleNamespace(stdout=ids.encode()),
        SimpleNamespace(stdout=details.encode()),
    ]
    with pytest.raises(launcher.LauncherError, match=f"^{SESSION_REFUSAL}$"):
        launcher.session_uid(CONFIG)


@pytest.fixture
def launcher_session(install, subprocess_boundary):
    subprocess_boundary.run.side_effect = lambda argv, **kwargs: SimpleNamespace(
        stdout=b"c2\n" if "list-sessions" in argv else _record().encode(),
    )
    runtime = Path(f"/run/user/{UID}")
    install.info[Path("/run")] = _stat(stat.S_IFDIR | 0o755)
    install.info[Path("/run/user")] = _stat(stat.S_IFDIR | 0o755)
    install.info[runtime] = _stat(stat.S_IFDIR | 0o700, uid=UID)
    install.info[runtime / "bus"] = _stat(stat.S_IFSOCK | 0o600, uid=UID)
    install.info[Path("/authority-fixture")] = _stat(stat.S_IFREG | 0o600, uid=UID)
    install.spawn = subprocess_boundary.Popen
    return install


@pytest.mark.parametrize("root_worker", [False, True])
def test_launch_dispatches_one_fixed_argv_in_clean_environment_after_guard(
    launcher_session,
    monkeypatch,
    root_worker,
):
    fixture = launcher_session
    stage = []
    fixture.spawn.side_effect = lambda *args, **kwargs: stage.append("spawn")
    monkeypatch.setenv("LD_PRELOAD", "ambient-hook")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "ambient-bus")
    if root_worker:
        launcher.os.getresuid = lambda: (0, 0, 0)
        app = fixture.local_apps[KRITA]
        _registration(fixture.local / KRITA, app.desktop_exec)
        config = {**CONFIG, "xauthority": "/authority-fixture", "session_uid": UID}
        launcher.launch(
            config, KRITA, expected_uid=UID, before_effect=lambda: stage.append("guard")
        )
        identity = {"user": UID, "group": GID, "extra_groups": [GID, 49]}
        variables = dict(app.environment)
    else:
        app = fixture.apps[EDITOR]
        config = CONFIG
        launcher.launch(config, EDITOR, before_effect=lambda: stage.append("guard"))
        identity, variables = {}, {}
    assert stage == ["guard", "spawn"]
    fixture.spawn.assert_called_once_with(
        [str(app.executable)],
        cwd="/",
        env={
            "PATH": "/usr/bin",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HOME": str(fixture.home),
            "USER": "fixture",
            "LOGNAME": "fixture",
            "DISPLAY": CONFIG["display_name"],
            "XAUTHORITY": config["xauthority"] or "/dev/null",
            "XDG_RUNTIME_DIR": f"/run/user/{UID}",
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{UID}/bus",
            "XDG_DATA_HOME": str(fixture.home / ".local/share"),
            "XDG_DATA_DIRS": "/usr/local/share:/usr/share",
            "XDG_SESSION_TYPE": "x11",
            "GDK_BACKEND": "x11",
            "QT_QPA_PLATFORM": "xcb",
            **variables,
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
        shell=False,
        umask=0o077,
        **identity,
    )


@pytest.mark.parametrize(
    ("problem", "error"),
    [
        ("unknown-id", "desktop_app_not_available"),
        ("driver-uid", USER_REFUSAL),
        ("config-uid", USER_REFUSAL),
        ("mixed-uids", USER_REFUSAL),
        ("account-missing", "desktop_session_entries_unverified"),
        ("user-shadow", "desktop_app_not_available"),
        ("root-group", USER_REFUSAL),
        ("extra-group", USER_REFUSAL),
        ("mixed-gids", USER_REFUSAL),
        ("runtime-mode", "desktop_session_bus_unverified"),
        ("bus-mode", "desktop_session_bus_unverified"),
        ("authority-mode", "desktop_authority_unverified"),
        ("no-authority-file", "desktop_session_environment_unverified"),
    ],
)
def test_launch_refuses_before_effect_on_identity_and_installation_failures(
    launcher_session,
    problem,
    error,
):
    fixture = launcher_session
    config = {**CONFIG, "xauthority": "/authority-fixture"}
    desktop_id, expected_uid = EDITOR, UID
    if problem == "unknown-id":
        desktop_id = "unknown.desktop"
    elif problem == "driver-uid":
        expected_uid += 1
    elif problem == "config-uid":
        config["session_uid"] = str(UID)
    elif problem == "mixed-uids":
        launcher.os.getresuid = lambda: (UID, 0, UID)
    elif problem == "account-missing":
        getpwuid = launcher.pwd.getpwuid
        launcher.pwd.getpwuid = lambda uid: getpwuid(uid + 1)
    elif problem == "user-shadow":
        user_dir = fixture.home / ".local/share/applications"
        user_dir.mkdir(parents=True)
        (user_dir / EDITOR).touch()
    elif problem == "root-group":
        launcher.os.getgrouplist = lambda name, gid: [gid, 0]
    elif problem == "extra-group":
        launcher.os.getgroups = lambda: [GID, 99]
    elif problem == "mixed-gids":
        launcher.os.getresgid = lambda: (GID, GID, 0)
    elif problem == "runtime-mode":
        fixture.info[Path(f"/run/user/{UID}")] = _stat(stat.S_IFDIR | 0o755, uid=UID)
    elif problem == "bus-mode":
        fixture.info[Path(f"/run/user/{UID}/bus")] = _stat(stat.S_IFREG | 0o600, uid=UID)
    elif problem == "authority-mode":
        fixture.info[Path(config["xauthority"])] = _stat(stat.S_IFREG | 0o622, uid=UID)
    elif problem == "no-authority-file":
        config["xauthority"] = str(fixture.home / "no-file")
    guard = Mock()
    with pytest.raises(launcher.LauncherError, match=f"^{error}$"):
        launcher.launch(config, desktop_id, expected_uid=expected_uid, before_effect=guard)
    guard.assert_not_called()
    fixture.spawn.assert_not_called()


def test_launch_guard_can_refuse_and_spawn_failure_is_redacted_without_retry(launcher_session):
    fixture = launcher_session
    guard = Mock(side_effect=RuntimeError("target_changed"))
    with pytest.raises(RuntimeError, match="^target_changed$"):
        launcher.launch(CONFIG, EDITOR, before_effect=guard)
    guard.assert_called_once_with()
    fixture.spawn.assert_not_called()
    guard.reset_mock(side_effect=True)
    fixture.spawn.side_effect = OSError("native error with private contents")
    with pytest.raises(launcher.LauncherError, match="^desktop_app_dispatch_failed$") as exc:
        launcher.launch(CONFIG, EDITOR, before_effect=guard)
    assert exc.value.__suppress_context__
    guard.assert_called_once_with()
    assert fixture.spawn.call_count == 1
