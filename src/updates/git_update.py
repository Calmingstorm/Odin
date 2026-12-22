"""The git-checkout update's file and ref moves.

Odin's operator files (config.yml, .env) are never held only in memory during an
update. Before git rewrites the checkout, each is MOVED aside in its own folder
(an atomic rename that keeps its contents, mode, owner and any symlink) and moved
back afterwards; a manifest in data/ records the move first. An update that dies
between the two moves is put right by git_recovery.recover_interrupted_update()
at the next start, before the configuration is read (#862, Odin's PR #884 review).

A rollback switches back without discarding edits and undoes only our own
fast-forward, using the resolved release commit as the expected old ref.

Every function here blocks (git and the file system): call them off the event loop.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import BinaryIO

from ..permissions.persistence import write_private_atomic

PRESERVE = ("config.yml", ".env")
BACKUP_SUFFIX = ".odin-update-backup"
MANIFEST = Path("data") / "update-recovery.json"
MASTER = "refs/heads/master"


class GitStepError(Exception):
    """A git step failed; the message names it."""


@dataclass(frozen=True)
class StartState:
    """Where the checkout stood before the update."""

    head: str
    branch: str | None  # "refs/heads/<name>", or None for a detached HEAD
    master: str


@dataclass
class Transaction:
    start: StartState
    release: str = ""
    files: dict[str, bool] = field(default_factory=dict)  # name -> original skip-worktree
    applied: bool = False
    warnings: list[str] = field(default_factory=list)


def try_lease(root: Path) -> BinaryIO | None:
    """Never unlink this inode. Closing the handle (including on exit) releases it."""
    directory = root / "data"
    directory.mkdir(mode=0o700, exist_ok=True)
    handle = (directory / "update.lock").open("ab")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def checkout_version(base: str) -> str | None:
    try:
        with Path(base, "pyproject.toml").open("rb") as stream:
            version = tomllib.load(stream)["project"]["version"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return version if isinstance(version, str) else None


def backup_name(name: str) -> str:
    return f".{name}{BACKUP_SUFFIX}"


def _git(base: str, *args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", base, *args], capture_output=True, text=True,
                          timeout=timeout)


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value or "")


def _rev(base: str, ref: str) -> str:
    result = _git(base, "rev-parse", "--verify", "-q", ref, timeout=10)
    return _text(result.stdout).strip() if not result.returncode else ""


def capture_start(base: str) -> StartState:
    head = _rev(base, "HEAD")
    if not head:
        raise RuntimeError("Cannot capture current ref for rollback")
    branch = _git(base, "symbolic-ref", "-q", "HEAD", timeout=10)
    name = _text(branch.stdout).strip()
    if branch.returncode == 1:
        name = ""
    elif branch.returncode or not name.startswith("refs/heads/"):
        raise GitStepError("Cannot determine the current branch.")
    master = _rev(base, MASTER)
    if not master:
        raise GitStepError("Updating requires an existing local master branch.")
    return StartState(head, name or None, master)


def check_clean(base: str) -> None:
    if _git(base, "diff", "--cached", "--quiet", "HEAD").returncode:
        raise GitStepError("Cannot update with staged changes or an unreadable index.")
    result = _git(base, "diff", "--name-only", "-z", "HEAD", timeout=10)
    if result.returncode:
        raise GitStepError("Cannot check the worktree for local changes.")
    dirty = [f for f in _text(result.stdout).split("\0") if f and f not in PRESERVE]
    if dirty:
        raise GitStepError(f"Worktree has unexpected modifications ({', '.join(dirty[:5])}). "
                           "Only config.yml and .env are preserved automatically.")


def tracked_preserved(base: str) -> dict[str, bool]:
    """(name, skip-worktree) for each preserved file git tracks.

    Decided by git's exit codes, never its translated messages (#844).
    """
    found = {}
    for name in PRESERVE:
        probe = subprocess.run(
            ["git", "-C", base, "ls-files", "--error-unmatch", "-t", "--", name],
            capture_output=True, timeout=10,
        )
        if probe.returncode == 1:
            continue  # no template in this index; still preserve the operator file
        if probe.returncode != 0:
            raise GitStepError("preserved config checkout failed")
        found[name] = _text(probe.stdout).startswith("S ")
    return found


def _manifest(base: str) -> Path:
    return Path(base) / MANIFEST


def _write_manifest(base: str, purpose: str, tx: Transaction) -> None:
    write_private_atomic(_manifest(base), json.dumps({
        "purpose": purpose,
        "start": asdict(tx.start),
        "files": [{"name": name, "skip_worktree": skip} for name, skip in tx.files.items()],
    }, indent=2) + "\n")


def _drop_manifest(base: str) -> None:
    try:
        _manifest(base).unlink()
    except FileNotFoundError:
        pass


def _refuse_leftovers(base: str) -> None:
    for name in PRESERVE:
        if os.path.lexists(Path(base, backup_name(name))):
            raise GitStepError(
                f"an earlier update left {backup_name(name)} in place; restart Odin to "
                "restore it before updating")


def _swap_out(base: str, tx: Transaction, tracked: dict[str, bool], moved: list[str]) -> None:
    """The plan is fixed; only the index's templates and flags can change."""
    for name in tx.files:
        if tracked.get(name):
            result = _git(base, "update-index", "--no-skip-worktree", "--", name, timeout=10)
            if result.returncode != 0:
                raise GitStepError("preserved config checkout failed")
        path = Path(base, name)
        if os.path.lexists(path):
            os.rename(path, Path(base, backup_name(name)))
            moved.append(name)


def _swap_in(base: str, tx: Transaction, moved: list[str], errors: list[str]) -> None:
    """Restore bytes first. Only an index flag can be deferred until restart."""
    saved = False
    for name in moved:
        try:
            os.replace(Path(base, backup_name(name)), Path(base, name))
        except OSError:
            saved = True
            errors.append(f"restoring {name} failed (it is saved as {backup_name(name)})")
    flags = []
    for name, skip in tx.files.items():
        if not skip:
            continue
        try:
            if name not in tracked_preserved(base):
                continue  # this release no longer tracks the file
            result = _git(base, "update-index", "--skip-worktree", "--", name, timeout=10)
            if result.returncode != 0:
                flags.append(f"git update-index --skip-worktree {name} failed")
        except Exception:
            flags.append(f"git update-index --skip-worktree {name} raised")
    if not saved and not flags:
        _drop_manifest(base)
    elif flags and tx.applied and not errors:
        # The release and operator files are already in place. An index lock
        # would also prevent switching back. Finish pip and restart rather than
        # stranding the release; startup retries the flag without moving files.
        tx.warnings.extend(flags)
        _write_manifest(base, "retry flags", tx)
    else:
        errors.extend(flags)


def _checkout_templates(base: str, tracked: dict[str, bool]) -> None:
    for name in tracked:
        # The template goes back in place so git sees a clean tracked file.
        result = _git(base, "checkout", "--", name, timeout=10)
        if result.returncode != 0:
            raise GitStepError("preserved config checkout failed")


def _switch(base: str, *args: str) -> None:
    result = _git(base, "switch", "--no-guess", "--no-overwrite-ignore", *args)
    if result.returncode:
        raise GitStepError(f"git switch failed: {_text(result.stderr).strip()}")


def _expect_master(base: str, commit: str) -> None:
    if capture_start(base) != StartState(commit, MASTER, commit):
        raise GitStepError("HEAD or master changed outside this update; stopping.")


def _restore_refs(base: str, tx: Transaction) -> None:
    start = tx.start
    _expect_master(base, tx.release if tx.applied else start.master)
    if start.branch and start.branch != MASTER and _rev(base, start.branch) != start.head:
        raise GitStepError("The starting branch moved; refusing rollback.")
    if tx.applied and tx.release != start.master:
        # Get off master *before* moving its ref. A failed checkout must never
        # be followed by a ref write. CAS still protects a concurrent advance.
        _switch(base, "--detach", start.head)
        result = _git(base, "update-ref", MASTER, start.master, tx.release)
        if result.returncode:
            raise GitStepError("Conditional rollback of master failed.")
    elif not start.branch:
        _switch(base, "--detach", start.head)
    if start.branch:
        _switch(base, start.branch.removeprefix("refs/heads/"))
    tx.applied = False


def _fast_forward(base: str, tx: Transaction, errors: list[str]) -> None:
    switched = False
    try:
        if tx.start.branch != MASTER:
            _switch(base, "master")
            switched = True
        _expect_master(base, tx.start.master)
        result = _git(base, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore",
                      tx.release)
        if result.returncode:
            raise GitStepError(
                "fast-forward to release tag failed: " + _text(result.stderr).strip())
        # --ff-only also succeeds for a tag already behind master.
        _expect_master(base, tx.release)
        tx.applied = True
    except Exception as exc:
        errors.append(str(exc) or type(exc).__name__)
        if switched:  # a rejected merge on the original branch needs no undo
            _restore_refs(base, tx)


def _swap(base: str, tx: Transaction, target: str | None) -> list[str]:
    """Use the same plan in both directions, even across tracking changes."""
    check_clean(base)
    if target is not None:
        if capture_start(base) != tx.start:
            raise GitStepError("The checkout changed during fetch; stopping.")
        tx.release = _rev(base, f"refs/tags/{target}^{{commit}}")
        if not tx.release:
            raise GitStepError(f"fast-forward to release tag failed: cannot resolve {target}")
    else:
        _expect_master(base, tx.release)
    _refuse_leftovers(base)
    tracked = tracked_preserved(base)
    if target is not None:
        tx.files = {name: tracked.get(name, False) for name in PRESERVE}
    _write_manifest(base, f"update to {target}" if target else "rollback", tx)
    moved: list[str] = []
    errors: list[str] = []
    try:
        _swap_out(base, tx, tracked, moved)
        _checkout_templates(base, tracked)
        if target is not None:
            _fast_forward(base, tx, errors)
        else:
            _restore_refs(base, tx)
    except Exception as exc:
        errors.append(str(exc) or type(exc).__name__)
    finally:
        _swap_in(base, tx, moved, errors)
    return errors


def swap_and_fast_forward(base: str, target: str, tx: Transaction) -> list[str]:
    return _swap(base, tx, target)


def roll_back(base: str, tx: Transaction) -> list[str]:
    return _swap(base, tx, None)
