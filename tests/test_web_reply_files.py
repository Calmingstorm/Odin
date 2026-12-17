"""#740: reply files outlive one page, never enter model history or cross owners."""

import base64
import io
import json
import sqlite3
import stat
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.config.schema import ApiTokenIdentity
from src.sessions.manager import SessionManager
from src.web.chat import process_web_chat
from tests.test_web_campaign_authorization import production_server
from tests.test_web_chat import _id_bot

DATA = b"reply bytes only\x00\xff"
ENCODED = base64.b64encode(DATA).decode()
OWNER = "alice"
SCOPED = "web:alice:session:work"


def _headers(user=OWNER):
    return {"Authorization": f"Bearer fixture-{user}"}


def _server(sessions):
    server, bot = production_server()
    bot.sessions = sessions
    server._web_config.api_tokens = [
        ApiTokenIdentity(token=f"fixture-{user}", user_id=user, tier=tier)
        for user, tier in [(OWNER, "user"), ("bob", "user"), ("carol", "admin")]
    ]
    return server


async def _reply(bot, channel=OWNER, owner=OWNER, *, error=False, files=None, ephemeral=False):
    async def run(msg, history, **kwargs):
        assert ENCODED not in repr(history) and "reply bytes only" not in repr(history)
        await msg.channel.send(files=[
            SimpleNamespace(filename=name, fp=io.BytesIO(data))
            for name, data in (files if files is not None else [("plot.png", DATA), ("a.txt", b"")])
        ])
        return "oops" if error else "", False, error, ["post_file"], False

    bot.tool_loop.run = AsyncMock(side_effect=run)
    return await process_web_chat(bot, "show me", channel, user_id=owner, tier="user",
                                  ephemeral=ephemeral, persist_channel_lock=not ephemeral)


async def _files(client, channel=OWNER, reply_id=None):
    response = await client.get(f"/api/sessions/{channel}", headers=_headers())
    assert response.status == 200
    history = await response.json()
    assert ENCODED not in json.dumps(history)
    assert all("files" not in m for m in history["messages"] if m["role"] == "user")
    return {m["message_id"]: m.get("files", []) for m in history["messages"]}[reply_id]


@pytest.mark.parametrize("channel,error", [(OWNER, False), (SCOPED, True)])
async def test_owner_can_reopen_reply_files_but_other_users_cannot(tmp_path, channel, error):
    bot = _id_bot(tmp_path)
    result = await _reply(bot, channel, error=error)
    assert result["files"][0]["data"] == ENCODED and result["is_error"] == error
    second = await _reply(bot, channel, files=[])  # the next model request sees only text
    assert not second["is_error"]
    saved = (tmp_path / f"{channel}.json").read_text()
    assert all(s not in saved for s in (ENCODED, "reply bytes only", "plot.png", '"files"'))
    sessions = SessionManager(50, 24, str(tmp_path))
    sessions.load()
    server = _server(sessions)
    async with TestClient(TestServer(server._app)) as client:
        files = await _files(client, channel, result["reply_id"])
        assert [f["filename"] for f in files] == ["plot.png", "a.txt"]
        assert set(files[0]) == {"filename", "size", "content_type", "file_id"}
        assert files[0]["size"] == len(DATA) and files[0]["content_type"] == "image/png"
        # A new sign-in for the same stable user, not the original credential.
        session, _ = server._session_manager.create(identity=server._web_config.api_tokens[0])
        server._session_manager.set_auth_source(session, "static")
        url = f"/api/sessions/{channel}/files/{files[0]['file_id']}"
        response = await client.get(url, headers={"Authorization": f"Bearer {session}"})
        assert response.status == 200 and await response.read() == DATA
        assert "no-store" in response.headers["Cache-Control"]
        assert response.headers["Content-Disposition"].startswith("attachment;")
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        empty = await client.get(f"/api/sessions/{channel}/files/{files[1]['file_id']}",
                                 headers=_headers())
        assert empty.status == 200 and await empty.read() == b""
        assert (await client.get(url)).status == 401
        for user in ("bob", "carol"):
            assert (await client.get(url, headers=_headers(user))).status == 403
            wrong = f"/api/sessions/{user}/files/{files[0]['file_id']}"
            assert (await client.get(wrong, headers=_headers(user))).status == 404
        admin = await client.get(f"/api/sessions/{channel}", headers=_headers("carol"))
        assert admin.status == 200 and "plot.png" not in await admin.text()
        export = await client.get(f"/api/sessions/{channel}/export", headers=_headers())
        assert "plot.png" not in await export.text()
        # Compacted or removed replies are not a file library.
        sessions.get(channel).messages = []
        assert (await client.get(url, headers=_headers())).status == 404


def _rows(root):
    path = root / "reply-files" / "files.sqlite3"
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT channel, reply FROM files ORDER BY rowid").fetchall()


async def test_reset_bulk_clear_and_archive_lifecycle(tmp_path):
    bot = _id_bot(tmp_path)
    a = await _reply(bot)
    b = await _reply(bot, SCOPED)
    c = await _reply(bot, "bob", "bob")
    assert len(_rows(tmp_path)) == 6
    bot.sessions.reset(OWNER)
    assert _rows(tmp_path) == [(SCOPED, b["reply_id"])] * 2 + [("bob", c["reply_id"])] * 2
    # A delayed save must not bring back a reset reply.
    bot.sessions.save_reply_files(OWNER, OWNER, a["reply_id"], a["files"])
    assert len(_rows(tmp_path)) == 4
    bot.sessions.reset_many([SCOPED, "unused"])
    assert _rows(tmp_path) == [("bob", c["reply_id"])] * 2
    bot.sessions.get("bob").last_active -= 48 * 3600
    assert bot.sessions.prune() == 1
    assert ENCODED not in next((tmp_path / "archive").glob("*.json")).read_text()
    bot.sessions.get_or_create("bob")
    assert len(_rows(tmp_path)) == 2
    bot.sessions.clear_all()
    assert _rows(tmp_path) == []


async def test_quotas_evict_whole_replies_and_never_truncate_live_files(tmp_path, monkeypatch):
    from src.sessions import reply_files

    bot = _id_bot(tmp_path)
    monkeypatch.setattr(reply_files, "MAX_OWNER_BYTES", 5)
    monkeypatch.setattr(reply_files, "MAX_TOTAL_BYTES", 7)
    monkeypatch.setattr(reply_files, "MAX_FILE_BYTES", 4)
    await _reply(bot, files=[("a", b"ab"), ("b", b"c")])
    b = await _reply(bot, SCOPED, files=[("b", b"abc")])
    assert _rows(tmp_path) == [(SCOPED, b["reply_id"])]
    c = await _reply(bot, "bob", "bob", files=[("c", b"abcd")])
    assert len(_rows(tmp_path)) == 2
    d = await _reply(bot, files=[("d", b"a")])
    expected = [("bob", c["reply_id"]), (OWNER, d["reply_id"])]
    assert _rows(tmp_path) == expected
    over = await _reply(bot, files=[("too-big", b"abcde")])
    assert base64.b64decode(over["files"][0]["data"]) == b"abcde"
    assert _rows(tmp_path) == expected
    monkeypatch.setattr(reply_files, "MAX_TOTAL_FILES", 2)
    await _reply(bot, files=[("empty", b"")])
    assert len(_rows(tmp_path)) == 2 and _rows(tmp_path)[0] == expected[1]


async def test_stateless_and_text_only_never_create_store_and_io_failure_is_nonfatal(tmp_path):
    bot = _id_bot(tmp_path)
    with bot.sessions.ephemeral("once"):
        result = await _reply(bot, "once", ephemeral=True)
    assert result["files"][0]["data"] == ENCODED
    await _reply(bot, files=[])
    path = tmp_path / "reply-files"
    assert not path.exists()
    path.write_text("storage unavailable")
    result = await _reply(bot)
    assert not result["is_error"] and result["files"][0]["data"] == ENCODED
    async with TestClient(TestServer(_server(bot.sessions)._app)) as client:
        assert await _files(client, OWNER, result["reply_id"]) == []
    bot.sessions.reset(OWNER)
    assert not bot.sessions.exists(OWNER)


@pytest.mark.parametrize("operation", ["descriptors", "read"])
async def test_reset_during_lookup_fences_old_results(tmp_path, monkeypatch, operation):
    bot = _id_bot(tmp_path)
    reply = await _reply(bot)
    async with TestClient(TestServer(_server(bot.sessions)._app)) as client:
        files = await _files(client, OWNER, reply["reply_id"])
        assert len(files) == 2
        url = f"/api/sessions/{OWNER}"
        if operation == "read":
            url += f"/files/{files[0]['file_id']}"
        original = getattr(bot.sessions.reply_files, operation)

        def read_before_reset(*args):
            result = original(*args)
            bot.sessions.reset(OWNER)
            bot.sessions.get_or_create(OWNER)
            return result

        monkeypatch.setattr(bot.sessions.reply_files, operation, read_before_reset)
        assert (await client.get(url, headers=_headers())).status == 404
        assert _rows(tmp_path) == []


async def test_reply_limits_rollback_and_bad_storage_does_not_break_chat(tmp_path, monkeypatch):
    from src.sessions import reply_files

    bot = _id_bot(tmp_path)
    monkeypatch.setattr(reply_files, "MAX_REPLY_BYTES", 5)
    monkeypatch.setattr(reply_files, "MAX_REPLY_FILES", 2)
    monkeypatch.setattr(reply_files, "MAX_FILE_BYTES", 4)
    for files in ([('a', b'abc'), ('b', b'def')], [('f', b'')] * 3, [('a', b'x' * 10)]):
        result = await _reply(bot, files=files)
        assert not result["is_error"] and len(result["files"]) == len(files)
        assert not _rows(tmp_path)

    store = bot.sessions.reply_files
    store.path.write_bytes(b"not a database")
    assert store.descriptors(OWNER, OWNER) == {}
    assert store.read(OWNER, OWNER, "missing") is None
    bot.sessions.reset(OWNER)
    assert not bot.sessions.exists(OWNER)

    def unexpected_failure(*args):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(bot.sessions, "save_reply_files", unexpected_failure)
    result = await _reply(bot)
    assert not result["is_error"] and result["files"][0]["data"] == ENCODED


async def test_rest_reply_survives_new_request_until_owner_deletes_chat(tmp_path):
    server, bot = production_server()
    bot.sessions = SessionManager(50, 24, str(tmp_path))
    bot.turn_recorder._new_context_trace.return_value = None
    bot.delivery.set_status = AsyncMock()
    server._web_config.api_tokens = [
        ApiTokenIdentity(token="fixture-alice", user_id=OWNER, tier="user"),
    ]

    async def run(msg, history, **kwargs):
        file = SimpleNamespace(filename="report.txt", fp=io.BytesIO(DATA))
        await msg.channel.send(file=file)
        return "Here it is", False, False, ["post_file"], False

    bot.tool_loop.run = AsyncMock(side_effect=run)
    async with TestClient(TestServer(server._app)) as client:
        response = await client.post("/api/chat", headers=_headers(), json={"content": "report"})
        assert response.status == 200
        result = await response.json()
        assert result["files"][0]["data"] == ENCODED
        files = await _files(client, OWNER, result["reply_id"])
        assert len(files) == 1
        url = f"/api/sessions/{OWNER}/files/{files[0]['file_id']}"
        assert await (await client.get(url, headers=_headers())).read() == DATA
        assert (await client.delete(f"/api/sessions/{OWNER}", headers=_headers())).status == 200
        assert _rows(tmp_path) == []
        assert (await client.get(url, headers=_headers())).status == 404
