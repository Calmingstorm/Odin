"""Files and progress posted into a web chat after its starting turn (#921)."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import threading
from types import SimpleNamespace as Namespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

import discord
from src.discord.background_task import BackgroundTask, _send_progress, run_background_task
from src.discord.native_tools.channel_ops import ChannelOpsTools
from src.discord.native_tools.media import MediaTools
from src.discord.native_tools.skills_tools import skill_file_callback
from src.sessions import reply_files
from src.sessions.manager import SessionManager
from src.web.api.sessions_chat import register_sessions
from src.web.chat import WebChannelSendError, _WebChannel, detached_web_channel
from src.web.websocket import WebSocketManager
from tests.test_background_task_failure_visibility import _FakeExecutor, _FakeSkillManager
from tests.test_web_chat import _id_bot

OWNER = "alice"
CHAT = "web:alice:session:work"


@pytest.fixture
def chat(tmp_path):
    posts = []
    sessions = SessionManager(50, 24, str(tmp_path))
    bot = Namespace(sessions=sessions, health_server=Namespace(
        publish_chat_post=lambda owner, payload: posts.append((owner, payload))))
    return bot, detached_web_channel(bot, CHAT, OWNER), posts


async def api(sessions, owner=OWNER, *, file_id=None):
    routes = web.RouteTableDef()
    register_sessions(routes, Namespace(sessions=sessions))
    match_info = {"channel_id": CHAT}
    path = "/api/sessions/{channel_id}"
    if file_id is not None:
        match_info["file_id"] = file_id
        path += "/files/{file_id}"
    request = make_mocked_request("GET", "/", match_info=match_info)
    request._api_identity = Namespace(user_id=owner, tier="admin")
    route = next(r for r in routes if r.method == "GET" and r.path == path)
    return await route.handler(request)


async def test_later_generate_file_is_live_owner_only_and_saved(chat, tmp_path):
    bot, channel, posts = chat
    tools = MediaTools(get_config=None, browser_manager=None, tool_executor=None)
    result = await tools._handle_generate_file(Namespace(channel=channel), {
        "filename": "week.csv", "content": "day,total\n",
    })
    assert result.startswith("File `week.csv`")
    (owner, live), = posts
    assert owner == OWNER and live["type"] == "chat_post" and live["channel_id"] == CHAT
    descriptor, = live["files"]
    assert set(descriptor) == {"file_id", "filename", "content_type", "size"}
    assert descriptor["filename"] == "week.csv"
    assert "day,total" not in str(live)
    assert "day,total" not in (tmp_path / f"{CHAT}.json").read_text()

    sessions = SessionManager(50, 24, str(tmp_path))
    sessions.load()
    history = json.loads((await api(sessions)).text)
    assert history["messages"] == []
    assert history["posts"] == [{k: v for k, v in live.items() if k not in {"type", "channel_id"}}]
    as_admin = json.loads((await api(sessions, "bob")).text)
    assert "files" not in as_admin["posts"][0]
    fid = descriptor["file_id"]
    response = await api(sessions, file_id=fid)
    assert response.status == 200 and response.body == b"day,total\n"
    assert (await api(sessions, "bob", file_id=fid)).status == 403


async def test_post_edit_uses_stable_id_and_file_only_history_names_it(chat):
    bot, channel, posts = chat
    progress = await channel.send("step 1")
    await progress.edit(content="step 12")
    first, updated = (payload for _, payload in posts)
    assert first["post_id"] == updated["post_id"]
    assert first["timestamp"] == updated["timestamp"]
    assert updated["content"] == "step 12"
    await channel.send(file=discord.File(io.BytesIO(b"report"), filename="report.txt"))
    assert [p.content for p in bot.sessions.get(CHAT).posts] == ["step 12", ""]
    tools = ChannelOpsTools(
        sessions=bot.sessions, permissions=MagicMock(), get_channel=lambda _: None,
    )
    history = await tools._handle_read_channel(Namespace(channel=channel), {})
    assert "[attachment: report.txt]" in history
    # Editing the caption must not replace the attached file set.
    sent = await channel.send(file=discord.File(io.BytesIO(b"x"), filename="caption.txt"))
    file_post = posts[-1][1]
    await sent.edit(content="New caption")
    history = json.loads((await api(bot.sessions)).text)
    assert history["posts"][-1]["files"] == file_post["files"]
    assert history["posts"][-1]["revision"] == 1


async def test_rollover_and_clear_reclaim_later_files(chat, monkeypatch):
    bot, channel, posts = chat
    monkeypatch.setattr("src.sessions.manager.MAX_SESSION_POSTS", 2)
    for i in range(3):
        await channel.send(f"post {i}", file=discord.File(io.BytesIO(b"file"), filename="r.txt"))
    ids = [payload["files"][0]["file_id"] for _, payload in posts]
    assert bot.sessions.reply_files.read(OWNER, CHAT, ids[0]) is None
    assert (await api(bot.sessions, file_id=ids[0])).status == 404
    assert (await api(bot.sessions, file_id=ids[1])).status == 200
    assert len(bot.sessions.get(CHAT).posts) == 2
    bot.sessions.clear_all()
    await bot.sessions.wait_for_reply_cleanup()
    assert not bot.sessions.reply_files.descriptors(OWNER, CHAT)


async def test_limits_and_unowned_sinks_cannot_claim_success(chat, monkeypatch):
    bot, channel, posts = chat
    monkeypatch.setattr(reply_files, "MAX_REPLY_FILES", 0)
    tools = MediaTools(get_config=None, browser_manager=None, tool_executor=None)
    ephemeral = _WebChannel("api-execute", ephemeral=True)
    ephemeral.bind_later_posts(lambda _: None)
    ephemeral.detach(lambda _: None)
    for target in (channel, detached_web_channel(bot, CHAT, "bob"),
                   ephemeral.later_posts()):
        result = await tools._handle_generate_file(Namespace(channel=target), {
            "filename": "week.csv", "content": "day,total\n",
        })
        assert "attached to channel" not in result
    assert not posts


async def test_stateless_children_can_send_files_until_the_response_is_sealed():
    turn = _WebChannel("api-execute", ephemeral=True)
    turn.bind_later_posts(lambda _: None)
    child = turn.later_posts()
    await skill_file_callback(child)(b"inline", "inline.txt")
    assert [f["filename"] for f in turn.captured_files] == ["inline.txt"]
    turn.detach(lambda _: None)
    assert not child.can_deliver_files()
    assert len(turn.captured_files) == 1


async def test_442_can_reopen_edited_and_unedited_posts_and_their_archive(chat, tmp_path):
    bot, channel, _ = chat
    sessions = bot.sessions
    sessions.add_message(CHAT, "user", "question", source="web")
    sessions.add_post(CHAT, "pre-upgrade")
    sent = await channel.send("one")
    await sent.edit(content="two")
    await sent.edit(content="three")
    await channel.send("unchanged")
    sessions.save()

    def check_442(path):
        data = json.loads(path.read_text())
        # 4.42.0 calls Message(**m) on both collections, ignoring extra root fields.
        assert [m["content"] for m in data["messages"]] == ["question"]
        assert [p["content"] for p in data["posts"]] == ["pre-upgrade", "three", "unchanged"]
        for record in data["messages"] + data["posts"]:
            assert set(record) == {"role", "content", "timestamp", "user_id", "message_id"}

    check_442(tmp_path / f"{CHAT}.json")
    restored = SessionManager(50, 24, str(tmp_path))
    restored.load()
    progress = restored.get(CHAT).posts[1]
    assert progress.revision == 2
    restored.get(CHAT).last_active -= restored.max_age_seconds + 1
    assert restored.prune() == 1
    check_442(next((tmp_path / "archive").glob("*.json")))
    restored.get_or_create(CHAT)
    assert restored.edit_post(CHAT, progress.message_id, "four")[1] == 3


async def test_later_file_quota_is_shared_with_replies(chat, monkeypatch):
    bot, channel, _ = chat
    sessions = bot.sessions
    monkeypatch.setattr(reply_files, "MAX_OWNER_BYTES", 6)
    sessions.add_message(OWNER, "assistant", "Original reply", source="web", message_id="reply")
    await asyncio.to_thread(sessions.save_reply_files, OWNER, OWNER, "reply", [
        {"filename": "reply.txt", "content_type": "text/plain", "data": "Zm9v"},
    ])
    first = sessions.reply_files.descriptors(OWNER, OWNER)["reply"][0]["file_id"]
    await skill_file_callback(channel)(b"file", "later.txt", "Caption")
    assert sessions.reply_files.read(OWNER, OWNER, first) is None
    assert sessions.get(OWNER).messages[0].content == "Original reply"
    assert sessions.get(CHAT).posts[0].content == "Caption"


async def test_clear_during_later_file_insert_cannot_publish_or_evict(chat, monkeypatch):
    bot, channel, published = chat
    sessions = bot.sessions
    monkeypatch.setattr(reply_files, "MAX_TOTAL_FILES", 1)
    other = detached_web_channel(bot, "bob", "bob")
    await skill_file_callback(other)(b"keep", "keep.txt")
    (fid,) = [f["file_id"] for f in published[0][1]["files"]]
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    trim = sessions.reply_files._trim

    def pause(db, owner, limit):
        if owner == OWNER:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(10)
        trim(db, owner, limit)

    monkeypatch.setattr(sessions.reply_files, "_trim", pause)
    pending = asyncio.create_task(skill_file_callback(channel)(b"clear", "clear.txt"))
    try:
        await asyncio.wait_for(started.wait(), 5)
        sessions.reset(CHAT)
    finally:
        release.set()
        with pytest.raises(WebChannelSendError, match="Nothing was posted"):
            await pending
    await sessions.wait_for_reply_cleanup()
    assert not sessions.exists(CHAT) and len(published) == 1
    assert sessions.reply_files.read("bob", "bob", fid)[2] == b"keep"


@pytest.mark.parametrize("reject_files", [False, True])
async def test_long_background_task_has_final_progress_and_truthful_attachments(
    chat, monkeypatch, reject_files,
):
    bot, channel, published = chat
    if reject_files:
        monkeypatch.setattr(reply_files, "MAX_REPLY_FILES", 0)
    task = BackgroundTask("abcdef", "Disk checks", [
        {"tool_name": "run_command", "tool_input": {"host": "localhost", "command": "echo ok"},
         "description": f"Check disk {i} for errors and high temperatures"}
        for i in range(14)
    ], channel, OWNER, requester_id=OWNER)
    await run_background_task(task, _FakeExecutor(["healthy " * 32] * 14), _FakeSkillManager())
    assert task.status == "completed"
    assert "Step 1/14" in published[0][1]["content"]
    progress = bot.sessions.get(CHAT).posts[0]
    assert "(DONE)" in progress.content
    assert progress.message_id == published[0][1]["post_id"]
    if reject_files:
        assert "report could not be attached" in progress.content
        assert "summary could not be attached" in bot.sessions.get(CHAT).posts[-1].content
    else:
        files = [file for _, payload in published for file in payload.get("files", [])]
        assert {f["filename"] for f in files} == {
            "task_abcdef_report.txt", "task_abcdef_summary.txt",
        }
        for file in files:
            assert b"healthy" in (await api(bot.sessions, file_id=file["file_id"])).body


async def test_anonymous_socket_with_same_fallback_name_does_not_get_file_descriptors():
    manager = WebSocketManager(Namespace(name="odin"))
    manager._policy_authorized = lambda _: True

    def ws(identity):
        socket = MagicMock(closed=False, send_json=AsyncMock())
        socket._odin_identity = identity
        return socket

    owner = ws(Namespace(user_id="web-user"))
    anonymous = ws(None)
    manager._clients.update({owner, anonymous})
    payload = {"type": "chat_post", "files": [{"file_id": "opaque"}]}
    manager.queue_chat_post("web-user", payload)
    await asyncio.gather(*manager._event_fanouts)
    owner.send_json.assert_awaited_once_with(payload)
    anonymous.send_json.assert_not_awaited()


async def test_websocket_anonymous_turn_and_restarted_channel_only_keep_text(tmp_path):
    bot = _id_bot(tmp_path)
    manager = WebSocketManager(bot)
    manager._policy_authorized = lambda _: True
    socket = MagicMock(closed=False, send_json=AsyncMock())
    socket._odin_identity = None
    later = []

    async def run(message, *_args, **_kwargs):
        later.append(message.channel.later_posts())
        await skill_file_callback(message.channel)(b"inline", "inline.txt")
        return "OK", False, False, [], False

    bot.tool_loop.run = AsyncMock(side_effect=run)
    await manager._handle_chat(socket, {"content": "Watch checks"})
    assert socket.send_json.await_args.args[0]["files"][0]["filename"] == "inline.txt"
    channel, = later
    assert channel.keeps_later_files is False
    for target in (channel, detached_web_channel(bot, "web-user", "web-user")):
        with pytest.raises(WebChannelSendError, match="Nothing was posted"):
            await skill_file_callback(target)(b"late", "late.txt")
        await target.send("status")
    assert not bot.sessions.reply_files.path.exists()


async def test_file_only_chat_survives_archive_restore(chat):
    bot, channel, published = chat
    await skill_file_callback(channel)(b"keep", "keep.txt")
    fid = published[0][1]["files"][0]["file_id"]
    session = bot.sessions.get(CHAT)
    session.last_active -= bot.sessions.max_age_seconds + 1
    assert bot.sessions.prune() == 1
    bot.sessions.get_or_create(CHAT)
    assert (await api(bot.sessions, file_id=fid)).body == b"keep"


async def test_reset_before_sidecar_worker_and_late_progress_edit(chat):
    bot, channel, published = chat
    sent = await channel.send("step 1")
    old_epoch = bot.sessions.post_reset_epoch(CHAT)
    bot.sessions.reset(CHAT)
    await sent.edit(content="too late")
    assert bot.sessions.add_post_with_files(OWNER, CHAT, old_epoch, "post:stale", "", []) is None
    await channel.send("fresh")
    await sent.edit(content="still too late")
    assert [event["content"] for _, event in published] == ["step 1", "fresh"]


@pytest.mark.parametrize("existing", [False, True])
async def test_discord_background_report_and_summary_keep_their_previous_shape(existing):
    task_channel = MagicMock(send=AsyncMock())
    task = BackgroundTask("abcdef", "Disk checks", [
        {"tool_name": "run_command", "tool_input": {"host": "localhost", "command": "echo ok"},
         "description": f"Check disk {i} for errors and high temperatures"}
        for i in range(14)
    ], task_channel, OWNER, requester_id=OWNER)
    await run_background_task(task, _FakeExecutor(["healthy " * 32] * 14), _FakeSkillManager())
    assert "Full summary attached." in task_channel.send.await_args.kwargs["content"]
    task_channel.send.reset_mock()
    progress_message = MagicMock(edit=AsyncMock()) if existing else None
    await _send_progress(task, progress_message)
    assert task_channel.send.await_args.kwargs["file"].filename == "task_abcdef_report.txt"
    if existing:
        assert "Full report attached" in progress_message.edit.await_args.kwargs["content"]
    else:
        assert "Full report attached" in task_channel.send.await_args.kwargs["content"]


async def test_read_channel_does_not_return_file_names_across_reset(chat, monkeypatch):
    bot, channel, _ = chat
    await skill_file_callback(channel)(b"report", "before-reset.txt")
    sessions = bot.sessions
    original = sessions.reply_files.descriptors

    def reset_after_read(*args):
        descriptors = original(*args)
        sessions.reset(CHAT)
        return descriptors

    monkeypatch.setattr(sessions.reply_files, "descriptors", reset_after_read)
    tools = ChannelOpsTools(
        sessions=sessions, permissions=MagicMock(), get_channel=lambda _: None,
    )
    output = await tools._handle_read_channel(Namespace(channel=channel), {})
    assert "reset" in output and "before-reset.txt" not in output


async def test_bad_or_missing_parent_does_not_keep_later_files(chat):
    bot, channel, _ = chat
    sessions = bot.sessions
    epoch = sessions.post_reset_epoch(CHAT)
    assert sessions.add_post_with_files("bob", CHAT, epoch, "post:bad", "", []) is None
    assert sessions.add_post_with_files(OWNER, CHAT, epoch, "post:empty", "", []) is None
    sessions.add_message(CHAT, "assistant", "Other origin", source="discord")
    with pytest.raises(WebChannelSendError, match="Nothing was posted"):
        await skill_file_callback(channel)(b"file", "bad.txt")
    assert not sessions.reply_files.path.exists()


async def test_reset_after_sidecar_commit_drops_unpublished_files(chat, monkeypatch):
    bot, channel, published = chat
    sessions = bot.sessions
    original = sessions.reply_files.save
    loop = asyncio.get_running_loop()
    committed = asyncio.Event()
    release = threading.Event()

    def pause_after_commit(*args):
        result = original(*args)
        loop.call_soon_threadsafe(committed.set)
        assert release.wait(10)
        return result

    monkeypatch.setattr(sessions.reply_files, "save", pause_after_commit)
    pending = asyncio.create_task(skill_file_callback(channel)(b"file", "cleared.txt"))
    try:
        await asyncio.wait_for(committed.wait(), 5)
        sessions.reset(CHAT)
    finally:
        release.set()
        with pytest.raises(WebChannelSendError, match="Nothing was posted"):
            await pending
    await sessions.wait_for_reply_cleanup()
    assert not sessions.reply_files.descriptors(OWNER, CHAT) and not published


def test_sidecar_cleanup_error_is_logged(chat, monkeypatch, caplog):
    bot, _, _ = chat
    store = bot.sessions.reply_files
    store.path.parent.mkdir()
    store.path.touch()

    def fail():
        raise sqlite3.OperationalError("test fixture")

    monkeypatch.setattr(store, "_db", fail)
    store.clear_posts({(CHAT, "post:expired")})
    assert "Could not clear old web post files" in caplog.text


async def test_web_report_failure_without_a_progress_message_says_so(chat, monkeypatch):
    bot, channel, _ = chat
    monkeypatch.setattr(reply_files, "MAX_REPLY_FILES", 0)
    task = BackgroundTask("abcdef", "Disk checks", [
        {"tool_name": "run_command", "tool_input": {"host": "localhost", "command": "echo ok"},
         "description": f"Check disk {i} for errors and high temperatures"}
        for i in range(14)
    ], channel, OWNER, requester_id=OWNER)
    await run_background_task(task, _FakeExecutor(["healthy " * 32] * 14), _FakeSkillManager())
    await _send_progress(task, None)
    assert "report could not be attached" in bot.sessions.get(CHAT).posts[-1].content
