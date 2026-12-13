"""Chat intake integration with synthetic recordings and fake transports."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

import discord
from src.audio import AudioEvidence
from src.audio.prepare import Prepared
from src.discord.attachments import AUDIO_UNAVAILABLE, MAX_CHAT_AUDIO_BYTES, AttachmentProcessor
from src.discord.intake_pipeline import process_message_attachments, with_current_media
from src.sessions.manager import SessionManager
from src.tools.output_authorization import request_scope_id
from src.tools.safe_fetch import ResponseTooLargeError, SafeFetchResponse
from tests.characterization.test_intake_gating import BOT_USER_ID, FakeClientUser, _wait_for_buffer
from tests.fakes import FakeAuthor, FakeChannel, FakeLLM, FakeMessage, make_bot
from tests.test_web_chat_uploads import (
    OWNER,
    FakePart,
    _app,
    _chat_bot,
    _store,
)
from tests.test_web_chat_uploads import (
    TestWebSocketChat as WebSocketHarness,
)

SYNTHETIC = b"RIFF\x00\x00\x00\x00WAVE-marked synthetic input"
PROVIDER = SimpleNamespace(provider_name="codex")


def attachment(name, mime=None, data=SYNTHETIC, **details):
    return SimpleNamespace(filename=name, content_type=mime, size=len(data),
                           read=AsyncMock(return_value=data), **details)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def upload(monkeypatch):
    async def synthetic(data, *, filename, index, user_id, **kwargs):
        if data == b"broken":
            raise ValueError("That recording is not playable.")
        part = Prepared(data, "audio/wav", 0.0, 1.25, 2.0, "synthetic")
        receipt = f"[Audio: {filename}; source item {index}; 0–1.25s of 2s; clip=test-{index}]"
        item = AudioEvidence(part, receipt, owner=user_id)
        return {"type": "audio", "audio": item, "text": receipt}

    mock = AsyncMock(side_effect=synthetic)
    monkeypatch.setattr("src.audio.upload", mock)
    return mock


@pytest.mark.parametrize(("data", "mime"), [
    (SYNTHETIC, "audio/wav"), (b"OggS" + b"0" * 20 + b"OpusHead", "audio/ogg"),
    (b"fLaC1234", "audio/flac"), (b"ID3" + b"0" * 10, "audio/mpeg"),
    (b"FORM1234AIFF", "audio/aiff"), (b"1234ftypM4A ", "audio/mp4"),
])
async def test_generic_file_is_sniffed_once_and_kept_out_of_workspaces(data, mime, upload):
    att = attachment("../odd name.bin", "application/octet-stream", data)
    msg = FakeMessage("", attachments=[att])
    config = SimpleNamespace(attachments=None)
    result = await process_message_attachments(
        msg, config=config, sessions=SimpleNamespace(get=lambda _: None), audio_provider=PROVIDER,
    )
    att.read.assert_awaited_once()
    assert upload.await_args.args == (data,)
    assert upload.await_args.kwargs["filename"] == "odd_name.bin"
    assert upload.await_args.kwargs["media_type"] == mime
    assert [block["type"] for block in result.media_blocks] == ["audio"]
    assert not result.saved_files and not result.retained_content
    assert result.inline_text == result.media_blocks[0]["text"]
    assert str(data) not in result.inline_text


async def test_disguised_binary_stream_exceeds_limit_before_sniffing(upload):
    att = attachment("unknown.bin", "application/octet-stream")
    att.read.side_effect = ResponseTooLargeError("private link")
    result = await process_message_attachments(
        FakeMessage(attachments=[att]), config=SimpleNamespace(attachments=None),
        sessions=SimpleNamespace(get=lambda _: None), audio_provider=PROVIDER,
    )
    assert "exceeds 50 MiB" in result.inline_text and "private link" not in result.inline_text
    assert not result.media_blocks and not result.saved_files
    upload.assert_not_awaited()


async def test_web_audio_only_disabled_releases_staging_and_retries_id(tmp_path, upload):
    from src.web.chat import process_web_chat

    staged = _store(tmp_path)
    clip = await staged.receive(OWNER, FakePart(SYNTHETIC, "voice.ogg", "audio/ogg"))
    bot = _chat_bot(tmp_path, AsyncMock())
    bot.llm_gateway.active_client = SimpleNamespace(provider_name="compat")
    bot.sessions.has_message_id.side_effect = [True, False]
    result = await process_web_chat(
        bot, "", OWNER, user_id=OWNER, username=OWNER,
        attachments=[clip.upload_id], upload_store=staged,
    )
    assert result["response"] == AUDIO_UNAVAILABLE
    assert result["audio_receipts"][0]["status"] == "unavailable"
    assert clip.state == "staged" and clip.path.exists()
    assert bot.sessions.has_message_id.call_count == 2
    bot.tool_loop.run.assert_not_awaited()
    upload.assert_not_awaited()


@pytest.mark.parametrize("caption,extract", [
    ("Please extract the audio from the video", True),
    ("Don't extract the audio", False), ("Look at the video", False),
])
async def test_video_extraction_requires_explicit_audio_direction(
    caption, extract, tmp_path, upload,
):
    from src.discord.attachments import ChatAudioIntake

    proc = AttachmentProcessor(temp_dir=str(tmp_path))
    result = await proc.process(
        [attachment("x.mp4", "video/mp4", b"video")], "channel", "workspace",
        audio=ChatAudioIntake(True, "caller", "credential", "source", caption),
    )
    if extract:
        assert upload.await_args.kwargs["extract_audio"] is True
        assert not result.saved_files
    else:
        upload.assert_not_called()
        assert len(result.saved_files) == 1


@pytest.mark.parametrize("guest", [False, True])
async def test_addressed_voice_attaches_only_to_current_request_and_stores_receipt(guest, upload):
    bot = make_bot(fake_llm=FakeLLM([]))
    bot.llm_gateway.active_client.provider_name = "codex"
    bot._connection.user = FakeClientUser(BOT_USER_ID)
    bot.permissions.is_guest = lambda _: guest
    bot.tool_loop.run = AsyncMock(return_value=("Answer", False, False, [], False))
    bot.llm_gateway.chat = AsyncMock(return_value="Answer")
    msg = FakeMessage("", attachments=[attachment("unknown", "audio/ogg; codecs=opus")])
    msg.flags = SimpleNamespace(voice=True)
    cid = str(msg.channel.id)
    bot.sessions.add_message(cid, "user", "Earlier unrelated message", message_id="earlier")

    await bot.on_message(msg)
    args = upload.await_args.kwargs
    assert args == {
        "filename": "unknown", "media_type": "audio/ogg", "user_id": str(msg.author.id),
        "channel_id": cid, "credential": "", "message_id": str(msg.id), "index": 0,
        "voice": True, "question": "", "extract_audio": False,
    }
    if guest:
        sent = bot.llm_gateway.chat.await_args.kwargs["messages"]
        bot.tool_loop.run.assert_not_awaited()
    else:
        sent = bot.tool_loop.run.await_args.args[1]
        bot.llm_gateway.chat.assert_not_awaited()
    assert sent[-2] == {"role": "user", "content": "Earlier unrelated message"}
    assert [block["type"] for block in sent[-1]["content"]] == ["audio", "text"]
    assert "message_id" not in sent[-1]
    rows = bot.sessions.get_history(cid)
    assert "clip=test-0" in rows[-2]["content"]
    assert all(isinstance(row["content"], str) for row in rows)


def test_projected_history_matches_exact_message_id_not_matching_text_or_last_user(tmp_path):
    manager = SessionManager(max_history=100, max_age_hours=24, persist_dir=str(tmp_path))
    manager.add_message("c", "user", "same text", message_id="other")
    manager.add_message("c", "user", "same text", message_id="current")
    manager.add_message("c", "user", "newer text", message_id="newer")
    history = manager.get_history("c", current_message_id="current")
    assert history[1]["message_id"] == "current"
    blocks = [{"type": "audio"}]
    projected = with_current_media(history, "current", "fallback", blocks)
    assert [row["content"] for row in projected[:2]] == ["same text", "newer text"]
    assert projected[-1]["content"][-1]["text"] == "same text"
    assert with_current_media(history[:1], "absent", "fallback", blocks)[-1]["content"][-1] == {
        "type": "text", "text": "fallback",
    }


async def test_disabled_only_bypasses_turn_mixed_continues_without_audio_and_no_read(upload):
    bot = make_bot(fake_llm=FakeLLM([]))
    bot.llm_gateway.active_client.provider_name = "compat"
    bot._connection.user = FakeClientUser(BOT_USER_ID)
    bot.tool_loop.run = AsyncMock(return_value=("Text answer", False, False, [], False))
    audio = attachment("a.ogg")
    only = FakeMessage("", attachments=[audio])
    await bot.on_message(only)
    assert only.channel.sent_texts == [AUDIO_UNAVAILABLE]
    bot.tool_loop.run.assert_not_called()
    txt = attachment("notes.txt", "text/plain", b"important sibling")
    mixed = FakeMessage("look at both", attachments=[audio, txt])
    await bot.on_message(mixed)
    audio.read.assert_not_called()
    upload.assert_not_called()
    history = bot.tool_loop.run.await_args.args[1]
    assert "important sibling" in history[-1]["content"]
    assert AUDIO_UNAVAILABLE in history[-1]["content"]


async def test_buffered_parts_keep_original_ids_order_scope_and_surviving_siblings(upload):
    bot = make_bot(fake_llm=FakeLLM([]), config_overrides={"discord": {"respond_to_bots": True}})
    bot.llm_gateway.active_client.provider_name = "codex"
    bot._connection.user = FakeClientUser(BOT_USER_ID)
    bot.channel_state.bot_msg_buffer_delay = 0.01
    bot.pipeline.run = AsyncMock()
    author = FakeAuthor(id=2211, bot=True)
    channel = FakeChannel(id=2233)
    first = FakeMessage("look at both", author=author, channel=channel, attachments=[
        attachment("bad.ogg", data=b"broken"), attachment("first.ogg"),
    ])
    second = FakeMessage("", author=author, channel=channel, attachments=[
        attachment("second.ogg", duration=1.25), attachment("photo.png", data=b"image"),
    ])
    await bot.on_message(first)
    await bot.on_message(second)
    await _wait_for_buffer(lambda: bot.pipeline.run.await_count == 1)
    sources = [(call.kwargs["message_id"], call.kwargs["index"]) for call in upload.await_args_list]
    assert sources == [
        (str(first.id), 0), (str(first.id), 1), (str(second.id), 0),
    ]
    assert {call.kwargs["user_id"] for call in upload.await_args_list} == {str(author.id)}
    assert {call.kwargs["channel_id"] for call in upload.await_args_list} == {str(channel.id)}
    assert {call.kwargs["question"] for call in upload.await_args_list} == {"look at both"}
    assert all(not call.kwargs["voice"] for call in upload.await_args_list)
    run = bot.pipeline.run.await_args
    assert run.args[0] is second
    assert "That recording is not playable" in run.args[1]
    assert [block["type"] for block in run.kwargs["media_blocks"]] == ["audio", "audio", "image"]


@pytest.mark.parametrize("kind", ["ok", "declared", "actual", "cdn-cap", "cdn-error", "unsafe"])
async def test_discord_audio_cdn_reads_are_bounded_and_errors_safe(kind, upload, monkeypatch):
    class CDN(discord.Attachment):
        def __init__(self):
            self.filename = "clip.ogg"
            self.content_type = "audio/ogg"
            self.size = MAX_CHAT_AUDIO_BYTES + 1 if kind == "declared" else len(SYNTHETIC)
            self.url = "https://cdn.discordapp.com/attachments/file?sig=private"
            if kind == "unsafe":
                self.url = "https://not-discord.example/clip?sig=private"

    fetch = AsyncMock(return_value=SafeFetchResponse(200, {}, SYNTHETIC, "audio/ogg", ""))
    if kind == "actual":
        monkeypatch.setattr("src.discord.attachments.MAX_CHAT_AUDIO_BYTES", len(SYNTHETIC) - 1)
    if kind == "cdn-cap":
        fetch.side_effect = ResponseTooLargeError("private")
    if kind == "cdn-error":
        fetch.return_value.status = 403
    monkeypatch.setattr("src.tools.safe_fetch.safe_fetch", fetch)
    att = CDN()
    if kind == "actual":
        att.size = 1
    result = await process_message_attachments(
        FakeMessage("question", attachments=[att]), config=SimpleNamespace(attachments=None),
        sessions=SimpleNamespace(get=lambda _: None), audio_provider=PROVIDER,
    )
    if kind in {"unsafe", "declared"}:
        fetch.assert_not_called()
    else:
        assert fetch.await_args.kwargs["follow_redirects"] is False
        assert fetch.await_args.kwargs["max_bytes"] <= MAX_CHAT_AUDIO_BYTES
    assert bool(result.media_blocks) == (kind == "ok")
    assert upload.await_count == int(kind == "ok")
    assert "private" not in result.inline_text


@pytest.mark.parametrize("transport", ["rest", "websocket"])
async def test_web_audio_end_to_end_scope_one_time_consume_and_public_receipts(
    transport, tmp_path, upload,
):
    store = _store(tmp_path)
    failed = await store.receive(OWNER, FakePart(b"broken", "bad.ogg", "audio/ogg"))
    sent = await store.receive(OWNER, FakePart(SYNTHETIC, "good.wav", "audio/wav"))
    deferred = await store.receive(OWNER, FakePart(SYNTHETIC, "defer.wav", "audio/wav"))
    unavailable = await store.receive(OWNER, FakePart(SYNTHETIC, "down.wav", "audio/wav"))
    bearer = "synthetic-chat-scope"
    scope = hashlib.sha256(bearer.encode()).hexdigest()

    async def run(message, history, **kwargs):
        assert str(message.author.id) == OWNER
        assert request_scope_id.get() == scope
        assert failed.path.exists() and failed.state == "staged"
        assert not any(file.path.exists() for file in (sent, deferred, unavailable))
        items = [block["audio"] for block in history[-1]["content"] if block["type"] == "audio"]
        assert len(items) == 3
        items[0].delivered = True
        items[0].observation = "private speech not sent back in receipt metadata"
        items[1].observation = "[Audio deferred: request byte limit]"
        items[2].observation = "[Audio unavailable: failure]"
        return ("Listened to available audio.", False, False, [], False)

    bot = _chat_bot(tmp_path, run)
    bot.llm_gateway.active_client = PROVIDER
    data = {"message_id": "question-1", "attachments": [
        failed.upload_id, sent.upload_id, deferred.upload_id, unavailable.upload_id,
    ]}
    if transport == "rest":
        app = _app(store, chat_bot=bot)
        async with TestClient(TestServer(app)) as client:
            result = await client.post("/api/chat", json=data,
                                       headers={"Authorization": f"Bearer {bearer}"})
            assert result.status == 200
            response = await result.json()
    else:
        setup = WebSocketHarness()
        manager, ws = setup._manager(store), setup._socket()
        manager._bot = bot
        ws._odin_credential_policy = SimpleNamespace(bearer=bearer)
        await manager._handle_chat(ws, data)
        response = ws.send_json.await_args.args[0]
        assert response["type"] == "chat_response"
    assert response["question_id"] == "question-1"
    receipts = response["audio_receipts"]
    assert receipts[0] == {"index": 0, "filename": "bad.ogg", "status": "unavailable",
                           "reason": "That recording is not playable."}
    assert receipts[1] == {"index": 1, "filename": "good.wav", "status": "sent",
                           "duration_s": 2.0, "start_s": 0.0, "end_s": 1.25,
                           "deferred_start_s": 1.25}
    assert (receipts[2]["status"], receipts[3]["status"]) == ("deferred", "unavailable")
    assert "private speech" not in json.dumps(response)
    assert "clip=test-" not in json.dumps(response)
    for call in upload.await_args_list:
        assert call.kwargs["message_id"] == response["question_id"]
        assert call.kwargs["user_id"] == call.kwargs["channel_id"] == OWNER
        assert call.kwargs["credential"] == scope
