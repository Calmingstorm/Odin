"""Private, bounded retention of original user uploads on a local filesystem.

The application supplies the trusted data root and authenticated scope. A clip
reference is not authorization. This store does not probe or decode media.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

MAX_CLIP_BYTES = 50 * 1024 * 1024
MAX_RETENTION_SECONDS = 24 * 60 * 60
_UNAVAILABLE = "Audio upload storage is unavailable."
_MISSING = "Audio clip is unavailable. Please reattach it."
_BAD_SCOPE = "Invalid audio clip scope."
_REF = re.compile(r"clip_[0-9a-f]{64}")
_MIME = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*")


def _identifier(value: str, error: str) -> str:
    if (not isinstance(value, str) or not value or len(value) > 512
            or any(unicodedata.category(char).startswith("C") for char in value)
            or not value.strip()):
        raise ValueError(error)
    return value


def _scope(user_id: str, channel_id: str, credential: str, *, error: str) -> bytes:
    # Native Discord has no Web credential. Its empty scope must not collide
    # with a WebUI identity, even when the user and channel happen to match.
    parts = [_identifier(value, error) for value in (user_id, channel_id)]
    parts.append("" if credential == "" else _identifier(credential, error))
    return hashlib.sha256(json.dumps(parts).encode("ascii")).digest()


def _label(filename: str) -> str:
    if not isinstance(filename, str) or len(filename) > 4096:
        raise ValueError("Invalid audio filename.")
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if unicodedata.category(char)[0] not in "CZ"
                   or char == " ").strip()[:200].strip()
    return name if name not in ("", ".", "..") else "audio"


def _mime(media_type: str) -> str:
    if not isinstance(media_type, str) or len(media_type) > 512 or not media_type.isascii():
        raise ValueError("Invalid audio media type.")
    mime = media_type.partition(";")[0].strip().lower()
    if not _MIME.fullmatch(mime) or any(ord(char) < 32 or ord(char) == 127 for char in media_type):
        raise ValueError("Invalid audio media type.")
    return mime


def _private(info: os.stat_result, kind: int) -> bool:
    return (stat.S_IFMT(info.st_mode) == kind and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077)


@dataclass(frozen=True)
class _Store:
    directory: Path
    retention_seconds: int
    max_bytes: int
    max_clips: int

    def _db_path(self) -> Path:
        try:
            self.directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            # Persist the directory entry as well as SQLite's data/journal.
            fd = os.open(self.directory.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        if not _private(self.directory.lstat(), stat.S_IFDIR):
            raise ValueError(_UNAVAILABLE)
        path = self.directory / "clips.sqlite3"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not _private(info, stat.S_IFREG) or info.st_nlink != 1:
                raise ValueError(_UNAVAILABLE)
        finally:
            os.close(fd)
        return path

    @contextmanager
    def transaction(
        self, *, write: bool = True, initialize: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        # The private directory is reserved for this store. SQLite's rollback
        # journal handles interrupted operations; never unlink journal files.
        try:
            with closing(sqlite3.connect(self._db_path(), timeout=5)) as db, db:
                db.execute("PRAGMA synchronous=EXTRA")
                db.execute("PRAGMA secure_delete=ON")
                if initialize:
                    db.execute("PRAGMA auto_vacuum=FULL")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        except (OSError, sqlite3.Error):
            raise ValueError(_UNAVAILABLE) from None

    def initialize(self) -> None:
        with self.transaction(initialize=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS clips (
                ref BLOB PRIMARY KEY NOT NULL, scope BLOB NOT NULL,
                message_id TEXT NOT NULL, attachment_index INTEGER NOT NULL,
                filename TEXT NOT NULL, mime TEXT NOT NULL,
                received REAL NOT NULL, expires REAL NOT NULL,
                size INTEGER NOT NULL, digest BLOB NOT NULL, payload BLOB NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS clips_received ON clips(received)")
            self.prune(db, time.time())
            db.execute(
                "UPDATE clips SET expires = received + ? WHERE expires > received + ?",
                (self.retention_seconds, self.retention_seconds),
            )
            self.make_room(db, 0, 0)

    def prune(self, db: sqlite3.Connection, now: float) -> int:
        if not self.retention_seconds:
            return db.execute("DELETE FROM clips").rowcount
        return db.execute(
            "DELETE FROM clips WHERE expires <= ? OR received <= ?",
            (now, now - self.retention_seconds),
        ).rowcount

    def make_room(self, db: sqlite3.Connection, size: int, count: int) -> None:
        used, entries = db.execute("SELECT coalesce(sum(size), 0), count(*) FROM clips").fetchone()
        if used + size <= self.max_bytes and entries + count <= self.max_clips:
            return
        victims: list[tuple[int]] = []
        for row_id, stored in db.execute("SELECT rowid, size FROM clips ORDER BY received, rowid"):
            victims.append((row_id,))
            used -= stored
            entries -= 1
            if used + size <= self.max_bytes and entries + count <= self.max_clips:
                break
        db.executemany("DELETE FROM clips WHERE rowid = ?", victims)


_store: _Store | None = None
_live_retention: Callable[[], int] | None = None


def configure_audio_store(
    data_root: Path,
    *,
    retention_seconds: int = MAX_RETENTION_SECONDS,
    max_bytes: int = 512 * 1024 * 1024,
    max_clips: int = 1024,
    live_retention: Callable[[], int] | None = None,
) -> None:
    """Open and sweep an existing trusted data root at startup, before serving.

    Keep ``audio-uploads`` exclusively for this store. A zero retention disables
    storage and purges retained clips; values over 24 hours are capped. The byte
    quota counts original payloads, not SQLite metadata or journal overhead.
    Reconfigure only after draining active store calls.
    """
    global _store, _live_retention
    _store = None
    _live_retention = live_retention
    if (type(retention_seconds) is not int or retention_seconds < 0
            or type(max_bytes) is not int or max_bytes < 1
            or type(max_clips) is not int or max_clips < 1):
        raise ValueError("Invalid audio storage limits.")
    try:
        directory = data_root.absolute() / "audio-uploads"
    except OSError:
        raise ValueError(_UNAVAILABLE) from None
    store = _Store(directory, min(retention_seconds, MAX_RETENTION_SECONDS), max_bytes, max_clips)
    store.initialize()
    _store = store


def _configured() -> _Store:
    store = _store
    if store is None:
        raise ValueError(_UNAVAILABLE)
    if _live_retention is not None:
        return replace(store, retention_seconds=min(MAX_RETENTION_SECONDS, _live_retention()))
    return store


def sweep_audio_store() -> int:
    """Remove expired clips even when there is no new upload traffic."""
    store = _configured()
    with store.transaction() as db:
        return store.prune(db, time.time())


def store_clip(
    data: bytes, *, filename: str, media_type: str, user_id: str, channel_id: str,
    credential: str, message_id: str, index: int,
) -> str:
    """Atomically retain an upload and return a random, scoped reference.

    Cancellation of an async waiter cannot stop an already running worker
    thread. A successful but unclaimed commit is still bounded by quota and TTL.
    """
    received = time.time()
    store = _configured()
    if not isinstance(data, bytes) or not data or len(data) > MAX_CLIP_BYTES:
        raise ValueError("Invalid audio upload size.")
    if not store.retention_seconds or len(data) > store.max_bytes:
        raise ValueError("Audio upload cannot be retained under the storage limits.")
    scope = _scope(user_id, channel_id, credential, error=_BAD_SCOPE)
    _identifier(message_id, "Invalid audio source message.")
    if type(index) is not int or not 0 <= index < 2**63:
        raise ValueError("Invalid audio attachment index.")
    name, mime = _label(filename), _mime(media_type)
    clip = "clip_" + secrets.token_hex(32)
    ref, digest = hashlib.sha256(clip.encode("ascii")).digest(), hashlib.sha256(data).digest()
    expires = received + store.retention_seconds
    with store.transaction() as db:
        now = time.time()
        if expires <= now:
            raise ValueError(_MISSING)
        store.prune(db, now)
        store.make_room(db, len(data), 1)
        db.execute(
            "INSERT INTO clips VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ref, scope, message_id, index, name, mime, received, expires, len(data), digest, data),
        )
    return clip


@contextmanager
def _authorized(
    clip: str, *, user_id: str, channel_id: str, credential: str,
) -> Iterator[tuple[sqlite3.Connection, tuple]]:
    if not isinstance(clip, str) or not _REF.fullmatch(clip):
        raise ValueError(_MISSING)
    scope = _scope(user_id, channel_id, credential, error=_MISSING)
    store = _configured()
    if not store.retention_seconds:
        raise ValueError(_MISSING)
    with store.transaction(write=False) as db:
        now = time.time()
        row = db.execute(
            """SELECT rowid, filename, mime, digest, size FROM clips
                WHERE ref = ? AND scope = ? AND expires > ? AND received > ?""",
            (hashlib.sha256(clip.encode("ascii")).digest(), scope,
             now, now - store.retention_seconds),
        ).fetchone()
        if row is None:
            raise ValueError(_MISSING)
        yield db, row


def authorize_clip(
    clip: str, *, user_id: str, channel_id: str, credential: str, expected_sha256: str,
) -> None:
    """Reauthorize listener notes without reloading an already heard recording."""
    scope = _authorized(clip, user_id=user_id, channel_id=channel_id, credential=credential)
    with scope as (_, row):
        if not isinstance(row[3], bytes) or row[3].hex() != expected_sha256:
            raise ValueError(_MISSING)


def read_clip(
    clip: str, *, user_id: str, channel_id: str, credential: str,
) -> tuple[bytes, str, str]:
    """Authorize before loading the payload and return only intact originals."""
    scope = _authorized(clip, user_id=user_id, channel_id=channel_id, credential=credential)
    with scope as (db, row):
        row_id, filename, mime, digest, size = row
        # Bound the actual SQLite BLOB before materializing it, not just the
        # recorded size. The read transaction pins this snapshot until verified.
        payload = db.execute(
            """SELECT payload FROM clips WHERE rowid = ?
                AND length(payload) = ? AND size BETWEEN 1 AND ?""",
            (row_id, size, MAX_CLIP_BYTES),
        ).fetchone()
        if payload is None or not isinstance(payload[0], bytes):
            raise ValueError(_MISSING)
        data = payload[0]
        if hashlib.sha256(data).digest() != digest:
            raise ValueError(_MISSING)
        return data, filename, mime
