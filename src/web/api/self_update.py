"""Self-update routes: the release check, one-click updates and their progress.

How an update applies depends on how this Odin was installed
(src/updates/install_kind.py):

- A git checkout updates itself in the background: fetch the release tag,
  fast-forward master, reinstall dependencies and restart in place.
- A .deb install hands the update to the root update job the package ships
  (src/updates/package_update.py and packaging/odin-update).
- Docker and other installs get the manual steps.

Both one-click paths answer at once (202) and report progress through
GET /api/update/status, which the Update page polls through the restart.
Every git, pip and systemctl call runs off the event loop, so Discord and the
WebUI keep working while an update runs (#863).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from aiohttp import web

from ... import restart
from ...odin_log import get_logger
from ...permissions.persistence import write_private_atomic
from ...runtime_paths import runtime_install_root
from ...updates import install_kind as kinds
from ...updates import package_update, releases

log = get_logger("web.api")

_TAG = re.compile(r"v?\d+\.\d+\.\d+")
# Operator files the git path keeps byte-for-byte (and mode-for-mode, #862).
_PRESERVE = ("config.yml", ".env")
# Folders the bytecode cleanup never enters: the running interpreter's own
# environment, git internals and live data (#863).
_PRUNE = frozenset({".git", ".venv", ".cache", "node_modules", "data", "logs"})
_PIP_TIMEOUT = 900
# Differs after the in-place re-exec, so a record written before a restart is
# recognised by the process that comes back.
_PROCESS = secrets.token_hex(8)
_jobs: set[asyncio.Task] = set()


def _repo_root() -> str:
    """Repo root = nearest ancestor of this module containing pyproject.toml.

    Derived by marker rather than a fixed number of dirname hops: the
    RFC-003 package split moved this module one level deeper
    (src/web/api.py -> src/web/api/self_update.py) and the old 3-hop
    derivation silently pointed base at <repo>/src — so the updater's
    pip reinstall step never ran (src/.venv does not exist), config.yml
    preservation joined the wrong directory, and the bot kept reporting
    the pre-update version from stale package metadata.
    """

    path = os.path.dirname(os.path.abspath(__file__))
    for _ in range(8):
        if os.path.isfile(os.path.join(path, "pyproject.toml")):
            return path
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    # Fallback: historical layout, src/web/api/ is three levels below root
    return os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    )


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _run(cmd: list[str], **kwargs):
    """subprocess.run off the event loop."""

    def call():
        return subprocess.run(cmd, **kwargs)

    return await asyncio.to_thread(call)


def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _jobs.add(task)
    task.add_done_callback(_jobs.discard)
    return task


async def drain_update_jobs() -> None:
    """Wait until no background update is running (tests)."""
    while _jobs:
        await asyncio.gather(*list(_jobs), return_exceptions=True)


def _decode(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value or "")


def _read_backup(path: Path) -> tuple[bytes, int]:
    with open(path, "rb") as stream:
        data = stream.read()
    return data, stat.S_IMODE(os.stat(path).st_mode)


def _restore_file(path: Path, data: bytes, mode: int) -> None:
    """Put operator bytes back with their original mode (#862).

    A regular file is replaced atomically; an operator's symlink is kept and
    written through, as before.
    """
    if path.is_symlink():
        with open(path, "wb") as stream:
            stream.write(data)
        os.chmod(path, mode)
        return
    temporary = path.with_name(f".{path.name}.odin-update-{secrets.token_hex(4)}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _clear_bytecode(base: str) -> None:
    """Delete stale __pycache__ folders of the updated source tree only."""
    for root, dirs, _files in os.walk(base):
        keep = []
        for name in dirs:
            if name == "__pycache__":
                shutil.rmtree(os.path.join(root, name), ignore_errors=True)
            elif name not in _PRUNE:
                keep.append(name)
        dirs[:] = keep


def _git_status_path(base: str) -> Path:
    return Path(base) / "data" / "update-status.json"


def _save_git_record(base: str, record: dict) -> None:
    """Keep the git update's last report for the process that comes back."""
    if not Path(base, "data").is_dir():
        return
    try:
        write_private_atomic(_git_status_path(base),
                             json.dumps(record, indent=2, sort_keys=True) + "\n")
    except Exception as exc:  # the in-memory record still serves this process
        log.warning("Could not record the update status: %s", exc)


def _load_git_record(base: str) -> dict | None:
    try:
        raw = _git_status_path(base).read_text(encoding="utf-8")
        record = json.loads(raw)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _settle(record: dict | None, current: str) -> dict | None:
    """Finish a record written before the restart, read by the process that came back."""
    if not record or record.get("state") != "restarting" or record.get("process") == _PROCESS:
        return record
    target = record.get("target")
    if releases.version_tuple(target) == releases.version_tuple(current):
        return {**record, "state": "done", "message": f"Updated to {target}.",
                "finished_at": record.get("finished_at") or _now()}
    return {**record, "state": "failed",
            "message": f"Odin restarted but is still on {current}, not {target}."}


class _GitUpdates:
    """The one in-process git update and its latest report."""

    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.record: dict | None = None

    def running(self) -> bool:
        return self.task is not None and not self.task.done()


async def _git_update(base: str, target: str, prev_ref: str, record: dict) -> None:
    """Fetch, fast-forward, reinstall and restart; roll back on any failure."""
    backups: dict[str, tuple[bytes, int]] = {}
    # Preserved files git hides with skip-worktree. Their flag is cleared while
    # git rewrites them (the fast-forward and any rollback reset refuse such a
    # file with local changes, #862) and set again once the bytes are back.
    skip_flagged: list[str] = []
    mutation_started = False

    async def report(state: str, message: str) -> None:
        now = _now()
        record.update(state=state, message=message, updated_at=now, process=_PROCESS,
                      finished_at=now if state in ("done", "failed") else None)
        await asyncio.to_thread(_save_git_record, base, dict(record))

    async def set_skip_flags(flag: str, errors: list[str]) -> None:
        for fname in skip_flagged:
            try:
                result = await _run(["git", "-C", base, "update-index", flag, "--", fname],
                                    capture_output=True, timeout=10)
                if result.returncode != 0:
                    errors.append(f"git update-index {flag} {fname} failed")
            except Exception:
                errors.append(f"git update-index {flag} {fname} raised")

    async def rollback(reason: str) -> None:
        errors: list[str] = []
        try:
            if mutation_started and prev_ref:
                await set_skip_flags("--no-skip-worktree", errors)
                for cmd in (
                    ["git", "-C", base, "checkout", "master"],
                    ["git", "-C", base, "reset", "--hard", prev_ref],
                ):
                    try:
                        result = await _run(cmd, capture_output=True, timeout=30)
                        if result.returncode != 0:
                            errors.append("code rollback command failed")
                    except Exception:
                        errors.append("code rollback command raised")
        finally:
            # A failed rollback must never skip preserved operator bytes.
            for fname, (data, mode) in backups.items():
                try:
                    await asyncio.to_thread(_restore_file, Path(base, fname), data, mode)
                except OSError:
                    errors.append(f"restoring {fname} failed")
            await set_skip_flags("--skip-worktree", errors)
        if errors:
            reason += "; " + "; ".join(errors)
        log.warning("Self-update to %s failed: %s", target, reason)
        await report("failed", reason)

    try:
        for fname in _PRESERVE:
            fpath = os.path.join(base, fname)
            if os.path.exists(fpath):
                backups[fname] = await asyncio.to_thread(_read_backup, Path(fpath))
        mutation_started = True
        # Reset only the preserved config files for a clean fast-forward. Ask
        # git whether it tracks each one and decide by exit code, never by
        # message text: updates rolled back whenever git translated
        # "pathspec" in the error for the untracked .env (#844).
        for fname in _PRESERVE:
            probe = await _run(
                ["git", "-C", base, "ls-files", "--error-unmatch", "-t", "--", fname],
                capture_output=True, timeout=10,
            )
            if probe.returncode == 1:
                continue  # untracked (e.g. .env): nothing to reset
            if probe.returncode != 0:
                return await rollback("preserved config checkout failed")
            if _decode(probe.stdout).startswith("S "):
                result = await _run(
                    ["git", "-C", base, "update-index", "--no-skip-worktree", "--", fname],
                    capture_output=True, timeout=10,
                )
                if result.returncode != 0:
                    return await rollback("preserved config checkout failed")
                skip_flagged.append(fname)
            result = await _run(["git", "-C", base, "checkout", "--", fname],
                                capture_output=True, timeout=10)
            if result.returncode != 0:
                return await rollback("preserved config checkout failed")

        steps = [
            (["git", "-C", base, "fetch", "--tags", "origin"], "fetch", 120,
             "Fetching the release from GitHub."),
            (["git", "-C", base, "checkout", "master"], "checkout master", 30,
             "Switching to master."),
            (["git", "-C", base, "merge", "--ff-only", target], "fast-forward to release tag",
             30, f"Moving master to {target}."),
        ]
        for cmd, label, timeout, message in steps:
            await report("installing", message)
            result = await _run(cmd, capture_output=True, text=True, timeout=timeout)
            if result.returncode != 0:
                return await rollback(f"{label} failed: {_decode(result.stderr).strip()}")

        for fname, (data, mode) in backups.items():
            await asyncio.to_thread(_restore_file, Path(base, fname), data, mode)
        errors: list[str] = []
        await set_skip_flags("--skip-worktree", errors)
        if errors:
            return await rollback("; ".join(errors))

        # Stale build metadata (a leftover odin_bot.egg-info, e.g. root-owned
        # from a manual install) can poison the reinstall and keep
        # importlib.metadata reporting the previous version.
        egg_info = os.path.join(base, "odin_bot.egg-info")
        if os.path.isdir(egg_info):
            await asyncio.to_thread(shutil.rmtree, egg_info, ignore_errors=True)

        venv_pip = os.path.join(base, ".venv", "bin", "pip")
        if os.path.exists(venv_pip):
            await report("installing", "Installing Python dependencies.")
            result = await _run([venv_pip, "install", "-q", base], capture_output=True,
                                text=True, timeout=_PIP_TIMEOUT)
            if result.returncode != 0:
                return await rollback(
                    f"dependency install failed: {_decode(result.stderr).strip()}")

        await asyncio.to_thread(_clear_bytecode, base)

        # Record restart intent, then trigger the normal graceful shutdown;
        # main() re-execs in place once the loop drains, so coming back does
        # not depend on the unit's Restart= policy.
        await report("restarting", f"Updated master to {target}; restarting.")
        restart.request_restart()
        asyncio.get_running_loop().call_later(2, lambda: os.kill(os.getpid(), 15))
    except Exception as exc:
        await rollback(str(exc) or type(exc).__name__)


async def _capability(kind: kinds.InstallKind) -> tuple[bool, str | None]:
    if kind is kinds.InstallKind.GIT:
        return True, None
    if kind is kinds.InstallKind.PACKAGE:
        return await asyncio.to_thread(package_update.job_ready)
    if kind is kinds.InstallKind.DOCKER:
        return False, ("Docker installs update on the host, not from inside the container: "
                       "rebuild the image with the commands below.")
    return False, ("This install is neither a git checkout nor the Odin .deb package, so the "
                   "Update button cannot update it.")


def register_self_update(routes: web.RouteTableDef, bot) -> None:
    """Release check, one-click updates and their progress."""
    git = _GitUpdates()
    package_lock = asyncio.Lock()

    def _current() -> str:
        from src.version import get_version
        return get_version()

    async def _resolve(target: object, current: str) -> tuple[str, web.Response | None]:
        """A release tag for `target`, or ("", the error response)."""
        if target == "latest":
            try:
                release = await releases.latest_release(force=True, user_agent=f"Odin/{current}")
            except releases.ReleaseLookupError as exc:
                return "", web.json_response(
                    {"error": f"Failed to resolve latest release tag: {exc}"}, status=502)
            target = release.tag
        if not isinstance(target, str) or not _TAG.fullmatch(target):
            return "", web.json_response(
                {"error": f"Invalid version format: {target}"}, status=400)
        return target, None

    @routes.get("/api/update/check")
    async def check_update(request: web.Request) -> web.Response:
        current = _current()
        base = _repo_root()
        kind = await asyncio.to_thread(kinds.detect, base)
        try:
            release = await releases.latest_release(
                force=request.query.get("refresh") == "1", user_agent=f"Odin/{current}")
        except releases.ReleaseLookupError as exc:
            return web.json_response(
                {"current": current, "error": str(exc), "install_type": kind.value}, status=502)
        available = releases.is_newer(release.tag, current)
        can_apply, blocker = await _capability(kind)
        return web.json_response({
            "current": current,
            "latest": release.tag,
            "update_available": available,
            "changelog": release.body[:2000],
            "release_url": release.html_url,
            "install_type": kind.value,
            "can_apply": can_apply,
            "apply_blocker": blocker,
            "manual": kinds.manual_steps(kind, release.version, base),
        })

    async def _apply_git(base: str, requested: object, current: str) -> web.Response:
        if git.running():
            return web.json_response({"error": "An update is already running."}, status=409)
        target, problem = await _resolve(requested, current)
        if problem is not None:
            return problem
        try:
            # Refuse before touching anything: unexpected local changes...
            r = await _run(["git", "-C", base, "diff", "--name-only", "HEAD"],
                           capture_output=True, text=True, timeout=10)
            dirty = [
                f for f in _decode(r.stdout).strip().splitlines()
                if f.strip() and f.strip() not in _PRESERVE
            ]
            if dirty:
                return web.json_response({
                    "error": (
                        f"Worktree has unexpected modifications ({', '.join(dirty[:5])}). "
                        "Only config.yml and .env are preserved automatically."
                    ),
                }, status=409)

            # ...a local command workspace the updated code could not use. The
            # incoming code refuses to run local commands without one, and this
            # updater re-execs in place, so systemd never re-applies
            # StateDirectory= (PR #239 round-4 review).
            ws_error = await asyncio.to_thread(_ensure_local_workspace_for_update, bot, base)
            if ws_error:
                return web.json_response({
                    "error": (
                        "update refused: the local command workspace could not be "
                        f"provisioned, so the updated Odin would be unable to run "
                        f"local commands. {ws_error}"
                    ),
                }, status=409)

            # ...or no ref to roll back to.
            r = await _run(["git", "-C", base, "rev-parse", "HEAD"],
                           capture_output=True, text=True, timeout=5)
            prev_ref = _decode(r.stdout).strip()
            if r.returncode != 0 or not prev_ref:
                return web.json_response(
                    {"error": "Cannot capture current ref for rollback"}, status=500)
        except Exception as exc:
            return web.json_response({"error": str(exc) or type(exc).__name__}, status=500)

        record = {"id": secrets.token_hex(8), "install_type": "git", "target": target,
                  "previous": current, "previous_ref": prev_ref, "started_at": _now(),
                  "log_tail": []}
        git.record = record
        git.task = _spawn(_git_update(base, target, prev_ref, record))
        return web.json_response({
            "status": "started",
            "install_type": "git",
            "version": target,
            "previous": prev_ref[:12],
            "message": f"Updating to {target}; Odin restarts when it is done.",
        }, status=202)

    async def _apply_package(base: str, requested: object, current: str) -> web.Response:
        async with package_lock:
            target, problem = await _resolve(requested, current)
            if problem is not None:
                return problem
            version = target.lstrip("v")
            manual = kinds.manual_steps(kinds.InstallKind.PACKAGE, version, base)
            if not releases.is_newer(version, current):
                return web.json_response({
                    "error": (f"Odin {current} is installed; the Update button only installs "
                              "newer releases."),
                }, status=409)
            ready, why = await asyncio.to_thread(package_update.job_ready)
            if not ready:
                return web.json_response({"error": why, "manual": manual}, status=409)
            status = await asyncio.to_thread(package_update.effective_status)
            if status and status.get("state") in package_update.ACTIVE_STATES:
                return web.json_response({"error": "An update is already running."}, status=409)
            try:
                request_id = await asyncio.to_thread(package_update.request_update, version)
            except package_update.PackageUpdateError as exc:
                return web.json_response({"error": str(exc), "manual": manual}, status=503)
        return web.json_response({
            "status": "started",
            "install_type": "package",
            "version": f"v{version}",
            "request_id": request_id,
            "message": f"Installing Odin {version}; Odin restarts during the install.",
        }, status=202)

    @routes.post("/api/update/apply")
    async def apply_update(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            data = {}
        target = data.get("version", "latest") if isinstance(data, dict) else "latest"
        current = _current()
        base = _repo_root()
        kind = await asyncio.to_thread(kinds.detect, base)
        if kind is kinds.InstallKind.GIT:
            return await _apply_git(base, target, current)
        if kind is kinds.InstallKind.PACKAGE:
            return await _apply_package(base, target, current)
        _can, blocker = await _capability(kind)
        named = target if isinstance(target, str) and _TAG.fullmatch(target) else None
        return web.json_response({
            "error": blocker,
            "install_type": kind.value,
            "manual": kinds.manual_steps(kind, named, base),
        }, status=409)

    @routes.get("/api/update/status")
    async def update_status(_request: web.Request) -> web.Response:
        current = _current()
        base = _repo_root()
        kind = await asyncio.to_thread(kinds.detect, base)
        record: dict | None = None
        if kind is kinds.InstallKind.PACKAGE:
            record = await asyncio.to_thread(package_update.effective_status)
        elif kind is kinds.InstallKind.GIT:
            record = git.record or await asyncio.to_thread(_load_git_record, base)
            record = _settle(record, current)
        body: dict = {"install_type": kind.value, "current": current,
                      "update": record or {"state": "idle"}}
        if record and record.get("state") in ("failed", "rolled_back", "interrupted"):
            body["manual"] = kinds.manual_steps(kind, record.get("target"), base)
        return web.json_response(body)

    @routes.post("/api/loops/stop-all")
    async def stop_all_loops(_request: web.Request) -> web.Response:
        result = await bot.loop_manager.stop_loop("all")
        return web.json_response({"result": result})


def _ensure_local_workspace_for_update(bot=None, base: str | None = None) -> str | None:
    """Provision the local command workspace ahead of an in-place update.

    Returns None on success, or an operator-actionable message on failure.

    Delegates to the SINGLE authoritative implementation rather than
    reimplementing a weaker contract here. An independent copy accepted
    workspaces the runtime then rejected — a relative path, a symlink, one
    inside the install — and could create a directory the restarted executor
    would refuse, or provision a different directory from the one it actually
    uses (PR #239 round-5 review reproduced four such mismatches).

    The configuration comes from the LIVE bot when available, so the path
    checked here is the path the restarted process will use, including any
    alternate config file or environment substitution already applied.
    """
    from ...tools.workspace import (
        WorkspaceError,
        provision_workspace,
        provisioning_hint,
    )

    configured = _live_workspace_setting(bot)
    try:
        provision_workspace(configured, protected_roots=_live_protected_roots(bot, base))
        return None
    except WorkspaceError as exc:
        return f"{exc} {provisioning_hint(configured)}"
    except Exception as exc:  # pragma: no cover - defensive
        return f"{exc} {provisioning_hint(configured)}"


def _live_workspace_setting(bot) -> str:
    """The workspace path the RESTARTED process will actually use.

    Returned VERBATIM from the live config, never substituted. Treating a
    present-but-blank value as "nothing configured" and validating the default
    instead let the preflight approve an update whose restarted process then
    failed closed on every local command (PR #239 round-7 review). The schema
    normalizes blank to the default, so a blank value here means the live
    config is not a validated ToolsConfig — which is exactly when guessing is
    least safe. The default is used ONLY when there is no live config at all.
    """
    try:
        configured = bot.config.tools.local_working_dir
        if isinstance(configured, str):
            return configured
    except Exception:
        pass
    from ...config.schema import ToolsConfig

    return ToolsConfig().local_working_dir


def _live_protected_roots(bot, base: str | None) -> list[str]:
    """Install root plus canonical live-data roots, from the LIVE config.

    Delegates to the ONE shared derivation so the preflight cannot approve a
    workspace the restarted executor refuses. Deriving them here separately
    omitted live memory.json entirely, so with audit/trajectory paths relocated
    the updater created a workspace beside memory.json, reported success, and
    handed over to an executor that rejected every local command (PR #239
    round-6 review, reproduced).

    The live memory path is read from the running executor when reachable —
    that is the value wiring actually supplied — and falls back to the shared
    default otherwise.
    """
    from src.tools.workspace import DEFAULT_MEMORY_PATH, command_protected_roots

    memory_path = getattr(getattr(bot, "tool_executor", None), "_memory_path", None)
    return command_protected_roots(
        Path(base).absolute() if base else runtime_install_root(),
        getattr(bot, "config", None),
        memory_path=memory_path or DEFAULT_MEMORY_PATH,
    )
