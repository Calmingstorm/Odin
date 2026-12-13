"""Chat intake integration with synthetic recordings and fake transports."""

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

import discord
from src.audio import AudioEvidence
from src.audio import store as clips
from src.audio.prepare import Prepared, prepare
from src.config.schema import AttachmentsConfig, ToolsConfig
from src.discord.attachments import (
    MAX_CHAT_AUDIO_BYTES,
    AttachmentProcessor,
    AudioAttachmentReceipt,
    ChatAudioIntake,
    SavedAttachment,
)
from src.discord.intake_pipeline import process_message_attachments, with_current_media
from src.sessions.manager import SessionManager
from src.tools.executor import ToolExecutor
from src.tools.output_authorization import request_scope_id
from src.tools.runtime_delivery import execution_delivery_scope
from src.tools.safe_fetch import ResponseTooLargeError, SafeFetchResponse
from tests.characterization.test_intake_gating import BOT_USER_ID, FakeClientUser, _wait_for_buffer
from tests.fakes import FakeAuthor, FakeChannel, FakeLLM, FakeMessage, make_bot
from tests.test_audio_prepare import _encode, _readwav, _wav
from tests.test_audio_prepare import real_worker as real_worker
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
pytestmark = pytest.mark.usefixtures("audio_worker_available")


def attachment(name, mime=None, data=SYNTHETIC, **details):
    return SimpleNamespace(filename=name, content_type=mime, size=len(data),
                           read=AsyncMock(return_value=data), **details)


def assert_saved(result, att, data):
    """Pin the ordinary binary receipt, metadata and original bytes, independent of listening."""
    (saved,) = result.saved_files
    digest = hashlib.sha256(data).hexdigest()
    assert Path(saved.path).read_bytes() == data
    assert saved == SavedAttachment(att.filename, saved.path, att.size, digest, att.content_type)
    line = (f"[Attachment saved: `{saved.path}` ({att.content_type or 'binary'}, "
            f"{att.size:,} bytes, SHA256: `{digest[:16]}...`)]")
    assert result.inline_text.split("\n\n")[0] == line
    return line


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_public_receipt_omits_continuation_for_frame_aligned_end():
    part = Prepared(b"synthetic", "audio/mpeg", 0.0, 0.985, 1.0, "mp3 stream copy")
    item = AudioEvidence(part, "covered to 1s within one frame", delivered=True)
    public = AudioAttachmentReceipt(0, "test.mp3", item).public()
    assert public["status"] == "sent" and public["end_s"] == 0.985
    assert "deferred_start_s" not in public


@pytest.fixture
def upload(monkeypatch):
    async def synthetic(data, *, filename, index, user_id, **kwargs):
        if data == b"broken":
            raise ValueError("That recording is not playable.")
        part = Prepared(data, "audio/wav", 0.0, 1.25, 2.0, "synthetic", deferred=True)
        receipt = f"[Audio: {filename}; source item {index}; 0–1.25s of 2s; clip=test-{index}]"
        item = AudioEvidence(part, receipt, owner=user_id)
        return {"type": "audio", "audio": item, "text": receipt}

    mock = AsyncMock(side_effect=synthetic)
    monkeypatch.setattr("src.audio.upload", mock)
    return mock


@pytest.mark.parametrize(("name", "mime", "voice"), [
    ("song.mp3", "audio/mpeg", False), ("clip.mp4", "video/mp4", False),
    ("unknown.bin", None, False), ("voice.ogg", "audio/ogg; codecs=opus", True),
])
async def test_disabled_keeps_only_the_original_binary_receipt(
    name, mime, voice, tmp_path, monkeypatch, upload,
):
    sniff = Mock(side_effect=AssertionError("audio is disabled"))
    monkeypatch.setattr("src.discord.attachments._sniff_audio", sniff)
    att = attachment(name, mime)
    msg = FakeMessage("", attachments=[att])
    msg.flags = SimpleNamespace(voice=voice)
    config = SimpleNamespace(attachments=AttachmentsConfig(temp_directory=str(tmp_path)))
    result = await process_message_attachments(
        msg, config=config, sessions=SimpleNamespace(get=lambda _: None),
        audio_provider=SimpleNamespace(provider_name="compat"),
    )
    att.read.assert_awaited_once_with()
    assert result.inline_text == assert_saved(result, att, SYNTHETIC)
    assert Path(result.saved_files[0].path).parent == tmp_path / str(msg.channel.id) / str(msg.id)
    assert not result.media_blocks and not result.audio_receipts and not result.video_failures
    sniff.assert_not_called()
    upload.assert_not_awaited()


@pytest.mark.parametrize(("data", "mime"), [
    (SYNTHETIC, "audio/wav"), (b"OggS" + b"0" * 20 + b"OpusHead", "audio/ogg"),
    (b"fLaC1234", "audio/flac"), (b"ID3" + b"0" * 10, "audio/mpeg"),
    (b"FORM1234AIFF", "audio/aiff"), (b"1234ftypM4A ", "audio/mp4"),
])
async def test_generic_file_is_saved_and_sniffed_from_one_read(data, mime, tmp_path, upload):
    att = attachment("../odd name.bin", "application/octet-stream", data)
    msg = FakeMessage("", attachments=[att])
    config = SimpleNamespace(attachments=AttachmentsConfig(temp_directory=str(tmp_path)))
    result = await process_message_attachments(
        msg, config=config, sessions=SimpleNamespace(get=lambda _: None), audio_provider=PROVIDER,
    )
    att.read.assert_awaited_once()
    assert upload.await_args.args == (data,)
    assert upload.await_args.kwargs["filename"] == "odd_name.bin"
    assert upload.await_args.kwargs["media_type"] == mime
    assert [block["type"] for block in result.media_blocks] == ["audio"]
    line = assert_saved(result, att, data)
    assert not result.retained_content
    assert result.inline_text == line + "\n\n" + result.media_blocks[0]["text"]
    assert str(data) not in result.inline_text


async def test_enabled_listener_leaves_non_audio_binary_handling_unchanged(tmp_path, upload):
    data = b"not a recording"
    att = attachment("unknown.bin", None, data)
    result = await AttachmentProcessor(temp_dir=str(tmp_path)).process(
        [att], "room", "workspace", audio=ChatAudioIntake(True, "caller", "", "message"),
    )
    att.read.assert_awaited_once_with()
    assert result.inline_text == assert_saved(result, att, data)
    assert not result.media_blocks and not result.audio_receipts
    upload.assert_not_awaited()


async def test_workspace_failure_does_not_discard_the_listening_result(tmp_path, upload):
    processor = AttachmentProcessor(temp_dir=str(tmp_path))
    processor._save = Mock(side_effect=OSError("disk full"))
    att = attachment("song.mp3", "audio/mpeg")
    result = await processor.process(
        [att], "room", "workspace", audio=ChatAudioIntake(True, "caller", "", "message"),
    )
    att.read.assert_awaited_once_with()
    upload.assert_awaited_once()
    assert not result.saved_files
    assert "[Attachment: song.mp3 (failed: disk full)]" in result.inline_text
    assert "clip=test-0" in result.inline_text and len(result.media_blocks) == 1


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


@pytest.mark.parametrize(("name", "mime"), [
    ("voice.ogg", "audio/ogg"), ("clip.mp4", "video/mp4"),
    ("unknown.bin", "application/octet-stream"),
])
async def test_web_disabled_saves_consumes_and_runs_the_turn(name, mime, tmp_path, upload):
    from src.web.chat import process_web_chat

    staged = _store(tmp_path)
    clip = await staged.receive(OWNER, FakePart(SYNTHETIC, name, mime))
    staged.release = Mock(wraps=staged.release)
    bot = _chat_bot(tmp_path, AsyncMock(return_value=("Answer", False, False, [], False)))
    bot.llm_gateway.active_client = SimpleNamespace(provider_name="compat")
    bot.sessions.has_message_id.side_effect = [True, False]
    result = await process_web_chat(
        bot, "", OWNER, user_id=OWNER, username=OWNER,
        attachments=[clip.upload_id], upload_store=staged,
    )
    assert result["response"] == "Answer" and "audio_receipts" not in result
    stored = bot.sessions.add_unique_message.call_args_list[0].args[2]
    (saved,) = (tmp_path / "workspaces").rglob(f"*-{name}")
    assert saved.read_bytes() == SYNTHETIC
    assert f"[Attachment saved: `{saved}`" in stored and "[Audio" not in stored
    assert not clip.path.exists()
    staged.release.assert_not_called()
    assert bot.sessions.has_message_id.call_count == 2
    bot.tool_loop.run.assert_awaited_once()
    upload.assert_not_awaited()


async def test_web_failed_audio_still_has_a_normal_file_turn(tmp_path, upload):
    from src.web.chat import process_web_chat

    store = _store(tmp_path)
    clip = await store.receive(OWNER, FakePart(b"broken", "bad.ogg", "audio/ogg"))
    bot = _chat_bot(tmp_path, AsyncMock(return_value=("Answer", False, False, [], False)))
    bot.llm_gateway.active_client = PROVIDER
    result = await process_web_chat(
        bot, "", OWNER, user_id=OWNER, username=OWNER,
        attachments=[clip.upload_id], upload_store=store,
    )
    bot.tool_loop.run.assert_awaited_once()
    assert result["response"] == "Answer" and result["audio_receipts"][0]["status"] == "unavailable"
    stored = bot.sessions.add_unique_message.call_args_list[0].args[2]
    (saved,) = (tmp_path / "workspaces").rglob("*-bad.ogg")
    assert saved.read_bytes() == b"broken"
    assert f"[Attachment saved: `{saved}`" in stored and "[Audio omitted: bad.ogg." in stored
    upload.assert_awaited_once()


@pytest.fixture
def clip_store(tmp_path, monkeypatch):
    monkeypatch.setattr(clips, "_store", None)
    monkeypatch.setattr(clips, "_live_retention", None)
    clips.configure_audio_store(tmp_path)


@pytest.mark.parametrize("transport", ["discord", "rest", "websocket"])
@pytest.mark.parametrize("caption", ["¿Qué dice en este video?", ""])
async def test_video_receipt_allows_later_scoped_extraction(
    transport, caption, tmp_path, monkeypatch, real_worker, clip_store,
):
    if transport == "discord":
        bot = make_bot(fake_llm=FakeLLM([]), config_overrides={
            "attachments": {"temp_directory": str(tmp_path / "workspaces")},
        })
        bot.llm_gateway.active_client.provider_name = "codex"
        bot._connection.user = FakeClientUser(BOT_USER_ID)
        # make_bot configures the store from the application data root.
        clips.configure_audio_store(tmp_path)
        msg = FakeMessage(caption)
        owner, channel = str(msg.author.id), str(msg.channel.id)
        credential = ""
    else:
        bearer = "synthetic-video-scope"
        credential = hashlib.sha256(bearer.encode()).hexdigest()
        owner = channel = OWNER

    audio = _wav(8000)
    video = _encode(tmp_path, "mkv", "-f", "lavfi", "-i", "color=black:s=32x32:r=10:d=1",
                    "-map", "1:v", "-map", "0:a", "-c:v", "mpeg4", "-c:a", "flac",
                    source=audio)
    prepare_spy = AsyncMock(wraps=prepare)
    monkeypatch.setattr("src.audio.prepare.prepare", prepare_spy)
    executor = ToolExecutor(config=ToolsConfig())
    executor.audio_provider = lambda: "codex"
    tool_input = {}

    async def run(message, history, **kwargs):
        assert str(message.author.id) == owner
        assert str(message.channel.id) == channel
        assert request_scope_id.get() == credential
        prepare_spy.assert_not_awaited()
        text = history[-1]["content"]
        assert isinstance(text, str)
        if caption:
            assert caption in text
        (saved,) = (tmp_path / "workspaces").rglob("*-sample.mkv")
        assert saved.read_bytes() == video
        assert f"[Attachment saved: `{saved}`" in text
        match = re.search(
            r"\[Video: sample\.mkv; sound not extracted; "
            r"analyze_audio clip=(clip_[a-f0-9]{64}) extract_audio=true\]", text,
        )
        assert match is not None
        tool_input.update(clip=match[1], extract_audio=True)
        return ("Video received.", False, False, [], False)

    if transport == "discord":
        # Extension fallback, with duration metadata that must not turn it into audio.
        att = attachment("sample.mkv", "application/octet-stream", video, duration=1.0)
        msg.attachments = [att]
        bot.tool_loop.run = AsyncMock(side_effect=run)
        await bot.on_message(msg)
        att.read.assert_awaited_once()
    else:
        staged = _store(tmp_path)
        att = await staged.receive(OWNER, FakePart(video, "sample.mkv", "video/x-matroska"))
        bot = _chat_bot(tmp_path, run)
        bot.llm_gateway.active_client = PROVIDER
        bot.sessions = SessionManager(max_history=100, max_age_hours=24,
                                      persist_dir=str(tmp_path / "sessions"))
        data = {"message_id": "video-question", "content": caption, "attachments": [att.upload_id]}
        if transport == "rest":
            async with TestClient(TestServer(_app(staged, chat_bot=bot))) as client:
                response = await client.post("/api/chat", json=data,
                                             headers={"Authorization": f"Bearer {bearer}"})
                assert response.status == 200, await response.json()
                assert "audio_receipts" not in await response.json()
        else:
            setup = WebSocketHarness()
            manager, ws = setup._manager(staged), setup._socket()
            manager._bot = bot
            ws._odin_credential_policy = SimpleNamespace(bearer=bearer)
            await manager._handle_chat(ws, data)
            response = ws.send_json.await_args.args[0]
            assert response["type"] == "chat_response" and not response["is_error"]
            assert "audio_receipts" not in response
        assert not att.path.exists()

    assert "clip" in tool_input

    async def listen_as(user_id, channel_id, credential_id, *, extract_audio=True):
        scope = request_scope_id.set(credential_id)
        try:
            with execution_delivery_scope(user_id, channel_id):
                return await executor.execute(
                    "analyze_audio", {**tool_input, "extract_audio": extract_audio},
                    user_id=user_id,
                )
        finally:
            request_scope_id.reset(scope)

    for wrong_scope in (("other-user", channel, credential), (owner, "other-channel", credential),
                        (owner, channel, "other-credential")):
        result = await listen_as(*wrong_scope)
        assert not result.ok and not result.audio_blocks
    prepare_spy.assert_not_awaited()

    result = await listen_as(owner, channel, credential)
    assert result.ok, result.output
    prepare_spy.assert_awaited_once()
    assert prepare_spy.await_args.args == (video,)
    assert prepare_spy.await_args.kwargs["extract_audio"] is True
    (part,) = result.audio_blocks
    assert part.prepared.media_type == "audio/wav"
    assert _readwav(part.prepared.data) == _readwav(audio)

    result = await listen_as(owner, channel, credential, extract_audio=False)
    assert not result.ok and not result.audio_blocks
    assert "Video audio requires explicit extraction" in result.output
    assert "extract_audio=true" in result.output


@pytest.mark.parametrize("failure", ["declared", "actual", "download", "read", "store"])
async def test_video_retention_failure_preserves_every_downloaded_file(
    failure, tmp_path, monkeypatch, upload,
):
    data = b"synthetic video payload"
    att = attachment("../another sample.mp4", "video/mp4", data)
    monkeypatch.setattr("src.discord.attachments.MAX_CHAT_AUDIO_BYTES", len(data) - 1)
    if failure != "declared":
        att.size = 1
    if failure == "download":
        att.read.side_effect = ResponseTooLargeError("private signed link")
    if failure == "read":
        att.read.side_effect = OSError("private signed link")
    if failure == "store":
        monkeypatch.setattr("src.discord.attachments.MAX_CHAT_AUDIO_BYTES", len(data))

    def store(*args, **kwargs):
        assert failure == "store"
        raise OSError("private storage path")

    monkeypatch.setattr(clips, "store_clip", store)
    proc = AttachmentProcessor(temp_dir=str(tmp_path / "workspaces"))
    result = await proc.process(
        [att], "room", "workspace", audio=ChatAudioIntake(True, "caller", "", "message"),
    )
    att.read.assert_awaited_once_with()
    assert result.video_failures == {0}
    assert "[Video: another_sample.mp4; sound not extracted;" in result.inline_text
    oversized = failure in {"declared", "actual", "download"}
    assert ("exceeds 50 MiB" in result.inline_text) == oversized
    assert ("Could not read the attachment." in result.inline_text) == (failure == "read")
    assert "clip=" not in result.inline_text and "private" not in result.inline_text
    assert not result.media_blocks and not result.retained_content
    if failure in {"download", "read"}:
        assert not result.saved_files and not (tmp_path / "workspaces").exists()
    else:
        assert_saved(result, att, data)
    upload.assert_not_awaited()


@pytest.mark.parametrize(("name", "mime"), [("audio.webm", "audio/webm"), ("song.mp3", None)])
async def test_enabled_audio_adds_clip_to_ordinary_saved_file(name, mime, tmp_path, upload):
    proc = AttachmentProcessor(temp_dir=str(tmp_path))
    recording = attachment(name, mime)
    result = await proc.process(
        [recording], "room", "workspace", audio=ChatAudioIntake(True, "caller", "", "message"),
    )
    assert [block["type"] for block in result.media_blocks] == ["audio"]
    line = assert_saved(result, recording, SYNTHETIC)
    assert result.inline_text == line + "\n\n" + result.media_blocks[0]["text"]
    assert "clip=test-0" in result.inline_text and not result.video_failures
    recording.read.assert_awaited_once_with()
    upload.assert_awaited_once()


async def test_web_video_remains_staged_on_retention_failure(tmp_path, monkeypatch, upload):
    from src.web.chat import process_web_chat

    monkeypatch.setattr(clips, "_store", None)
    staged = _store(tmp_path)
    video = await staged.receive(OWNER, FakePart(b"video", "clip.mp4", "video/mp4"))
    bot = _chat_bot(tmp_path, AsyncMock(return_value=("Answer", False, False, [], False)))
    bot.llm_gateway.active_client = PROVIDER
    response = await process_web_chat(
        bot, "", OWNER, user_id=OWNER, username=OWNER,
        attachments=[video.upload_id], upload_store=staged,
    )
    assert video.path.exists() and video.state == "staged"
    stored = bot.sessions.add_unique_message.call_args_list[0].args[2]
    assert "[Attachment saved:" in stored
    assert "Could not retain the video for later audio analysis." in stored
    assert "clip=" not in stored and "audio_receipts" not in response
    upload.assert_not_awaited()


@pytest.mark.parametrize("guest", [False, True])
async def test_addressed_voice_attaches_only_to_current_request_and_stores_receipt(guest, upload):
    bot = make_bot(fake_llm=FakeLLM([]), config_overrides={
        "attachments": {"temp_directory": "workspaces"},
    })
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
        "voice": True, "question": "",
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
    assert "[Attachment saved:" in rows[-2]["content"] and "clip=test-0" in rows[-2]["content"]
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


async def test_disabled_textless_voice_and_mixed_file_both_run_normal_turns(upload):
    bot = make_bot(fake_llm=FakeLLM([]), config_overrides={
        "attachments": {"temp_directory": "workspaces"},
    })
    bot.llm_gateway.active_client.provider_name = "compat"
    bot._connection.user = FakeClientUser(BOT_USER_ID)
    bot.tool_loop.run = AsyncMock(return_value=("Text answer", False, False, [], False))
    audio = attachment("a.ogg")
    only = FakeMessage("", attachments=[audio])
    only.flags = SimpleNamespace(voice=True)
    await bot.on_message(only)
    assert only.all_delivered_texts() == ["Text answer"]
    bot.tool_loop.run.assert_awaited_once()
    text = bot.tool_loop.run.await_args.args[1][-1]["content"]
    assert "[Attachment saved:" in text and "-a.ogg`" in text and "[Audio" not in text
    audio.read.assert_awaited_once_with()
    txt = attachment("notes.txt", "text/plain", b"important sibling")
    mixed = FakeMessage("look at both", attachments=[audio, txt])
    await bot.on_message(mixed)
    assert audio.read.await_count == bot.tool_loop.run.await_count == 2
    upload.assert_not_called()
    history = bot.tool_loop.run.await_args.args[1]
    assert "important sibling" in history[-1]["content"]
    assert "[Attachment saved:" in history[-1]["content"] and "[Audio" not in history[-1]["content"]


@pytest.mark.parametrize("buffered", [True, False])
@pytest.mark.parametrize(("voice", "caption"), [(True, ""), (False, ""), (True, "trim it")])
async def test_only_failed_unaccompanied_voice_bypasses_turn(buffered, voice, caption, upload):
    bot = make_bot(fake_llm=FakeLLM([]), config_overrides={
        "discord": {"respond_to_bots": True}, "attachments": {"temp_directory": "workspaces"},
    })
    bot.llm_gateway.active_client.provider_name = "codex"
    bot._connection.user = FakeClientUser(BOT_USER_ID)
    bot.channel_state.bot_msg_buffer_delay = 0.01
    bot.pipeline.run = AsyncMock()
    att = attachment("bad.ogg", "audio/ogg", b"broken")
    msg = FakeMessage(caption, author=FakeAuthor(id=2211, bot=buffered), attachments=[att])
    msg.flags = SimpleNamespace(voice=voice)
    await bot.on_message(msg)
    if buffered:
        await _wait_for_buffer(lambda: bool(bot.pipeline.run.await_count or msg.channel.sent_texts))
    att.read.assert_awaited_once_with()
    upload.assert_awaited_once()
    (saved,) = Path("workspaces").rglob("*-bad.ogg")
    assert saved.read_bytes() == b"broken"
    if voice and not caption:
        assert msg.channel.sent_texts == [
            "Could not process the audio. That recording is not playable.",
        ]
        bot.pipeline.run.assert_not_awaited()
    else:
        bot.pipeline.run.assert_awaited_once()
        text = bot.pipeline.run.await_args.args[1]
        assert f"[Attachment saved: `{saved}`" in text and caption in text
        assert "[Audio omitted: bad.ogg. That recording is not playable.]" in text
        assert not msg.channel.sent_texts


async def test_buffered_parts_keep_original_ids_order_scope_and_surviving_siblings(upload):
    bot = make_bot(fake_llm=FakeLLM([]), config_overrides={
        "discord": {"respond_to_bots": True}, "attachments": {"temp_directory": "workspaces"},
    })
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
        FakeMessage("question", attachments=[att]),
        config=SimpleNamespace(attachments=AttachmentsConfig(temp_directory="workspaces")),
        sessions=SimpleNamespace(get=lambda _: None), audio_provider=PROVIDER,
    )
    if kind == "unsafe":
        fetch.assert_not_called()
    else:
        fetch.assert_awaited_once()
        assert fetch.await_args.kwargs["follow_redirects"] is False
        assert fetch.await_args.kwargs["max_bytes"] <= max(att.size, MAX_CHAT_AUDIO_BYTES)
    if kind in {"ok", "declared", "actual"}:
        assert_saved(result, att, SYNTHETIC)
    else:
        assert not result.saved_files
    if kind in {"declared", "actual", "cdn-cap"}:
        assert "exceeds 50 MiB" in result.inline_text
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
        text = history[-1]["content"][-1]["text"]
        assert text.count("[Attachment saved:") == 4 and "clip=test-1" in text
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
