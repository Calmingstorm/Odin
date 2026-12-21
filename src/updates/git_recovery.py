"""Put operator files back after a git self-update that died half-way.

The git update moves config.yml/.env aside before git rewrites them and records
that in data/update-recovery.json (src/updates/git_update.py). If the process is
killed between moving them aside and back, the next start calls
recover_interrupted_update() before it reads the configuration: each saved file
is moved back, skip-worktree flags are set again, and the update's status record
says what happened. Without the manifest this is a single stat and returns.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from .git_update import MANIFEST, PRESERVE, backup_name, try_lease


def _install_root() -> Path:
    path = Path(__file__).resolve().parent
    for _ in range(8):
        if (path / "pyproject.toml").is_file():
            return path
        if path.parent == path:
            break
        path = path.parent
    return Path(__file__).resolve().parents[2]


def recover_interrupted_update(root: Path | None = None) -> str | None:
    """Restore files an interrupted update left aside; returns a note, or None."""
    root = root or _install_root()
    manifest = root / MANIFEST
    if not manifest.is_file():
        return None
    lease = try_lease(root)
    if lease is None:
        return None  # the updater still owns these files
    with lease:
        return _restore(root, manifest) if manifest.is_file() else None


def _restore(root: Path, manifest: Path) -> str:
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        flags_only = data.get("purpose") == "retry flags"
        entries = [entry for entry in data.get("files", [])
                   if isinstance(entry, dict) and entry.get("name") in PRESERVE]
    except (OSError, ValueError, AttributeError):
        return f"the update recovery record {manifest} is unreadable; it was left in place"
    restored, problems = [], []
    for entry in entries:
        name = entry["name"]
        saved = root / backup_name(name)
        if not flags_only and os.path.lexists(saved):
            try:
                os.replace(saved, root / name)
                restored.append(name)
            except OSError as exc:
                problems.append(f"{name} ({exc.strerror})")
        if entry.get("skip_worktree"):
            result = subprocess.run(
                ["git", "-C", str(root), "update-index", "--skip-worktree", "--", name],
                capture_output=True, timeout=10, check=False)
            if result.returncode:
                problems.append(f"{name} (skip-worktree)")
    if problems:
        return "update files or flags could not be restored: " + ", ".join(problems)
    manifest.unlink(missing_ok=True)
    if flags_only:
        return "restored the update's skip-worktree flags"
    note = "Odin restarted in the middle of an update"
    if restored:
        note += f"; {' and '.join(restored)} were put back"
    _record_interrupted(root, note + ".")
    return note


def _record_interrupted(root: Path, message: str) -> None:
    status = root / "data" / "update-status.json"
    try:
        record = json.loads(status.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            record = {}
    except (OSError, ValueError):
        record = {}
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    record.update(state="interrupted", message=message, updated_at=now, finished_at=now,
                  install_type="git")
    try:
        temporary = status.with_name(f".{status.name}.recovery")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, status)
    except OSError:
        pass
