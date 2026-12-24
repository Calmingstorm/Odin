"""Private sidecar for web replies and later posts. No file or descriptor lives in a Session.

Only the session manager publishes and clears files. A chat's opaque reply id
survives save, archive and restore; readers must still match a current reply.
"""

from __future__ import annotations

import base64
import os
import secrets
import sqlite3
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path

from ..odin_log import get_logger

log = get_logger("sessions")

MAX_FILE_BYTES = 25 * 1024**2  # _WebChannel's capture limit
MAX_REPLY_FILES = 16
MAX_REPLY_BYTES = 100 * 1024**2
MAX_OWNER_BYTES = 256 * 1024**2
MAX_TOTAL_BYTES = 1024**3
MAX_TOTAL_FILES = 4096  # includes empty files


def owns_reply_channel(owner: str | None, channel: str) -> bool:
    """Retention and retrieval have the same scope, even for administrators."""
    return bool(owner) and (channel == owner or channel.startswith(f"web:{owner}:session:"))


class ReplyFiles:
    def __init__(self, persist_dir: Path) -> None:
        self.path = persist_dir / "reply-files" / "files.sqlite3"

    @contextmanager
    def _db(self, *, create=False):
        # Session storage is operator-controlled. Nothing supplied by a chat,
        # including the displayed filename, is ever used in a filesystem path.
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise OSError("Invalid reply file store")
        if create:
            self.path.parent.mkdir(mode=0o700, exist_ok=True)
            self.path.parent.chmod(0o700)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            self.path.chmod(0o600)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            if create:
                db.execute("PRAGMA auto_vacuum=FULL")
                db.execute("""CREATE TABLE IF NOT EXISTS files (
                    id TEXT PRIMARY KEY, owner TEXT, channel TEXT, reply TEXT,
                    filename TEXT, content_type TEXT, size INTEGER, data BLOB)""")
                db.execute("CREATE INDEX IF NOT EXISTS by_chat ON files(channel, owner, reply)")
            yield db

    @staticmethod
    def _trim(db, owner: str | None, limit: int) -> None:
        """Keep newest whole replies within budget, in the insert transaction."""
        rows = db.execute("""
            SELECT channel, reply, SUM(size), COUNT(*) FROM files
            WHERE ? IS NULL OR owner = ? GROUP BY channel, reply ORDER BY MAX(rowid) DESC
        """, (owner, owner)).fetchall()
        size = count = 0
        for i, (_, _, charge, files) in enumerate(rows):
            size += charge
            count += files
            if size > limit or count > MAX_TOTAL_FILES:
                db.executemany("DELETE FROM files WHERE channel=? AND reply=?",
                               [(cid, rid) for cid, rid, _, _ in rows[i:]])
                break

    def save(self, owner: str, channel: str, reply: str, files: list[dict],
             is_current: Callable[[], bool]) -> list[dict]:
        if not files:
            return []
        try:
            if len(files) > min(MAX_REPLY_FILES, MAX_TOTAL_FILES):
                raise ValueError("too many reply files")
            total = 0
            descriptors = []
            with self._db(create=True) as db:
                for file in files:
                    encoded = file["data"]
                    if len(encoded) > 4 * ((MAX_FILE_BYTES + 2) // 3):
                        raise ValueError("file too large")
                    data = base64.b64decode(encoded, validate=True)
                    total += len(data)
                    if len(data) > MAX_FILE_BYTES or total > min(
                        MAX_REPLY_BYTES, MAX_OWNER_BYTES, MAX_TOTAL_BYTES,
                    ):
                        raise ValueError("reply too large")
                    file_id = secrets.token_hex(16)
                    filename = file["filename"][:255]
                    mime = file["content_type"][:128]
                    db.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?,?)", (
                        file_id, owner, channel, reply, filename, mime, len(data), data,
                    ))
                    descriptors.append({"file_id": file_id, "filename": filename,
                                        "content_type": mime, "size": len(data)})
                self._trim(db, owner, MAX_OWNER_BYTES)
                self._trim(db, None, MAX_TOTAL_BYTES)
                # A reset or compaction during the insert invalidates the whole
                # transaction, including any quota evictions of other replies.
                if not is_current():
                    db.rollback()
                    return []
            return descriptors
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            # Limits or unavailable storage never spoil the live inline reply.
            log.warning("Could not retain web reply files: %s", type(exc).__name__)
            return []

    def clear(self, channels: set[str] | None = None) -> None:
        try:
            if not self.path.exists():
                return
            with self._db() as db:
                if channels is None:
                    db.execute("DELETE FROM files")
                else:
                    db.executemany("DELETE FROM files WHERE channel=?", [(c,) for c in channels])
        except (OSError, sqlite3.Error) as exc:
            # The durable session reset still fences reads of these replies.
            log.warning("Could not clear web reply files: %s", type(exc).__name__)

    def clear_posts(self, posts: set[tuple[str, str]]) -> None:
        try:
            if self.path.exists():
                with self._db() as db:
                    db.executemany("DELETE FROM files WHERE channel=? AND reply=?", posts)
        except (OSError, sqlite3.Error) as exc:
            log.warning("Could not clear old web post files: %s", type(exc).__name__)

    def descriptors(self, owner: str, channel: str) -> dict[str, list[dict]]:
        result: dict[str, list[dict]] = {}
        try:
            if self.path.exists():
                with self._db() as db:
                    for reply, file_id, filename, mime, size in db.execute("""
                        SELECT reply, id, filename, content_type, size FROM files
                        WHERE owner=? AND channel=? ORDER BY rowid
                    """, (owner, channel)):
                        result.setdefault(reply, []).append({
                            "file_id": file_id, "filename": filename,
                            "content_type": mime, "size": size,
                        })
        except (OSError, sqlite3.Error) as exc:
            log.warning("Could not list web reply files: %s", type(exc).__name__)
        return result

    def read(self, owner: str, channel: str, file_id: str) -> tuple[str, str, bytes] | None:
        try:
            if self.path.exists():
                with self._db() as db:
                    return db.execute("""
                        SELECT reply, filename, data FROM files
                        WHERE owner=? AND channel=? AND id=? AND length(data)<=?
                    """, (owner, channel, file_id, MAX_FILE_BYTES)).fetchone()
        except (OSError, sqlite3.Error) as exc:
            log.warning("Could not read web reply file: %s", type(exc).__name__)
        return None
