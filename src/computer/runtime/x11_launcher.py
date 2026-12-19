"""Launch only installed, allowlisted applications on an attached local X11 session.

The caller owns authorization, effect accounting and all window/focus checks.
User entries can mask a system registration but never supply executable code.
"""

from __future__ import annotations

import configparser
import errno
import os
import pwd
import re
import stat
import subprocess
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TypedDict

_APPLICATIONS = Path("/usr/share/applications")
_LOCAL_APPLICATIONS = Path("/usr/local/share/applications")
_LOGINCTL = Path("/usr/bin/loginctl")
_KRITA_BUNDLE = Path("/opt/krita/krita-5.3.3-extracted")
_ENV = {"PATH": "/usr/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
_SESSION_KEYS = ("Id", "User", "Display", "Seat", "Type", "Class", "Remote", "Active")


class LauncherError(RuntimeError):
    """Static refusal or dispatch failure, without local credentials or paths."""


@dataclass(frozen=True)
class _App:
    desktop_exec: str
    executable: Path
    window_paths: tuple[Path, ...] = ()
    registered_launcher: Path | None = None
    environment: tuple[tuple[str, str], ...] = ()
    root_group_writable: bool = False

    @property
    def windows(self) -> tuple[Path, ...]:
        return self.window_paths or (self.executable,)


class _DesktopParser(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


class _ChildIdentity(TypedDict, total=False):
    user: int
    group: int
    extra_groups: list[int]


# Match the main Exec exactly; field codes stand for absent arguments and are
# never expanded. Calc here is GNOME Calculator; soffice.bin cannot distinguish
# LibreOffice Calc from Writer and the other LibreOffice applications. All IDs
# are flat and contain no hyphens, so a nested path cannot map to one of them.
_APPS = MappingProxyType(
    {
        "org.x.editor.desktop": _App("xed %U", Path("/usr/bin/xed")),
        "nemo.desktop": _App("nemo %U", Path("/usr/bin/nemo")),
        "org.kde.krita.desktop": _App("krita %F", Path("/usr/bin/krita")),
        "org.gnome.Calculator.desktop": _App(
            "gnome-calculator",
            Path("/usr/bin/gnome-calculator"),
        ),
        "org.inkscape.Inkscape.desktop": _App(
            "inkscape %F",
            Path("/usr/bin/inkscape"),
        ),
        # Mint's registered /usr/bin/firefox is a shell script that sets one
        # variable and execs the native program. Do that directly, without a shell.
        "firefox.desktop": _App(
            "firefox %u",
            Path("/usr/lib/firefox/firefox"),
            (Path("/usr/lib/firefox/firefox"), Path("/usr/lib/firefox/firefox-bin")),
            registered_launcher=Path("/usr/bin/firefox"),
            environment=(("MOZ_APP_LAUNCHER", "/usr/bin/firefox"), ("MOZ_ENABLE_WAYLAND", "0")),
        ),
    }
)

_LOCAL_APPS = MappingProxyType(
    {
        # Mint's installed local registration shadows the distro build. Preserve
        # the wrapper's fixed environment and invoke the native AppRun directly.
        # In this bundle AppRun is 0775 root:root; only this ELF may be group-writable.
        "org.kde.krita.desktop": _App(
            "/usr/local/bin/krita %F",
            _KRITA_BUNDLE / "AppRun",
            (_KRITA_BUNDLE / "usr/bin/krita",),
            registered_launcher=Path("/usr/local/bin/krita"),
            environment=(
                ("APPDIR", str(_KRITA_BUNDLE)),
                ("PYTHONHOME", str(_KRITA_BUNDLE / "usr")),
                ("FONTCONFIG_PATH", "/etc/fonts"),
            ),
            root_group_writable=True,
        ),
    }
)


def _root_owned(
    path: Path,
    *,
    directory: bool = False,
    root_group_writable: bool = False,
) -> os.stat_result:
    """No links or non-root-writable components in a system trust path."""
    for parent in reversed(path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise LauncherError("untrusted_system_path")
    info = path.lstat()
    check_type = stat.S_ISDIR if directory else stat.S_ISREG
    forbidden = 0o002 if root_group_writable and info.st_gid == 0 else 0o022
    if not check_type(info.st_mode) or info.st_uid != 0 or info.st_mode & forbidden:
        raise LauncherError("untrusted_system_path")
    if root_group_writable and info.st_mode & 0o020:
        _forbid_xattr(path, "system.posix_acl_access")
    return info


def _forbid_xattr(path: Path, name: str) -> None:
    try:
        value = os.getxattr(path, name, follow_symlinks=False)
    except OSError as exc:
        if exc.errno not in {errno.ENODATA, errno.ENOTSUP}:
            raise
    else:
        if value:
            raise LauncherError("untrusted_launcher_executable")


def _executable(
    path: Path,
    *,
    native: bool = True,
    root_group_writable: bool = False,
) -> None:
    mode = _root_owned(path, root_group_writable=root_group_writable).st_mode
    if not mode & stat.S_IXOTH or mode & (stat.S_ISUID | stat.S_ISGID):
        raise LauncherError("untrusted_launcher_executable")
    _forbid_xattr(path, "security.capability")
    if native:
        with path.open("rb") as stream:
            if stream.read(4) != b"\x7fELF":
                raise LauncherError("untrusted_launcher_executable")


def _registered(path: Path, app: _App) -> bool:
    try:
        _root_owned(path)
        with path.open("rb") as stream:
            data = stream.read(65537)
        if len(data) > 65536 or b"\0" in data:
            return False
        parser = _DesktopParser(interpolation=None, delimiters=("=",))
        parser.read_string(data.decode("utf-8"))
        entry = parser["Desktop Entry"]
        registered_exe = app.registered_launcher or app.executable
        if (
            parser.defaults()
            or entry.get("Type") != "Application"
            or entry.get("Exec") != app.desktop_exec
            or any(
                entry.get(key, "false") != "false"
                for key in ("Hidden", "NoDisplay", "Terminal", "DBusActivatable")
            )
            or any(key in entry for key in ("Path", "OnlyShowIn", "NotShowIn"))
            or entry.get("TryExec", str(registered_exe))
            not in {str(registered_exe), registered_exe.name}
        ):
            return False
        _executable(app.executable, root_group_writable=app.root_group_writable)
        for path in app.window_paths:
            if path != app.executable:
                _executable(path)
        if app.registered_launcher is not None:
            _executable(app.registered_launcher, native=False)
        return True
    except (OSError, UnicodeError, configparser.Error, KeyError, LauncherError):
        return False


def _home(account: pwd.struct_passwd) -> Path:
    home = Path(account.pw_dir)
    if not home.is_absolute() or ".." in home.parts:
        raise LauncherError("desktop_session_home_unverified")
    info = home.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != account.pw_uid:
        raise LauncherError("desktop_session_home_unverified")
    return home


def _presence(path: str | Path, *, dir_fd: int | None = None) -> bool:
    """A broken link or an entry we cannot inspect still masks lower entries."""
    try:
        os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


@contextmanager
def _applications_home(home: Path, uid: int) -> Iterator[int | None]:
    """Inspect only names beneath the session user's default data directory."""
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        current = os.open(home, flags)
        stack.callback(os.close, current)
        if os.fstat(current).st_uid != uid:
            raise LauncherError("desktop_session_home_unverified")
        try:
            for part in (".local", "share", "applications"):
                current = os.open(part, flags, dir_fd=current)
                stack.callback(os.close, current)
        except FileNotFoundError:
            yield None
            return
        yield current


def _selected_app(desktop_id: str, user_entries: int | None) -> _App | None:
    if desktop_id not in _APPS:
        return None
    if user_entries is not None and _presence(desktop_id, dir_fd=user_entries):
        return None  # Do not open or parse an untrusted desktop file.
    path, app = _system_registration(desktop_id)
    return app if app is not None and _registered(path, app) else None


def _system_registration(desktop_id: str) -> tuple[Path, _App | None]:
    local = _LOCAL_APPLICATIONS / desktop_id
    if _presence(local):
        return local, _LOCAL_APPS.get(desktop_id)
    return _APPLICATIONS / desktop_id, _APPS.get(desktop_id)


def _attachment(config: Mapping[str, object]) -> tuple[str, str]:
    display = config.get("display_name")
    authority = config.get("xauthority")
    if not isinstance(display, str) or not re.fullmatch(r":[0-9]{1,5}", display):
        raise LauncherError("explicit_local_display_required")
    if not isinstance(authority, str) or (
        authority and (not authority.startswith("/") or any(ord(c) < 32 for c in authority))
    ):
        raise LauncherError("explicit_authority_path_required")
    return display, authority


def available_apps(config: Mapping[str, object]) -> dict[str, tuple[str, ...]]:
    """Return installed registrations and exact XRes/proc executable basenames.

    This is a filesystem-only catalog, not proof of runtime launch eligibility.
    With a trusted worker-provided session_uid, check only that account's default
    XDG entries. A root worker without a UID can list the system shortlist only.
    """
    _attachment(config)
    euid = os.geteuid()
    uid = config.get("session_uid")
    if uid is None:
        uid = euid or None
    if uid is None:
        return _catalog(None)
    if type(uid) is not int or not 0 < uid < 2**32 - 1 or euid not in {0, uid}:
        return {}
    try:
        with _applications_home(_home(pwd.getpwuid(uid)), uid) as user_entries:
            return _catalog(user_entries)
    except (KeyError, OSError, LauncherError):
        return {}


def _catalog(user_entries: int | None) -> dict[str, tuple[str, ...]]:
    return {
        desktop_id: tuple(dict.fromkeys(path.name for path in app.windows))
        for desktop_id in _APPS
        if (app := _selected_app(desktop_id, user_entries)) is not None
    }


def matches_window(desktop_id: str, process: dict) -> bool:
    """Verify AppScope's trusted native executable path and device/inode proof.

    The caller independently checks session UID, visibility, and focus.
    """
    if (
        type(desktop_id) is not str
        or desktop_id not in _APPS
        or not isinstance(process, dict)
        or process.get("trusted_executable") is not True
        or process.get("script_identity") is not None
    ):
        return False
    _, app = _system_registration(desktop_id)
    if app is not None:
        for path in app.windows:
            if process.get("exe") == str(path):
                try:
                    info = _root_owned(path)
                except (OSError, LauncherError):
                    return False
                identity = process.get("exe_identity")
                return (
                    isinstance(identity, (list, tuple))
                    and len(identity) == 2
                    and all(type(value) is int for value in identity)
                    and tuple(identity) == (info.st_dev, info.st_ino)
                )
    return False


def _logind(*args: str) -> str:
    result = subprocess.run(
        [str(_LOGINCTL), "--no-pager", "--no-ask-password", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        check=True,
        timeout=1.0,
        cwd="/",
        env=_ENV,
    )
    if len(result.stdout) > 65536:
        raise LauncherError("desktop_session_unverified")
    return result.stdout.decode("utf-8")


def _session_ids(output: str) -> list[str]:
    ids = [line.split()[0] for line in output.splitlines() if line.strip()]
    if (
        not 1 <= len(ids) <= 64
        or len(ids) != len(set(ids))
        or any(
            not re.fullmatch(r"[a-zA-Z0-9]{1,32}", item) or item in {"self", "auto"} for item in ids
        )
    ):
        raise LauncherError("desktop_session_unverified")
    return ids


def _parse_session_uid(display: str, ids: list[str], output: str) -> int:
    sessions = []
    optional = {"Display", "Seat"}
    required = set(_SESSION_KEYS) - optional
    for block in re.split(r"\n[ \t]*\n", output.strip("\n")):
        props: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if not sep or key not in _SESSION_KEYS or key in props:
                raise LauncherError("desktop_session_unverified")
            props[key] = value
        if not required <= props.keys() or not re.fullmatch(r"0|[1-9][0-9]{0,9}", props["User"]):
            raise LauncherError("desktop_session_unverified")
        sessions.append(props)
    if sorted(row["Id"] for row in sessions) != sorted(ids):
        raise LauncherError("desktop_session_unverified")

    matches = [row for row in sessions if row.get("Display") == display]
    if len(matches) != 1:
        raise LauncherError("desktop_session_unverified")
    session = matches[0]
    if (
        session["Type"] != "x11"
        or session["Class"] != "user"
        or session["Remote"] != "no"
        or session["Active"] != "yes"
        or not re.fullmatch(r"seat[a-zA-Z0-9_-]{1,64}", session.get("Seat", ""))
        or not 0 < int(session["User"]) < 2**32 - 1
        or any(
            row is not session
            and row["User"] == session["User"]
            and (row.get("Display") or row["Type"] in {"x11", "wayland", "mir"})
            for row in sessions
        )
    ):
        raise LauncherError("desktop_session_unverified")
    return int(session["User"])


def session_uid(config: Mapping[str, object]) -> int:
    """Return the unique active local logind user for the configured display."""
    display, _ = _attachment(config)
    try:
        _executable(_LOGINCTL)
        ids = _session_ids(_logind("--full", "--no-legend", "list-sessions"))
        output = _logind(
            "--all", *(f"--property={key}" for key in _SESSION_KEYS), "show-session", *ids
        )
        return _parse_session_uid(display, ids, output)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise LauncherError("desktop_session_unverified") from None


def _launch_context(
    display: str,
    authority: str,
    uid: int,
    account: pwd.struct_passwd,
    home: Path,
    app: _App,
) -> tuple[dict[str, str], _ChildIdentity]:
    uids = os.getresuid()
    if uids not in {(0, 0, 0), (uid, uid, uid)}:
        raise LauncherError("desktop_session_user_mismatch")
    try:
        gid = account.pw_gid
        groups = os.getgrouplist(account.pw_name, gid)
        if account.pw_uid != uid or gid <= 0 or 0 in groups:
            raise LauncherError("desktop_session_user_mismatch")
        if uids[0] == 0:
            identity: _ChildIdentity = {"user": uid, "group": gid, "extra_groups": groups}
        else:
            if os.getresgid() != (gid, gid, gid) or set(os.getgroups()) - set(groups):
                raise LauncherError("desktop_session_user_mismatch")
            identity = {}

        base = Path("/run/user")
        _root_owned(base, directory=True)
        runtime = base / str(uid)
        bus = runtime / "bus"
        runtime_info, bus_info = runtime.lstat(), bus.lstat()
        if (
            not stat.S_ISDIR(runtime_info.st_mode)
            or runtime_info.st_uid != uid
            or stat.S_IMODE(runtime_info.st_mode) != 0o700
            or not stat.S_ISSOCK(bus_info.st_mode)
            or bus_info.st_uid != uid
        ):
            raise LauncherError("desktop_session_bus_unverified")
        if authority and authority != "/dev/null":
            info = Path(authority).lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid not in {0, uid}
                or info.st_mode & 0o022
            ):
                raise LauncherError("desktop_authority_unverified")
    except (KeyError, OSError, ValueError, OverflowError):
        raise LauncherError("desktop_session_environment_unverified") from None

    env = {
        **_ENV,
        "HOME": str(home),
        "USER": account.pw_name,
        "LOGNAME": account.pw_name,
        "DISPLAY": display,
        "XAUTHORITY": authority or "/dev/null",
        "XDG_RUNTIME_DIR": str(runtime),
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={bus}",
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_DATA_DIRS": "/usr/local/share:/usr/share",
        "XDG_SESSION_TYPE": "x11",
        "GDK_BACKEND": "x11",
        "QT_QPA_PLATFORM": "xcb",
        **dict(app.environment),
    }
    return env, identity


def launch(
    config: Mapping[str, object],
    desktop_id: str,
    *,
    before_effect: Callable[[], object],
    expected_uid: int | None = None,
) -> None:
    """Dispatch once. A successful spawn is not proof that a window opened.

    The callback must raise to refuse dispatch. Once entered, the caller must
    account for a possible effect even if no successful reply is delivered.
    """
    display, authority = _attachment(config)
    if type(desktop_id) is not str or desktop_id not in _APPS:
        raise LauncherError("desktop_app_not_available")
    uid = session_uid(config)
    for claimed_uid in (expected_uid, config.get("session_uid")):
        if claimed_uid is not None and (type(claimed_uid) is not int or claimed_uid != uid):
            raise LauncherError("desktop_session_user_mismatch")
    if os.getresuid() not in {(0, 0, 0), (uid, uid, uid)}:
        raise LauncherError("desktop_session_user_mismatch")
    try:
        account = pwd.getpwuid(uid)
        home = _home(account)
        with _applications_home(home, uid) as user_entries:
            app = _selected_app(desktop_id, user_entries)
    except (KeyError, OSError, ValueError):
        raise LauncherError("desktop_session_entries_unverified") from None
    if app is None:
        raise LauncherError("desktop_app_not_available")
    env, identity = _launch_context(display, authority, uid, account, home, app)
    argv = [str(app.executable)]
    before_effect()
    try:
        subprocess.Popen(
            argv,
            cwd="/",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            shell=False,
            umask=0o077,
            **identity,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        raise LauncherError("desktop_app_dispatch_failed") from None
