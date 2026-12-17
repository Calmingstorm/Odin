"""Route coverage for web/api/knowledge_mem.py (RFC-006 P4-continuation, CONT-1).

Per Odin's advisory: drive the real route handlers against real store / memory /
reflector interfaces backed by temp storage. Embeddings are the only external
boundary faked (``bot.embedder = None`` → the store runs FTS-only), so the
knowledge routes exercise real ingest / version / dedup / merge machinery.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.knowledge.store import IngestOutcome, KnowledgeStore
from src.learning.reflector import ConversationReflector
from src.search.errors import InvalidSearchQuery, validate_search_query
from src.search.fts import FullTextIndex
from src.web.api.knowledge_mem import (
    register_knowledge,
    register_learned_context,
    register_memory_notes,
)


def _app(*registrars, bot):
    routes = web.RouteTableDef()
    for reg in registrars:
        reg(routes, bot)
    app = web.Application()
    app.router.add_routes(routes)
    return app


async def _ingest(client, source, content):
    return await client.post("/api/knowledge", json={"source": source, "content": content})


# --------------------------------------------------------------------------- #
# Knowledge — real store, temp db, FTS-only (embedder=None)
# --------------------------------------------------------------------------- #
@pytest.fixture
def store(tmp_path):
    s = KnowledgeStore(tmp_path / "kb.db")
    yield s
    s.close()


@pytest.fixture
def kbot(store):
    bot = type("B", (), {})()
    bot.knowledge = store
    bot.embedder = None
    return bot


class TestKnowledgeUnavailable:
    """Every knowledge route short-circuits to 503 when the store is down."""

    async def test_all_routes_503(self):
        bot = type("B", (), {})()
        bot.knowledge = None
        async with TestClient(TestServer(_app(register_knowledge, bot=bot))) as c:
            assert (await c.get("/api/knowledge")).status == 503
            assert (await _ingest(c, "s", "c")).status == 503
            assert (await c.delete("/api/knowledge/s")).status == 503
            assert (await c.post("/api/knowledge/s/reingest")).status == 503
            assert (await c.get("/api/knowledge/search?q=x")).status == 503
            assert (await c.get("/api/knowledge/s/chunks")).status == 503
            assert (await c.get("/api/knowledge/duplicates")).status == 503
            assert (await c.post("/api/knowledge/merge", json={})).status == 503
            assert (await c.get("/api/knowledge/s/versions")).status == 503
            assert (await c.get("/api/knowledge/s/versions/1")).status == 503
            assert (await c.post("/api/knowledge/s/versions/1/restore")).status == 503
            assert (await c.get("/api/knowledge/s/versions/1/diff/2")).status == 503
            assert (await c.post("/api/knowledge/import", json={"items": []})).status == 503


class TestKnowledgeCrud:
    async def test_ingest_list_delete_roundtrip(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            r = await _ingest(c, "doc.md", "hello world alpha")
            assert r.status == 201 and (await r.json())["chunks"] >= 1

            sources = await (await c.get("/api/knowledge")).json()
            assert any(s["source"] == "doc.md" for s in sources)

            r = await c.delete("/api/knowledge/doc.md")
            assert r.status == 200 and (await r.json())["chunks_removed"] >= 1
            assert (await c.delete("/api/knowledge/doc.md")).status == 404

    async def test_ingest_and_reingest_report_durability_failure(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            kbot.knowledge.ingest = AsyncMock(return_value=0)
            r = await _ingest(c, "doc.md", "body")
            assert r.status == 500
            assert await r.json() == {"error": "document was not durably ingested"}

            kbot.knowledge.get_source_snapshot = lambda source: "body"
            r = await c.post("/api/knowledge/doc.md/reingest")
            assert r.status == 500
            assert await r.json() == {"error": "document was not durably reingested"}

    async def test_ingest_validation(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            assert (await c.post("/api/knowledge", json={})).status == 400  # no source/content
            # an over-long source name fails validation
            assert (await _ingest(c, "x" * 5000, "c")).status == 400

    async def test_reingest(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            await _ingest(c, "d.md", "some content here")
            r = await c.post("/api/knowledge/d.md/reingest")
            body = await r.json()
            assert r.status == 200 and body["source"] == "d.md"
            assert body["status"] == "already stored, unchanged"
            assert body["outcome"] == "unchanged"
            assert (await c.post("/api/knowledge/ghost.md/reingest")).status == 404

    async def test_duplicate_content_is_not_a_durability_failure(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            first = await _ingest(c, "one.md", "a durable document with several words")
            assert first.status == 201
            second = await _ingest(c, "two.md", "a durable document with several words")
            body = await second.json()
            assert second.status == 200
            assert body["status"] == "identical content already stored elsewhere; not ingested"
            assert body["outcome"] == "duplicate"
            assert body["duplicate_of"] == "one.md"

    async def test_conflict_ingest_returns_deduplication_metadata(self, kbot):
        kbot.knowledge.ingest = AsyncMock(
            return_value=IngestOutcome(0, "conflict", "canonical.md")
        )
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            response = await _ingest(c, "near.md", "near duplicate content")
            assert response.status == 200
            assert await response.json() == {
                "source": "near.md",
                "status": "near-duplicate conflict; new content not stored",
                "outcome": "conflict", "duplicate_of": "canonical.md",
                "message": (
                    "Near-duplicate content conflicts with 'canonical.md'; "
                    "the new content was not stored."
                ),
            }

    async def test_duplicate_ingest_says_content_is_stored_under_other_source(self, kbot):
        kbot.knowledge.ingest = AsyncMock(
            return_value=IngestOutcome(0, "duplicate", "canonical.md")
        )
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            response = await _ingest(c, "copy.md", "identical body")
            assert response.status == 200
            assert await response.json() == {
                "source": "copy.md",
                "status": "identical content already stored elsewhere; not ingested",
                "outcome": "duplicate", "duplicate_of": "canonical.md",
                "message": (
                    "Identical content is already stored as 'canonical.md'; "
                    "no new source was created."
                ),
            }

    async def test_ingest_unchanged_returns_chunk_count_without_created_status(self, kbot):
        kbot.knowledge.ingest = AsyncMock(return_value=IngestOutcome(4, "unchanged"))
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            response = await _ingest(c, "existing.md", "unchanged content")
            assert response.status == 200
            assert await response.json() == {
                "source": "existing.md", "chunks": 4,
                "status": "already stored, unchanged", "outcome": "unchanged",
            }

    async def test_reingest_duplicate_returns_duplicate_metadata(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            assert (await _ingest(c, "near.md", "near duplicate source body")).status == 201
            kbot.knowledge.get_source_snapshot = lambda source: "new reingest body"
            kbot.knowledge.ingest = AsyncMock(
                return_value=IngestOutcome(0, "duplicate", "other.md")
            )
            response = await c.post("/api/knowledge/near.md/reingest")
            assert response.status == 200
            assert await response.json() == {
                "source": "near.md",
                "status": "identical content already stored elsewhere; not ingested",
                "outcome": "duplicate", "duplicate_of": "other.md",
                "message": (
                    "Identical content is already stored as 'other.md'; "
                    "no new source was created."
                ),
            }

    async def test_reingest_unchanged_preserves_count_and_response_shape(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            assert (await _ingest(c, "existing.md", "initial source body")).status == 201
            kbot.knowledge.get_source_snapshot = lambda source: "latest source body"
            kbot.knowledge.ingest = AsyncMock(return_value=IngestOutcome(3, "unchanged"))
            response = await c.post("/api/knowledge/existing.md/reingest")
            assert response.status == 200
            assert await response.json() == {
                "source": "existing.md", "chunks": 3,
                "status": "already stored, unchanged", "outcome": "unchanged",
            }

    async def test_reingest_newly_stored_returns_chunk_count(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            assert (await _ingest(c, "refresh.md", "original source body")).status == 201
            kbot.knowledge.get_source_snapshot = lambda source: "refreshed source body"
            kbot.knowledge.ingest = AsyncMock(return_value=IngestOutcome(2, "stored"))
            response = await c.post("/api/knowledge/refresh.md/reingest")
            assert response.status == 200
            assert await response.json() == {"source": "refresh.md", "chunks": 2}

    async def test_reingest_refuses_chunk_only_reconstruction(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            await _ingest(c, "chunk-only.md", "durable source body")
            kbot.knowledge.get_source_snapshot = lambda source: None
            response = await c.post("/api/knowledge/chunk-only.md/reingest")
            assert response.status == 409
            assert await response.json() == {
                "error": "No current full-document snapshot; refusing reconstruction from chunks"
            }

    async def test_search(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            await _ingest(c, "d.md", "pangolins are scaly mammals")
            r = await c.get("/api/knowledge/search?q=pangolins")
            assert r.status == 200 and isinstance(await r.json(), list)
            assert (await c.get("/api/knowledge/search?q=")).status == 400
            # a non-integer limit gracefully falls back to the default (no 400)
            assert (await c.get("/api/knowledge/search?q=x&limit=notanint")).status == 200
            # The parameter parser normally clamps; retain coverage for the
            # route's defensive error response if the parser rejects a value.
            with patch("src.web.api.knowledge_mem._safe_int_param", side_effect=ValueError):
                invalid_limit = await c.get("/api/knowledge/search?q=x&limit=10")
            assert invalid_limit.status == 400
            assert await invalid_limit.json() == {"error": "limit must be an integer"}

    async def test_surrogate_query_is_400_at_route_boundary(self, kbot):
        async def search_with_real_validation(query, **_kwargs):
            validate_search_query(query)
            return []

        kbot.knowledge.search_hybrid = AsyncMock(side_effect=search_with_real_validation)
        routes = web.RouteTableDef()
        register_knowledge(routes, kbot)
        handler = next(
            route.handler for route in routes if route.handler.__name__ == "search_knowledge"
        )
        response = await handler(SimpleNamespace(query={"q": "\ud800"}))
        assert response.status == 400
        assert response.text == '{"error": "invalid query"}'

    async def test_search_invalid_query_and_failure_are_distinct(self, kbot):
        kbot.knowledge.search_hybrid = AsyncMock(
            side_effect=InvalidSearchQuery("invalid query")
        )
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            r = await c.get("/api/knowledge/search?q=bad")
            assert r.status == 400
            assert (await r.json()) == {"error": "invalid query"}

        kbot.knowledge.search_hybrid = AsyncMock(side_effect=RuntimeError("database failure"))
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            r = await c.get("/api/knowledge/search?q=valid")
            assert r.status == 500
            assert (await r.json()) == {"error": "search failed"}

    async def test_chunks(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            await _ingest(c, "d.md", "chunk body text")
            r = await c.get("/api/knowledge/d.md/chunks")
            assert r.status == 200 and len(await r.json()) >= 1
            assert (await c.get("/api/knowledge/ghost.md/chunks")).status == 404


class TestKnowledgeDedupMerge:
    async def test_duplicates_and_merge(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            # Distinct content so both sources actually persist (identical content
            # would be dedup-skipped on the second ingest and never stored).
            await _ingest(c, "a.md", "alpha body content one")
            await _ingest(c, "b.md", "beta body content two")

            dups = await (await c.get("/api/knowledge/duplicates")).json()
            assert "exact" in dups and "near" in dups
            # threshold parse fallback (bad value ignored, no crash)
            assert (await c.get("/api/knowledge/duplicates?threshold=oops")).status == 200

            r = await c.post("/api/knowledge/merge",
                             json={"keep_source": "a.md", "remove_source": "b.md"})
            assert r.status == 200 and (await r.json())["kept"] == "a.md"

    async def test_merge_validation(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            assert (await c.post("/api/knowledge/merge", data="not json")).status == 400
            assert (await c.post("/api/knowledge/merge", json={"keep_source": "a"})).status == 400
            r = await c.post("/api/knowledge/merge",
                             json={"keep_source": "ghost", "remove_source": "also"})
            assert r.status == 404


class TestKnowledgeVersions:
    async def test_versions_lifecycle(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            await _ingest(c, "v.md", "first version body")
            await _ingest(c, "v.md", "second version body changed")

            versions = await (await c.get("/api/knowledge/v.md/versions")).json()
            assert len(versions) >= 2

            r = await c.get("/api/knowledge/v.md/versions/1")
            assert r.status == 200 and (await r.json())["version"] == 1
            assert (await c.get("/api/knowledge/v.md/versions/999")).status == 404

            r = await c.post("/api/knowledge/v.md/versions/1/restore")
            assert r.status == 200 and (await r.json())["status"] == "restored"
            assert (await c.post("/api/knowledge/v.md/versions/999/restore")).status == 404

            r = await c.get("/api/knowledge/v.md/versions/1/diff/2")
            assert r.status == 200
            assert (await c.get("/api/knowledge/v.md/versions/1/diff/999")).status == 404


    async def test_restore_reports_durability_failure(self, kbot, tmp_path):
        fts = FullTextIndex(str(tmp_path / "restore-fts.db"))
        try:
            async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
                assert (await _ingest(c, "v.md", "version body")).status == 201
                initial_versions = len(kbot.knowledge.get_versions("v.md"))
                kbot.knowledge._fts = fts

                with patch.object(fts, "replace_knowledge_source", return_value=False) as failed:
                    response = await c.post("/api/knowledge/v.md/versions/1/restore")

                failed.assert_called_once()
                assert response.status == 500
                assert await response.json() == {"error": "version was not durably restored"}
                assert kbot.knowledge.get_source_content("v.md") == "version body"
                assert len(kbot.knowledge.get_versions("v.md")) == initial_versions
                assert not fts.has_knowledge_source("v.md")
        finally:
            if fts._conn is not None:
                fts._conn.close()


class TestKnowledgeImport:
    async def test_import_batch(self, kbot, tmp_path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "one.md").write_text("imported document body one")
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            r = await c.post("/api/knowledge/import", json={"items": [
                {"type": "directory", "path": str(docs), "pattern": "**/*.md"},
                {"type": "url", "url": ""},  # missing url → recorded as failure
            ]})
            assert r.status == 200
            body = await r.json()
            assert body["total"] == 2 and body["succeeded"] >= 1 and body["failed"] >= 1

    async def test_import_validation(self, kbot):
        async with TestClient(TestServer(_app(register_knowledge, bot=kbot))) as c:
            assert (await c.post("/api/knowledge/import", data="bad")).status == 400
            assert (await c.post("/api/knowledge/import", json={"items": "notalist"})).status == 400


# --------------------------------------------------------------------------- #
# Memory notes — real round-tripping backing (load→mutate→save contract)
# --------------------------------------------------------------------------- #
def _memory_bot(initial=None):
    """A bot whose tool_executor persists memory through real copy semantics."""
    backing: dict[str, dict[str, str]] = {"global": {}}
    if initial:
        backing.update({k: dict(v) for k, v in initial.items()})

    def load():
        return {k: dict(v) for k, v in backing.items()}

    def save(data):
        backing.clear()
        backing.update({k: dict(v) for k, v in data.items()})

    bot = type("B", (), {})()
    bot.tool_executor = type("E", (), {})()
    bot.tool_executor._load_all_memory = load
    bot.tool_executor._save_all_memory = save
    # The mutation routes now serialize load+mutate+save under the executor's
    # memory lock (they previously raced the tool path).
    bot.tool_executor._memory_lock = asyncio.Lock()
    bot._backing = backing
    return bot


class TestMemoryNotes:
    async def test_list(self):
        bot = _memory_bot({"global": {"a": "1", "b": "2"}, "user_5": {"x": "9"}})
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            body = await (await c.get("/api/memory")).json()
            assert body["global"]["count"] == 2 and set(body["global"]["keys"]) == {"a", "b"}
            assert body["user_5"]["count"] == 1

    async def test_get(self):
        bot = _memory_bot({"global": {"a": "hello"}})
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            r = await c.get("/api/memory/global/a")
            assert r.status == 200 and (await r.json())["value"] == "hello"
            assert (await c.get("/api/memory/global/missing")).status == 404

    async def test_set_persists(self):
        bot = _memory_bot()
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            assert (await c.put("/api/memory/global/k", json={"value": "v"})).status == 200
            assert (await c.put("/api/memory/global/k", json={})).status == 400  # no value
            # writing to a scope that doesn't exist yet creates it
            assert (await c.put("/api/memory/user_9/greeting", json={"value": "hi"})).status == 200
        assert bot._backing["global"]["k"] == "v"  # real persistence
        assert bot._backing["user_9"]["greeting"] == "hi"

    async def test_delete_persists(self):
        bot = _memory_bot({"global": {"gone": "soon"}})
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            assert (await c.delete("/api/memory/global/gone")).status == 200
            assert (await c.delete("/api/memory/global/gone")).status == 404
        assert "gone" not in bot._backing["global"]

    async def test_bulk_delete(self):
        bot = _memory_bot({"global": {"a": "1", "b": "2", "c": "3"}})
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            assert (await c.post("/api/memory/bulk-delete", data="bad")).status == 400
            assert (await c.post("/api/memory/bulk-delete", json={"entries": []})).status == 400
            assert (await c.post(
                "/api/memory/bulk-delete", json={"entries": ["not-an-object"]}
            )).status == 400
            assert (await c.post(
                "/api/memory/bulk-delete", json={"entries": [{"scope": "global"}]}
            )).status == 400
            r = await c.post("/api/memory/bulk-delete", json={"entries": [
                {"scope": "global", "key": "a"},
                {"scope": "global", "key": "c"},
                {"scope": "nope", "key": "z"},  # skipped
            ]})
            assert r.status == 200 and (await r.json())["count"] == 2
        assert set(bot._backing["global"]) == {"b"}

    async def test_corrupt_store_reads_503_mutations_409(self):
        from src.json_store import StoreCorruptError

        bot = _memory_bot()

        def _raise():
            raise StoreCorruptError("corrupt")

        bot.tool_executor._load_all_memory = _raise
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            # Reads report unavailable (503), NOT an empty store.
            assert (await c.get("/api/memory")).status == 503
            assert (await c.get("/api/memory/global/a")).status == 503
            # Mutations refuse (409) rather than overwrite a corrupt store.
            assert (await c.put("/api/memory/global/k", json={"value": "v"})).status == 409
            assert (await c.delete("/api/memory/global/k")).status == 409
            assert (
                await c.post(
                    "/api/memory/bulk-delete",
                    json={"entries": [{"scope": "global", "key": "a"}]},
                )
            ).status == 409


# --------------------------------------------------------------------------- #
# Learned context — real reflector, temp learned.json
# --------------------------------------------------------------------------- #
@pytest.fixture
def learned_bot(tmp_path):
    path = tmp_path / "learned.json"
    path.write_text(json.dumps({
        "version": 2,
        "last_reflection": "2026-07-07T00:00:00+00:00",
        "entries": [
            {"key": "e1", "category": "operational", "content": "first lesson"},
            {"key": "e2", "category": "correction", "content": "second lesson"},
        ],
    }))
    bot = type("B", (), {})()
    bot.reflector = ConversationReflector(str(path))
    return bot


class TestLearnedContext:
    @pytest.fixture
    def same_key(self, learned_bot):
        reflector = learned_bot.reflector
        data = reflector._empty_store()
        shared = {"key": "format", "category": "fact", "content": "default"}
        data["entries"] = [shared, {**shared, "user_id": "A", "content": "ISO"},
                           {**shared, "user_id": "B & C", "content": "short"}]
        reflector._save(data)
        return learned_bot

    async def test_edit_by_owner(self, same_key):
        async with TestClient(TestServer(_app(register_learned_context, bot=same_key))) as c:
            url = "/api/learned/format"
            r = await c.put(url, params={"user_id": "B & C"}, json={"content": "long"})
            assert r.status == 200 and (await r.json()).get("user_id") == "B & C"
            r = await c.put(url + "?shared=1", json={"content": "shared"})
            assert r.status == 200
            rows = (await (await c.get("/api/learned")).json())["entries"]
            assert [e["content"] for e in rows] == ["shared", "ISO", "long"]

    async def test_delete_by_owner(self, same_key):
        async with TestClient(TestServer(_app(register_learned_context, bot=same_key))) as c:
            url = "/api/learned/format"
            assert (await c.delete(url + "?user_id=A")).status == 200
            assert (await c.delete(url + "?shared=1")).status == 200
            assert (await c.delete(url + "?shared=1")).status == 404
            rows = same_key.reflector.get_all_entries()
            assert [e["user_id"] for e in rows] == ["B & C"]
            # Existing key-only clients can still address a unique personal lesson.
            assert (await c.put(url, json={"content": "unique"})).status == 200
            assert (await c.delete(url)).status == 200

    @pytest.mark.parametrize("method", ["PUT", "DELETE"])
    async def test_owner_must_match_exactly_one_entry(self, same_key, method):
        before = same_key.reflector.get_all_entries()
        async with TestClient(TestServer(_app(register_learned_context, bot=same_key))) as c:
            for query, status in [("", 409), ("?user_id=missing", 404), ("?shared=0", 400),
                                  ("?user_id=A&shared=1", 400), ("?user_id=A&user_id=B", 400)]:
                r = await c.request(
                    method, "/api/learned/format" + query, json={"category": "fact"}
                )
                assert r.status == status
                assert same_key.reflector.get_all_entries() == before

    async def test_list(self, learned_bot):
        async with TestClient(TestServer(_app(register_learned_context, bot=learned_bot))) as c:
            body = await (await c.get("/api/learned")).json()
            assert body["count"] == 2 and len(body["entries"]) == 2

    async def test_delete(self, learned_bot):
        async with TestClient(TestServer(_app(register_learned_context, bot=learned_bot))) as c:
            assert (await c.delete("/api/learned/e1")).status == 200
            assert (await c.delete("/api/learned/e1")).status == 404

    async def test_update(self, learned_bot):
        async with TestClient(TestServer(_app(register_learned_context, bot=learned_bot))) as c:
            r = await c.put("/api/learned/e2",
                            json={"content": "revised", "category": "preference"})
            assert r.status == 200 and (await r.json())["content"] == "revised"
            assert (await c.put("/api/learned/ghost", json={"content": "x"})).status == 404
            assert (await c.put("/api/learned/e2", data="not json")).status == 400

    async def test_update_rejects_non_string_values(self, learned_bot):
        async with TestClient(TestServer(_app(register_learned_context, bot=learned_bot))) as c:
            # Numeric content/category must be rejected (400), never persisted —
            # a persisted numeric value would corrupt the store on the next read.
            assert (await c.put("/api/learned/e2", json={"content": 42})).status == 400
            assert (await c.put("/api/learned/e2", json={"category": 7})).status == 400
            # The store is untouched and still readable.
            body = await (await c.get("/api/learned")).json()
            assert body["count"] == 2

    async def test_update_rejects_non_objects_nulls_and_empty_updates(self, learned_bot):
        async with TestClient(TestServer(_app(register_learned_context, bot=learned_bot))) as c:
            before = await (await c.get("/api/learned")).json()
            original = next(e for e in before["entries"] if e["key"] == "e2")

            for body in ([], 42, "x", None):
                assert (await c.put("/api/learned/e2", json=body)).status == 400
            for body in ({}, {"unknown": "value"}, {"content": None}, {"category": None}):
                assert (await c.put("/api/learned/e2", json=body)).status == 400

            after = await (await c.get("/api/learned")).json()
            current = next(e for e in after["entries"] if e["key"] == "e2")
            assert current == original


class TestMemoryScopeEndpoint:
    """GET /api/memory/{scope} — the whole scope in one request.

    The per-key route loads the ENTIRE memory file to return one value, so a
    scope with a few hundred keys cost that many requests and that many full
    loads — enough for the WebUI to trip its own per-IP rate limit (120/60s)
    just by expanding a scope. Bounding client concurrency cannot fix that;
    only asking once can.
    """

    async def test_returns_every_entry_in_one_request(self):
        bot = _memory_bot({"global": {"a": "1", "b": "2"}, "user_5": {"x": "9"}})
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            r = await c.get("/api/memory/global")
            assert r.status == 200
            body = await r.json()
            assert body["scope"] == "global"
            assert body["entries"] == {"a": "1", "b": "2"}

    async def test_unknown_scope_is_404(self):
        bot = _memory_bot({"global": {"a": "1"}})
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            assert (await c.get("/api/memory/nope")).status == 404

    async def test_empty_scope_returns_empty_entries(self):
        bot = _memory_bot({"global": {}})
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            body = await (await c.get("/api/memory/global")).json()
            assert body["entries"] == {}

    async def test_corrupt_store_reports_503(self):
        from src.json_store import StoreCorruptError

        bot = _memory_bot({"global": {"a": "1"}})
        def boom():
            raise StoreCorruptError("corrupt")
        bot.tool_executor._load_all_memory = boom
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            assert (await c.get("/api/memory/global")).status == 503


class TestMemoryScopeOwnership:
    """Memory is not under ADMIN_ONLY_PREFIXES, so every route here served any
    scope to any authenticated caller — a user-tier token could read and write
    `user_<someone-else>` directly. The per-key route made that tedious; a
    scope route would have made it a single request."""

    def _identity(self, tier, user_id):
        from types import SimpleNamespace

        return SimpleNamespace(tier=tier, user_id=user_id)

    def _with_identity(self, bot, identity):
        """Attach an identity the way the auth middleware does."""
        from aiohttp import web as _web

        @_web.middleware
        async def _mw(request, handler):
            request._api_identity = identity
            return await handler(request)

        routes = _web.RouteTableDef()
        register_memory_notes(routes, bot)
        app = _web.Application(middlewares=[_mw])
        app.router.add_routes(routes)
        return app

    def _authed_bot(self, memory):
        from types import SimpleNamespace

        bot = _memory_bot(memory)
        # Auth IS configured, so the guard must enforce rather than fall back
        # to dev mode.
        bot.config = SimpleNamespace(
            web=SimpleNamespace(api_token="configured", api_tokens=[])
        )
        return bot

    async def test_user_tier_cannot_read_another_users_scope(self):
        bot = self._authed_bot({"user_alice": {"note": "alice-secret"},
                                "user_bob": {"note": "bob-secret"}})
        app = self._with_identity(bot, self._identity("user", "alice"))
        async with TestClient(TestServer(app)) as c:
            r = await c.get("/api/memory/user_bob")
            assert r.status == 403, await r.text()
            assert "bob-secret" not in await r.text()

    async def test_user_tier_list_hides_other_users_scope_metadata(self):
        bot = self._authed_bot({
            "global": {"shared": "g"},
            "user_alice": {"mine": "a"},
            "user_bob": {"private-key-name": "bob-secret"},
        })
        app = self._with_identity(bot, self._identity("user", "alice"))
        async with TestClient(TestServer(app)) as c:
            r = await c.get("/api/memory")
            assert r.status == 200
            body = await r.json()
            assert set(body) == {"global", "user_alice"}
            assert "private-key-name" not in await r.text()

    async def test_user_tier_cannot_bulk_delete_another_users_key(self):
        bot = self._authed_bot({
            "user_alice": {"mine": "a"},
            "user_bob": {"private": "bob-secret"},
        })
        app = self._with_identity(bot, self._identity("user", "alice"))
        async with TestClient(TestServer(app)) as c:
            r = await c.post("/api/memory/bulk-delete", json={"entries": [
                {"scope": "user_alice", "key": "mine"},
                {"scope": "user_bob", "key": "private"},
            ]})
            assert r.status == 403
        # Authorization is checked for the complete request before mutation:
        # neither the unauthorized key nor the preceding authorized key moved.
        assert bot._backing["user_alice"] == {"mine": "a"}
        assert bot._backing["user_bob"] == {"private": "bob-secret"}

    async def test_user_tier_can_bulk_delete_own_and_global_keys(self):
        bot = self._authed_bot({
            "global": {"shared": "g"},
            "user_alice": {"mine": "a"},
        })
        app = self._with_identity(bot, self._identity("user", "alice"))
        async with TestClient(TestServer(app)) as c:
            r = await c.post("/api/memory/bulk-delete", json={"entries": [
                {"scope": "global", "key": "shared"},
                {"scope": "user_alice", "key": "mine"},
            ]})
            assert r.status == 200
            assert (await r.json())["count"] == 2

    async def test_user_tier_cannot_read_another_users_key(self):
        bot = self._authed_bot({"user_bob": {"note": "bob-secret"}})
        app = self._with_identity(bot, self._identity("user", "alice"))
        async with TestClient(TestServer(app)) as c:
            r = await c.get("/api/memory/user_bob/note")
            assert r.status == 403
            assert "bob-secret" not in await r.text()

    async def test_user_tier_cannot_write_another_users_scope(self):
        bot = self._authed_bot({"user_bob": {"note": "bob-secret"}})
        app = self._with_identity(bot, self._identity("user", "alice"))
        async with TestClient(TestServer(app)) as c:
            assert (await c.put("/api/memory/user_bob/note", json={"value": "x"})).status == 403
            assert (await c.delete("/api/memory/user_bob/note")).status == 403

    async def test_user_tier_reads_its_own_scope_and_global(self):
        bot = self._authed_bot({"global": {"g": "shared"}, "user_alice": {"note": "mine"}})
        app = self._with_identity(bot, self._identity("user", "alice"))
        async with TestClient(TestServer(app)) as c:
            own = await (await c.get("/api/memory/user_alice")).json()
            shared = await (await c.get("/api/memory/global")).json()
            assert own["entries"] == {"note": "mine"}
            assert shared["entries"] == {"g": "shared"}

    async def test_admin_tier_is_unrestricted(self):
        bot = self._authed_bot({"user_bob": {"note": "bob-secret"}})
        app = self._with_identity(bot, self._identity("admin", "alice"))
        async with TestClient(TestServer(app)) as c:
            r = await c.get("/api/memory/user_bob")
            assert r.status == 200
            assert (await r.json())["entries"] == {"note": "bob-secret"}

    async def test_missing_identity_fails_closed_when_auth_is_configured(self):
        bot = self._authed_bot({"user_bob": {"note": "bob-secret"}})
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            assert (await c.get("/api/memory")).status == 403
            assert (await c.get("/api/memory/user_bob")).status == 403

    async def test_no_auth_configured_still_allows_access(self):
        """Dev mode: no tokens anywhere means auth is disabled wholesale, and
        this guard must not become the only thing enforcing it."""
        bot = _memory_bot({"user_bob": {"note": "bob-secret"}})
        async with TestClient(TestServer(_app(register_memory_notes, bot=bot))) as c:
            assert (await c.get("/api/memory/user_bob")).status == 200
