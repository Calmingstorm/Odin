"""Characterization: response delivery (_send_chunked / _send_with_retry).

Pins chunking behavior (code-fence continuity, long-line pre-splitting,
file fallback for very long responses), pending-file attachment, and the
send retry/backoff loop.
"""

from __future__ import annotations

import io
from types import SimpleNamespace

import aiohttp
import pytest

import discord
from src.discord.delivery import DISCORD_MAX_LEN
from tests.fakes import FakeLLM, FakeMessage, make_bot


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def bot():
    return make_bot(fake_llm=FakeLLM([]))


class TestSendChunked:
    async def test_short_text_single_reply(self, bot):
        msg = FakeMessage("q")
        await bot.delivery.send_chunked(msg, "short answer")
        assert msg.reply_texts == ["short answer"]
        assert msg.channel.sent == []

    async def test_chunked_first_is_reply_rest_are_sends(self, bot):
        msg = FakeMessage("q")
        text = "\n".join(f"line {i} " + "x" * 40 for i in range(90))  # ~4.3K chars
        await bot.delivery.send_chunked(msg, text)
        assert len(msg.replies) == 1  # first chunk replies to the message
        assert len(msg.channel.sent) >= 1  # later chunks are plain sends
        rejoined = "\n".join(t.rstrip("\n") for t in msg.all_delivered_texts())
        assert "line 0" in rejoined and "line 89" in rejoined
        for t in msg.all_delivered_texts():
            assert len(t) <= DISCORD_MAX_LEN

    async def test_empty_text_with_no_files_sends_nothing(self, bot):
        """A deliberately-silent turn delivers silence. Discord rejects empty
        content, and the old path would have thrown that 400 after retries —
        or worse, upstream fabricated an apology to have something to send."""
        msg = FakeMessage("q")
        await bot.delivery.send_chunked(msg, "")
        # Raw lists, not reply_texts — that property filters falsy content,
        # which is exactly how an empty send would hide from the assertion.
        assert msg.replies == []
        assert msg.channel.sent == []

    async def test_empty_text_with_pending_files_still_delivers_the_files(self, bot):
        """An attachment with no commentary is a complete reply — the video
        case: the file went out, and there was nothing more to say."""
        msg = FakeMessage("q")
        bot.channel_state.pending_files[str(msg.channel.id)] = [(b"vid", "clip.mp4")]
        await bot.delivery.send_chunked(msg, "")
        assert len(msg.replies) == 1
        assert msg.replies[0]["files"]
        assert str(msg.channel.id) not in bot.channel_state.pending_files

    async def test_code_fence_reopened_across_chunks(self, bot):
        msg = FakeMessage("q")
        body = "\n".join("x = 1  # padding padding padding" for _ in range(90))
        text = f"```python\n{body}\n```"
        await bot.delivery.send_chunked(msg, text)
        chunks = msg.all_delivered_texts()
        assert len(chunks) >= 2
        # Every chunk that opens a block closes it, and continuation chunks
        # re-open with the original language.
        assert chunks[0].startswith("```python")
        assert chunks[0].rstrip().endswith("```")
        assert chunks[1].startswith("```python\n")

    @staticmethod
    def _fence_lines(chunk: str) -> list[str]:
        return [line for line in chunk.split("\n") if line.startswith("```")]

    async def test_closing_fence_at_split_point_ends_the_chunk(self, bot):
        """The closing fence must close the outgoing chunk, not the next one."""
        msg = FakeMessage("q")
        text = "```python\n" + "x" * 1977 + "\n```\nnormal prose after code block"
        await bot.delivery.send_chunked(msg, text)
        assert msg.all_delivered_texts() == [
            "```python\n" + "x" * 1977 + "\n```\n",
            "normal prose after code block\n",
        ]

    async def test_opening_fence_at_split_point_starts_the_next_chunk(self, bot):
        msg = FakeMessage("q")
        prose = "p" * 1000 + "\n" + "q" * 985
        text = prose + "\n```python\nprint('hi')\n```\nprose after"
        await bot.delivery.send_chunked(msg, text)
        assert msg.all_delivered_texts() == [
            prose + "\n",
            "```python\nprint('hi')\n```\nprose after\n",
        ]

    async def test_block_whose_first_line_does_not_fit_moves_whole(self, bot):
        msg = FakeMessage("q")
        prose = "p" * 1000 + "\n" + "q" * 950
        code = "echo " + "z" * 60
        text = prose + "\n```bash\n" + code + "\n```\nafter"
        await bot.delivery.send_chunked(msg, text)
        assert msg.all_delivered_texts() == [prose + "\n", "```bash\n" + code + "\n```\nafter\n"]

    async def test_long_language_tag_continuation_stays_within_limit(self, bot):
        msg = FakeMessage("q")
        text = "```typescriptreact\n" + "x" * 5000 + "\n```\nprose"
        await bot.delivery.send_chunked(msg, text)
        chunks = msg.all_delivered_texts()
        assert all(len(c) <= DISCORD_MAX_LEN for c in chunks)
        assert all(len(self._fence_lines(c)) % 2 == 0 for c in chunks)
        assert "".join(chunks).count("x") == 5000

    async def test_split_inside_a_block_is_unchanged(self, bot):
        msg = FakeMessage("q")
        text = "```python\n" + "x" * 1900 + "\n" + "y" * 100 + "\n```\nprose after"
        await bot.delivery.send_chunked(msg, text)
        assert msg.all_delivered_texts() == [
            "```python\n" + "x" * 1900 + "\n\n```",
            "```python\n" + "y" * 100 + "\n```\nprose after\n",
        ]

    async def test_generated_code_heavy_replies_split_balanced(self, bot):
        import random

        rng = random.Random(375)
        for _ in range(300):
            parts: list[str] = []
            target = rng.randint(2100, 7900)
            while sum(len(p) + 1 for p in parts) < target:
                if rng.random() < 0.5:
                    words = ("w" * rng.randint(1, 9) for _ in range(rng.randint(5, 120)))
                    parts.append(" ".join(words))
                else:
                    lang = rng.choice(["python", "bash", "", "json"])
                    body = "\n".join("x" * rng.randint(1, 100) for _ in range(rng.randint(2, 30)))
                    parts.append(f"```{lang}\n{body}\n```")
            text = "\n".join(parts)
            if len(text) > DISCORD_MAX_LEN * 4:
                continue
            msg = FakeMessage("q")
            await bot.delivery.send_chunked(msg, text)
            chunks = msg.all_delivered_texts()
            for chunk in chunks:
                assert len(chunk) <= DISCORD_MAX_LEN
                assert len(self._fence_lines(chunk)) % 2 == 0, chunk[-80:]
                assert not chunk.endswith("\n\n```") or not chunk.split("\n")[-3].startswith("```")
            sent = [
                line for c in chunks for line in c.split("\n")
                if line and not line.startswith("```")
            ]
            want = [line for line in text.split("\n") if line and not line.startswith("```")]
            assert sent == want

    def test_close_open_fence(self):
        from src.discord.delivery import close_open_fence

        assert close_open_fence("```py\nx = 1") == "```py\nx = 1\n```"
        assert close_open_fence("a\n```py\nx\n```\nb") == "a\n```py\nx\n```\nb"
        assert close_open_fence("no fences") == "no fences"

    async def test_single_overlong_line_is_presplit(self, bot):
        msg = FakeMessage("q")
        text = "y" * 5000  # one line, no newlines, still under the 4x file threshold
        await bot.delivery.send_chunked(msg, text)
        chunks = msg.all_delivered_texts()
        assert len(chunks) >= 3
        for t in chunks:
            assert len(t) <= DISCORD_MAX_LEN
        assert sum(len(t.replace("\n", "")) for t in chunks) == 5000

    async def test_very_long_response_becomes_file(self, bot):
        msg = FakeMessage("q")
        await bot.delivery.send_chunked(msg, "z" * (DISCORD_MAX_LEN * 4 + 1))
        assert len(msg.replies) == 1
        entry = msg.replies[0]
        assert entry["content"] == "Response too long for chat, attached as file:"
        assert entry["files"] is not None
        assert entry["files"][0].filename == "response.md"

    async def test_pending_files_attach_to_first_message_and_are_popped(self, bot):
        msg = FakeMessage("q")
        bot.channel_state.pending_files[str(msg.channel.id)] = [(b"data", "report.txt")]
        await bot.delivery.send_chunked(msg, "here is your file")
        entry = msg.replies[0]
        assert entry["content"] == "here is your file"
        assert [f.filename for f in entry["files"]] == ["report.txt"]
        assert str(msg.channel.id) not in bot.channel_state.pending_files

    async def test_pending_files_ride_along_with_file_fallback(self, bot):
        msg = FakeMessage("q")
        bot.channel_state.pending_files[str(msg.channel.id)] = [(b"data", "extra.bin")]
        await bot.delivery.send_chunked(msg, "z" * (DISCORD_MAX_LEN * 4 + 1))
        names = [f.filename for f in msg.replies[0]["files"]]
        assert names == ["extra.bin", "response.md"]


class TestSendWithRetry:
    @staticmethod
    def _http_error(*, code: int, status: int = 400, errors=None):
        import discord

        response = type("Response", (), {"status": status, "reason": "test", "headers": {}})()
        return discord.HTTPException(response, {"code": code, "message": "test", "errors": errors})

    @staticmethod
    def _live_unknown_reference_error():
        """The 50035 the journal showed for a deleted reply target (#759)."""
        import discord

        response = type("Response", (), {"status": 400, "reason": "Bad Request", "headers": {}})()
        return discord.HTTPException(response, {
            "code": 50035,
            "message": "Invalid Form Body",
            "errors": {"message_reference": {"_errors": [
                {"code": "REPLIES_UNKNOWN_MESSAGE", "message": "Unknown message"},
            ]}},
        })

    def _gone(self, shape: str):
        if shape == "structured_50035":
            return self._live_unknown_reference_error()
        return self._http_error(code=10008)

    @staticmethod
    def _connector_error() -> aiohttp.ClientConnectorError:
        """A definite pre-request connection failure, not an ambiguous I/O error."""
        return aiohttp.ClientConnectorError(
            SimpleNamespace(host="discord.com", port=443, ssl=True),
            OSError(111, "Connection refused"),
        )

    @pytest.mark.parametrize("as_reply", [True, False])
    async def test_retries_confirmed_connector_failures(self, bot, monkeypatch, as_reply):
        sleeps = []

        async def fake_sleep(secs):
            sleeps.append(secs)

        monkeypatch.setattr("asyncio.sleep", fake_sleep)
        msg = FakeMessage("q")
        attempts = 0
        target, method = (msg, "reply") if as_reply else (msg.channel, "send")
        original_send = getattr(target, method)

        async def fail_before_connecting_then_send(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise self._connector_error()
            return await original_send(*args, **kwargs)

        monkeypatch.setattr(target, method, fail_before_connecting_then_send)

        sent = await bot.delivery.send_with_retry(msg, "eventually delivered", as_reply=as_reply)

        assert sent is not None
        assert msg.all_delivered_texts() == ["eventually delivered"]
        assert attempts == 3
        assert sleeps == [1, 2]

    async def test_connector_retry_exhaustion_is_bounded(self, bot, monkeypatch):
        from unittest.mock import AsyncMock

        msg = FakeMessage("q")
        reply = AsyncMock(side_effect=self._connector_error())
        sleep = AsyncMock()
        monkeypatch.setattr(msg, "reply", reply)
        monkeypatch.setattr("asyncio.sleep", sleep)
        assert await bot.delivery.send_with_retry(msg, "never connected") is None
        assert reply.await_count == 3
        assert [call.args for call in sleep.await_args_list] == [(1,), (2,)]

    @pytest.mark.parametrize("error", [
        aiohttp.ClientOSError(104, "connection reset"),
        TimeoutError("read timeout"),
    ])
    async def test_does_not_retry_without_connect_phase_proof(self, bot, monkeypatch, error):
        sleeps = []

        async def fake_sleep(secs):
            sleeps.append(secs)

        monkeypatch.setattr("asyncio.sleep", fake_sleep)
        msg = FakeMessage("q")
        msg.reply_error = error

        sent = await bot.delivery.send_with_retry(msg, "outcome unknown")

        assert sent is None
        assert msg.reply_texts == []
        assert sleeps == []

    async def test_server_disconnect_propagates_without_retry(self, bot, monkeypatch):
        from unittest.mock import AsyncMock

        msg = FakeMessage("q")
        reply = AsyncMock(side_effect=aiohttp.ServerDisconnectedError("server disconnected"))
        sleep = AsyncMock()
        monkeypatch.setattr(msg, "reply", reply)
        monkeypatch.setattr("asyncio.sleep", sleep)
        with pytest.raises(aiohttp.ServerDisconnectedError):
            await bot.delivery.send_with_retry(msg, "possibly delivered")
        reply.assert_awaited_once()
        sleep.assert_not_awaited()

    async def test_does_not_retry_uncertain_transport_failure(self, bot, monkeypatch):
        sleeps = []

        async def fake_sleep(secs):
            sleeps.append(secs)

        monkeypatch.setattr("asyncio.sleep", fake_sleep)
        msg = FakeMessage("q")
        msg.reply_error = ConnectionError("blip")  # first attempt fails
        sent = await bot.delivery.send_with_retry(msg, "eventually delivered")
        assert sent is None
        assert msg.reply_texts == []
        assert sleeps == []

    async def test_uncertain_transport_failure_returns_none_without_retries(self, bot, monkeypatch):
        sleeps = []

        async def fake_sleep(secs):
            sleeps.append(secs)

        monkeypatch.setattr("asyncio.sleep", fake_sleep)
        msg = FakeMessage("q")

        async def always_fail(*a, **k):
            raise ConnectionError("still down")

        msg.reply = always_fail
        sent = await bot.delivery.send_with_retry(msg, "never arrives")
        assert sent is None
        assert sleeps == []

    async def test_as_reply_false_uses_channel_send(self, bot):
        msg = FakeMessage("q")
        await bot.delivery.send_with_retry(msg, "broadcast", as_reply=False)
        assert msg.replies == []
        assert msg.channel.sent_texts == ["broadcast"]

    async def test_confirmed_deleted_reply_reference_falls_back_once_to_plain_send(self, bot):
        msg = FakeMessage("q")
        msg.reply_error = self._http_error(code=10008)

        sent = await bot.delivery.send_with_retry(msg, "still delivered")

        assert sent is not None
        assert msg.replies == []
        assert msg.channel.sent_texts == ["still delivered"]

    async def test_structured_invalid_reference_falls_back_to_plain_send(self, bot):
        msg = FakeMessage("q")
        msg.reply_error = self._http_error(
            code=50035,
            errors={
                "message_reference": {"message_id": {"_errors": [{"code": "UNKNOWN_MESSAGE"}]}}
            },
        )

        sent = await bot.delivery.send_with_retry(msg, "still delivered")

        assert sent is not None
        assert msg.replies == []
        assert msg.channel.sent_texts == ["still delivered"]

    async def test_live_shaped_unknown_reference_falls_back_to_plain_send(self, bot):
        """#759: the refusal Discord really sends for a deleted reply target.

        The journal read "400 Bad Request (error code: 50035): Invalid Form
        Body / In message_reference: Unknown message": the field error sits
        directly under ``message_reference``. It was retried three times and
        dropped.
        """
        error = self._live_unknown_reference_error()
        assert str(error) == (
            "400 Bad Request (error code: 50035): Invalid Form Body\n"
            "In message_reference: Unknown message"
        )
        msg = FakeMessage("q")
        msg.reply_error = error

        sent = await bot.delivery.send_with_retry(msg, "still delivered")

        assert sent is not None
        assert msg.replies == []
        assert msg.channel.sent_texts == ["still delivered"]

    @pytest.mark.parametrize("item", [
        # A recognised code with no message at all.
        {"code": "REPLIES_UNKNOWN_MESSAGE"},
        {"code": "UNKNOWN_MESSAGE"},
        # The exact message with a code not seen before, and with none.
        {"code": "A_CODE_NOT_SEEN_YET", "message": " Unknown message "},
        {"message": "unknown MESSAGE"},
    ])
    async def test_unknown_reference_is_recognised_by_known_code_or_exact_message(
        self, bot, item
    ):
        msg = FakeMessage("q")
        msg.reply_error = self._http_error(
            code=50035, errors={"message_reference": {"_errors": [item]}},
        )

        sent = await bot.delivery.send_with_retry(msg, "still delivered")

        assert sent is not None
        assert msg.channel.sent_texts == ["still delivered"]

    @pytest.mark.parametrize("errors", [
        # Another refusal of the reference: the message exists.
        {"message_reference": {"_errors": [
            {"code": "REPLIES_CANNOT_REPLY_TO_SYSTEM_MESSAGE",
             "message": "Cannot reply to a system message"}]}},
        # A code that merely ends like a known one is not a known one.
        {"message_reference": {"_errors": [{"code": "NOT_REALLY_UNKNOWN_MESSAGE"}]}},
        {"message_reference": {"_errors": [{"message": "Unknown message type"}]}},
        # A non-string code never matches (discord.py itself requires the
        # message to be text; non-text messages are pinned on the helper).
        {"message_reference": {"_errors": [{"code": 10008, "message": "no"}]}},
        {"message_reference": {"_errors": [{"code": ["UNKNOWN_MESSAGE"], "message": "no"}]}},
        # The same words under any other field prove nothing about the reply.
        {"content": {"_errors": [
            {"code": "REPLIES_UNKNOWN_MESSAGE", "message": "Unknown message"}]}},
        {"embeds": [{"_errors": [{"code": "UNKNOWN_MESSAGE", "message": "Unknown message"}]}]},
    ])
    async def test_nothing_else_uses_the_plain_send_fallback(self, bot, monkeypatch, errors):
        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("asyncio.sleep", no_sleep)
        msg = FakeMessage("q")
        msg.reply_error = self._http_error(code=50035, errors=errors)

        await bot.delivery.send_with_retry(msg, "must not broadcast")

        assert msg.channel.sent_texts == []

    async def test_unknown_message_in_the_top_level_text_alone_never_falls_back(
        self, bot, monkeypatch
    ):
        import discord

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("asyncio.sleep", no_sleep)
        response = type("Response", (), {"status": 400, "reason": "Bad Request", "headers": {}})()
        msg = FakeMessage("q")
        msg.reply_error = discord.HTTPException(response, {
            "code": 50035,
            "message": "In message_reference: Unknown message",
            "errors": {"content": {"_errors": [{"code": "BASE_TYPE_BAD_LENGTH",
                                                "message": "Must be 2000 or fewer in length."}]}},
        })

        await bot.delivery.send_with_retry(msg, "must not broadcast")

        assert msg.channel.sent_texts == []

    async def test_an_unrecognised_reference_refusal_is_named_once_in_the_log(
        self, bot, monkeypatch
    ):
        from unittest.mock import AsyncMock, Mock

        from src.discord import delivery

        sleep = AsyncMock()
        monkeypatch.setattr("asyncio.sleep", sleep)
        warning = Mock()
        monkeypatch.setattr(delivery.log, "warning", warning)
        msg = FakeMessage("q")
        error = self._http_error(
            code=50035,
            errors={"message_reference": {"_errors": [
                {"code": "REPLIES_CANNOT_REPLY_TO_SYSTEM_MESSAGE", "message": "no"},
            ]}},
        )
        msg.reply = AsyncMock(side_effect=error)

        assert await bot.delivery.send_with_retry(msg, "must not broadcast") is None
        msg.reply.assert_awaited_once()
        sleep.assert_not_awaited()
        assert msg.channel.sent_texts == []

        named = [call for call in warning.call_args_list
                 if "REPLIES_CANNOT_REPLY_TO_SYSTEM_MESSAGE" in str(call)]
        assert len(named) == 1

    @pytest.mark.parametrize("as_reply", [True, False])
    @pytest.mark.parametrize("status", [403, 502])
    async def test_http_failure_is_final_after_discord_py_returns(
        self, bot, monkeypatch, as_reply, status
    ):
        from unittest.mock import AsyncMock

        msg = FakeMessage("q")
        error_type = discord.Forbidden if status == 403 else discord.DiscordServerError
        error = error_type(SimpleNamespace(status=status, reason="test"), "refused")
        send = AsyncMock(side_effect=error)
        sleep = AsyncMock()
        monkeypatch.setattr("asyncio.sleep", sleep)
        if as_reply:
            msg.reply = send
        else:
            msg.channel.send = send

        assert await bot.delivery.send_with_retry(msg, "only once", as_reply=as_reply) is None
        send.assert_awaited_once()
        sleep.assert_not_awaited()
        assert msg.all_delivered_texts() == []

    @pytest.mark.parametrize("gone", ["top_level_10008", "structured_50035"])
    @pytest.mark.parametrize("attachment_kind", ["path", "buffer"])
    async def test_invalid_reply_fallback_preserves_attachment_after_parameter_cleanup(
        self, bot, tmp_path, attachment_kind, monkeypatch, gone
    ):
        """discord.py closes request parameters even when Discord rejects them."""
        payload = b"the exact attachment bytes"
        if attachment_kind == "path":
            path = tmp_path / "report.txt"
            path.write_bytes(payload)
            file = discord.File(path, filename="report.txt", spoiler=True, description="report")
        else:
            file = discord.File(
                io.BytesIO(payload), filename="report.txt", spoiler=True, description="report"
            )

        msg = FakeMessage("q")
        fallback_payloads: list[bytes] = []

        async def rejected_reply(*_args, **kwargs):
            # This mirrors MultipartParameters.__exit__ calling File.close().
            for sent_file in kwargs["files"]:
                sent_file.close()
            raise self._gone(gone)

        original_send = msg.channel.send

        async def capture_fallback(*args, **kwargs):
            fallback_payloads.extend(sent_file.fp.read() for sent_file in kwargs["files"])
            return await original_send(*args, **kwargs)

        monkeypatch.setattr(msg, "reply", rejected_reply)
        monkeypatch.setattr(msg.channel, "send", capture_fallback)
        sent = await bot.delivery.send_with_retry(msg, "still delivered", files=[file])

        assert sent is not None
        assert msg.channel.sent_texts == ["still delivered"]
        fallback = msg.channel.sent[0]["files"]
        assert len(fallback) == 1
        assert fallback_payloads == [payload]
        assert fallback[0].fp.closed
        assert fallback[0].filename == "SPOILER_report.txt"
        assert fallback[0].description == "report"

    @pytest.mark.parametrize("gone", ["top_level_10008", "structured_50035"])
    async def test_invalid_reply_fallback_rewinds_owned_file_after_request_consumes_it(
        self, bot, tmp_path, monkeypatch, gone
    ):
        """The fallback must not inherit the first multipart request's EOF."""
        payload = b"the attachment survives Discord's cleanup"
        path = tmp_path / "report.txt"
        path.write_bytes(payload)
        file = discord.File(path, filename="report.txt")
        msg = FakeMessage("q")
        captured: list[bytes] = []

        async def rejected_reply(*_args, **kwargs):
            for sent_file in kwargs["files"]:
                assert sent_file.fp.read() == payload
                sent_file.close()
            raise self._gone(gone)

        async def rejected_fallback(*_args, **kwargs):
            for sent_file in kwargs["files"]:
                captured.append(sent_file.fp.read())
                sent_file.close()
            raise self._http_error(code=50013, status=403)

        monkeypatch.setattr(msg, "reply", rejected_reply)
        monkeypatch.setattr(msg.channel, "send", rejected_fallback)

        sent = await bot.delivery.send_with_retry(msg, "still delivered", files=[file])

        assert sent is None
        assert captured == [payload]

    async def test_other_invalid_form_body_never_uses_plain_send_fallback(self, bot, monkeypatch):
        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("asyncio.sleep", no_sleep)
        msg = FakeMessage("q")
        msg.reply_error = self._http_error(
            code=50035,
            errors={"content": {"_errors": [{"code": "BASE_TYPE_BAD_LENGTH"}]}},
        )

        await bot.delivery.send_with_retry(msg, "must not broadcast")

        assert msg.channel.sent_texts == []

    async def test_other_http_failure_never_uses_plain_send_fallback(self, bot, monkeypatch):
        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr("asyncio.sleep", no_sleep)
        msg = FakeMessage("q")
        msg.reply_error = self._http_error(code=50013, status=403)

        await bot.delivery.send_with_retry(msg, "must not broadcast")

        assert msg.channel.sent_texts == []

    async def test_transport_failure_is_not_retried_or_fallen_back(self, bot):
        msg = FakeMessage("q")
        msg.reply_error = ConnectionError("outcome uncertain")

        sent = await bot.delivery.send_with_retry(msg, "must not duplicate")

        assert sent is None
        assert msg.replies == []
        assert msg.channel.sent_texts == []
