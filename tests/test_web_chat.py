"""Tests for web chat backend (src/web/chat.py).

Covers WebMessage, _WebChannel, _WebAuthor, _NoOpContextManager,
_WebSentMessage, and process_web_chat. Tests the virtual Discord
message layer without requiring the actual Discord library.
"""
from __future__ import annotations

import asyncio
import base64
import io
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from src.error_presentation import LLM_SETUP_TEXT
from src.web.chat import (
    MAX_CHAT_CONTENT_LEN,
    WebMessage,
    _NoOpContextManager,
    _WebAuthor,
    _WebChannel,
    _WebSentMessage,
    process_web_chat,
)

# ---------------------------------------------------------------------------
# _NoOpContextManager
# ---------------------------------------------------------------------------

class TestNoOpContextManager:
    @pytest.mark.asyncio
    async def test_enter_exit(self):
        async with _NoOpContextManager() as ctx:
            assert ctx is not None

    @pytest.mark.asyncio
    async def test_multiple_uses(self):
        cm = _NoOpContextManager()
        async with cm:
            pass
        async with cm:
            pass


# ---------------------------------------------------------------------------
# _WebSentMessage
# ---------------------------------------------------------------------------

class TestWebSentMessage:
    @pytest.mark.asyncio
    async def test_edit_is_noop(self):
        channel = _WebChannel("ch")
        msg = await channel.send("old")
        await msg.edit(content="new")
        assert channel.captured_messages == ["new"]


# ---------------------------------------------------------------------------
# _WebChannel
# ---------------------------------------------------------------------------

class TestWebChannel:
    def test_attributes(self):
        ch = _WebChannel("ch-123")
        assert ch.id == "ch-123"
        assert ch.name == "web-chat"
        assert ch.guild is None
        assert ch.captured_files == []
        assert ch.captured_messages == []

    def test_typing_returns_context_manager(self):
        ch = _WebChannel("ch1")
        ctx = ch.typing()
        assert isinstance(ctx, _NoOpContextManager)

    @pytest.mark.asyncio
    async def test_send_returns_sent_message(self):
        ch = _WebChannel("ch1")
        result = await ch.send("hello")
        assert isinstance(result, _WebSentMessage)
        assert ch.captured_messages == ["hello"]

    @pytest.mark.asyncio
    async def test_send_edits_replace_streamed_content(self):
        ch = _WebChannel("ch1")
        sent = await ch.send("working")
        await sent.edit(content="done")
        await ch.send("second")
        assert ch.captured_messages == ["done", "second"]

    @pytest.mark.asyncio
    async def test_send_captures_file(self):
        ch = _WebChannel("ch1")
        mock_file = MagicMock()
        mock_file.fp = io.BytesIO(b"PNG image data")
        mock_file.filename = "screenshot.png"
        await ch.send(file=mock_file)
        assert len(ch.captured_files) == 1
        assert ch.captured_files[0]["filename"] == "screenshot.png"
        assert ch.captured_files[0]["content_type"] == "image/png"
        assert ch.captured_files[0]["size"] == len(b"PNG image data")
        # Data should be base64-encoded
        decoded = base64.b64decode(ch.captured_files[0]["data"])
        assert decoded == b"PNG image data"

    @pytest.mark.asyncio
    async def test_send_captures_multiple_files(self):
        ch = _WebChannel("ch1")
        files = []
        for name in ["a.txt", "b.json"]:
            f = MagicMock()
            f.fp = io.BytesIO(b"data")
            f.filename = name
            files.append(f)
        await ch.send(files=files)
        assert len(ch.captured_files) == 2

    @pytest.mark.asyncio
    async def test_send_content_type_detection(self):
        types = {
            "img.png": "image/png",
            "photo.jpg": "image/jpeg",
            "photo.jpeg": "image/jpeg",
            "anim.gif": "image/gif",
            "pic.webp": "image/webp",
            "icon.svg": "image/svg+xml",
            "doc.pdf": "application/pdf",
            "log.txt": "text/plain",
            "data.json": "application/json",
            "binary.bin": "application/octet-stream",
        }
        for filename, expected_type in types.items():
            ch = _WebChannel("ch1")
            f = MagicMock()
            f.fp = io.BytesIO(b"x")
            f.filename = filename
            await ch.send(file=f)
            assert ch.captured_files[0]["content_type"] == expected_type, f"Failed for {filename}"

    @pytest.mark.asyncio
    async def test_send_empty_file(self):
        ch = _WebChannel("ch1")
        f = MagicMock()
        f.fp = io.BytesIO(b"")
        f.filename = "empty.txt"
        await ch.send(file=f)
        assert len(ch.captured_files) == 1
        assert ch.captured_files[0]["size"] == 0

    @pytest.mark.asyncio
    async def test_send_file_failure_is_not_fake_success(self):
        ch = _WebChannel("ch1")
        f = MagicMock()
        f.fp = io.BytesIO(b"x" * (25 * 1024 * 1024 + 1))
        f.filename = "too-large.bin"
        with pytest.raises(RuntimeError, match="Failed to capture"):
            await ch.send("caption", file=f)
        assert ch.captured_files == []
        assert ch.captured_messages == []

    @pytest.mark.asyncio
    async def test_fetch_message_raises(self):
        ch = _WebChannel("ch1")
        with pytest.raises(Exception, match="Cannot fetch"):
            await ch.fetch_message(123)

    @pytest.mark.asyncio
    async def test_history_returns_empty(self):
        ch = _WebChannel("ch1")
        result = await ch.history()
        assert result == []


# ---------------------------------------------------------------------------
# _WebAuthor
# ---------------------------------------------------------------------------

class TestWebAuthor:
    def test_attributes(self):
        author = _WebAuthor("user-1", "Alice")
        assert author.id == "user-1"
        assert author.bot is False
        assert author.display_name == "Alice"
        assert author.name == "Alice"
        assert author.mention == "@Alice"

    def test_str(self):
        author = _WebAuthor("user-1", "Alice")
        assert str(author) == "Alice"


# ---------------------------------------------------------------------------
# WebMessage
# ---------------------------------------------------------------------------

class TestWebMessage:
    def test_basic_creation(self):
        msg = WebMessage("ch-1", "user-1", "TestUser", "hello")
        assert msg.content == "hello"
        assert msg.channel.id == "ch-1"
        assert msg.author.id == "user-1"
        assert msg.author.name == "TestUser"
        assert msg.webhook_id is None
        assert msg.attachments == []
        assert msg.guild is None

    def test_unique_ids(self):
        msg1 = WebMessage("ch", "u", "U")
        msg2 = WebMessage("ch", "u", "U")
        assert msg1.id != msg2.id

    def test_default_content(self):
        msg = WebMessage("ch", "u", "U")
        assert msg.content == ""

    def test_channel_is_webchannel(self):
        msg = WebMessage("ch-1", "u", "U")
        assert isinstance(msg.channel, _WebChannel)

    def test_author_is_webauthor(self):
        msg = WebMessage("ch-1", "u", "U")
        assert isinstance(msg.author, _WebAuthor)


# ---------------------------------------------------------------------------
# process_web_chat
# ---------------------------------------------------------------------------

class TestProcessWebChat:
    def _make_bot(self, *, has_codex=True, response="I'm Odin", tools=None, is_error=False):
        bot = MagicMock()
        bot.sessions = MagicMock()
        bot.sessions.add_message = MagicMock()
        bot.sessions.remove_last_message = MagicMock()
        bot.sessions.prune = MagicMock()
        bot.sessions.save = MagicMock()
        bot.sessions.get_task_history = AsyncMock(return_value=[])

        if has_codex:
            bot.llm_gateway.codex_client = MagicMock()
            bot.llm_gateway.active_client = bot.llm_gateway.codex_client
        else:
            bot.llm_gateway.codex_client = None
            bot.llm_gateway.active_client = None

        bot.prompt_builder.build_full_prompt = MagicMock(return_value="system prompt")
        bot.delivery.set_status = AsyncMock()
        bot.turn_recorder._new_context_trace = MagicMock(return_value=None)
        bot.tool_loop.run = AsyncMock(return_value=(
            response,
            False,  # already_sent
            is_error,
            tools or [],
            False,  # handoff
        ))
        return bot

    @pytest.mark.asyncio
    async def test_no_codex_client(self):
        bot = self._make_bot(has_codex=False)
        result = await process_web_chat(bot, "hello", "ch-1")
        assert result["is_error"] is True
        assert result["response"] == LLM_SETUP_TEXT  # neutral, model-agnostic
        bot.sessions.remove_last_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_compatible_main_model_serves_without_codex(self):
        # Codex disabled, an OpenAI-compatible/Ollama main model serving:
        # Discord answers (it checks active_client), so web chat must too.
        bot = self._make_bot(has_codex=False, response="from the compatible model")
        bot.llm_gateway.active_client = MagicMock()
        result = await process_web_chat(bot, "hello", "ch-1")
        assert result["is_error"] is False
        assert result["response"] == "from the compatible model"
        bot.tool_loop.run.assert_awaited_once()
        bot.sessions.remove_last_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_successful_chat(self):
        bot = self._make_bot(response="Hello from Odin", tools=["run_command"])
        result = await process_web_chat(bot, "hello", "ch-1", user_id="u1", username="Alice")
        assert result["is_error"] is False
        assert result["response"] == "Hello from Odin"
        assert result["tools_used"] == ["run_command"]

    @pytest.mark.asyncio
    async def test_streamed_web_output_does_not_repeat_outer_final(self):
        bot = self._make_bot(response="outer final")

        async def streamed_run(message, *_args, **_kwargs):
            sent = await message.channel.send("draft")
            await sent.edit(content="streamed final")
            return "outer final", True, False, [], False

        bot.tool_loop.run = streamed_run
        result = await process_web_chat(bot, "hello", "ch-stream")
        assert result["response"] == "streamed final"

    @pytest.mark.asyncio
    async def test_chat_no_tools_no_save(self):
        bot = self._make_bot(response="Just chat", tools=[])
        bot.tool_loop.run = AsyncMock(return_value=(
            "Just chat", False, False, [], False,
        ))
        result = await process_web_chat(bot, "hello", "ch-1")
        assert result["is_error"] is False
        # Session should still be pruned
        bot.sessions.prune.assert_called_once()

    @pytest.mark.asyncio
    async def test_error_response(self):
        bot = self._make_bot(response="Error occurred", tools=["run_command"], is_error=True)
        result = await process_web_chat(bot, "hello", "ch-1")
        assert result["is_error"] is True

    @pytest.mark.asyncio
    async def test_exception_handling(self):
        bot = self._make_bot()
        bot.tool_loop.run = AsyncMock(side_effect=RuntimeError("boom"))
        result = await process_web_chat(bot, "hello", "ch-1")
        assert result["is_error"] is True
        # User-facing error is intentionally generic (no internal details leaked)
        assert "Something went wrong" in result["response"]
        bot.sessions.remove_last_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_web_chat_ends_status_after_tool_processing_success(self):
        bot = self._make_bot(response="done")
        result = await process_web_chat(bot, "hello", "ch-1")
        assert result["is_error"] is False
        bot.delivery.set_status.assert_awaited_once_with(None, task_end=True)

    @pytest.mark.asyncio
    async def test_web_chat_ends_status_when_tool_processing_raises(self):
        bot = self._make_bot()
        bot.tool_loop.run = AsyncMock(side_effect=RuntimeError("boom"))
        result = await process_web_chat(bot, "hello", "ch-1")
        assert result["is_error"] is True
        bot.delivery.set_status.assert_awaited_once_with(None, task_end=True)

    @pytest.mark.asyncio
    async def test_files_returned(self):
        bot = self._make_bot(tools=["generate_image"])
        result = await process_web_chat(bot, "make image", "ch-1")
        assert "files" in result
        assert isinstance(result["files"], list)

    @pytest.mark.asyncio
    async def test_single_use_channel_does_not_register_lock(self):
        """persist_channel_lock=False (e.g. /api/execute) must not cache a
        per-channel lock; otherwise each ephemeral UUID channel leaks one
        permanent entry in the module's WEB_CHANNEL_LOCKS cache."""
        bot = self._make_bot()
        from src.web import chat as web_chat
        web_chat.WEB_CHANNEL_LOCKS.clear()  # module cache — observable growth
        for i in range(5):
            await process_web_chat(bot, "hi", f"api-{i}", persist_channel_lock=False)
        assert web_chat.WEB_CHANNEL_LOCKS == {}

    @pytest.mark.asyncio
    async def test_stateful_channel_registers_one_lock_per_channel(self):
        """The default path (/api/chat, WebSocket) still caches exactly one
        lock per channel_id so a user's overlapping requests serialize."""
        bot = self._make_bot()
        from src.web import chat as web_chat
        web_chat.WEB_CHANNEL_LOCKS.clear()
        await process_web_chat(bot, "hi", "user-1")
        await process_web_chat(bot, "again", "user-1")
        assert set(web_chat.WEB_CHANNEL_LOCKS) == {"user-1"}
        assert isinstance(web_chat.WEB_CHANNEL_LOCKS["user-1"], asyncio.Lock)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

class TestConstants:
    def test_max_chat_content_len(self):
        assert MAX_CHAT_CONTENT_LEN == 32000


@pytest.mark.asyncio
async def test_web_chat_records_web_origin_on_its_session(tmp_path):
    # #719: the Sessions page labels by recorded origin, so the first stored
    # message of a web/API chat marks the session as "web" — and the mark
    # survives a save and reload.
    from src.sessions.manager import SessionManager

    sessions = SessionManager(max_history=50, max_age_hours=24, persist_dir=str(tmp_path))
    bot = TestProcessWebChat()._make_bot(response="ok")
    bot.sessions = sessions
    await process_web_chat(bot, "hello", "claude-api-2", user_id="claude-api-2")
    assert sessions.get("claude-api-2").source == "web"
    sessions.save()
    reloaded = SessionManager(max_history=50, max_age_hours=24, persist_dir=str(tmp_path))
    reloaded.load()
    assert reloaded.get("claude-api-2").source == "web"


# ---------------------------------------------------------------------------
# #730/#731: stored message ids
# ---------------------------------------------------------------------------

def _id_bot(tmp_path, **kwargs):
    from src.sessions.manager import SessionManager

    bot = TestProcessWebChat()._make_bot(**kwargs)
    bot.sessions = SessionManager(max_history=50, max_age_hours=24, persist_dir=str(tmp_path))
    return bot


def _stored(bot, channel_id):
    return [(m.role, m.message_id) for m in bot.sessions.get(channel_id).messages]


@pytest.mark.parametrize("value", ["q", "a-B_9", "x" * 64])
def test_a_message_id_is_1_to_64_safe_characters(value):
    from src.web.chat import valid_message_id

    assert valid_message_id(value)


@pytest.mark.parametrize("value", ["", "x" * 65, "abc\n", "a b", "é", "a/b", None, 7, ["q"]])
def test_anything_else_is_not_a_message_id(value):
    from src.web.chat import valid_message_id

    assert not valid_message_id(value)


@pytest.mark.asyncio
async def test_a_turn_stores_and_returns_its_ids(tmp_path):
    from src.sessions.manager import SessionManager

    bot = _id_bot(tmp_path, response="hi there")
    result = await process_web_chat(bot, "hello", "u1", user_id="u1", message_id="q-1")
    reply_id = result["reply_id"]
    assert result["question_id"] == "q-1" and reply_id.startswith("w") and len(reply_id) == 17
    assert _stored(bot, "u1") == [("user", "q-1"), ("assistant", reply_id)]
    # Without a caller id the question gets a new one.
    second = await process_web_chat(bot, "again", "u1", user_id="u1")
    assert second["question_id"] not in ("q-1", reply_id)
    assert [mid for _, mid in _stored(bot, "u1")][2:] == [second["question_id"], second["reply_id"]]
    # The ids survive a save and reload.
    bot.sessions.save()
    reloaded = SessionManager(max_history=50, max_age_hours=24, persist_dir=str(tmp_path))
    reloaded.load()
    assert [m.message_id for m in reloaded.get("u1").messages][:2] == ["q-1", reply_id]


@pytest.mark.asyncio
async def test_an_error_turn_stores_its_marker_under_the_reply_id(tmp_path):
    bot = _id_bot(tmp_path, response="tool loop failed", tools=["run_command"], is_error=True)
    result = await process_web_chat(bot, "hello", "u1", user_id="u1", message_id="q-1")
    stored = bot.sessions.get("u1").messages[-1]
    assert result["is_error"] and result["response"] == "tool loop failed"
    assert stored.message_id == result["reply_id"] and "encountered an error" in stored.content


@pytest.mark.asyncio
async def test_a_reused_message_id_is_refused_before_anything_runs(tmp_path):
    from src.web.chat import ChatMessageIdError

    bot = _id_bot(tmp_path, response="same text")
    first = await process_web_chat(bot, "hello", "u1", user_id="u1", message_id="q-1")
    for reused in ("q-1", first["reply_id"]):  # a question's id or a reply's
        with pytest.raises(ChatMessageIdError):
            await process_web_chat(bot, "hello", "u1", user_id="u1", message_id=reused)
    assert bot.tool_loop.run.await_count == 1 and len(_stored(bot, "u1")) == 2
    # The same text under another id is a new message; another chat may use the id.
    await process_web_chat(bot, "hello", "u1", user_id="u1", message_id="q-2")
    await process_web_chat(bot, "hello", "u2", user_id="u2", message_id="q-1")
    assert len(_stored(bot, "u1")) == 4 and _stored(bot, "u2")[0] == ("user", "q-1")


@pytest.mark.asyncio
async def test_concurrent_turns_with_one_id_store_one_question(tmp_path):
    from src.web.chat import ChatMessageIdError

    bot = _id_bot(tmp_path, response="ok")
    results = await asyncio.gather(
        process_web_chat(bot, "a", "u1", user_id="u1", message_id="q-1"),
        process_web_chat(bot, "b", "u1", user_id="u1", message_id="q-1"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ChatMessageIdError) for r in results) == 1
    assert [mid for role, mid in _stored(bot, "u1") if role == "user"] == ["q-1"]


@pytest.mark.asyncio
async def test_ids_are_returned_only_for_what_is_still_stored(tmp_path, monkeypatch):
    # No backend, or a failure before the reply: the question is removed.
    bot = _id_bot(tmp_path, has_codex=False)
    result = await process_web_chat(bot, "hello", "u1", user_id="u1", message_id="q-1")
    assert "question_id" not in result and "reply_id" not in result
    bot = _id_bot(tmp_path / "loop")
    bot.tool_loop.run = AsyncMock(side_effect=RuntimeError("boom"))
    result = await process_web_chat(bot, "hello", "u1", user_id="u1", message_id="q-1")
    assert "question_id" not in result and _stored(bot, "u1") == []
    # A failure after the reply was stored leaves both, so both ids come back.
    bot = _id_bot(tmp_path / "prune", response="answer")
    monkeypatch.setattr(bot.sessions, "prune", Mock(side_effect=OSError("disk")))
    result = await process_web_chat(bot, "hello", "u1", user_id="u1", message_id="q-1")
    assert result["is_error"] and result["question_id"] == "q-1"
    assert _stored(bot, "u1") == [("user", "q-1"), ("assistant", result["reply_id"])]
