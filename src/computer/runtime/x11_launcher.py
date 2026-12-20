"""Launch a trusted system desktop registration on an attached local X11 session.

The caller owns authorization, effect accounting and all window/focus checks.
User entries can mask a system registration but never supply executable code.
"""

from __future__ import annotations

import configparser
import errno
import os
import pwd
import re
import secrets
import stat
import subprocess
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

_APPLICATIONS = Path("/usr/share/applications")
_LOCAL_APPLICATIONS = Path("/usr/local/share/applications")
_LOGINCTL = Path("/usr/bin/loginctl")
_SYSTEMD_RUN = Path("/usr/bin/systemd-run")
_ENV_PROGRAM = Path("/usr/bin/env")
_PYTHON = Path("/usr/bin/python3")
_SYSTEM_PATH = (Path("/usr/local/bin"), Path("/usr/bin"), Path("/bin"))
_DESKTOP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,110}\.desktop")
_LITERAL_ARG = re.compile(r"(?:--?[A-Za-z0-9][A-Za-z0-9_.-]*=)?[A-Za-z0-9_./+@,:-]+")
_COMMAND_WRAPPERS = {"env", "sh", "bash", "dash", "ash", "ksh", "zsh", "fish", "csh", "tcsh"}
_MAX_ENTRIES = 4096
_ENV = {"PATH": "/usr/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
_SESSION_KEYS = ("Id", "User", "Display", "Seat", "Type", "Class", "Remote", "Active")


class LauncherError(RuntimeError):
    """Static refusal or dispatch failure, without local credentials or paths."""


@dataclass(frozen=True)
class _App:
    executable: Path
    arguments: tuple[str, ...]
    classes: tuple[str, ...]


@dataclass(frozen=True)
class Launch:
    """Private evidence for one dispatch, not the PID of the systemd client."""

    cgroup: str
    startup_id: str
    classes: tuple[str, ...]


class _DesktopParser(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


class _ChildIdentity(TypedDict, total=False):
    user: int
    group: int
    extra_groups: list[int]


def _root_owned(path: Path, *, directory: bool = False) -> Path:
    """Check every traversed component, including intermediate symlink targets."""
    if not path.is_absolute():
        raise LauncherError("untrusted_system_path")
    pending = list(reversed(path.parts))
    current = Path("/")
    links = 0
    while pending:
        part = pending.pop()
        current = current.parent if part == ".." else current / part
        info = current.lstat()
        if info.st_uid != 0:
            raise LauncherError("untrusted_system_path")
        if stat.S_ISLNK(info.st_mode):
            links += 1
            if links > 32:
                raise LauncherError("untrusted_system_path")
            pending.extend(reversed(current.readlink().parts))
            current = current.parent
            continue
        check_type = stat.S_ISDIR if pending or directory else stat.S_ISREG
        if not check_type(info.st_mode) or info.st_mode & 0o022:
            raise LauncherError("untrusted_system_path")
    return current


def _forbid_xattr(path: Path, name: str) -> None:
    try:
        value = os.getxattr(path, name, follow_symlinks=False)
    except OSError as exc:
        if exc.errno not in {errno.ENODATA, errno.ENOTSUP}:
            raise
    else:
        if value:
            raise LauncherError("untrusted_launcher_executable")


def _executable(path: Path, *, native: bool = True) -> Path:
    path = _root_owned(path)
    mode = path.lstat().st_mode
    if not mode & stat.S_IXOTH or mode & (stat.S_ISUID | stat.S_ISGID):
        raise LauncherError("untrusted_launcher_executable")
    _forbid_xattr(path, "security.capability")
    with path.open("rb") as stream:
        header = stream.read(4)
    if header != b"\x7fELF" and (native or not header.startswith(b"#!")):
        raise LauncherError("untrusted_launcher_executable")
    return path


def _resolve(value: str, *, exec_line: bool = False) -> tuple[Path, tuple[str, ...]]:
    """Resolve TryExec (program only) or a trusted Exec without shell parsing.

    Only the program can be quoted. Drop one absent file/URL operand; reject
    all other field codes, escapes and assignments (but allow --flag=value).
    """
    match = re.fullmatch(r'([A-Za-z0-9_./+@-]+|"[A-Za-z0-9_./+@ -]+")(?:[ \t]+(\S.*))?', value)
    if not match or (match[2] and not exec_line):
        raise LauncherError("invalid_desktop_program")
    args = re.split(r"[ \t]+", match[2]) if match[2] else []
    if args and args[-1] in {"%f", "%F", "%u", "%U"}:
        args.pop()
    if any(not _LITERAL_ARG.fullmatch(arg) for arg in args):
        raise LauncherError("invalid_desktop_program")
    name = match[1].strip('"')
    path = Path(name)
    if not path.name or ".." in path.parts or (not path.is_absolute() and path.name != name):
        raise LauncherError("invalid_desktop_program")
    for candidate in (path,) if path.is_absolute() else (base / path for base in _SYSTEM_PATH):
        if _presence(candidate):
            # Preserve argv[0] of a trusted link. Never skip an untrusted shadow.
            target = _executable(candidate, native=False)
            if exec_line and {candidate.name, target.name} & _COMMAND_WRAPPERS:
                raise LauncherError("invalid_desktop_program")
            return candidate, tuple(args)
    raise LauncherError("missing_desktop_program")


def _registered(path: Path, desktop_id: str) -> _App | None:
    try:
        path = _root_owned(path)
        with path.open("rb") as stream:
            data = stream.read(65537)
        if len(data) > 65536 or b"\0" in data:
            return None
        parser = _DesktopParser(interpolation=None, delimiters=("=",))
        parser.read_string(data.decode("utf-8"))
        entry = parser["Desktop Entry"]
        if (
            parser.defaults()
            or entry.get("Type") != "Application"
            or any(
                entry.get(key, "false") != "false" for key in ("Hidden", "NoDisplay", "Terminal")
            )
            or "TerminalEmulator" in entry.get("Categories", "").split(";")
            # No inherited desktop identity or registration-provided cwd.
            or any(key in entry for key in ("OnlyShowIn", "NotShowIn"))
            or entry.get("Path")
        ):
            return None
        if "TryExec" in entry:
            _resolve(entry["TryExec"])
        executable, arguments = _resolve(entry["Exec"], exec_line=True)
        wm_class = entry.get("StartupWMClass")
        classes = (
            (wm_class,) if wm_class else (executable.name, desktop_id.removesuffix(".desktop"))
        )
        return _App(executable, arguments, tuple(name.casefold() for name in classes))
    except (OSError, UnicodeError, configparser.Error, KeyError, LauncherError):
        return None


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


def _user_masked(desktop_id: str, directory: int, *, depth: int = 0) -> bool:
    """XDG flattens subdirectories with '-'. Probe names only, never follow user links."""
    if depth > 12 or _presence(desktop_id, dir_fd=directory):
        return True
    for dash in re.finditer("-", desktop_id):
        prefix = desktop_id[: dash.start()]
        if prefix in {"", ".", ".."}:
            continue
        try:
            fd = os.open(prefix, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        try:
            if _user_masked(desktop_id[dash.end() :], fd, depth=depth + 1):
                return True
        finally:
            os.close(fd)
    return False


def _registrations() -> dict[str, Path | None]:
    """System XDG precedence, *before* checking visibility, validity or trust.

    Two relative paths mapping to the same ID in one tree are ambiguous. Neither
    an ambiguous nor a broken local entry can expose the lower-priority program.
    """
    registrations: dict[str, Path | None] = {}
    remaining = _MAX_ENTRIES
    for base in (_APPLICATIONS, _LOCAL_APPLICATIONS):
        if not _presence(base):
            continue
        layer: dict[str, Path | None] = {}
        pending = [(base, "")]
        while pending:
            directory, prefix = pending.pop()
            _root_owned(directory, directory=True)
            with os.scandir(directory) as entries:
                for item in entries:
                    remaining -= 1
                    if remaining < 0:
                        raise LauncherError("desktop_catalog_too_large")
                    name = prefix + item.name
                    if len(name) > 119:
                        continue
                    if _DESKTOP_ID.fullmatch(name):
                        layer[name] = None if name in layer else directory / item.name
                    if item.is_dir(follow_symlinks=False):
                        pending.append((directory / item.name, name + "-"))
        registrations.update(layer)
    return registrations


def _selected_app(desktop_id: str, path: Path | None, user_entries: int | None) -> _App | None:
    if path is None or (user_entries is not None and _user_masked(desktop_id, user_entries)):
        return None
    return _registered(path, desktop_id)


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
    """Return installed registrations with private WM class hints, not launch authority.

    This is a filesystem-only catalog, not proof of runtime launch eligibility.
    With a trusted worker-provided session_uid, check only that account's default
    XDG entries. A root worker without a UID can list system entries only.
    """
    _attachment(config)
    euid = os.geteuid()
    uid = config.get("session_uid")
    if uid is None:
        uid = euid or None
    try:
        if uid is None:
            return _catalog(None)
        if type(uid) is not int or not 0 < uid < 2**32 - 1 or euid not in {0, uid}:
            return {}
        with _applications_home(_home(pwd.getpwuid(uid)), uid) as user_entries:
            return _catalog(user_entries)
    except (KeyError, OSError, LauncherError):
        return {}


def _catalog(user_entries: int | None) -> dict[str, tuple[str, ...]]:
    return {
        desktop_id: app.classes
        for desktop_id, path in sorted(_registrations().items())
        if (app := _selected_app(desktop_id, path, user_entries)) is not None
    }


def in_launch_session(launch: Launch, process: dict) -> bool:
    """Match the XRes process to this exact, single-use desktop user service.

    Forks and execs inherit the unit, even across setsid. Read start ticks last
    so PID reuse since the XRes snapshot cannot borrow the new owner's unit.
    """
    try:
        proc = Path("/proc") / str(process["pid"])
        if f"0::{launch.cgroup}" not in (proc / "cgroup").read_text().splitlines():
            return False
        data = (proc / "stat").read_bytes()
        fields = data[data.rindex(b")") + 2 :].split()
        return fields[0] not in {b"Z", b"X", b"x"} and int(fields[19]) == process["start_ticks"]
    except (OSError, KeyError, IndexError, ValueError):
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
        "PATH": os.pathsep.join(map(str, _SYSTEM_PATH)),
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
    }
    return env, identity


# A user manager cannot generally migrate a --scope caller out of system.slice.
# Have it fork here instead. Type=forking waits for this fixed bootstrap to exit;
# Type=exec alone would only confirm exec of env, even if the editor cannot run.
# Pass data as separate argv, never Python source or a shell command. The desktop
# user need not be able to read Odin's installation or import its dependencies.
_SERVICE_START = """\
import os, subprocess, sys
uid = int(sys.argv[1])
with open('/proc/self/cgroup') as groups:
    if os.getresuid() != (uid, uid, uid) or '0::' + sys.argv[2] not in groups.read().splitlines():
        sys.exit(1)
subprocess.Popen(sys.argv[3:], cwd='/', close_fds=True, start_new_session=True, umask=0o022)
"""


def launch(
    config: Mapping[str, object],
    desktop_id: str,
    *,
    before_effect: Callable[[], object],
    expected_uid: int | None = None,
) -> Launch:
    """Dispatch once. A successful spawn is not proof that a window opened.

    The callback must raise to refuse dispatch. Once entered, the caller must
    account for a possible effect even if no successful reply is delivered.
    """
    display, authority = _attachment(config)
    if type(desktop_id) is not str or not _DESKTOP_ID.fullmatch(desktop_id):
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
            app = _selected_app(desktop_id, _registrations().get(desktop_id), user_entries)
    except (KeyError, OSError, ValueError):
        raise LauncherError("desktop_session_entries_unverified") from None
    if app is None:
        raise LauncherError("desktop_app_not_available")
    env, identity = _launch_context(display, authority, uid, account, home)
    try:
        for program in (_SYSTEMD_RUN, _ENV_PROGRAM, _PYTHON):
            _executable(program)
    except (OSError, LauncherError):
        raise LauncherError("desktop_session_environment_unverified") from None
    token = secrets.token_hex(16)
    unit = f"odin-editor-{token}.service"
    cgroup = f"/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/{unit}"
    startup_id = f"odin-{token}_TIME0"
    env["DESKTOP_STARTUP_ID"] = startup_id
    argv = [
        str(_SYSTEMD_RUN),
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
        str(_ENV_PROGRAM),
        "-i",
        *(f"{key}={value}" for key, value in env.items()),
        str(_PYTHON),
        "-I",
        "-S",
        "-c",
        _SERVICE_START,
        str(uid),
        cgroup,
        str(app.executable),
        *app.arguments,
    ]
    before_effect()
    try:
        subprocess.run(
            argv,
            check=True,
            timeout=2.0,
            cwd="/",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            shell=False,
            umask=0o022,
            **identity,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        raise LauncherError("desktop_app_dispatch_failed") from None
    return Launch(cgroup, startup_id, app.classes)
