"""Headless X11 launcher coverage: registration bytes are real, effects are not."""

import errno
import io
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.computer.runtime import x11_launcher as launcher

EDITOR = "org.example.Editor.desktop"
PAINT = "Example-Paint.desktop"
PAINT_ONLY = {PAINT: ("examplepaint",)}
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
    # A developer's collaborative umask must not manufacture an untrusted entry.
    path.chmod(0o644)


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
    editor, paint, wrapper, logind = (
        binaries / name for name in ("editor", "paint", "wrapper", "loginctl")
    )
    runner, env, python = (binaries / name for name in ("systemd-run", "env", "python3"))
    for exe in (editor, paint, logind, runner, env, python):
        exe.write_bytes(b"\x7fELFtest fixture, not an executable")
        exe.chmod(0o755)
    wrapper.write_text("#!/bin/sh\nexit 1\n")
    wrapper.chmod(0o755)
    _registration(system / EDITOR, "editor %U")
    _registration(system / PAINT, "paint %F", "StartupWMClass=ExamplePaint\n")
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
    monkeypatch.setattr(launcher, "_SYSTEM_PATH", (binaries,))
    monkeypatch.setattr(launcher, "_LOGINCTL", logind)
    monkeypatch.setattr(launcher, "_SYSTEMD_RUN", runner)
    monkeypatch.setattr(launcher, "_ENV_PROGRAM", env)
    monkeypatch.setattr(launcher, "_PYTHON", python)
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
        editor=editor,
        wrapper=wrapper,
        xattrs=xattrs,
        account=account,
        logind=logind,
        runner=runner,
        env=env,
        python=python,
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
    assert launcher.available_apps(CONFIG) == {
        EDITOR: ("editor", "org.example.editor"),
        **PAINT_ONLY,
    }
    user = install.home / ".local/share/applications"
    user.mkdir(parents=True)
    (user / EDITOR).symlink_to(user / "missing")
    (install.local / PAINT).write_text("unexpected local registration")
    assert launcher.available_apps(CONFIG) == {}
    monkeypatch.setenv("XDG_DATA_HOME", str(install.home / "other-data-location"))
    _registration(install.local / PAINT, "wrapper %f", "TryExec=paint\n")
    paint = {PAINT: ("wrapper", "example-paint")}
    assert launcher.available_apps(CONFIG) == paint
    launcher.os.geteuid = lambda: 0
    assert launcher.available_apps(CONFIG) == {EDITOR: ("editor", "org.example.editor"), **paint}
    assert launcher.available_apps({**CONFIG, "session_uid": UID}) == paint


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


def test_untrusted_or_broken_local_entry_still_masks_system_registration(install):
    path = install.local / EDITOR
    path.symlink_to("missing")
    assert launcher.available_apps(CONFIG) == PAINT_ONLY
    path.unlink()
    _registration(path, "editor")
    install.info[path] = _stat(stat.S_IFREG | 0o644, uid=UID)
    assert launcher.available_apps(CONFIG) == PAINT_ONLY
    install.info[path] = _stat(stat.S_IFREG | 0o664)
    assert launcher.available_apps(CONFIG) == PAINT_ONLY


def test_nested_ids_and_nonunique_layer_collisions_also_mask(install):
    folder = install.system / "Example"
    folder.mkdir(mode=0o755)
    _registration(folder / "Paint.desktop", "editor")
    assert PAINT not in launcher.available_apps(CONFIG)
    (install.system / PAINT).unlink()
    assert launcher.available_apps(CONFIG)[PAINT] == ("editor", "example-paint")
    user = install.home / ".local/share/applications/Example"
    user.mkdir(parents=True)
    os.mkfifo(user / "Paint.desktop")
    assert PAINT not in launcher.available_apps(CONFIG)
    (user / "Paint.desktop").unlink()
    user.rmdir()
    user.symlink_to(install.system, target_is_directory=True)
    assert PAINT not in launcher.available_apps(CONFIG)


def test_catalog_bounded_and_restricted_to_actionable_desktop_ids(install, monkeypatch):
    for name in (
        ".hidden.desktop",
        "trailing.desktop ",
        "unusable app.desktop",
        "x" * 112 + ".desktop",
    ):
        _registration(install.system / name, "editor")
    assert set(launcher.available_apps(CONFIG)) == {EDITOR, PAINT}
    monkeypatch.setattr(launcher, "_MAX_ENTRIES", 1)
    assert not launcher.available_apps(CONFIG)


@pytest.mark.parametrize(
    "entry",
    [
        b"\n" * 65537,
        b"[Desktop Entry]\nType=Application\nExec=editor %U\nName=bad\x00name",
        b"[Desktop Entry]\nType=Application\nExec=editor %U\nName=bad\xffname",
        b"[Default]\nExec=editor %U\n",
        b"[DEFAULT]\nExec=editor %U\n[Desktop Entry]\nType=Application\n",
        b"[Desktop Entry]\nType=Link\nExec=editor %U\n",
        b"[Desktop Entry]\nType=Application\nExec=editor %U\nExec=editor %U\n",
        b"[Desktop Entry]\nType=Application\nExec=editor %U; other\n",
        b"[Desktop Entry]\nType=Application\nexec=editor %U\n",
        *(
            f"[Desktop Entry]\nType=Application\nExec=editor %U\n{key}=true\n".encode()
            for key in ("Hidden", "NoDisplay", "Terminal")
        ),
        *(
            f"[Desktop Entry]\nType=Application\nExec=editor %U\n{setting}\n".encode()
            for setting in (
                "Path=/tmp",
                "OnlyShowIn=Example;",
                "NotShowIn=Example;",
                "Categories=System;TerminalEmulator;",
                "TryExec=another",
                "TryExec=paint --new",
                "TryExec=paint %u",
            )
        ),
    ],
)
def test_unapproved_registration_bytes_remove_offer(install, entry):
    (install.system / EDITOR).write_bytes(entry)
    assert launcher.available_apps(CONFIG) == PAINT_ONLY


@pytest.mark.parametrize(
    "command",
    [
        "",
        "missing",
        "./editor",
        "../editor",
        "dir/editor",
        "editor %U --new",
        "editor --new %i %F",
        "editor --file=%f",
        "editor --new %U %u",
        "editor %F %U",
        "editor %z",
        "editor %i",
        "editor %c",
        "editor %k",
        "editor %%",
        "editor %ufile",
        "editor%f",
        "editor '%f'",
        'editor "%u"',
        'editor "two words" %F',
        "editor 'literal'",
        r"editor two\ words",
        "editor --new\n  --continued",
        'sh -c "editor"',
        "sh -c editor",
        "editor | paint",
        "editor;paint",
        "`editor`",
        "$(editor)",
        "editor $HOME",
        "A=B editor",
        "editor A=B %U",
        "env editor %U",
        "env A=B editor",
        '"{bin}/env" -- editor',
        "environment-alias editor",
    ],
)
def test_unsupported_exec_never_offered_or_dispatched(launcher_session, command):
    install = launcher_session
    # Real candidates ensure wrappers aren't rejected merely for being absent.
    (install.binaries / "sh").hardlink_to(install.editor)
    (install.binaries / "environment-alias").symlink_to("env")
    _registration(install.system / EDITOR, command.format(bin=install.binaries))
    assert launcher.available_apps(CONFIG) == PAINT_ONLY
    guard = Mock()
    with pytest.raises(launcher.LauncherError, match="^desktop_app_not_available$"):
        launcher.launch(CONFIG, EDITOR, before_effect=guard)
    guard.assert_not_called()
    install.spawn.assert_not_called()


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
    install.info[install.editor] = _stat(mode)
    assert launcher.available_apps(CONFIG) == PAINT_ONLY


def test_executable_requires_trusted_ancestor_format_and_no_file_capabilities(install):
    binary = install.editor
    install.info[install.binaries] = _stat(stat.S_IFDIR | 0o775)
    assert launcher.available_apps(CONFIG) == {}
    del install.info[install.binaries]
    binary.write_bytes(b"no ELF")
    assert launcher.available_apps(CONFIG) == PAINT_ONLY
    binary.write_bytes(b"\x7fELFfixture")
    key = binary, "security.capability"
    for xattr in (b"capability", PermissionError(errno.EACCES, "fixture")):
        install.xattrs[key] = xattr
        assert launcher.available_apps(CONFIG) == PAINT_ONLY
    for xattr in (OSError(errno.ENOTSUP, "fixture"), b""):
        install.xattrs[key] = xattr
        assert launcher.available_apps(CONFIG)[EDITOR] == ("editor", "org.example.editor")


def test_symlinks_must_be_trusted_all_the_way_through(install):
    link = install.binaries / "alias"
    link.symlink_to(install.wrapper)
    _registration(install.system / EDITOR, "alias %F")
    assert launcher.available_apps(CONFIG)[EDITOR][0] == "alias"
    install.info[install.wrapper] = _stat(stat.S_IFREG | 0o775)
    assert launcher.available_apps(CONFIG) == PAINT_ONLY
    del install.info[install.wrapper]
    link.unlink()
    (install.home / "middle").symlink_to(install.wrapper)
    link.symlink_to(install.home / "middle")
    assert launcher.available_apps(CONFIG) == PAINT_ONLY
    link.unlink()
    link.symlink_to("alias")
    assert launcher.available_apps(CONFIG) == PAINT_ONLY


def test_first_path_match_is_decisive_and_ambient_path_is_never_used(install, monkeypatch):
    monkeypatch.setenv("PATH", str(install.home))
    _registration(install.system / EDITOR, "editor")
    (install.home / "editor").touch()
    assert EDITOR in launcher.available_apps(CONFIG)
    monkeypatch.setattr(launcher, "_SYSTEM_PATH", (install.home, install.binaries))
    assert EDITOR not in launcher.available_apps(CONFIG)


def test_launch_matches_xres_ticks_and_exact_user_service_not_helper_pid(monkeypatch, tmp_path):
    monkeypatch.setattr(
        launcher, "Path", lambda value: tmp_path if value == "/proc" else pytest.fail()
    )
    group = "/user.slice/user-4123.slice/user@4123.service/app.slice/odin-editor-fixture.service"
    launched = launcher.Launch(group, "fixture", ())
    process = {"pid": 123, "start_ticks": 99}
    proc = tmp_path / "123"
    proc.mkdir()
    assert not launcher.in_launch_session(launched, process)
    (proc / "stat").write_bytes(b"123 (name ) with spaces) S 111 88 77 " + b"0 " * 15 + b"99\n")
    for wrong in ("/system.slice/odin.service", group + "-other", group.replace("4123", "4124")):
        (proc / "cgroup").write_text(f"0::{wrong}\n")
        assert not launcher.in_launch_session(launched, process)
    (proc / "cgroup").write_text(f"0::{group}\n")
    assert launcher.in_launch_session(launched, process)
    assert not launcher.in_launch_session(launched, {**process, "start_ticks": 100})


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
    install.spawn = Mock()

    def run(argv, **kwargs):
        if argv[0] == str(install.logind):
            output = b"c2\n" if "list-sessions" in argv else _record().encode()
            return SimpleNamespace(stdout=output)
        assert argv[0] == str(install.runner)
        return install.spawn(argv, **kwargs)

    subprocess_boundary.run.side_effect = run
    runtime = Path(f"/run/user/{UID}")
    install.info[Path("/run")] = _stat(stat.S_IFDIR | 0o755)
    install.info[Path("/run/user")] = _stat(stat.S_IFDIR | 0o755)
    install.info[runtime] = _stat(stat.S_IFDIR | 0o700, uid=UID)
    install.info[runtime / "bus"] = _stat(stat.S_IFSOCK | 0o600, uid=UID)
    install.info[Path("/authority-fixture")] = _stat(stat.S_IFREG | 0o600, uid=UID)
    return install


@pytest.mark.parametrize("program", ["runner", "python", "env"])
def test_untrusted_service_helper_refused_before_guard(launcher_session, program):
    fixture = launcher_session
    fixture.info[getattr(fixture, program)] = _stat(stat.S_IFREG | 0o775)
    guard = Mock()
    with pytest.raises(launcher.LauncherError, match="^desktop_session_environment_unverified$"):
        launcher.launch(CONFIG, EDITOR, before_effect=guard)
    guard.assert_not_called()
    fixture.spawn.assert_not_called()


@pytest.mark.parametrize("problem", [None, "uid", "odin", "different-unit", "exec"])
def test_service_waits_for_editor_exec_only_inside_its_user_cgroup(launcher_session, problem):
    fixture = launcher_session
    _registration(fixture.system / EDITOR, "editor --mode=page --zoom 2 %U")
    launched = launcher.launch(CONFIG, EDITOR, before_effect=Mock())
    argv = fixture.spawn.call_args.args[0]
    code = argv.index("-c") + 1
    group = launched.cgroup
    if problem == "odin":
        group = "/system.slice/odin.service"
    if problem == "different-unit":
        group += "-another"
    user = UID + 1 if problem == "uid" else UID
    # Exercise the actual fixed bootstrap, never open /proc or execute a program.
    with (
        patch.object(sys, "argv", ["-c", *argv[code + 1 :]]),
        patch.object(os, "getresuid", return_value=(user,) * 3),
        patch.object(subprocess, "Popen") as editor,
    ):
        files = {"open": Mock(return_value=io.StringIO(f"0::{group}\n"))}
        if problem in {"uid", "odin", "different-unit"}:
            with pytest.raises(SystemExit, match="^1$"):
                exec(argv[code], files)
            editor.assert_not_called()
            return
        if problem == "exec":
            editor.side_effect = PermissionError
            with pytest.raises(PermissionError):
                exec(argv[code], files)
        else:
            exec(argv[code], files)
        files["open"].assert_called_once_with("/proc/self/cgroup")
        editor.assert_called_once_with(
            [str(fixture.editor), "--mode=page", "--zoom", "2"],
            cwd="/",
            close_fds=True,
            start_new_session=True,
            umask=0o022,
        )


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
        executable = fixture.wrapper
        _registration(fixture.local / PAINT, f'"{executable}" %F', "StartupWMClass=CustomApp\n")
        config = {**CONFIG, "xauthority": "/authority-fixture", "session_uid": UID}
        launched = launcher.launch(
            config, PAINT, expected_uid=UID, before_effect=lambda: stage.append("guard")
        )
        identity = {"user": UID, "group": GID, "extra_groups": [GID, 49]}
        assert launched.classes == ("customapp",)
    else:
        executable = fixture.editor
        config = CONFIG
        launched = launcher.launch(config, EDITOR, before_effect=lambda: stage.append("guard"))
        identity = {}
        assert launched.classes == ("editor", "org.example.editor")
    assert launched.startup_id.startswith("odin-") and launched.startup_id.endswith("_TIME0")
    token = launched.startup_id.removeprefix("odin-").removesuffix("_TIME0")
    assert len(token) == 32 and int(token, 16) >= 0
    unit = f"odin-editor-{token}.service"
    assert launched.cgroup == f"/user.slice/user-{UID}.slice/user@{UID}.service/app.slice/{unit}"
    assert stage == ["guard", "spawn"]
    env = fixture.spawn.call_args.kwargs["env"]
    fixture.spawn.assert_called_once_with(
        [
            str(fixture.runner),
            "--user",
            "--quiet",
            "--no-ask-password",
            "--collect",
            "--description=Odin X11 application",
            f"--unit={unit}",
            "--slice=app.slice",
            "--service-type=forking",
            "--property=GuessMainPID=no",
            "--property=ExitType=cgroup",
            "--property=Restart=no",
            "--property=WorkingDirectory=/",
            "--property=UMask=0022",
            "--property=StandardInput=null",
            "--property=StandardOutput=null",
            "--property=StandardError=null",
            "--expand-environment=no",
            "--",
            str(fixture.env),
            "-i",
            *(f"{k}={v}" for k, v in env.items()),
            str(fixture.python),
            "-I",
            "-S",
            "-c",
            launcher._SERVICE_START,
            str(UID),
            launched.cgroup,
            str(executable),
        ],
        check=True,
        timeout=2.0,
        cwd="/",
        env={
            "PATH": str(fixture.binaries),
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
            "DESKTOP_STARTUP_ID": launched.startup_id,
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
        shell=False,
        umask=0o022,
        **identity,
    )


@pytest.mark.parametrize(
    ("command", "arguments"),
    [
        ("editor --calc %U", ["--calc"]),
        ("editor --new", ["--new"]),
        ('"editor" --mode=page\t  --zoom 2 %f', ["--mode=page", "--zoom", "2"]),
    ],
)
def test_dispatch_preserves_literal_arguments(launcher_session, command, arguments):
    fixture = launcher_session
    _registration(fixture.system / EDITOR, command)
    assert launcher.available_apps(CONFIG)[EDITOR] == ("editor", "org.example.editor")
    fixture.spawn.side_effect = None
    launcher.launch(CONFIG, EDITOR, before_effect=lambda: None)
    assert fixture.spawn.call_count == 1
    argv = fixture.spawn.call_args.args[0]
    assert argv[argv.index(launcher._SERVICE_START) + 3 :] == [str(fixture.editor), *arguments]
    assert fixture.spawn.call_args.kwargs["shell"] is False


@pytest.mark.parametrize("field", ["", " %u", " %U", " %f", " %F"])
def test_new_registration_dispatches_only_the_program_even_with_actions(launcher_session, field):
    fixture = launcher_session
    executable = fixture.binaries / "New Application"
    executable.symlink_to("wrapper")
    app = "new-app.desktop"
    _registration(
        fixture.local / app,
        f'"{executable}"{field}',
        "TryExec=wrapper\n[Desktop Action Edit]\nExec=editor --edit\n",
    )
    assert app in launcher.available_apps(CONFIG)
    fixture.spawn.side_effect = None
    launcher.launch(CONFIG, app, before_effect=lambda: None)
    assert fixture.spawn.call_count == 1
    argv = fixture.spawn.call_args.args[0]
    assert argv[argv.index(launcher._SERVICE_START) + 3 :] == [str(executable)]
    assert fixture.spawn.call_args.kwargs["shell"] is False


@pytest.mark.parametrize("bad", [None, "../foo.desktop", "A.desktop\n", "A.desktop --launch"])
def test_invalid_id_never_probes_session_or_dispatches(subprocess_boundary, bad):
    with pytest.raises(launcher.LauncherError, match="^desktop_app_not_available$"):
        launcher.launch(CONFIG, bad, before_effect=Mock(side_effect=AssertionError))
    subprocess_boundary.run.assert_not_called()
    subprocess_boundary.Popen.assert_not_called()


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


@pytest.mark.parametrize(
    "failure",
    [
        OSError("native error with private contents"),
        subprocess.CalledProcessError(1, "private user service"),
        subprocess.TimeoutExpired("private user service", 2),
    ],
)
def test_launch_guard_can_refuse_and_spawn_failure_is_redacted_without_retry(
    launcher_session, failure
):
    fixture = launcher_session
    guard = Mock(side_effect=RuntimeError("target_changed"))
    with pytest.raises(RuntimeError, match="^target_changed$"):
        launcher.launch(CONFIG, EDITOR, before_effect=guard)
    guard.assert_called_once_with()
    fixture.spawn.assert_not_called()
    guard.reset_mock(side_effect=True)
    fixture.spawn.side_effect = failure
    with pytest.raises(launcher.LauncherError, match="^desktop_app_dispatch_failed$") as exc:
        launcher.launch(CONFIG, EDITOR, before_effect=guard)
    assert exc.value.__suppress_context__
    guard.assert_called_once_with()
    assert fixture.spawn.call_count == 1
