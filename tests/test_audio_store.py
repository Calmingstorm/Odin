from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.audio import store

SCOPE = {"user_id": "test-user", "channel_id": "test-channel", "credential": "test-credential"}
PAYLOAD = b"synthetic original audio bytes"
MISSING = "Audio clip is unavailable. Please reattach it."
UNAVAILABLE = "Audio upload storage is unavailable."


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_store", None)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    value = SimpleNamespace(now=100_000.0)
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: value.now))
    return value


@pytest.fixture
def path(tmp_path: Path) -> Path:
    store.configure_audio_store(tmp_path)
    return tmp_path / "audio-uploads" / "clips.sqlite3"


@pytest.fixture
def db(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path)) as connection:
        yield connection


def put(data: bytes = PAYLOAD, /, **overrides: str | int) -> str:
    values = {**SCOPE, "filename": "voice.ogg", "media_type": "audio/ogg",
              "message_id": "message-42", "index": 3, **overrides}
    return store.store_clip(
        data, filename=str(values["filename"]), media_type=str(values["media_type"]),
        user_id=str(values["user_id"]), channel_id=str(values["channel_id"]),
        credential=str(values["credential"]), message_id=str(values["message_id"]),
        index=int(values["index"]),
    )


def test_private_round_trip_and_restart(tmp_path: Path, path: Path, db: sqlite3.Connection) -> None:
    ref = put(filename="C:\\secret\\path/voice\n\u202e.ogg", media_type="Audio/OGG; codecs=opus")
    other = put()
    assert other != ref
    assert re.fullmatch(r"clip_[0-9a-f]{64}", ref)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    row = db.execute("SELECT message_id, attachment_index, digest FROM clips LIMIT 1").fetchone()
    assert row == ("message-42", 3, hashlib.sha256(PAYLOAD).digest())
    assert db.execute("PRAGMA auto_vacuum").fetchone() == (1,)
    contents = path.read_bytes()
    assert all(value.encode() not in contents for value in [ref, *SCOPE.values(), "secret"])
    store.configure_audio_store(tmp_path)
    assert store.read_clip(ref, **SCOPE) == (PAYLOAD, "voice.ogg", "audio/ogg")


@pytest.mark.parametrize("key", [*SCOPE])
def test_scope_mismatch_is_indistinguishable_from_missing(path: Path, key: str) -> None:
    ref = put()
    with pytest.raises(ValueError) as denied:
        store.read_clip(ref, **{**SCOPE, key: "other"})
    with pytest.raises(ValueError) as missing:
        store.read_clip("clip_" + "0" * 64, **SCOPE)
    assert str(denied.value) == str(missing.value) == MISSING


def test_malformed_ref_and_scope(path: Path) -> None:
    ref = put()
    with pytest.raises(ValueError, match="reattach"):
        store.read_clip("../../clips.sqlite3", **SCOPE)
    with pytest.raises(ValueError, match="reattach"):
        store.read_clip(ref, **{**SCOPE, "credential": ""})


@pytest.mark.parametrize("damage", ["payload = zeroblob(size)", "size = size + 1",
                                    "payload = cast(payload AS TEXT)"])
def test_corruption_is_rejected(path: Path, db: sqlite3.Connection, damage: str) -> None:
    ref = put()
    with db:
        db.execute(f"UPDATE clips SET {damage}")  # fixed test literals
    with pytest.raises(ValueError, match="reattach"):
        store.read_clip(ref, **SCOPE)


def test_expiry_clamp_and_sweep(tmp_path: Path, clock: SimpleNamespace) -> None:
    store.configure_audio_store(tmp_path, retention_seconds=999_999)
    ref = put()
    clock.now += 86_399
    assert store.sweep_audio_store() == 0
    assert store.read_clip(ref, **SCOPE)[0] == PAYLOAD
    clock.now += 1
    with pytest.raises(ValueError, match="reattach"):
        store.read_clip(ref, **SCOPE)
    assert store.sweep_audio_store() == 1
    assert store.sweep_audio_store() == 0


def test_restart_shortens_retention(tmp_path: Path, clock: SimpleNamespace) -> None:
    store.configure_audio_store(tmp_path, retention_seconds=60)
    old = put()
    clock.now += 20
    fresh = put()
    store.configure_audio_store(tmp_path, retention_seconds=10)
    store.configure_audio_store(tmp_path)
    with pytest.raises(ValueError, match="reattach"):
        store.read_clip(old, **SCOPE)
    assert store.read_clip(fresh, **SCOPE)[0] == PAYLOAD
    clock.now += 11
    assert store.sweep_audio_store() == 1


def test_disable_purges_even_after_clock_moves_backwards(
    tmp_path: Path, clock: SimpleNamespace,
) -> None:
    store.configure_audio_store(tmp_path)
    ref = put()
    clock.now -= 1
    store.configure_audio_store(tmp_path, retention_seconds=0)
    with pytest.raises(ValueError, match="storage limits"):
        put()
    with pytest.raises(ValueError, match="reattach"):
        store.read_clip(ref, **SCOPE)
    store.configure_audio_store(tmp_path)
    with pytest.raises(ValueError, match="reattach"):
        store.read_clip(ref, **SCOPE)


def test_byte_quota_and_invalid_upload_preserve_existing(
    tmp_path: Path, clock: SimpleNamespace,
) -> None:
    store.configure_audio_store(tmp_path, max_bytes=6)
    old = put(b"111")
    clock.now += 1
    keep = put(b"222")
    with pytest.raises(ValueError, match="storage limits"):
        put(b"oversize")
    assert store.read_clip(old, **SCOPE)[0] == b"111"
    clock.now += 1
    newest = put(b"3")
    with pytest.raises(ValueError, match="reattach"):
        store.read_clip(old, **SCOPE)
    assert store.read_clip(keep, **SCOPE)[0] == b"222"
    assert store.read_clip(newest, **SCOPE)[0] == b"3"


def test_count_quota_under_concurrent_writers(tmp_path: Path) -> None:
    store.configure_audio_store(tmp_path, max_clips=3)
    with ThreadPoolExecutor(max_workers=8) as pool:
        refs = set(pool.map(put, [PAYLOAD] * 16))
    assert len(refs) == 16
    path = tmp_path / "audio-uploads" / "clips.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM clips").fetchone() == (3,)
    store.configure_audio_store(tmp_path, max_clips=1)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM clips").fetchone() == (1,)


@pytest.mark.parametrize("outcome", ["cancel", "collision"])
def test_rollback_restores_evictions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    store.configure_audio_store(tmp_path, max_clips=2)
    old = put()
    newer = put()
    if outcome == "cancel":
        make_room = store._Store.make_room

        def cancel_after_eviction(
            self: store._Store, db: sqlite3.Connection, size: int, count: int,
        ) -> None:
            make_room(self, db, size, count)
            raise asyncio.CancelledError

        monkeypatch.setattr(store._Store, "make_room", cancel_after_eviction)
        with pytest.raises(asyncio.CancelledError):
            put()
    else:
        monkeypatch.setattr(secrets, "token_hex", lambda _: newer.removeprefix("clip_"))
        with pytest.raises(ValueError, match=re.escape(UNAVAILABLE)):
            put()
    assert store.read_clip(old, **SCOPE)[0] == PAYLOAD
    assert store.read_clip(newer, **SCOPE)[0] == PAYLOAD


def test_recover_after_process_exits_before_commit(tmp_path: Path, path: Path) -> None:
    ref = put()
    result = subprocess.run(
        [sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=1')
db.execute('BEGIN IMMEDIATE')
db.execute('DELETE FROM clips')
db.execute('INSERT INTO clips VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, zeroblob(1048576))',
           (b'x', b'y', 'test', 0, 'voice.ogg', 'audio/ogg', 1, 2, 1048576, b'z'))
os._exit(47)
""", str(path)], check=False, timeout=15,
    )
    assert result.returncode == 47
    assert path.with_name("clips.sqlite3-journal").is_file()
    store.configure_audio_store(tmp_path)
    assert store.read_clip(ref, **SCOPE)[0] == PAYLOAD
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM clips").fetchone() == (1,)


@pytest.mark.parametrize(("overrides", "error"), [
    ({"user_id": "   "}, "scope"), ({"channel_id": "\n"}, "scope"),
    ({"credential": "x" * 513}, "scope"), ({"message_id": ""}, "source message"),
    ({"index": -1}, "attachment index"), ({"index": 2**63}, "attachment index"),
    ({"filename": "x" * 4097}, "filename"), ({"media_type": "bad"}, "media type"),
    ({"media_type": "audio/ogg;\r\nx"}, "media type"), ({"media_type": "audió/ogg"}, "media type"),
])
def test_metadata_validation(path: Path, overrides: dict[str, str | int], error: str) -> None:
    with pytest.raises(ValueError, match=error):
        put(**overrides)


def test_filename_fallback_and_bound(path: Path) -> None:
    assert store.read_clip(put(filename="../.."), **SCOPE)[1] == "audio"
    assert len(store.read_clip(put(filename="x" * 210), **SCOPE)[1]) == 200


def test_source_cap(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "MAX_CLIP_BYTES", 3)
    assert store.read_clip(put(b"123"), **SCOPE)[0] == b"123"
    for data in (b"", b"1234"):
        with pytest.raises(ValueError, match="upload size"):
            put(data)


def test_expiry_while_waiting_to_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store.configure_audio_store(tmp_path, retention_seconds=1)
    times = iter([1.0, 2.0])
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: next(times)))
    with pytest.raises(ValueError, match="reattach"):
        put()


@pytest.mark.parametrize("damage", ["open-dir", "open-db", "dir-link", "db-link", "hardlink"])
def test_refuses_non_private_paths(tmp_path: Path, path: Path, damage: str) -> None:
    if damage == "open-dir":
        path.parent.chmod(0o755)
    elif damage == "open-db":
        path.chmod(0o644)
    elif damage == "dir-link":
        target = path.parent.rename(tmp_path / "actual-directory")
        path.parent.symlink_to(target, target_is_directory=True)
    elif damage == "db-link":
        target = path.rename(tmp_path / "actual.sqlite3")
        path.symlink_to(target)
    else:
        (tmp_path / "hardlink").hardlink_to(path)
    with pytest.raises(ValueError, match=re.escape(UNAVAILABLE)):
        store.configure_audio_store(tmp_path)
    with pytest.raises(ValueError, match=re.escape(UNAVAILABLE)):
        put()


def test_unconfigured_and_invalid_limits(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=re.escape(UNAVAILABLE)):
        store.sweep_audio_store()
    for key in ("retention_seconds", "max_bytes", "max_clips"):
        with pytest.raises(ValueError, match="storage limits"):
            store.configure_audio_store(tmp_path, **{key: -1})
