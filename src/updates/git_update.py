"""The git-checkout update's file and ref moves.

Odin's operator files (config.yml, .env) are never held only in memory during an
update. Before git rewrites a tracked one, it is MOVED aside in its own folder
(an atomic rename that keeps its contents, mode, owner and any symlink) and moved
back afterwards; a manifest in data/ records the move first. An update that dies
between the two moves is put right by git_recovery.recover_interrupted_update()
at the next start, before the configuration is read (#862, Odin's PR #884 review).

A rollback restores HEAD, the branch that was checked out and master to where
they were, so an update started from a detached HEAD never moves master.

Every function here blocks (git and the file system): call them off the event loop.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from ..permissions.persistence import write_private_atomic

PRESERVE = ("config.yml", ".env")
BACKUP_SUFFIX = ".odin-update-backup"
MANIFEST = Path("data") / "update-recovery.json"


class GitStepError(Exception):
    """A git step failed; the message names it."""


@dataclass(frozen=True)
class StartState:
    """Where the checkout stood before the update."""

    head: str
    branch: str | None  # "refs/heads/<name>", or None for a detached HEAD
    master: str | None  # refs/heads/master's commit, when it exists


def backup_name(name: str) -> str:
    return f".{name}{BACKUP_SUFFIX}"


def _git(base: str, *args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", base, *args], capture_output=True, text=True,
                          timeout=timeout)


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value or "")


def capture_start(base: str, head: str) -> StartState:
    branch = _git(base, "symbolic-ref", "-q", "HEAD", timeout=10)
    master = _git(base, "rev-parse", "--verify", "-q", "refs/heads/master", timeout=10)
    name = _text(branch.stdout).strip()
    commit = _text(master.stdout).strip()
    return StartState(
        head=head,
        branch=name if branch.returncode == 0 and name.startswith("refs/heads/") else None,
        master=commit if master.returncode == 0 and commit else None,
    )


def tracked_preserved(base: str) -> list[tuple[str, bool]]:
    """(name, skip-worktree) for each preserved file git tracks.

    Decided by git's exit codes, never its translated messages (#844).
    """
    found = []
    for name in PRESERVE:
        probe = subprocess.run(
            ["git", "-C", base, "ls-files", "--error-unmatch", "-t", "--", name],
            capture_output=True, timeout=10,
        )
        if probe.returncode == 1:
            continue  # untracked (e.g. .env): git never rewrites it
        if probe.returncode != 0:
            raise GitStepError("preserved config checkout failed")
        found.append((name, _text(probe.stdout).startswith("S ")))
    return found


def _manifest(base: str) -> Path:
    return Path(base) / MANIFEST


def _write_manifest(base: str, purpose: str, start: StartState,
                    entries: list[tuple[str, bool]]) -> None:
    write_private_atomic(_manifest(base), json.dumps({
        "purpose": purpose,
        "start": asdict(start),
        "files": [{"name": name, "skip_worktree": skip} for name, skip in entries],
    }, indent=2) + "\n")


def _drop_manifest(base: str) -> None:
    try:
        _manifest(base).unlink()
    except FileNotFoundError:
        pass


def _refuse_leftovers(base: str, entries: list[tuple[str, bool]]) -> None:
    for name, _skip in entries:
        if os.path.lexists(Path(base, backup_name(name))):
            raise GitStepError(
                f"an earlier update left {backup_name(name)} in place; restart Odin to "
                "restore it before updating")


def _swap_out(base: str, entries: list[tuple[str, bool]], moved: list[str]) -> None:
    """Move each tracked preserved file aside, clearing skip-worktree first.

    git refuses to rewrite a skip-worktree file with local changes, both in a
    fast-forward and in `reset --hard` ("Entry 'config.yml' not uptodate").
    """
    for name, skip in entries:
        if skip:
            result = _git(base, "update-index", "--no-skip-worktree", "--", name, timeout=10)
            if result.returncode != 0:
                raise GitStepError("preserved config checkout failed")
        path = Path(base, name)
        if os.path.lexists(path):
            os.rename(path, Path(base, backup_name(name)))
            moved.append(name)


def _swap_in(base: str, entries: list[tuple[str, bool]], moved: list[str],
             errors: list[str]) -> bool:
    """Move the operator files back over what git wrote; hide flagged ones again.

    Returns whether every moved file is back.
    """
    complete = True
    for name in moved:
        try:
            os.replace(Path(base, backup_name(name)), Path(base, name))
        except OSError:
            complete = False
            errors.append(f"restoring {name} failed (it is saved as {backup_name(name)})")
    for name, skip in entries:
        if not skip:
            continue
        try:
            result = _git(base, "update-index", "--skip-worktree", "--", name, timeout=10)
            if result.returncode != 0:
                errors.append(f"git update-index --skip-worktree {name} failed")
        except Exception:
            errors.append(f"git update-index --skip-worktree {name} raised")
    return complete


def _restore_refs(base: str, start: StartState, errors: list[str]) -> None:
    """Put master, HEAD (branch or detached) and the work tree back."""

    def step(*args: str) -> None:
        try:
            result = _git(base, *args)
            if result.returncode != 0:
                errors.append("code rollback command failed")
        except Exception:
            errors.append("code rollback command raised")

    if start.master:
        step("update-ref", "refs/heads/master", start.master)
    if start.branch:
        step("symbolic-ref", "HEAD", start.branch)
    else:
        step("update-ref", "--no-deref", "HEAD", start.head)
    step("reset", "--hard", start.head)


def _checkout_templates(base: str, entries: list[tuple[str, bool]]) -> None:
    for name, _skip in entries:
        # The template goes back in place so git sees a clean tracked file.
        result = _git(base, "checkout", "--", name, timeout=10)
        if result.returncode != 0:
            raise GitStepError("preserved config checkout failed")


def _fast_forward(base: str, target: str, start: StartState) -> None:
    if start.branch != "refs/heads/master":
        result = _git(base, "checkout", "master")
        if result.returncode != 0:
            raise GitStepError(f"checkout master failed: {_text(result.stderr).strip()}")
    result = _git(base, "merge", "--ff-only", target)
    if result.returncode != 0:
        raise GitStepError(f"fast-forward to release tag failed: {_text(result.stderr).strip()}")


def swap_and_fast_forward(base: str, target: str, start: StartState) -> list[str]:
    """Fast-forward to `target` with the operator files moved aside.

    Returns the problems ([] = done). On failure the refs, work tree and
    operator files are put back as they were.
    """
    try:
        entries = tracked_preserved(base)
        _refuse_leftovers(base, entries)
    except GitStepError as exc:
        return [str(exc)]
    _write_manifest(base, f"update to {target}", start, entries)
    moved: list[str] = []
    errors: list[str] = []
    failure: str | None = None
    refs_may_have_moved = False
    try:
        _swap_out(base, entries, moved)
        _checkout_templates(base, entries)
        refs_may_have_moved = True  # every preserved file is aside from here on
        _fast_forward(base, target, start)
    except Exception as exc:
        failure = str(exc) or type(exc).__name__
        if refs_may_have_moved:
            _restore_refs(base, start, errors)
    finally:
        if _swap_in(base, entries, moved, errors):
            _drop_manifest(base)
    return ([failure] if failure else []) + errors


def roll_back(base: str, start: StartState) -> list[str]:
    """Return the checkout to `start` with the operator files moved aside."""
    try:
        entries = tracked_preserved(base)
        _refuse_leftovers(base, entries)
    except GitStepError as exc:
        return [str(exc)]
    _write_manifest(base, "rollback", start, entries)
    moved: list[str] = []
    errors: list[str] = []
    try:
        _swap_out(base, entries, moved)
        _restore_refs(base, start, errors)
    except Exception as exc:
        errors.append(f"rollback stopped: {exc or type(exc).__name__}")
    finally:
        if _swap_in(base, entries, moved, errors):
            _drop_manifest(base)
    return errors
