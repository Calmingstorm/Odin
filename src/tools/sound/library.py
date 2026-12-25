"""The clips made through this Odin: what each one is and how to get it again.

Odin works with our own short clip IDs. Only this list knows the service's task
IDs and which ChatGPT login owns them: a clip can be continued or fetched again
only by the login that made it. Clips made elsewhere, such as in the ChatGPT app,
are not in it.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass, field, fields
from pathlib import Path

DIRECTORY = Path("data") / "sound"
KEEP_DAYS = 30
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # nothing that reads like something else


@dataclass(frozen=True, slots=True)
class Clip:
    id: str
    created: float
    account: str | None = field(repr=False)
    # The service's task for each part, in order. Empty: a voice sample, or an order that
    # brought no clip. Neither is listed.
    tasks: tuple[str, ...] = field(repr=False)
    description: str
    path: str
    speech: bool = False
    voice: str = ""
    seconds: float = 0.0
    gain: float = 1.0
    digest: str = ""  # of the file we saved; empty until the audio is here

    @property
    def ready(self) -> bool:
        return bool(self.digest)


_COLUMNS = ", ".join(column.name for column in fields(Clip))


def new_id() -> str:
    return "snd_" + "".join(secrets.choice(_ALPHABET) for _ in range(6))


class ClipLibrary:
    def __init__(self, directory: Path = DIRECTORY) -> None:
        self.directory = directory

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.directory / "clips.sqlite3"
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
        with closing(sqlite3.connect(path, timeout=5)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS clips (id TEXT PRIMARY KEY, created REAL NOT NULL, "
                "account TEXT, tasks TEXT NOT NULL, description TEXT NOT NULL, path TEXT NOT NULL, "
                "speech INTEGER NOT NULL, voice TEXT NOT NULL, seconds REAL NOT NULL, "
                "gain REAL NOT NULL, digest TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS voices (id TEXT PRIMARY KEY, account TEXT)")
            yield db

    @staticmethod
    def _clip(row: tuple) -> Clip:
        values = dict(zip((column.name for column in fields(Clip)), row, strict=True))
        values["tasks"] = tuple(json.loads(values["tasks"]))
        values["speech"] = bool(values["speech"])
        return Clip(**values)

    def add(self, clip: Clip) -> None:
        """A new row. Never takes the place of a clip that already has this ID."""
        self._write("INSERT", clip)

    def save(self, clip: Clip) -> None:
        self._write("INSERT OR REPLACE", clip)

    def _write(self, insert: str, clip: Clip) -> None:
        row = [json.dumps(value) if isinstance(value, tuple) else value for value in astuple(clip)]
        with self._db() as db:
            db.execute(f"{insert} INTO clips ({_COLUMNS}) VALUES ({', '.join('?' * len(row))})",
                       row)

    def get(self, clip_id: str) -> Clip | None:
        with self._db() as db:
            row = db.execute(f"SELECT {_COLUMNS} FROM clips WHERE id = ? AND tasks != '[]'",
                             (clip_id,)).fetchone()
        return self._clip(row) if row else None

    def clips(self) -> list[Clip]:
        """Every clip, newest first."""
        with self._db() as db:
            rows = db.execute(f"SELECT {_COLUMNS} FROM clips WHERE tasks != '[]' "
                              "ORDER BY created DESC, rowid DESC").fetchall()
        return [self._clip(row) for row in rows]

    def own_voices(self, account: str | None, voice_ids: list[str]) -> None:
        """Remember which login a saved voice belongs to: no other one can use it."""
        with self._db() as db:
            db.executemany("INSERT OR REPLACE INTO voices (id, account) VALUES (?, ?)",
                           [(voice, account) for voice in voice_ids])

    def voice_owner(self, voice_id: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT account FROM voices WHERE id = ?", (voice_id,)).fetchone()
        return row[0] if row else None

    def forget_old(self, now: float) -> int:
        """Drop clips past their days and delete our copies. Posted files stay in the chat."""
        with self._db() as db:
            old = db.execute("SELECT id, path FROM clips WHERE created < ?",
                             (now - KEEP_DAYS * 86400,)).fetchall()
            for clip_id, path in old:
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError:
                    continue  # tried again on the next pass
                db.execute("DELETE FROM clips WHERE id = ?", (clip_id,))
        return len(old)


def sweep_clips(directory: Path = DIRECTORY) -> int:
    """The cleanup for the housekeeping timer. Creates nothing where no clip was ever made."""
    if not (directory / "clips.sqlite3").is_file():
        return 0
    return ClipLibrary(directory).forget_old(time.time())
