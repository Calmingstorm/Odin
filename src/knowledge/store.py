"""Knowledge base store — semantic search over ingested documents.

Uses SQLite + sqlite-vec for vector storage and FTS5 for keyword search.
Documents are chunked into ~500-token segments with overlap for better retrieval.
"""

from __future__ import annotations

import asyncio
import difflib
import functools
import hashlib
import re
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Concatenate, Literal, ParamSpec, TypeVar

from ..async_utils import to_thread_settled
from ..odin_log import get_logger
from ..search.errors import SearchExecutionError, validate_search_query
from ..search.hybrid import reciprocal_rank_fusion
from ..search.sqlite_vec import load_extension, serialize_vector

if TYPE_CHECKING:
    from ..search.embedder import LocalEmbedder
    from ..search.fts import FullTextIndex

log = get_logger("knowledge")

_P = ParamSpec("_P")
_R = TypeVar("_R")
_S = TypeVar("_S", bound="KnowledgeStore")


def _serialized(
    method: Callable[Concatenate[_S, _P], _R],
) -> Callable[Concatenate[_S, _P], _R]:
    """Hold the store's connection lock for the whole synchronous method.

    Every ``asyncio.to_thread`` caller, and a few event-loop callers, share one
    connection. WAL isolates separate connections, not callers sharing one: a
    reader inside another thread's open write transaction fails with
    ``InterfaceError`` or misses rows that are there, and concurrent reads of
    one statement can corrupt CPython 3.12's statement cache
    (python/cpython#118172). Unlocked, ``list_sources`` returned an empty
    list beside a writer.

    A write holds the lock through its FTS replacement and verification, which
    can wait on the FTS lock and SQLite's busy timeout, so there is no small
    bound on the wait: event-loop callers reach these methods through a worker
    thread (``asyncio.to_thread``).
    """

    @functools.wraps(method)
    def wrapper(self: _S, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        with self._conn_lock:
            return method(self, *args, **kwargs)

    return wrapper

CHUNK_SIZE = 1500  # chars per chunk (~375 tokens)
CHUNK_OVERLAP = 200  # overlap between chunks
VECTOR_DIM = 384  # must match LocalEmbedder.DIMENSIONS
NEAR_DUPE_THRESHOLD = 0.8  # chunk overlap ratio to consider near-duplicate

# --- Typed ingest outcomes (gist M7) ---------------------------------------
# ingest() used to report every dedup skip as 0, which a caller can only read
# as "nothing durable was written" — i.e. a durability failure. These names
# separate the five results a caller must distinguish:
#   stored     — a complete replacement was written and verified
#   unchanged  — this source already holds exactly this document, durably
#   duplicate  — identical content is already stored durably under another source
#   conflict   — a near-duplicate of another source is already stored durably
#   failure    — nothing durable was written (the original 0 contract)
IngestStatus = Literal["stored", "unchanged", "duplicate", "conflict", "failure"]

INGEST_STORED: IngestStatus = "stored"
INGEST_UNCHANGED: IngestStatus = "unchanged"
INGEST_DUPLICATE: IngestStatus = "duplicate"
INGEST_CONFLICT: IngestStatus = "conflict"
INGEST_FAILURE: IngestStatus = "failure"


class IngestOutcome(int):
    """Chunk count carrying the typed outcome of the ingest that produced it.

    Subclasses ``int`` on purpose: the established chunk-count contract
    (``count == 0``, ``count > 0``, storing the value in an import result)
    keeps working for every existing caller, including callers holding a
    pre-existing ``int`` from an older store or from a test double.
    """

    status: IngestStatus
    duplicate_of: str

    def __new__(
        cls,
        chunks: int,
        status: IngestStatus = "failure",
        duplicate_of: str = "",
    ) -> IngestOutcome:
        outcome = super().__new__(cls, chunks)
        outcome.status = status
        outcome.duplicate_of = duplicate_of
        return outcome

    def __reduce__(self):
        return (type(self), (int(self), self.status, self.duplicate_of))

    @property
    def chunks(self) -> int:
        return int(self)


class KnowledgeStore:
    """Semantic search over ingested documents (runbooks, configs, READMEs, etc.).

    Every public entry point checks ``self.available`` before touching
    ``_conn``/``_fts``; the per-line union-attr ignores record that
    invariant where mypy cannot see across the caller boundary.
    """

    def __init__(self, db_path: str, fts_index: FullTextIndex | None = None) -> None:
        self._conn: sqlite3.Connection | None = None
        # Read by resource usage, which otherwise asks the shared connection.
        self._db_path = db_path
        self._has_vec = False
        self._fts = fts_index
        self._semantic_failure_logged = False
        # Odin's PR #18 self-audit finding #3: the shared SQLite
        # connection with ``check_same_thread=False`` was being hit by
        # concurrent writers from ``asyncio.to_thread`` call sites and
        # threw a stream of "bad parameter or other API misuse" errors
        # under load (proved by live stress test with 40 concurrent
        # ingests). Two-part fix:
        #  1. ``busy_timeout`` lets SQLite wait for contended locks
        #     instead of failing immediately.
        #  2. ``_write_lock`` serializes async writers (ingest, delete)
        #     so only one to_thread-wrapped write runs at a time.
        #  3. ``_conn_lock`` serializes every synchronous use of the
        #     connection, reads included (see ``_serialized``): WAL does
        #     not isolate callers sharing one connection.
        self._write_lock = asyncio.Lock()
        self._conn_lock = threading.RLock()
        try:
            conn = sqlite3.connect(db_path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            # 30 seconds is generous but bounded — prevents indefinite
            # hangs while still absorbing typical contention windows.
            conn.execute("PRAGMA busy_timeout=30000")
            self._has_vec = load_extension(conn)
            if not self._has_vec:
                log.warning("sqlite-vec not available — vector search disabled, FTS-only mode")
            # Metadata table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS knowledge_chunks (
                    chunk_id TEXT PRIMARY KEY,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    total_chunks INTEGER NOT NULL,
                    uploader TEXT NOT NULL DEFAULT 'system',
                    ingested_at TEXT NOT NULL
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_source ON knowledge_chunks(source)"
            )
            # Dedup columns (schema migration for pre-existing DBs)
            for col, typedef in (
                ("content_hash", "TEXT"),
                ("doc_content_hash", "TEXT"),
            ):
                try:
                    conn.execute(f"ALTER TABLE knowledge_chunks ADD COLUMN {col} {typedef}")
                except sqlite3.OperationalError:
                    pass  # column already exists
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_content_hash "
                "ON knowledge_chunks(content_hash)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_doc_hash "
                "ON knowledge_chunks(doc_content_hash)"
            )
            # Version history table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS knowledge_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    content_hash TEXT NOT NULL DEFAULT '',
                    content TEXT,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    uploader TEXT NOT NULL DEFAULT 'system',
                    action TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    diff_summary TEXT DEFAULT ''
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_versions_source "
                "ON knowledge_versions(source, version)"
            )
            # Vector table (only if sqlite-vec loaded)
            if self._has_vec:
                conn.execute(f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_vec USING vec0(
                        chunk_id TEXT PRIMARY KEY,
                        embedding float[{VECTOR_DIM}] distance_metric=cosine
                    )
                """)
            conn.commit()
            self._conn = conn
            count = self.count()
            log.info("Knowledge base initialized (%d chunks indexed)", count)
        except Exception as e:
            log.error("Knowledge base init failed: %s", e)

    @property
    def available(self) -> bool:
        return self._conn is not None

    @_serialized
    def close(self) -> None:
        """Close the underlying SQLite connection (idempotent)."""
        if self._conn is not None:
            try:
                self._conn.close()
                log.info("Knowledge store connection closed")
            except Exception as exc:
                log.error("Error closing knowledge store: %s", exc)
            finally:
                self._conn = None

    @_serialized
    def count(self) -> int:
        if not self._conn:
            return 0
        try:
            row = self._conn.execute("SELECT COUNT(*) FROM knowledge_chunks").fetchone()
            return row[0] if row else 0
        except Exception:
            return 0

    @staticmethod
    def _content_hash(text: str) -> str:
        """SHA-256 hash of normalised text (stripped, lowered)."""
        return hashlib.sha256(text.strip().lower().encode()).hexdigest()

    async def ingest(
        self,
        content: str,
        source: str,
        embedder: LocalEmbedder | None = None,
        *,
        uploader: str = "system",
        dedup: bool = True,
    ) -> int:
        """Ingest a document by chunking and embedding it.

        Returns the number of chunks indexed.  When *dedup* is True (default),
        exact-content duplicates are skipped and near-duplicates (>=80 %
        chunk-hash overlap) are skipped with a log warning.

        The returned value is an :class:`IngestOutcome`, which is still an
        ``int`` (chunk count) but also carries ``status``: ``stored`` (a
        complete replacement was written and verified), ``unchanged`` (this
        source already holds this exact document durably), ``duplicate``
        (identical content already stored durably under another source),
        ``conflict`` (near-duplicate of another durable source), or
        ``failure`` (nothing durable was written).
        """
        if not self.available:
            return IngestOutcome(0, INGEST_FAILURE)

        chunks = self._chunk_text(content)
        if not chunks:
            return IngestOutcome(0, INGEST_FAILURE)

        doc_hash_id = hashlib.md5(source.encode()).hexdigest()[:8]
        doc_content_hash = self._content_hash(content)
        now = datetime.now().isoformat()

        # Exact repeats should not pay the embedding cost. Recheck under the
        # lock after embedding as well, since another ingest may race this one.
        if dedup:
            async with self._write_lock:
                outcome = await self._dedup_outcome(
                    source, chunks, doc_content_hash, content, log_non_durable=True
                )
                if outcome is not None:
                    return outcome

        # Chunking and embedding can run without the write lock. Dedup cannot:
        # it must observe the state admitted immediately before this write.
        vectors: list[list[float] | None] = []
        for chunk in chunks:
            if self._has_vec and embedder:
                vec = await embedder.embed(chunk)
                if vec is None:
                    log.warning("Failed to embed chunk %d of '%s'", len(vectors), source)
                vectors.append(vec)
            else:
                vectors.append(None)

        async with self._write_lock:
            return await self._ingest_locked(
                content,
                source,
                chunks,
                vectors,
                doc_hash_id,
                doc_content_hash,
                now,
                uploader,
                dedup,
                dedup_warnings=False,
            )

    async def _ingest_locked(
        self,
        content: str,
        source: str,
        chunks: list[str],
        vectors: list[list[float] | None],
        doc_hash_id: str,
        doc_content_hash: str,
        now: str,
        uploader: str,
        dedup: bool,
        dedup_warnings: bool = True,
    ) -> IngestOutcome:
        """Recheck duplicates and install a document under write admission."""
        if dedup:
            outcome = await self._dedup_outcome(
                source, chunks, doc_content_hash, content, log_non_durable=dedup_warnings
            )
            if outcome is not None:
                return outcome

        # Existing rows remain searchable until replacement is verified.
        old_content = await to_thread_settled(self.get_source_snapshot, source)
        source_exists = old_content is not None or await to_thread_settled(
            self.get_source_content, source,
        ) is not None
        action = "update" if source_exists else "create"
        diff_summary = (
            "previous full snapshot unavailable; content changes not measured"
            if source_exists and old_content is None
            else self._make_diff_summary(old_content, content)
        )
        indexed = await to_thread_settled(
            self._write_chunks_sync,
            chunks,
            vectors,
            doc_hash_id,
            source,
            now,
            uploader,
            doc_content_hash,
            version=(content, action, diff_summary),
        )

        log.info("Ingested '%s': %d/%d chunks indexed", source, indexed, len(chunks))
        if indexed == len(chunks):
            return IngestOutcome(indexed, INGEST_STORED)
        return IngestOutcome(indexed, INGEST_FAILURE)

    async def _dedup_outcome(
        self,
        source: str,
        chunks: list[str],
        doc_content_hash: str,
        content: str,
        *,
        log_non_durable: bool = True,
    ) -> IngestOutcome | None:
        """Check exact and near duplicates while the caller holds the lock."""
        decided, outcome = await self._same_source_outcome(source, doc_content_hash, content)
        if decided:
            return outcome
        existing = await to_thread_settled(self._find_by_doc_hash, doc_content_hash)
        if existing:
            existing_source, count = existing
            same_durable = existing_source == source and await to_thread_settled(
                self.source_is_durable,
                source,
                count,
            )
            # A durable same-source match with a verified snapshot was decided by
            # _same_source_outcome above, so a durable one here lacks its
            # snapshot: the re-ingest repairs it.
            if same_durable:
                log.warning("Re-ingesting '%s': missing version snapshot; repairing it", source)
            elif existing_source != source and await to_thread_settled(
                self.source_is_durable,
                existing_source,
                count,
            ):
                log.info(
                    "Skipping ingest of '%s': identical content already ingested as '%s'",
                    source,
                    existing_source,
                )
                return IngestOutcome(0, INGEST_DUPLICATE, existing_source)
            if existing_source != source:
                if log_non_durable:
                    log.warning(
                        "Ignoring non-durable duplicate source '%s' while ingesting '%s'",
                        existing_source,
                        source,
                    )
            elif log_non_durable and not same_durable:
                log.warning(
                    "Ignoring non-durable duplicate source '%s' while re-ingesting it",
                    existing_source,
                )

        hashes = [self._content_hash(chunk) for chunk in chunks]
        near_dup = await to_thread_settled(self._find_near_duplicate, hashes, source)
        if near_dup:
            if await to_thread_settled(self.source_is_durable, near_dup[0]):
                log.warning(
                    "Skipping ingest of '%s': %.0f%% chunk overlap with existing source '%s'",
                    source,
                    near_dup[1] * 100,
                    near_dup[0],
                )
                return IngestOutcome(0, INGEST_CONFLICT, near_dup[0])
            if log_non_durable:
                log.warning(
                    "Ignoring non-durable near-duplicate source '%s' while ingesting '%s'",
                    near_dup[0],
                    source,
                )
        return None

    async def _same_source_outcome(
        self, source: str, doc_content_hash: str, content: str
    ) -> tuple[bool, IngestOutcome | None]:
        """Decide a re-ingest of a source that already holds this document.

        Returns ``(decided, outcome)``. The duplicate hash ignores letter case
        and surrounding whitespace. When *source* itself durably holds a
        verified snapshot with that hash, it decides: the same text
        (surrounding whitespace aside) is unchanged; text that differs only in
        letter case replaces it (outcome ``None``: write). Cross-source checks
        never see this source's own update, since another owner of the same
        text (a ``dedup=False`` import) would turn a correction into a
        duplicate or conflict. ``decided`` False leaves it to those checks.
        """
        # Cheap indexed precheck first: an ordinary update (a different
        # document) never reads the stored snapshot here.
        if not await to_thread_settled(self._source_holds_doc_hash, source, doc_content_hash):
            return False, None
        snapshot = await to_thread_settled(self.get_source_snapshot, source)
        if snapshot is None or self._content_hash(snapshot) != doc_content_hash:
            return False, None
        if not await to_thread_settled(
            self.source_is_durable, source, expected_content_hash=doc_content_hash
        ):
            return False, None
        if snapshot.strip() == content.strip():
            count = await to_thread_settled(self._source_chunk_count, source)
            log.info(
                "Skipping ingest of '%s': content unchanged (hash=%s)",
                source,
                doc_content_hash[:12],
            )
            return True, IngestOutcome(count, INGEST_UNCHANGED, source)
        log.info("Re-ingesting '%s': its text changed only in letter case", source)
        return True, None

    @_serialized
    def _source_holds_doc_hash(self, source: str, doc_content_hash: str) -> bool:
        row = self._conn.execute(  # type: ignore[union-attr]
            "SELECT 1 FROM knowledge_chunks WHERE source = ? AND doc_content_hash = ? LIMIT 1",
            (source, doc_content_hash),
        ).fetchone()
        return row is not None

    @_serialized
    def _source_chunk_count(self, source: str) -> int:
        row = self._conn.execute(  # type: ignore[union-attr]
            "SELECT COUNT(*) FROM knowledge_chunks WHERE source = ?", (source,)
        ).fetchone()
        return int(row[0]) if row else 0

    @_serialized
    def _write_chunks_sync(
        self,
        chunks: list[str],
        vectors: list[list[float] | None],
        doc_hash: str,
        source: str,
        now: str,
        uploader: str,
        doc_content_hash: str = "",
        *,
        version: tuple[str, str, str] | None = None,
    ) -> int:
        """Publish one source with chunks, vectors, snapshot and FTS as a unit."""
        conn = self._conn
        assert conn is not None
        before_rows = [
            (str(row[0]), str(row[1]), int(row[2]))
            for row in conn.execute(
                "SELECT chunk_id, content, chunk_index FROM knowledge_chunks WHERE source = ?",
                (source,),
            ).fetchall()
        ]
        old_ids = {row[0] for row in before_rows}
        desired_rows: list[tuple[str, str, int]] = []
        fts_touched = False
        try:
            for i, chunk in enumerate(chunks):
                # Legacy IDs are retained wherever they belong to this source.
                # A short source-hash collision must never REPLACE another owner's
                # DB, FTS or vector row, even for restore and dedup=False imports.
                base_id = f"{doc_hash}_{i}_{doc_content_hash[:12]}"
                chunk_id = base_id
                suffix = hashlib.sha256(source.encode()).hexdigest()
                fallback_id = f"{base_id}_{suffix}"
                # Once a source has a fallback ID, keep that identity even if
                # another source later releases the original short ID.
                prior = conn.execute(
                    "SELECT source FROM knowledge_chunks WHERE chunk_id = ?", (fallback_id,),
                ).fetchone()
                if prior is not None and prior[0] == source:
                    chunk_id = fallback_id
                owner = conn.execute(
                    "SELECT source FROM knowledge_chunks WHERE chunk_id = ?", (chunk_id,),
                ).fetchone()
                if owner is not None and owner[0] != source:
                    chunk_id = fallback_id
                    counter = 0
                    while True:
                        owner = conn.execute(
                            "SELECT source FROM knowledge_chunks WHERE chunk_id = ?", (chunk_id,),
                        ).fetchone()
                        if owner is None or owner[0] == source:
                            break
                        counter += 1
                        chunk_id = f"{base_id}_{suffix}_{counter}"
                    log.warning("Chunk ID collision for '%s', using source-specific ID", source)
                desired_rows.append((chunk_id, chunk, i))
                conn.execute(
                    "INSERT OR REPLACE INTO knowledge_chunks "
                    "(chunk_id, content, source, chunk_index, total_chunks, "
                    "uploader, ingested_at, content_hash, doc_content_hash) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        chunk_id,
                        chunk,
                        source,
                        i,
                        len(chunks),
                        uploader,
                        now,
                        self._content_hash(chunk),
                        doc_content_hash,
                    ),
                )
                if vectors[i] is not None:
                    vec_bytes = serialize_vector(vectors[i])  # type: ignore[arg-type]
                    conn.execute(
                        "DELETE FROM knowledge_vec WHERE chunk_id = ?",
                        (chunk_id,),
                    )
                    conn.execute(
                        "INSERT INTO knowledge_vec (chunk_id, embedding) VALUES (?, ?)",
                        (chunk_id, vec_bytes),
                    )
                elif self._has_vec:
                    conn.execute("DELETE FROM knowledge_vec WHERE chunk_id = ?", (chunk_id,))
            obsolete_ids = old_ids - {row[0] for row in desired_rows}
            if obsolete_ids:
                placeholders = ",".join("?" for _ in obsolete_ids)
                if self._has_vec:
                    conn.execute(
                        f"DELETE FROM knowledge_vec WHERE chunk_id IN ({placeholders})",
                        tuple(obsolete_ids),
                    )
                conn.execute(
                    f"DELETE FROM knowledge_chunks WHERE chunk_id IN ({placeholders})",
                    tuple(obsolete_ids),
                )
            if version is not None:
                content, action, diff_summary = version
                self._insert_version_row(
                    source, doc_content_hash, content, len(chunks), uploader, action, diff_summary,
                )
            staged = sorted(
                (str(row[0]), str(row[1]), int(row[2]))
                for row in conn.execute(
                    "SELECT chunk_id, content, chunk_index FROM knowledge_chunks WHERE source = ?",
                    (source,),
                ).fetchall()
            )
            if staged != sorted(desired_rows):
                raise RuntimeError("staged DB rows do not match the replacement")
            if self._has_vec:
                expected_vector_ids = {
                    desired_rows[i][0] for i, vector in enumerate(vectors) if vector is not None
                }
                vector_ids = {
                    str(row[0])
                    for row in conn.execute(
                        "SELECT v.chunk_id FROM knowledge_vec v "
                        "JOIN knowledge_chunks c ON c.chunk_id = v.chunk_id "
                        "WHERE c.source = ?", (source,),
                    ).fetchall()
                }
                if vector_ids != expected_vector_ids:
                    raise RuntimeError("staged vectors do not match the replacement")
            if self._fts is not None:
                if not self._fts.available:
                    raise RuntimeError("FTS store is unavailable")
                if not self._fts.replace_knowledge_source(source, desired_rows):
                    raise RuntimeError("FTS replacement failed")
                fts_touched = True
                fts_rows = self._fts.get_knowledge_source_rows(source)
                if fts_rows is None or sorted(fts_rows) != sorted(desired_rows):
                    raise RuntimeError("FTS rows do not match the replacement")
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except Exception as rollback_exc:
                log.error("Rollback failed for '%s': %s", source, rollback_exc)
            if fts_touched and self._fts is not None:
                if not self._fts.replace_knowledge_source(source, before_rows):
                    log.error("FTS compensation failed for '%s'", source)
            log.error("Failed to publish replacement for '%s': %s", source, exc)
            return 0

        if not self.source_is_durable(
            source,
            expected_chunks=len(chunks),
            expected_content_hash=doc_content_hash,
        ):
            log.error("Final durable DB/FTS verification failed for '%s'", source)
            return 0
        return len(chunks)

    async def search(
        self,
        query: str,
        embedder: LocalEmbedder | None = None,
        limit: int = 5,
    ) -> list[dict]:
        """Semantic search across the knowledge base.

        Returns list of dicts with: chunk_id, content, source, score, chunk_index.
        """
        validate_search_query(query)
        if not self.available:
            raise SearchExecutionError("search failed: knowledge store is unavailable")
        if not self._has_vec or not embedder:
            raise SearchExecutionError("search failed: semantic knowledge search is unavailable")

        vector = await embedder.embed(query)
        if vector is None:
            raise SearchExecutionError("search failed: query embedding was unavailable")

        vec_bytes = serialize_vector(vector)
        # Over-fetch candidates: the KNN k-cap and the >0.8 distance filter
        # compound, so fetching exactly `limit` rows often returns far fewer
        # (or none) after filtering. Fetch a wider pool, then trim to `limit`.
        candidate_k = max(limit * 4, 20)
        rows = await asyncio.to_thread(self._search_vec_sync, vec_bytes, candidate_k)

        out = []
        for row in rows:
            distance = row[1]
            # Cosine distance: 0 = identical, higher = more different. Skip poor matches.
            if distance > 0.8:
                continue
            out.append(
                {
                    "chunk_id": str(row[0]),
                    "content": row[2],
                    "source": row[3],
                    "score": round(1 - distance, 3),  # Convert to similarity
                    "chunk_index": row[4],
                }
            )

        return out[:limit]

    @_serialized
    def _search_literal_sync(self, query: str, limit: int) -> list[dict]:
        """Literal implicit-AND fallback over stored chunks when FTS is not injected."""
        terms = query.split()
        if not terms:
            return []
        clauses = " AND ".join("instr(lower(content), lower(?)) > 0" for _ in terms)
        rows = self._conn.execute(  # type: ignore[union-attr]
            "SELECT chunk_id, content, source, chunk_index FROM knowledge_chunks "
            f"WHERE {clauses} ORDER BY ingested_at DESC, chunk_index LIMIT ?",
            (*terms, limit),
        ).fetchall()
        return [
            {
                "chunk_id": str(row[0]),
                "content": row[1],
                "source": row[2],
                "chunk_index": row[3],
                "type": "literal",
            }
            for row in rows
        ]

    @_serialized
    def _search_vec_sync(self, vec_bytes: bytes, limit: int) -> list:
        """Execute vector similarity search (sync, for use with asyncio.to_thread)."""
        return self._conn.execute(  # type: ignore[union-attr]
            """
            SELECT v.chunk_id, v.distance, c.content, c.source, c.chunk_index
            FROM knowledge_vec v
            JOIN knowledge_chunks c ON c.chunk_id = v.chunk_id
            WHERE v.embedding MATCH ?
            AND k = ?
            ORDER BY v.distance
            """,
            (vec_bytes, limit),
        ).fetchall()

    @_serialized
    def list_sources(self) -> list[dict]:
        """List all ingested document sources with metadata."""
        if not self.available:
            return []

        try:
            rows = self._conn.execute(  # type: ignore[union-attr]
                """
                SELECT source, COUNT(*) as chunks, uploader,
                       MAX(ingested_at) as ingested_at,
                       doc_content_hash
                FROM knowledge_chunks
                GROUP BY source
                ORDER BY source
                """
            ).fetchall()
        except Exception:
            return []

        results = []
        for r in rows:
            entry: dict = {
                "source": r[0],
                "chunks": r[1],
                "uploader": r[2],
                "ingested_at": r[3],
                "content_hash": r[4] or "",
            }
            # Add preview from first chunk
            try:
                first = self._conn.execute(  # type: ignore[union-attr]
                    "SELECT content FROM knowledge_chunks WHERE source = ? "
                    "ORDER BY chunk_index LIMIT 1",
                    (r[0],),
                ).fetchone()
                if first and first[0]:
                    text = first[0][:200]
                    if len(first[0]) > 200:
                        text += "..."
                    entry["preview"] = text
            except Exception:
                pass
            results.append(entry)
        return results

    @_serialized
    def get_source_chunks(self, source: str) -> list[dict]:
        """Get all chunks for a source with metadata for the chunk browser."""
        if not self.available:
            return []
        try:
            rows = self._conn.execute(  # type: ignore[union-attr]
                "SELECT chunk_id, content, chunk_index, total_chunks, ingested_at "
                "FROM knowledge_chunks WHERE source = ? ORDER BY chunk_index",
                (source,),
            ).fetchall()
            return [
                {
                    "chunk_id": r[0],
                    "content": r[1],
                    "chunk_index": r[2],
                    "total_chunks": r[3],
                    "ingested_at": r[4],
                    "char_count": len(r[1]) if r[1] else 0,
                }
                for r in rows
            ]
        except Exception:
            return []

    @_serialized
    def get_source_content(self, source: str) -> str | None:
        """Return a lossy chunk preview, never an authoritative re-ingest body."""
        if not self.available:
            return None
        try:
            rows = self._conn.execute(  # type: ignore[union-attr]
                "SELECT content FROM knowledge_chunks WHERE source = ? ORDER BY chunk_index",
                (source,),
            ).fetchall()
            if not rows:
                return None
            return "\n\n".join(r[0] for r in rows)
        except Exception:
            return None

    @_serialized
    def get_source_snapshot(self, source: str) -> str | None:
        """Read the current full snapshot, refusing absent/stale provenance.

        Existing snapshots are reused as stored. No source migration, backfill,
        chunk reconstruction, or changes to normalized dedup semantics occur.
        """
        if not self._conn:
            return None
        # One SQLite statement observes snapshot and derived current hash together.
        row = self._conn.execute(
            "SELECT v.content, v.content_hash FROM knowledge_versions v "
            "WHERE v.id=(SELECT id FROM knowledge_versions WHERE source=? "
            "ORDER BY version DESC, id DESC LIMIT 1) "
            "AND EXISTS (SELECT 1 FROM knowledge_chunks c WHERE c.source=v.source) "
            "AND NOT EXISTS (SELECT 1 FROM knowledge_chunks c WHERE c.source=v.source "
            "AND (c.doc_content_hash IS NULL OR c.doc_content_hash != v.content_hash))",
            (source,),
        ).fetchone()
        if not row or row[0] is None or not row[1] or self._content_hash(row[0]) != row[1]:
            return None
        return row[0]

    @_serialized
    def source_is_durable(
        self,
        source: str,
        expected_chunks: int | None = None,
        *,
        require_fts: bool = False,
        expected_content_hash: str | None = None,
    ) -> bool:
        """Verify that *source* is complete in the DB and configured FTS store."""
        if not self.available:
            return False
        try:
            rows = self._conn.execute(  # type: ignore[union-attr]
                "SELECT chunk_id, content, chunk_index, doc_content_hash "
                "FROM knowledge_chunks WHERE source = ? ORDER BY chunk_id",
                (source,),
            ).fetchall()
            db_rows = [(str(row[0]), str(row[1]), int(row[2])) for row in rows]
            if not db_rows:
                return False
            if expected_chunks is not None and len(db_rows) != expected_chunks:
                return False
            if expected_content_hash is not None and any(
                str(row[3] or "") != expected_content_hash for row in rows
            ):
                return False
            if self._fts is None:
                return not require_fts
            if not self._fts.available:
                return False
            fts_rows = self._fts.get_knowledge_source_rows(source)
            return fts_rows is not None and fts_rows == db_rows
        except Exception as exc:
            log.error("Durability verification failed for '%s': %s", source, exc)
            return False

    async def source_is_durable_async(
        self,
        source: str,
        expected_chunks: int | None = None,
        *,
        require_fts: bool = False,
        expected_content_hash: str | None = None,
    ) -> bool:
        """Run :meth:`source_is_durable` off the event loop."""
        return await asyncio.to_thread(
            self.source_is_durable,
            source,
            expected_chunks,
            require_fts=require_fts,
            expected_content_hash=expected_content_hash,
        )

    @_serialized
    def delete_source(self, source: str, *, _record_version: bool = True) -> int:
        """Delete all chunks for a document source. Returns count deleted."""
        if not self.available:
            return 0
        if self._fts is not None:
            return self.delete_source_confirmed(
                source,
                _record_version=_record_version,
            )

        try:
            # Get chunk IDs for this source
            ids = [
                r[0]
                for r in self._conn.execute(  # type: ignore[union-attr]
                    "SELECT chunk_id FROM knowledge_chunks WHERE source = ?", (source,)
                ).fetchall()
            ]
            if not ids:
                return 0

            # Snapshot version metadata, but do not record a successful delete
            # until absence has been verified in every configured store.
            content = self.get_source_content(source) if _record_version else None
            content_hash = self._content_hash(content) if content else ""

            # Delete from vector table
            if self._has_vec:
                for chunk_id in ids:
                    self._conn.execute(  # type: ignore[union-attr]
                        "DELETE FROM knowledge_vec WHERE chunk_id = ?", (chunk_id,)
                    )
            # Delete from chunks table
            self._conn.execute(  # type: ignore[union-attr]
                "DELETE FROM knowledge_chunks WHERE source = ?", (source,)
            )
            self._conn.commit()  # type: ignore[union-attr]
            db_remains = self._conn.execute(  # type: ignore[union-attr]
                "SELECT 1 FROM knowledge_chunks WHERE source = ? LIMIT 1",
                (source,),
            ).fetchone()
            if db_remains:
                log.error("Delete failed durable DB verification for '%s'", source)
                return 0
            if _record_version:
                self._record_version(
                    source,
                    content_hash,
                    None,
                    0,
                    "system",
                    "delete",
                    "deleted",
                )
            log.info("Deleted %d chunks for source '%s'", len(ids), source)
            return len(ids)
        except Exception as e:
            try:
                self._conn.rollback()  # type: ignore[union-attr]
            except Exception as rollback_exc:
                log.error("Delete rollback failed for '%s': %s", source, rollback_exc)
            log.error("Failed to delete source '%s': %s", source, e)
        return 0

    @_serialized
    def delete_source_confirmed(
        self,
        source: str,
        *,
        survivor_source: str | None = None,
        survivor_expected_chunks: int | None = None,
        survivor_content_hash: str | None = None,
        expected_source_hash: str | None = None,
        _record_version: bool = False,
    ) -> int:
        """Delete *source* only after confirming FTS removal.

        This is the migration-safe deletion path. FTS is removed and checked
        first, while the source of truth still exists in ``knowledge_chunks``.
        The DB rows are committed only after that check passes, then both
        stores are checked again. Any partial failure returns zero; callers
        must retain the replacement document.
        """
        if not self.available or self._fts is None or not self._fts.available:
            log.error(
                "Confirmed delete refused for '%s': DB and FTS must both be available",
                source,
            )
            return 0
        conn = self._conn
        assert conn is not None
        rows = conn.execute(
            "SELECT chunk_id, content, chunk_index FROM knowledge_chunks "
            "WHERE source = ? ORDER BY chunk_index",
            (source,),
        ).fetchall()
        if not rows:
            orphans = self._fts.count_knowledge_source(source)
            if not orphans:
                return 0
            self._fts.delete_knowledge_source(source)
            if self._fts.has_knowledge_source(source):
                log.error("Failed to remove %d orphan FTS rows for '%s'", orphans, source)
                return 0
            log.warning("Removed %d orphan FTS rows for '%s'", orphans, source)
            return orphans
        content = self.get_source_content(source) if _record_version else None
        content_hash = self._content_hash(content) if content else ""

        try:
            if survivor_source and not self.source_is_durable(
                survivor_source,
                expected_chunks=survivor_expected_chunks,
                require_fts=True,
                expected_content_hash=survivor_content_hash,
            ):
                log.error(
                    "Confirmed delete refused for '%s': survivor '%s' is not durable",
                    source,
                    survivor_source,
                )
                return 0
            if self._fts:
                if expected_source_hash is not None and any(
                    str(row[0] or "") != expected_source_hash
                    for row in conn.execute(
                        "SELECT doc_content_hash FROM knowledge_chunks WHERE source = ?",
                        (source,),
                    ).fetchall()
                ):
                    log.error(
                        "Confirmed delete refused for '%s': stored content is not expected",
                        source,
                    )
                    return 0
                fts_before = self._fts.count_knowledge_source(source)
                removed_fts = self._fts.delete_knowledge_source(source)
                fts_remains = self._fts.has_knowledge_source(source)
                if removed_fts != fts_before or fts_remains:
                    # delete_knowledge_source may commit and then report/fail;
                    # restore from the still-authoritative DB snapshot before
                    # refusing the migration.
                    restored = True
                    for chunk_id, content, chunk_index in rows:
                        restored = (
                            self._fts.index_knowledge_chunk(
                                chunk_id,
                                content,
                                source,
                                int(chunk_index),
                            )
                            and restored
                        )
                    restored = (
                        self.source_is_durable(
                            source,
                            expected_chunks=len(rows),
                            require_fts=True,
                        )
                        and restored
                    )
                    log.error(
                        "Confirmed delete refused for '%s': FTS removal was not durable; "
                        "restore_verified=%s",
                        source,
                        restored,
                    )
                    return 0

            if self._has_vec:
                for chunk_id, _content, _index in rows:
                    conn.execute(
                        "DELETE FROM knowledge_vec WHERE chunk_id = ?",
                        (chunk_id,),
                    )
            conn.execute("DELETE FROM knowledge_chunks WHERE source = ?", (source,))
            conn.commit()

            db_remains = conn.execute(
                "SELECT 1 FROM knowledge_chunks WHERE source = ? LIMIT 1",
                (source,),
            ).fetchone()
            fts_remains = bool(self._fts and self._fts.has_knowledge_source(source))
            if db_remains or fts_remains:
                log.error(
                    "Confirmed delete failed for '%s': db_remains=%s fts_remains=%s",
                    source,
                    bool(db_remains),
                    fts_remains,
                )
                return 0
            if _record_version:
                self._record_version(
                    source,
                    content_hash,
                    None,
                    0,
                    "system",
                    "delete",
                    "deleted",
                )
            log.info("Confirmed deletion of %d chunks for source '%s'", len(rows), source)
            return len(rows)
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            # If FTS was committed first but the DB deletion failed, restore
            # its searchable rows from the still-authoritative DB snapshot.
            db_remains = False
            try:
                db_remains = (
                    conn.execute(
                        "SELECT 1 FROM knowledge_chunks WHERE source = ? LIMIT 1",
                        (source,),
                    ).fetchone()
                    is not None
                )
            except Exception:
                pass
            fts_missing = bool(self._fts and not self._fts.has_knowledge_source(source))
            if db_remains and fts_missing and self._fts:
                restored = True
                for chunk_id, content, chunk_index in rows:
                    restored = (
                        self._fts.index_knowledge_chunk(
                            chunk_id,
                            content,
                            source,
                            int(chunk_index),
                        )
                        and restored
                    )
                if not restored or not self.source_is_durable(
                    source,
                    expected_chunks=len(rows),
                    require_fts=True,
                ):
                    log.error("Failed to restore FTS rows for '%s'", source)
            log.error("Confirmed delete failed for source '%s': %s", source, exc)
            return 0

    async def delete_source_confirmed_async(
        self,
        source: str,
        *,
        survivor_source: str | None = None,
        survivor_expected_chunks: int | None = None,
        survivor_content_hash: str | None = None,
        expected_source_hash: str | None = None,
        _record_version: bool = False,
    ) -> int:
        """Run migration-safe confirmed deletion under the async write lock."""
        async with self._write_lock:
            return await to_thread_settled(
                self.delete_source_confirmed,
                source,
                survivor_source=survivor_source,
                survivor_expected_chunks=survivor_expected_chunks,
                survivor_content_hash=survivor_content_hash,
                expected_source_hash=expected_source_hash,
                _record_version=_record_version,
            )

    async def delete_source_async(self, source: str) -> int:
        """Delete a source under the write lock, off the event loop.

        delete_source() shares the single SQLite connection with ingest() but
        took no _write_lock — interleaving a delete with an in-flight ingest
        could commit half-written chunks. Callers in async contexts must use
        this wrapper (it also moves the blocking DB work to a thread)."""
        async with self._write_lock:
            return await to_thread_settled(self.delete_source, source)

    async def merge_sources_async(self, keep_source: str, remove_source: str) -> int:
        """Merge sources under the write lock, off the event loop (see delete_source_async)."""
        async with self._write_lock:
            return await to_thread_settled(self.merge_sources, keep_source, remove_source)

    async def search_hybrid(
        self,
        query: str,
        embedder: LocalEmbedder | None = None,
        limit: int = 5,
    ) -> list[dict]:
        """Combined FTS5 + semantic search with Reciprocal Rank Fusion.

        Works in FTS-only mode when embedder is None or vector search unavailable.
        """
        validate_search_query(query)
        if not self.available:
            raise SearchExecutionError("search failed: knowledge store is unavailable")

        semantic_results = []
        searched = False
        if embedder and self._has_vec:
            try:
                semantic_results = await self.search(query, embedder, limit=limit * 2)
                searched = True
            except Exception:
                # A missing or damaged model must not disable working full-text
                # retrieval. Cancellation is a BaseException and still propagates.
                if not self._semantic_failure_logged:
                    self._semantic_failure_logged = True
                    log.warning(
                        "Semantic knowledge search failed; searching full text only",
                        exc_info=True,
                    )
        fts_results = []
        if self._fts:
            fts_results = await asyncio.to_thread(
                self._fts.search_knowledge,
                query,
                limit * 2,
            )
            searched = True

        if not searched:
            return await asyncio.to_thread(self._search_literal_sync, query, limit)
        if not semantic_results and not fts_results:
            return []

        return reciprocal_rank_fusion(
            semantic_results,
            fts_results,
            id_key="chunk_id",
            limit=limit,
            prefer_list=1,
            list_names=("semantic", "keyword"),
        )

    def backfill_fts(self) -> int:
        """Reconcile FTS against DB, removing orphan rows and indexing missing rows."""
        if not self._fts or not self.available:
            return 0
        try:
            with self._conn_lock:
                rows = self._conn.execute(  # type: ignore[union-attr]
                    "SELECT chunk_id, content, source, chunk_index FROM knowledge_chunks"
                ).fetchall()
        except Exception:
            return 0

        db_ids = {str(row[0]) for row in rows}
        inventory = self._fts.knowledge_chunk_sources()
        if inventory is None:
            return 0
        indexed_ids = {chunk_id for chunk_id, _source in inventory}
        orphan_ids = indexed_ids - db_ids
        if orphan_ids:
            removed = self._fts.delete_knowledge_chunks(orphan_ids)
            log.warning(
                "Removed %d orphan knowledge FTS row(s) for %d chunk id(s) no document owns",
                removed, len(orphan_ids),
            )

        # Membership is linear in the already-read inventory, not one FTS table
        # scan per chunk. Missing rows need inserts, not delete/insert replacements.
        missing = [row for row in rows if str(row[0]) not in indexed_ids and row[1]]
        if not missing:
            return 0
        attempted = set()
        if self._fts.index_absent_knowledge_chunks(missing) == len(missing):
            attempted = {str(row[0]) for row in missing}
        else:
            # A failed batch is rolled back atomically before trying individual
            # rows, so failures remain isolated and successful rows stay useful.
            for chunk_id, content, source, chunk_index in missing:
                if self._fts.index_knowledge_chunk(chunk_id, content, source, chunk_index):
                    attempted.add(str(chunk_id))
        # Count only writes confirmed by a fresh inventory, never an ACK alone.
        confirmed = self._fts.knowledge_chunk_sources()
        if confirmed is None:
            return 0
        return len(attempted & {chunk_id for chunk_id, _source in confirmed})

    async def backfill_fts_async(self) -> int:
        """Run reconciliation under the write lock, settled through cancellation."""
        async with self._write_lock:
            return await to_thread_settled(self.backfill_fts)

    # ------------------------------------------------------------------
    # Deduplication helpers
    # ------------------------------------------------------------------

    @_serialized
    def _find_by_doc_hash(self, doc_content_hash: str) -> tuple[str, int] | None:
        """Return (source, chunk_count) if *doc_content_hash* already stored."""
        if not self._conn:
            return None
        try:
            row = self._conn.execute(
                "SELECT source, COUNT(*) FROM knowledge_chunks "
                "WHERE doc_content_hash = ? GROUP BY source LIMIT 1",
                (doc_content_hash,),
            ).fetchone()
            return (row[0], row[1]) if row else None
        except Exception:
            return None

    @_serialized
    def _find_near_duplicate(
        self,
        chunk_hashes: list[str],
        exclude_source: str,
        threshold: float = NEAR_DUPE_THRESHOLD,
    ) -> tuple[str, float] | None:
        """Return (source, overlap_ratio) if any existing source already holds
        >= *threshold* of the new document's chunks (*chunk_hashes*)."""
        if not self._conn or not chunk_hashes:
            return None
        try:
            unique = list(dict.fromkeys(chunk_hashes))
            placeholders = ",".join("?" * len(unique))
            rows = self._conn.execute(
                f"SELECT DISTINCT source, content_hash FROM knowledge_chunks "
                f"WHERE content_hash IN ({placeholders}) AND source != ? "
                f"ORDER BY source",
                (*unique, exclude_source),
            ).fetchall()
            present: dict[str, set[str]] = {}
            for src, content_hash in rows:
                present.setdefault(src, set()).add(content_hash)
            for src, hashes in present.items():
                # Count the new document's chunks found in that source. A chunk
                # the source repeats must not count once per stored copy.
                matched = sum(1 for chunk_hash in chunk_hashes if chunk_hash in hashes)
                ratio = matched / len(chunk_hashes)
                if ratio >= threshold:
                    return (src, ratio)
        except Exception:
            pass
        return None

    @_serialized
    def find_duplicates(self) -> list[dict]:
        """Scan the store for groups of sources with identical doc_content_hash."""
        if not self.available:
            return []
        try:
            rows = self._conn.execute(  # type: ignore[union-attr]
                "SELECT DISTINCT doc_content_hash, source "
                "FROM knowledge_chunks "
                "WHERE doc_content_hash IS NOT NULL AND doc_content_hash != '' "
                "ORDER BY doc_content_hash, source"
            ).fetchall()
            grouped: dict[str, list[str]] = {}
            for content_hash, source in rows:
                grouped.setdefault(content_hash, []).append(source)
            return [
                {
                    "content_hash": content_hash,
                    "sources": sources,
                    "source_count": len(sources),
                }
                for content_hash, sources in grouped.items() if len(sources) > 1
            ]
        except Exception:
            return []

    @_serialized
    def find_near_duplicates(
        self,
        threshold: float = 0.5,
    ) -> list[dict]:
        """Find source pairs sharing more than *threshold* of chunk hashes.

        Returns list of dicts with: source_a, source_b, shared_chunks,
        total_a, total_b, overlap_ratio.
        """
        if not self.available:
            return []
        try:
            sources = self._conn.execute(  # type: ignore[union-attr]
                "SELECT DISTINCT source FROM knowledge_chunks "
                "WHERE content_hash IS NOT NULL AND content_hash != ''"
            ).fetchall()
            source_list = [r[0] for r in sources]
        except Exception:
            return []

        # Build per-source hash sets
        hash_sets: dict[str, set[str]] = {}
        for src in source_list:
            try:
                rows = self._conn.execute(  # type: ignore[union-attr]
                    "SELECT content_hash FROM knowledge_chunks "
                    "WHERE source = ? AND content_hash IS NOT NULL",
                    (src,),
                ).fetchall()
                hash_sets[src] = {r[0] for r in rows}
            except Exception:
                continue

        results: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for i, src_a in enumerate(source_list):
            set_a = hash_sets.get(src_a)
            if not set_a:
                continue
            for src_b in source_list[i + 1 :]:
                if (src_a, src_b) in seen:
                    continue
                seen.add((src_a, src_b))
                set_b = hash_sets.get(src_b)
                if not set_b:
                    continue
                shared = len(set_a & set_b)
                if shared == 0:
                    continue
                min_len = min(len(set_a), len(set_b))
                ratio = shared / min_len if min_len else 0
                if ratio >= threshold:
                    results.append(
                        {
                            "source_a": src_a,
                            "source_b": src_b,
                            "shared_chunks": shared,
                            "total_a": len(set_a),
                            "total_b": len(set_b),
                            "overlap_ratio": round(ratio, 3),
                        }
                    )
        return results

    @_serialized
    def merge_sources(self, keep_source: str, remove_source: str) -> int:
        """Merge *remove_source* into *keep_source*: delete remove_source chunks.

        Returns number of chunks removed.
        """
        if not self.available or keep_source == remove_source:
            return 0
        keep_exists = self._conn.execute(  # type: ignore[union-attr]
            "SELECT 1 FROM knowledge_chunks WHERE source = ? LIMIT 1",
            (keep_source,),
        ).fetchone()
        if not keep_exists:
            return 0
        if not self.source_is_durable(
            keep_source,
            require_fts=self._fts is not None,
        ):
            log.error(
                "Merge refused: survivor '%s' is not durable in DB and FTS",
                keep_source,
            )
            return 0
        return self.delete_source(remove_source)

    # ------------------------------------------------------------------
    # Version history
    # ------------------------------------------------------------------

    @_serialized
    def _next_version(self, source: str) -> int:
        """Return the next version number for *source*."""
        row = self._conn.execute(  # type: ignore[union-attr]
            "SELECT MAX(version) FROM knowledge_versions WHERE source = ?",
            (source,),
        ).fetchone()
        return (row[0] or 0) + 1

    @_serialized
    def _insert_version_row(
        self,
        source: str,
        content_hash: str,
        content: str | None,
        chunk_count: int,
        uploader: str,
        action: str,
        diff_summary: str = "",
    ) -> int:
        """Stage a version row in the caller's open transaction."""
        version = self._next_version(source)
        self._conn.execute(  # type: ignore[union-attr]
            "INSERT INTO knowledge_versions "
            "(source, version, content_hash, content, chunk_count, "
            "uploader, action, created_at, diff_summary) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source, version, content_hash, content, chunk_count,
                uploader, action, datetime.now(UTC).isoformat(), diff_summary,
            ),
        )
        return version

    @_serialized
    def _record_version(
        self,
        source: str,
        content_hash: str,
        content: str | None,
        chunk_count: int,
        uploader: str,
        action: str,
        diff_summary: str = "",
    ) -> int:
        """Record a version entry. Returns the version number (0 on failure)."""
        if not self._conn:
            return 0
        try:
            version = self._insert_version_row(
                source, content_hash, content, chunk_count, uploader, action, diff_summary,
            )
            self._conn.commit()
            return version
        except Exception as e:
            try:
                self._conn.rollback()
            except Exception as rollback_exc:
                log.error("Version rollback failed for '%s': %s", source, rollback_exc)
            log.error("Failed to record version for '%s': %s", source, e)
            return 0

    def _make_diff_summary(self, old_content: str | None, new_content: str | None) -> str:
        """Generate a human-readable diff summary between two content versions."""
        if old_content is None:
            return "initial version"
        if new_content is None:
            return "deleted"
        old_lines = old_content.splitlines(keepends=True)
        new_lines = new_content.splitlines(keepends=True)
        diff = list(difflib.unified_diff(old_lines, new_lines, n=0))
        added = sum(1 for ln in diff if ln.startswith("+") and not ln.startswith("+++"))
        removed = sum(1 for ln in diff if ln.startswith("-") and not ln.startswith("---"))
        if added == 0 and removed == 0:
            return "no content changes"
        parts = []
        if added:
            parts.append(f"+{added} lines")
        if removed:
            parts.append(f"-{removed} lines")
        return ", ".join(parts)

    @_serialized
    def get_versions(self, source: str) -> list[dict]:
        """Return version history for *source* (without content)."""
        if not self.available:
            return []
        try:
            rows = self._conn.execute(  # type: ignore[union-attr]
                "SELECT id, version, content_hash, chunk_count, uploader, "
                "action, created_at, diff_summary "
                "FROM knowledge_versions WHERE source = ? ORDER BY version DESC",
                (source,),
            ).fetchall()
            return [
                {
                    "id": r[0],
                    "version": r[1],
                    "content_hash": r[2],
                    "chunk_count": r[3],
                    "uploader": r[4],
                    "action": r[5],
                    "created_at": r[6],
                    "diff_summary": r[7] or "",
                }
                for r in rows
            ]
        except Exception:
            return []

    @_serialized
    def get_version(self, source: str, version: int) -> dict | None:
        """Return a specific version including content snapshot."""
        if not self.available:
            return None
        try:
            row = self._conn.execute(  # type: ignore[union-attr]
                "SELECT id, version, content_hash, content, chunk_count, "
                "uploader, action, created_at, diff_summary "
                "FROM knowledge_versions WHERE source = ? AND version = ?",
                (source, version),
            ).fetchone()
            if not row:
                return None
            return {
                "id": row[0],
                "version": row[1],
                "content_hash": row[2],
                "content": row[3],
                "chunk_count": row[4],
                "uploader": row[5],
                "action": row[6],
                "created_at": row[7],
                "diff_summary": row[8] or "",
            }
        except Exception:
            return None

    def get_version_diff(self, source: str, v1: int, v2: int) -> dict | None:
        """Compute a unified diff between two versions of *source*."""
        ver1 = self.get_version(source, v1)
        ver2 = self.get_version(source, v2)
        if not ver1 or not ver2:
            return None
        old_content = ver1.get("content") or ""
        new_content = ver2.get("content") or ""
        old_lines = old_content.splitlines(keepends=True)
        new_lines = new_content.splitlines(keepends=True)
        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"v{v1}",
                tofile=f"v{v2}",
            )
        )
        added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
        removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
        return {
            "source": source,
            "from_version": v1,
            "to_version": v2,
            "diff": "".join(diff_lines),
            "lines_added": added,
            "lines_removed": removed,
            "from_hash": ver1.get("content_hash", ""),
            "to_hash": ver2.get("content_hash", ""),
        }

    async def restore_version(
        self,
        source: str,
        version: int,
        embedder: LocalEmbedder | None = None,
    ) -> int:
        """Restore a previous version by re-ingesting its content snapshot.

        Returns chunk count of the restored version, or 0 on failure.
        """
        ver = await asyncio.to_thread(self.get_version, source, version)
        if not ver or not ver.get("content"):
            return 0
        return await self.ingest(
            ver["content"],
            source,
            embedder=embedder,
            uploader=f"restore-v{version}",
            dedup=False,
        )

    @staticmethod
    def _chunk_text(text: str) -> list[str]:
        """Split text into overlapping chunks for embedding."""
        text = text.strip()
        if not text:
            return []

        # If short enough, return as single chunk
        if len(text) <= CHUNK_SIZE:
            return [text]

        chunks = []
        # Try to split on paragraph boundaries first
        paragraphs = re.split(r"\n\n+", text)

        current_chunk = ""
        for para in paragraphs:
            if len(current_chunk) + len(para) + 2 <= CHUNK_SIZE:
                current_chunk = f"{current_chunk}\n\n{para}" if current_chunk else para
            else:
                if current_chunk.strip():
                    chunks.append(current_chunk.strip())
                current_chunk = ""
                # If a single paragraph is longer than chunk size, split it
                if len(para) > CHUNK_SIZE:
                    words = para.split()
                    current_chunk = ""
                    for word in words:
                        if len(word) > CHUNK_SIZE:
                            if current_chunk.strip():
                                chunks.append(current_chunk.strip())
                            current_chunk = ""
                            # Hard-split words without overlap. Repeated long
                            # base64/minified runs must not inflate reconstructed
                            # source content past importer size limits.
                            start = 0
                            while start < len(word):
                                piece = word[start : start + CHUNK_SIZE]
                                if start + CHUNK_SIZE >= len(word):
                                    current_chunk = piece
                                    break
                                chunks.append(piece)
                                start += CHUNK_SIZE
                            continue
                        if len(current_chunk) + len(word) + 1 <= CHUNK_SIZE:
                            current_chunk = f"{current_chunk} {word}" if current_chunk else word
                        else:
                            if current_chunk.strip():
                                chunks.append(current_chunk.strip())
                            # Overlap: keep last portion
                            overlap_size = max(
                                0,
                                min(
                                    len(current_chunk),
                                    CHUNK_OVERLAP,
                                    CHUNK_SIZE - len(word) - 1,
                                ),
                            )
                            overlap = current_chunk[-overlap_size:] if overlap_size else ""
                            current_chunk = f"{overlap} {word}" if overlap else word
                else:
                    # Keep the remaining paragraph even when it is whitespace;
                    # the next iteration decides whether it can be combined.
                    current_chunk = para

        if current_chunk.strip():
            chunks.append(current_chunk.strip())

        return chunks
