"""Full-text search index using SQLite FTS5.

Provides exact-match and keyword search to complement sqlite-vec semantic search.
Two tables: session_fts (archived conversations) and knowledge_fts (ingested docs).
"""
from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from ..credential_redaction import redact_credentials
from ..odin_log import get_logger
from .errors import SearchExecutionError, validate_search_query

log = get_logger("search.fts")


@dataclass(frozen=True)
class ChannelIndexAck:
    status: Literal["committed", "empty", "error"]
    count: int = 0


class FullTextIndex:
    """SQLite FTS5 index for sessions and knowledge chunks."""

    def __init__(self, db_path: str) -> None:
        self._conn: sqlite3.Connection | None = None
        # The shared connection uses ``check_same_thread=False`` and is
        # written concurrently from ``asyncio.to_thread`` call sites
        # (knowledge ingest, session archival, channel-log indexing).
        # Mirrors the fix already applied to KnowledgeStore:
        #  1. ``busy_timeout`` lets SQLite wait for contended locks
        #     instead of failing immediately.
        #  2. ``_write_lock`` serializes all access to this one connection,
        #     including reads and cursor fetches. These methods are
        #     synchronous (callers wrap them in ``asyncio.to_thread``), so a
        #     thread lock is used rather than an ``asyncio.Lock``. WAL permits
        #     concurrency on separate connections; it does not isolate callers
        #     sharing this connection's transaction and statement state. A
        #     reader entering a writer's open transaction fails with
        #     ``InterfaceError: bad parameter or other API misuse``. The name
        #     is kept; RLock lets same-thread nested queries proceed.
        self._write_lock = threading.RLock()
        self._channel_epoch = 0
        self._known_changes = 0
        try:
            conn = sqlite3.connect(db_path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            # Verify FTS5 is available
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts5_test USING fts5(x)")
            conn.execute("DROP TABLE _fts5_test")
            # Create tables
            conn.executescript("""
                CREATE VIRTUAL TABLE IF NOT EXISTS session_fts USING fts5(
                    doc_id UNINDEXED,
                    content,
                    channel_id UNINDEXED,
                    last_active UNINDEXED,
                    tokenize='unicode61 remove_diacritics 2'
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
                    chunk_id UNINDEXED,
                    content,
                    source UNINDEXED,
                    chunk_index UNINDEXED,
                    tokenize='unicode61 remove_diacritics 2'
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS channel_log_fts USING fts5(
                    content,
                    author UNINDEXED,
                    channel_id UNINDEXED,
                    timestamp UNINDEXED,
                    tokenize='unicode61 remove_diacritics 2'
                );
                CREATE TABLE IF NOT EXISTS channel_log_identity (
                    channel_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    fts_rowid INTEGER NOT NULL,
                    PRIMARY KEY (channel_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS channel_log_identity_fts_rowid
                    ON channel_log_identity(fts_rowid);
                CREATE TABLE IF NOT EXISTS channel_log_cursor (
                    channel_id TEXT PRIMARY KEY,
                    identity TEXT NOT NULL,
                    position TEXT
                );
            """)
            # Old cursors contain a JSONL position (a UUID on new messages),
            # not necessarily a Discord message identity. Keep those concepts
            # separate so a healthy UUID cursor is not forever inconsistent.
            if "position" not in {
                row[1] for row in conn.execute("PRAGMA table_info(channel_log_cursor)")
            }:
                conn.execute("ALTER TABLE channel_log_cursor ADD COLUMN position TEXT")
            self._conn = conn
            self._known_changes = conn.total_changes
            log.info("FTS5 index initialized at %s", db_path)
        except Exception as e:
            log.error("FTS5 init failed: %s", e)

    @property
    def available(self) -> bool:
        return self._conn is not None

    def _notice_untracked_changes(self) -> None:
        # data_version ignores this connection. Don't let a subsequent trusted
        # write hide a direct edit made outside the normal write paths.
        assert self._conn is not None
        if self._conn.total_changes != self._known_changes:
            self._channel_epoch += 1
            self._known_changes = self._conn.total_changes

    @contextmanager
    def _writing(self) -> Iterator[None]:
        """Account for successful local writes without invalidating channel checks."""
        with self._write_lock:
            assert self._conn is not None
            self._notice_untracked_changes()
            try:
                yield
                self._known_changes = self._conn.total_changes
            except BaseException:
                self._channel_epoch += 1
                raise

    def channel_check_version(self) -> tuple[int, int] | None:
        """Sample before scanning so a concurrent commit forces another check."""
        with self._write_lock:
            if self._conn is None:
                return None
            try:
                self._notice_untracked_changes()
                row = self._conn.execute("PRAGMA data_version").fetchone()
                return (row[0], self._channel_epoch) if row else None
            except sqlite3.Error:
                return None

    def _rollback_after_failure(self) -> None:
        """Discard an uncommitted replacement without masking its cause.

        A rollback that cannot run (closed or broken connection) must not
        replace the original exception, which the caller still reports.
        """
        try:
            self._conn.rollback()  # type: ignore[union-attr]
        except Exception as exc:
            log.error("FTS rollback failed: %s", exc)

    # --- Session methods ---

    def index_session(
        self, doc_id: str, content: str, channel_id: str, last_active: float,
    ) -> bool:
        if not self._conn:
            return False
        try:
            with self._writing():
                try:
                    # Delete existing then insert (FTS5 doesn't support upsert)
                    self._conn.execute(
                        "DELETE FROM session_fts WHERE doc_id = ?", (doc_id,),
                    )
                    self._conn.execute(
                        "INSERT INTO session_fts (doc_id, content, channel_id, last_active) "
                        "VALUES (?, ?, ?, ?)",
                        (doc_id, content, channel_id, str(last_active)),
                    )
                    self._conn.commit()
                except Exception:
                    # DELETE + INSERT is one logical replacement. Without this
                    # rollback a failed insert left the deletion pending on the
                    # shared connection, where another writer's later commit
                    # would make it durable and lose the prior searchable row.
                    self._rollback_after_failure()
                    raise
            return True
        except Exception as e:
            log.error("FTS session index failed for %s: %s", doc_id, e)
            return False

    def search_sessions(
        self, query: str, limit: int = 20, channel_id: str | None = None,
    ) -> list[dict]:
        if not self._conn:
            raise SearchExecutionError("full-text search is unavailable")
        fts_query = _prepare_query(query)
        if not fts_query:
            return []
        with self._write_lock:
            if channel_id:
                rows = self._conn.execute(
                    "SELECT doc_id, snippet(session_fts, 1, '>>>', '<<<', '...', 64), "
                    "channel_id, last_active, bm25(session_fts) as rank "
                    "FROM session_fts WHERE session_fts MATCH ? "
                    "AND channel_id = ? "
                    "ORDER BY rank LIMIT ?",
                    (fts_query, channel_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT doc_id, snippet(session_fts, 1, '>>>', '<<<', '...', 64), "
                    "channel_id, last_active, bm25(session_fts) as rank "
                    "FROM session_fts WHERE session_fts MATCH ? "
                    "ORDER BY rank LIMIT ?",
                    (fts_query, limit),
                ).fetchall()
        return [
            {
                "doc_id": r[0],
                "content": r[1],
                "channel_id": r[2],
                "timestamp": float(r[3]) if r[3] else 0.0,
                "type": "fts",
                "rank": r[4],
            }
            for r in rows
        ]

    def has_session(self, doc_id: str) -> bool:
        if not self._conn:
            return False
        with self._write_lock:
            row = self._conn.execute(
                "SELECT 1 FROM session_fts WHERE doc_id = ? LIMIT 1", (doc_id,),
            ).fetchone()
        return row is not None

    # --- Knowledge methods ---

    def index_knowledge_chunk(
        self, chunk_id: str, content: str, source: str, chunk_index: int,
    ) -> bool:
        if not self._conn:
            return False
        try:
            with self._writing():
                try:
                    self._conn.execute(
                        "DELETE FROM knowledge_fts WHERE chunk_id = ?", (chunk_id,),
                    )
                    self._conn.execute(
                        "INSERT INTO knowledge_fts (chunk_id, content, source, chunk_index) "
                        "VALUES (?, ?, ?, ?)",
                        (chunk_id, content, source, str(chunk_index)),
                    )
                    self._conn.commit()
                except Exception:
                    # DELETE + INSERT is one logical replacement. Do not leave
                    # the DELETE pending for a later writer to commit.
                    self._conn.rollback()
                    raise
            return True
        except Exception as e:
            log.error("FTS knowledge index failed for %s: %s", chunk_id, e)
            return False

    def replace_knowledge_source(
        self, source: str, rows: Iterable[tuple[str, str, int]],
    ) -> bool:
        """Replace every FTS row for a source in one transaction."""
        if not self._conn:
            return False
        try:
            with self._writing():
                try:
                    self._conn.execute("DELETE FROM knowledge_fts WHERE source = ?", (source,))
                    for chunk_id, content, chunk_index in rows:
                        self._conn.execute(
                            "DELETE FROM knowledge_fts WHERE chunk_id = ?", (chunk_id,),
                        )
                        self._conn.execute(
                            "INSERT INTO knowledge_fts (chunk_id, content, source, chunk_index) "
                            "VALUES (?, ?, ?, ?)",
                            (chunk_id, content, source, str(chunk_index)),
                        )
                    self._conn.commit()
                except Exception:
                    self._rollback_after_failure()
                    raise
            return True
        except Exception as exc:
            log.error("FTS knowledge replace failed for '%s': %s", source, exc)
            return False

    def index_absent_knowledge_chunks(self, rows: list[tuple[str, str, str, int]]) -> int:
        """Insert inventory-confirmed absent chunks atomically, without replacements.

        The caller owns knowledge reconciliation's write lock and supplies only
        absent rows. Avoid DELETE on the unindexed chunk_id column, and commit
        once for the whole backlog. A failed batch rolls back before row fallback.
        """
        if not self._conn or not rows:
            return 0
        try:
            with self._writing():
                try:
                    self._conn.executemany(
                        "INSERT INTO knowledge_fts (chunk_id, content, source, chunk_index) "
                        "VALUES (?, ?, ?, ?)",
                        [(str(chunk_id), content, source, str(chunk_index))
                         for chunk_id, content, source, chunk_index in rows],
                    )
                    self._conn.commit()
                except Exception:
                    self._rollback_after_failure()
                    raise
            return len(rows)
        except Exception as exc:
            log.error("FTS knowledge backlog index failed for %d chunk(s): %s", len(rows), exc)
            return 0

    def knowledge_chunk_sources(self) -> list[tuple[str, str]] | None:
        """Inventory all FTS chunk owners; None means unreadable, not empty."""
        if not self._conn:
            return None
        try:
            with self._write_lock:
                rows = self._conn.execute("SELECT chunk_id, source FROM knowledge_fts").fetchall()
            return [(str(row[0]), str(row[1])) for row in rows]
        except Exception as exc:
            log.error("FTS knowledge inventory failed: %s", exc)
            return None

    def search_knowledge(self, query: str, limit: int = 20) -> list[dict]:
        if not self._conn:
            raise SearchExecutionError("full-text search is unavailable")
        fts_query = _prepare_query(query)
        if not fts_query:
            return []
        with self._write_lock:
            rows = self._conn.execute(
                "SELECT chunk_id, snippet(knowledge_fts, 1, '>>>', '<<<', '...', 64), "
                "source, chunk_index, bm25(knowledge_fts) as rank "
                "FROM knowledge_fts WHERE knowledge_fts MATCH ? "
                "ORDER BY rank LIMIT ?",
                (fts_query, limit),
            ).fetchall()
        return [
            {
                "chunk_id": r[0],
                "content": r[1],
                "source": r[2],
                "chunk_index": int(r[3]) if r[3] else 0,
                "type": "fts",
                "rank": r[4],
            }
            for r in rows
        ]

    def delete_knowledge_chunks(self, chunk_ids: set[str]) -> int:
        """Delete exactly the named knowledge chunks and commit the change."""
        if not self._conn or not chunk_ids:
            return 0
        try:
            with self._writing():
                try:
                    placeholders = ",".join("?" for _ in chunk_ids)
                    cursor = self._conn.execute(
                        f"DELETE FROM knowledge_fts WHERE chunk_id IN ({placeholders})",
                        tuple(chunk_ids),
                    )
                    self._conn.commit()
                    return cursor.rowcount
                except Exception:
                    self._conn.rollback()
                    raise
        except Exception as exc:
            log.error("FTS knowledge chunk delete failed: %s", exc)
            return 0

    def delete_knowledge_source(self, source: str) -> int:
        if not self._conn:
            return 0
        try:
            with self._writing():
                try:
                    cursor = self._conn.execute(
                        "DELETE FROM knowledge_fts WHERE source = ?", (source,),
                    )
                    self._conn.commit()
                    rowcount = cursor.rowcount
                except Exception:
                    self._conn.rollback()
                    raise
            return rowcount
        except Exception as e:
            log.error("FTS knowledge delete failed for '%s': %s", source, e)
            return 0

    def count_knowledge_source(self, source: str) -> int:
        """Return the durable FTS row count for *source*."""
        if not self._conn:
            return 0
        with self._write_lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM knowledge_fts WHERE source = ?", (source,),
            ).fetchone()
        return int(row[0]) if row else 0

    def has_knowledge_source(self, source: str) -> bool:
        """Return whether any durable FTS row still names *source*."""
        if not self._conn:
            return False
        with self._write_lock:
            row = self._conn.execute(
                "SELECT 1 FROM knowledge_fts WHERE source = ? LIMIT 1", (source,),
            ).fetchone()
        return row is not None

    def has_knowledge_chunk(self, chunk_id: str) -> bool:
        if not self._conn:
            return False
        with self._write_lock:
            row = self._conn.execute(
                "SELECT 1 FROM knowledge_fts WHERE chunk_id = ? LIMIT 1", (chunk_id,),
            ).fetchone()
        return row is not None

    def get_knowledge_source_rows(
        self, source: str,
    ) -> list[tuple[str, str, int]] | None:
        """Return durable rows for *source*, or ``None`` if unreadable."""
        if not self._conn:
            return None
        try:
            with self._write_lock:
                rows = self._conn.execute(
                    "SELECT chunk_id, content, chunk_index FROM knowledge_fts "
                    "WHERE source = ? ORDER BY chunk_id",
                    (source,),
                ).fetchall()
            return [(str(row[0]), str(row[1]), int(row[2])) for row in rows]
        except Exception as exc:
            log.error("FTS knowledge verification failed for '%s': %s", source, exc)
            return None

    # --- Channel log methods ---

    def clear_channel_logs(self) -> bool:
        """Delete all rows from channel_log_fts.

        Called before a full re-index (e.g. after restart) to prevent duplicates.
        """
        if not self._conn:
            return False
        try:
            with self._writing():
                try:
                    self._conn.execute("DELETE FROM channel_log_fts")
                    self._conn.execute("DELETE FROM channel_log_identity")
                    self._conn.execute("DELETE FROM channel_log_cursor")
                    self._conn.commit()
                except BaseException:
                    self._rollback_after_failure()
                    raise
            return True
        except Exception as e:
            log.error("FTS channel log clear failed: %s", e)
            return False

    def index_channel_messages(self, messages: list[dict]) -> int:
        """Compatibility count API; cursor owners must use the typed batch API."""
        return self.index_channel_batch(messages).count

    def channel_cursor(self, channel_id: str) -> str | None:
        if not self._conn:
            raise SearchExecutionError("full-text search is unavailable")
        with self._write_lock:
            row = self._conn.execute(
                "SELECT COALESCE(position, identity) FROM channel_log_cursor WHERE channel_id=?",
                (channel_id,),
            ).fetchone()
            return row[0] if row else None

    def channel_needs_reconciliation(self, channel_id: str) -> bool:
        """Detect missing or inconsistent derived state without counting rows."""
        if not self._conn:
            raise SearchExecutionError("full-text search is unavailable")
        with self._write_lock:
            return self._channel_needs_reconciliation(channel_id)

    def untagged_channel_snapshot(self) -> frozenset | None:
        """Channels with an FTS row lacking a matching identity, for one indexing pass.

        ``channel_id`` is UNINDEXED in the FTS5 table, so the per-channel form of
        this predicate scans the whole table once per channel. This is the same
        anti-join (rowid AND channel), run once and fully materialized under the
        connection lock. ``None`` means unavailable: callers fall back to the
        fresh per-channel checks, never to an empty, healthy set.
        """
        if not self._conn:
            return None
        try:
            with self._write_lock:
                rows = self._conn.execute(
                    "SELECT DISTINCT f.channel_id FROM channel_log_fts AS f WHERE NOT EXISTS "
                    "(SELECT 1 FROM channel_log_identity AS i "
                    "WHERE i.fts_rowid=f.rowid AND i.channel_id=f.channel_id)"
                ).fetchall()
        except sqlite3.Error:
            log.warning("Channel FTS untagged-row snapshot failed; using per-channel checks")
            return None
        return frozenset(row[0] for row in rows)

    def channel_needs_reconciliation_cached(
        self, channel_id: str, untagged: frozenset,
    ) -> bool:
        """``channel_needs_reconciliation`` with the untagged predicate from a snapshot.

        Only that predicate comes from ``untagged`` (taken in this indexing pass);
        the cursor, anchor and dangling/wrong-channel identity checks stay fresh.
        """
        if not self._conn:
            raise SearchExecutionError("full-text search is unavailable")
        with self._write_lock:
            return self._channel_needs_reconciliation(channel_id, untagged=untagged)

    def channel_anchor_missing(self, channel_id: str) -> bool:
        """Only point lookups on the steady-state path."""
        with self._write_lock:
            return self._channel_anchor_missing(channel_id)

    def _channel_anchor_missing(self, channel_id: str) -> bool:
        assert self._conn is not None
        cursor = self._conn.execute(
            "SELECT identity, position FROM channel_log_cursor WHERE channel_id=?",
            (channel_id,),
        ).fetchone()
        if cursor is None:
            return True
        # Empty-content records advance the source position but create no FTS
        # row. An empty anchor with an explicit position means none was indexed
        # yet; otherwise the anchor must name a real indexed message.
        if cursor[0] or cursor[1] is None:
            if not self._conn.execute(
                "SELECT 1 FROM channel_log_identity WHERE channel_id=? AND message_id=? LIMIT 1",
                (channel_id, cursor[0]),
            ).fetchone():
                return True
        return False

    def _channel_needs_reconciliation(
        self, channel_id: str, *, untagged: frozenset | None = None,
    ) -> bool:
        """Caller holds the connection lock; also rechecked before replacement."""
        assert self._conn is not None
        if self._channel_anchor_missing(channel_id):
            return True
        if untagged is not None:
            if channel_id in untagged:
                return True
        elif self._conn.execute(
            "SELECT 1 FROM channel_log_fts AS f WHERE f.channel_id=? AND NOT EXISTS "
            "(SELECT 1 FROM channel_log_identity AS i "
            "WHERE i.fts_rowid=f.rowid AND i.channel_id=f.channel_id) LIMIT 1",
            (channel_id,),
        ).fetchone():
            return True
        return self._conn.execute(
            "SELECT 1 FROM channel_log_identity AS i WHERE i.channel_id=? AND NOT EXISTS "
            "(SELECT 1 FROM channel_log_fts AS f "
            "WHERE f.rowid=i.fts_rowid AND f.channel_id=i.channel_id) LIMIT 1",
            (channel_id,),
        ).fetchone() is not None

    def index_channel_batch(
        self, messages: list[dict], *, channel_id: str | None = None,
        cursor_identity: str | None = None,
    ) -> ChannelIndexAck:
        """Commit rows and consumed identity together, or acknowledge no progress."""
        return self._commit_channel_batches(
            [messages], channel_id=channel_id, cursor_identity=cursor_identity,
        )

    def reconcile_channel_batches(
        self, channel_id: str, batches: Iterable[list[dict]], *, deadline: float,
    ) -> ChannelIndexAck:
        """Replace an inconsistent channel after every source batch is indexed.

        Timeouts/errors roll back both the old rows and cursor. No intermediate
        batch is visible or acknowledged, including through this connection's
        public channel search API. Other database connections see the old WAL
        snapshot until the complete replacement commits.
        """
        return self._commit_channel_batches(
            batches, channel_id=channel_id, reconcile=True, deadline=deadline,
        )

    def _commit_channel_batches(
        self, batches: Iterable[list[dict]], *, channel_id: str | None,
        cursor_identity: str | None = None, reconcile: bool = False,
        deadline: float | None = None,
    ) -> ChannelIndexAck:
        if not self._conn:
            return ChannelIndexAck("error")
        try:
            with self._writing():
                try:
                    if deadline is not None:
                        # Bound long SQLite statements as well as the source loop.
                        self._conn.set_progress_handler(
                            lambda: int(time.monotonic() >= deadline), 1000,
                        )
                    if reconcile and channel_id is not None:
                        if not self._channel_needs_reconciliation(channel_id):
                            return ChannelIndexAck("empty")  # another indexer won
                    anchor = ""
                    if not reconcile and channel_id is not None:
                        previous = self._conn.execute(
                            "SELECT identity FROM channel_log_cursor WHERE channel_id=?",
                            (channel_id,),
                        ).fetchone()
                        if previous:
                            anchor = previous[0]
                    inserted = 0
                    started = False
                    for messages in batches:
                        if not messages:
                            continue
                        if reconcile and not started:
                            self._conn.execute(
                                "DELETE FROM channel_log_fts WHERE channel_id=?", (channel_id,),
                            )
                            self._conn.execute(
                                "DELETE FROM channel_log_identity WHERE channel_id=?",
                                (channel_id,),
                            )
                            self._conn.execute(
                                "DELETE FROM channel_log_cursor WHERE channel_id=?", (channel_id,),
                            )
                            started = True
                        for message in messages:
                            if deadline is not None and time.monotonic() >= deadline:
                                raise TimeoutError("Channel reconciliation deadline")
                            if not message.get("content"):
                                continue
                            row = (
                                redact_credentials(message["content"]),
                                redact_credentials(message.get("author", "Unknown")),
                                str(message.get("channel_id", "")),
                                str(message.get("ts", 0.0)),
                            )
                            message_id = str(message.get("message_id", "") or "")
                            if message_id:
                                if row[2] == channel_id:
                                    anchor = message_id
                                existing = self._conn.execute(
                                    "SELECT fts_rowid FROM channel_log_identity "
                                    "WHERE channel_id=? AND message_id=?", (row[2], message_id),
                                ).fetchone()
                                if existing:
                                    continue
                            cursor = self._conn.execute(
                                "INSERT INTO channel_log_fts "
                                "(content, author, channel_id, timestamp) VALUES (?, ?, ?, ?)", row,
                            )
                            inserted += 1
                            if message_id:
                                self._conn.execute(
                                    "INSERT INTO channel_log_identity VALUES (?, ?, ?)",
                                    (row[2], message_id, cursor.lastrowid),
                                )
                            else:
                                # Compatibility imports can create untagged rows.
                                self._channel_epoch += 1
                        if reconcile:
                            cursor_identity = messages[-1]["log_identity"]
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError("Channel reconciliation deadline")
                    if channel_id is not None and cursor_identity is not None:
                        self._conn.execute(
                            "INSERT OR REPLACE INTO channel_log_cursor "
                            "(channel_id, identity, position) VALUES (?, ?, ?)",
                            (channel_id, anchor, cursor_identity),
                        )
                    self._conn.commit()
                except BaseException:
                    self._conn.set_progress_handler(None, 0)
                    self._rollback_after_failure()
                    raise
                finally:
                    self._conn.set_progress_handler(None, 0)
            return ChannelIndexAck("committed" if inserted else "empty", inserted)
        except Exception as e:
            log.error("FTS channel log index failed: %s", e)
            return ChannelIndexAck("error")

    def remove_channel_message(self, channel_id: str, message_id: str) -> bool:
        """Remove only identity-tagged derived rows; never infer legacy identity."""
        if not self._conn or not message_id:
            return False
        try:
            with self._writing():
                try:
                    self._conn.execute(
                        "DELETE FROM channel_log_fts WHERE rowid IN "
                        "(SELECT fts_rowid FROM channel_log_identity "
                        "WHERE channel_id=? AND message_id=?)",
                        (channel_id, message_id),
                    )
                    self._conn.execute(
                        "DELETE FROM channel_log_identity WHERE channel_id=? AND message_id=?",
                        (channel_id, message_id),
                    )
                    self._conn.commit()
                except BaseException:
                    self._rollback_after_failure()
                    raise
            return True
        except Exception:
            return False

    def search_channel_logs(
        self, query: str, limit: int = 20, channel_id: str | None = None,
    ) -> list[dict]:
        # A shared connection sees its own uncommitted writes. Do not expose a
        # partially reconciled channel to same-connection readers.
        with self._write_lock:
            return self._search_channel_logs(query, limit, channel_id)

    def _search_channel_logs(
        self, query: str, limit: int = 20, channel_id: str | None = None,
    ) -> list[dict]:
        """Search the channel_log_fts table.

        Returns dicts with content, author, channel_id, timestamp, type="channel".
        """
        if not self._conn:
            raise SearchExecutionError("full-text search is unavailable")
        fts_query = _prepare_query(query)
        if not fts_query:
            return []
        if channel_id:
            rows = self._conn.execute(
                "SELECT snippet(channel_log_fts, 0, '>>>', '<<<', '...', 64), "
                "author, channel_id, timestamp, bm25(channel_log_fts) as rank, "
                "(SELECT message_id FROM channel_log_identity i "
                "WHERE i.fts_rowid=channel_log_fts.rowid "
                "AND i.channel_id=channel_log_fts.channel_id) "
                "FROM channel_log_fts WHERE channel_log_fts MATCH ? "
                "AND channel_id = ? "
                "ORDER BY rank LIMIT ?",
                (fts_query, channel_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT snippet(channel_log_fts, 0, '>>>', '<<<', '...', 64), "
                "author, channel_id, timestamp, bm25(channel_log_fts) as rank, "
                "(SELECT message_id FROM channel_log_identity i "
                "WHERE i.fts_rowid=channel_log_fts.rowid "
                "AND i.channel_id=channel_log_fts.channel_id) "
                "FROM channel_log_fts WHERE channel_log_fts MATCH ? "
                "ORDER BY rank LIMIT ?",
                (fts_query, limit),
            ).fetchall()
        return [
            {
                "content": r[0],
                "author": r[1],
                "channel_id": r[2],
                "timestamp": float(r[3]) if r[3] else 0.0,
                "type": "channel",
                "rank": r[4],
                "message_id": r[5],
            }
            for r in rows
        ]


def _prepare_query(raw: str) -> str:
    """Quote each whitespace-delimited term for literal FTS5 implicit-AND search.

    Advanced FTS5 syntax is deliberately unsupported. Quoting terms separately
    preserves the ordinary multi-term AND semantics without converting the whole
    query into an adjacent phrase.
    """
    validate_search_query(raw)
    raw = raw.strip()
    if not raw:
        return ""
    quoted = []
    for term in raw.split():
        escaped = term.replace('"', '""')
        quoted.append(f'"{escaped}"')
    return " ".join(quoted)
