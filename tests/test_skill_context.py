"""Coverage for src/tools/skill_context.py (RFC-006 P9).

SkillContext is the API surface handed to user skills — thin delegations to the
tool executor, callbacks, memory, config, HTTP, knowledge, and scheduler. Built
with a MagicMock executor + faked deps; memory is a real tmp file, HTTP uses a
fake aiohttp session (no network), and is_url_blocked is patched for
determinism (no DNS).
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.scheduler.scheduler import Scheduler
from src.tools.skill_context import (
    MAX_SKILL_HTTP_REQUESTS,
    MAX_SKILL_MESSAGES,
    MAX_SKILL_TOOL_CALLS,
    ResourceTracker,
    SkillContext,
    is_path_denied,
    set_skill_allowed_urls,
)


def _ctx(tmp_path=None, **kw):
    ex = MagicMock()
    ex.execute = AsyncMock(return_value="tool output")
    ex._run_on_host = AsyncMock(return_value=("cmd output", 0))
    ex.config = SimpleNamespace(hosts={"srv": {}})
    mem = str(tmp_path / "mem.json") if tmp_path else None
    kw.setdefault("tool_executor", ex)
    return SkillContext(skill_name="testskill", memory_path=mem, **kw)


class _Resp:
    def __init__(self, content_type="application/json", json_data=None, text="", data=b""):
        self.content_type = content_type
        self._json = json_data if json_data is not None else {}
        self._text = text
        self._data = data

    async def json(self):
        return self._json

    async def text(self):
        return self._text

    async def read(self):
        return self._data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    def __init__(self, resp):
        self._resp = resp

    def get(self, *a, **k):
        return self._resp

    def post(self, *a, **k):
        return self._resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


# --------------------------------------------------------------------------- #
# module helpers
# --------------------------------------------------------------------------- #
class TestHelpers:
    def test_is_path_denied(self):
        assert is_path_denied("/opt/odin/.env")
        assert is_path_denied("/home/x/config.yml")
        assert is_path_denied("/root/.ssh/id_ed25519")
        assert is_path_denied("/etc/shadow")
        assert not is_path_denied("/tmp/notes.txt")

    def test_resource_tracker(self):
        t = ResourceTracker()
        t.http_requests = 3
        d = t.to_dict()
        assert d["http_requests"] == 3

    def test_set_skill_allowed_urls(self):
        set_skill_allowed_urls(["https://api.example.com"])
        try:
            from src.tools import skill_context
            assert "https://api.example.com" in skill_context._SKILL_ALLOWED_URLS
        finally:
            set_skill_allowed_urls([])

    def test_is_url_blocked_real(self):
        from src.tools.skill_context import is_url_blocked
        assert is_url_blocked("http://localhost:8080/x") is True  # loopback → blocked

    def test_save_memory_no_path_is_noop(self):
        _ctx()._save_memory({"k": "v"})  # no memory_path → early return, no raise


# --------------------------------------------------------------------------- #
# host / file
# --------------------------------------------------------------------------- #
class TestHostAndFile:
    async def test_run_on_host_uses_executor_with_requester(self, tmp_path):
        c = _ctx(tmp_path)
        assert await c.run_on_host("srv", "uname") == "tool output"
        c._executor.execute.assert_awaited_once_with(
            "run_command", {"host": "srv", "command": "uname"}, user_id=None
        )

    async def test_read_file(self, tmp_path):
        c = _ctx(tmp_path)
        assert await c.read_file(
            "srv", "/tmp/x.txt", lines=25, start_line=101, raw=True
        ) == "tool output"
        c._executor.execute.assert_awaited_once_with(
            "read_file",
            {
                "host": "srv", "path": "/tmp/x.txt", "lines": 25,
                "start_line": 101, "raw": True,
            },
            user_id=None,
        )
        assert "Access denied" in await c.read_file(
            "srv", "/opt/odin/.env", lines=25, start_line=101
        )  # denied path fence remains before execution
        assert c._executor.execute.await_count == 1


# --------------------------------------------------------------------------- #
# messaging with tracker limits
# --------------------------------------------------------------------------- #
class TestMessaging:
    async def test_post_message(self):
        sent = []
        c = _ctx(message_callback=AsyncMock(side_effect=lambda t: sent.append(t)))
        await c.post_message("hi")
        assert sent == ["hi"] and c._tracker.messages_sent == 1
        # over the limit → silently dropped
        c._tracker.messages_sent = MAX_SKILL_MESSAGES
        await c.post_message("dropped")
        assert "dropped" not in sent

    async def test_post_message_no_callback(self):
        c = _ctx()  # no message_callback → warns, no-op
        await c.post_message("x")

    async def test_post_file(self):
        got = []
        c = _ctx(file_callback=AsyncMock(side_effect=lambda d, f, cap: got.append(f)))
        await c.post_file(b"data", "out.txt", "cap")
        assert got == ["out.txt"]
        c._tracker.files_sent = 999
        await c.post_file(b"x", "nope.txt")
        assert "nope.txt" not in got

    async def test_post_file_no_callback(self):
        await _ctx().post_file(b"x", "f.txt")  # no file_callback → warns, no-op


# --------------------------------------------------------------------------- #
# memory + config
# --------------------------------------------------------------------------- #
class TestMemoryConfig:
    def test_remember_recall(self, tmp_path):
        c = _ctx(tmp_path)
        c.remember("k", "v")
        assert c.recall("k") == "v" and c.recall("missing") is None

    def test_remember_no_path(self):
        c = _ctx()  # no memory_path → no-op
        c.remember("k", "v")
        assert c.recall("k") is None

    def test_load_memory_bad_json(self, tmp_path):
        c = _ctx(tmp_path)
        (tmp_path / "mem.json").write_text("not json")
        assert c._load_memory() == {}

    def test_config_and_hosts(self, tmp_path):
        c = _ctx(tmp_path, skill_config={"a": 1})
        assert c.get_config("a") == 1 and c.get_config("z", "def") == "def"
        assert c.get_all_config() == {"a": 1}
        assert c.get_hosts() == ["srv"] and c.get_services() == []

    def test_log(self, tmp_path):
        _ctx(tmp_path).log("a message")  # must not raise


# --------------------------------------------------------------------------- #
# HTTP (fake session, is_url_blocked patched)
# --------------------------------------------------------------------------- #
class TestHttp:
    async def test_get_blocked_and_limit(self):
        c = _ctx()
        with patch("src.tools.skill_context.is_url_blocked", return_value=True):
            assert "Access denied" in await c.http_get("http://localhost")
        with patch("src.tools.skill_context.is_url_blocked", return_value=False):
            c._tracker.http_requests = MAX_SKILL_HTTP_REQUESTS
            assert "limit" in await c.http_get("http://ok")

    async def test_get_and_post_redirect_blocked(self):
        # A redirect hop that targets a blocked address surfaces as
        # BlockedAddressError from safe_fetch; both http_get and http_post map
        # it to the "Access denied" refusal (pre-flight is_url_blocked passes).
        from src.tools.safe_fetch import BlockedAddressError

        async def _blocked(url, **kw):
            raise BlockedAddressError("redirect to private")

        c = _ctx()
        with patch("src.tools.skill_context.is_url_blocked", return_value=False):
            with patch("src.tools.safe_fetch.safe_fetch", _blocked):
                assert "Access denied" in await c.http_get("http://ok")
            with patch("src.tools.safe_fetch.safe_fetch", _blocked):
                assert "Access denied" in await c.http_post("http://ok", json={"a": 1})

    async def test_get_json_bytes_text(self):
        # http_get now routes through safe_fetch (its pre-flight is_url_blocked
        # check is unchanged and still patched here).
        from src.tools.safe_fetch import SafeFetchResponse

        def _ff(ct, body):
            if isinstance(body, str):
                body = body.encode()

            async def _f(url, **kw):
                return SafeFetchResponse(200, {}, body, ct, url, "")

            return _f

        c = _ctx()
        with patch("src.tools.skill_context.is_url_blocked", return_value=False):
            with patch("src.tools.safe_fetch.safe_fetch", _ff("application/json", '{"ok": 1}')):
                assert (await c.http_get("http://ok"))["ok"] == 1
            with patch("src.tools.safe_fetch.safe_fetch", _ff("image/png", b"\x89PNG")):
                assert await c.http_get("http://ok") == b"\x89PNG"
            with patch("src.tools.safe_fetch.safe_fetch", _ff("text/plain", "plain text")):
                assert await c.http_get("http://ok") == "plain text"
            with patch("src.tools.safe_fetch.safe_fetch", _ff("text/plain", '{"j": 2}')):
                # text that parses as json; also passes custom headers (merged)
                assert (await c.http_get("http://ok", headers={"X-K": "v"}))["j"] == 2

    async def test_post(self):
        from src.tools.safe_fetch import SafeFetchResponse

        def _ff(ct, body):
            if isinstance(body, str):
                body = body.encode()

            async def _f(url, **kw):
                return SafeFetchResponse(200, {}, body, ct, url, "")

            return _f

        c = _ctx()
        with patch("src.tools.skill_context.is_url_blocked", return_value=True):
            assert "Access denied" in await c.http_post("http://localhost")
        with patch("src.tools.skill_context.is_url_blocked", return_value=False):
            with patch("src.tools.safe_fetch.safe_fetch", _ff("application/json", '{"r": 1}')):
                assert (await c.http_post("http://ok", json={"a": 1},
                                          headers={"X-K": "v"}))["r"] == 1  # custom headers merged
            with patch("src.tools.safe_fetch.safe_fetch", _ff("text/plain", "posted")):
                assert await c.http_post("http://ok", data="x") == "posted"
            c._tracker.http_requests = MAX_SKILL_HTTP_REQUESTS
            assert "limit" in await c.http_post("http://ok")

    @pytest.mark.parametrize("content_type, body", [
        ("application/pdf", b"%PDF-1.7\n\xe2\xe3\xcf\xd3\x00"),
        ("application/pdf", b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"),
        ("", b"\r\n  %PDF-1.5\n%%EOF\n"),
        ("audio/mpeg", b"ID3\x04\x00\xff\xfb"),
        ("application/zip", b"PK\x03\x04\x00\xff"),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         b"PK\x03\x04\x14\x00\xe9"),
        ("", b"\x7fELF\x02\x01\x00\xff"),
    ])
    async def test_a_file_comes_back_as_its_bytes(self, content_type, body):
        """#915: a PDF, a sound file or an archive was decoded as text, which
        destroyed it; http_post did the same to images."""
        from src.tools.safe_fetch import SafeFetchResponse

        async def fetch(url, **_kwargs):
            return SafeFetchResponse(200, {}, body, content_type, url, "")

        async def image(url, **_kwargs):
            return SafeFetchResponse(200, {}, b"\x89PNG\x00\xff", "image/png", url, "")

        c = _ctx()
        with patch("src.tools.skill_context.is_url_blocked", return_value=False):
            with patch("src.tools.safe_fetch.safe_fetch", fetch):
                assert await c.http_get("http://ok") == body
                assert await c.http_post("http://ok", json={}) == body
            with patch("src.tools.safe_fetch.safe_fetch", image):
                assert await c.http_post("http://ok", json={}) == b"\x89PNG\x00\xff"
        assert c._tracker.bytes_downloaded == len(body) * 2 + 6

    @pytest.mark.parametrize("encoding", ["UTF-16LE", "UTF-16BE", "UTF-32LE", "UTF-32BE"])
    async def test_declared_wide_text_does_not_become_a_binary_file(self, encoding):
        from src.tools.safe_fetch import SafeFetchResponse
        from src.tools.web import fetch_url

        text = "SELECT id, name FROM customers;"
        kind = f"application/sql; charset={encoding}"
        url = "https://example.com/example.sql"
        response = SafeFetchResponse(200, {}, text.encode(encoding), kind, url, "OK")
        with (
            patch("src.tools.skill_context.is_url_blocked", return_value=False),
            patch("src.tools.safe_fetch.safe_fetch", AsyncMock(return_value=response)),
        ):
            assert await fetch_url(url) == text
            assert await _ctx().http_get(url) == text
            assert await _ctx().http_post(url) == text

    async def test_text_sent_as_a_file_type_is_as_before(self):
        from src.tools.safe_fetch import SafeFetchResponse

        async def fetch(url, **_kwargs):
            return SafeFetchResponse(200, {}, b"plain log line\n", kind, url, "")

        c = _ctx()
        with (
            patch("src.tools.skill_context.is_url_blocked", return_value=False),
            patch("src.tools.safe_fetch.safe_fetch", fetch),
        ):
            for kind in ("application/x-log", "application/xml", ""):
                assert await c.http_get("http://ok") == "plain log line\n"
                assert await c.http_post("http://ok", json={}) == "plain log line\n"
            kind = "application/octet-stream"
            assert await c.http_get("http://ok") == b"plain log line\n"
            assert await c.http_post("http://ok", json={}) == "plain log line\n"


# --------------------------------------------------------------------------- #
# knowledge / history / scheduler / execute_tool
# --------------------------------------------------------------------------- #
class TestDelegations:
    async def test_knowledge_and_history_disabled(self):
        c = _ctx()  # no store/embedder/session_manager
        assert await c.search_knowledge("q") == []
        assert await c.ingest_document("txt", "src") == 0
        assert await c.search_history("q") == []

    async def test_knowledge_enabled(self):
        store = MagicMock()
        store.search_hybrid = AsyncMock(return_value=[{"content": "x"}])
        store.ingest = AsyncMock(return_value=3)
        sm = MagicMock()
        sm.search_history = AsyncMock(return_value=[{"type": "user"}])
        c = _ctx(knowledge_store=store, embedder=object(), session_manager=sm)
        assert (await c.search_knowledge("q"))[0]["content"] == "x"
        assert await c.ingest_document("t", "s") == 3
        assert (await c.search_history("q"))[0]["type"] == "user"

    async def test_scheduler_disabled(self):
        c = _ctx()
        assert await c.schedule_task("d", "reminder", "1") is None
        assert c.list_schedules() == []
        assert await c.update_schedule("S1") is None
        assert await c.delete_schedule("S1") is False

    async def test_scheduler_enabled(self):
        sch = MagicMock()
        sch.add = AsyncMock(return_value={"id": "S1"})
        sch.list_all.return_value = [{"id": "S1"}]
        sch.update = AsyncMock(return_value={"id": "S1"})
        sch.delete = AsyncMock(return_value=True)
        c = _ctx(scheduler=sch)
        assert (await c.schedule_task("d", "reminder", "1"))["id"] == "S1"
        assert c.list_schedules()[0]["id"] == "S1"
        assert (await c.update_schedule("S1", cron="* * * * *"))["id"] == "S1"
        assert await c.delete_schedule("S1") is True

    async def test_add_webhook_with_web_chat_id(self, tmp_path):
        scheduler = Scheduler(str(tmp_path / "schedules.json"))
        ctx = _ctx(scheduler=scheduler, requester_id="alice")
        row = await ctx.schedule_task(
            "ping", "webhook", "web:alice:session:k", cron="0 5 * * *",
            webhook_config={"url": "https://example.invalid/hook"},
        )
        assert row["channel_id"] == "web:alice:session:k"
        assert not row.get("web_chat")

    async def test_edit_existing_webhook_with_web_chat_id(self, tmp_path):
        path = tmp_path / "schedules.json"
        path.write_text(json.dumps([{
            "id": "S1", "description": "ping", "action": "webhook", "cron": "0 5 * * *",
            "requester_id": "alice", "channel_id": "web:alice:session:k",
            "webhook_config": {"url": "https://example.invalid/hook"},
        }]))
        ctx = _ctx(scheduler=Scheduler(str(path)), requester_id="alice")
        await ctx.update_schedule("S1", cron="0 6 * * *")
        row, = Scheduler(str(path)).list_all()
        assert row["cron"] == "0 6 * * *"
        assert row["channel_id"] == "web:alice:session:k"
        assert not row.get("web_chat")

    async def test_execute_tool(self):
        c = _ctx()
        # blocked (not in SKILL_SAFE_TOOLS)
        assert "not allowed" in await c.execute_tool("run_command", {"command": "rm"})
        # allowed
        assert await c.execute_tool("web_search", {"q": "x"}) == "tool output"
        # read_file with denied path
        assert "Access denied" in await c.execute_tool("read_file", {"path": "/opt/odin/.env"})
        # over the call limit
        c._tracker.tool_calls = MAX_SKILL_TOOL_CALLS
        assert "limit" in await c.execute_tool("web_search", {})
