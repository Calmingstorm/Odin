"""Characterization: pipeline orchestration (_handle_message /
_handle_message_inner) — session persistence, error sanitization, guest
routing, skill handoff, thread context inheritance, CancelledError cleanup,
and delivery hand-off.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import discord
from src.error_presentation import INTERNAL_ERROR_TEXT, LLM_SETUP_TEXT
from tests.fakes import (
    FakeChannel,
    FakeLLM,
    FakeMessage,
    make_bot,
    text_response,
    tool_call_response,
)


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def build(script=None, chat=None, **overrides):
    fake = FakeLLM(script or [], chat_responses=chat)
    bot = make_bot(fake_llm=fake, config_overrides=overrides or None)
    return bot, fake


def history_of(bot, channel_id: str):
    session = bot.sessions.get(channel_id)
    return [(m.role, m.content) for m in session.messages] if session else []


class TestPersistence:
    async def test_success_persists_tagged_user_and_assistant_turns(self):
        bot, fake = build([text_response("the answer")])
        msg = FakeMessage("what is it?")
        await bot.pipeline.run(msg, "what is it?")
        hist = history_of(bot, str(msg.channel.id))
        assert hist[0] == ("user", "[tester]: what is it?")
        assert hist[1] == ("assistant", "the answer")
        assert msg.reply_texts == ["the answer"]

    async def test_tool_loop_response_is_stored_as_written(self):
        bot, fake = build(
            [
                tool_call_response(("parse_time", {"text": "now"})),
                text_response("Detailed multi-tool response " + "x" * 400),
            ]
        )
        msg = FakeMessage("do it")
        await bot.pipeline.run(msg, "do it")
        hist = history_of(bot, str(msg.channel.id))
        assert hist[-1] == ("assistant", "Detailed multi-tool response " + "x" * 400)

    @pytest.mark.parametrize("tool_calls", [9, 10, 12])
    async def test_long_reply_after_tool_calls_reaches_the_next_turn_whole(self, tool_calls):
        """#768: a turn with ten or more tool calls used to keep a header and
        the last paragraph of a long reply, so a follow-up such as "fix number
        3" had no finding 3 to refer to. Nine, ten or twelve calls now store
        the same thing: the reply as written, through a save and a reload."""
        from src.sessions.manager import CHAT_RESPONSE_MAX_CHARS, SessionManager

        reply = (
            "OPENING-MARKER Review of the change:\n\n"
            + "\n\n".join(f"{i}. Finding {i}: " + "detail " * 120 for i in range(1, 7))
            + "\n\nMIDDLE-MARKER is not here, it is in finding 3: see above."
            + "\n\nCLOSING-MARKER Tell me which of these you want fixed."
        )
        assert len(reply) > CHAT_RESPONSE_MAX_CHARS
        calls = [
            tool_call_response(("parse_time", {"expression": f"in {hours} hours"}))
            for hours in range(1, tool_calls + 1)
        ]
        bot, fake = build([*calls, text_response(reply)])
        msg = FakeMessage("review it")
        await bot.pipeline.run(msg, "review it")
        channel_id = str(msg.channel.id)

        assert history_of(bot, channel_id)[-1] == ("assistant", reply)

        bot.sessions.save()
        reloaded = SessionManager(
            max_history=50, max_age_hours=24, persist_dir=str(bot.sessions.persist_dir)
        )
        reloaded.load()
        reloaded.add_message(channel_id, "user", "[tester]: fix number 3", user_id="1")
        sent = await reloaded.get_task_history(
            channel_id, max_messages=160, current_query="fix number 3"
        )
        stored = [m["content"] for m in sent if m["role"] == "assistant"]
        assert stored == [reply]
        assert "OPENING-MARKER" in stored[0] and "3. Finding 3:" in stored[0]
        assert stored[0].endswith("CLOSING-MARKER Tell me which of these you want fixed.")

    async def test_reply_without_tools_keeps_its_four_thousand_character_limit(self):
        from src.sessions.manager import CHAT_RESPONSE_MAX_CHARS

        reply = "A" * CHAT_RESPONSE_MAX_CHARS + "B" * 1000
        bot, fake = build([text_response(reply)])
        msg = FakeMessage("tell me everything")
        await bot.pipeline.run(msg, "tell me everything")
        hist = history_of(bot, str(msg.channel.id))
        assert hist[-1] == ("assistant", "A" * CHAT_RESPONSE_MAX_CHARS)

    async def test_error_persists_sanitized_marker_not_raw_error(self):
        bot, fake = build([RuntimeError("provider meltdown")])
        msg = FakeMessage("do it")
        await bot.pipeline.run(msg, "do it")
        hist = history_of(bot, str(msg.channel.id))
        assert hist[-1][0] == "assistant"
        assert hist[-1][1] == "[Previous request encountered an error before tool execution.]"
        assert "provider meltdown" not in hist[-1][1]
        # The user sees a neutral sentence, never the exception (2026-12-11);
        # the detail stays in the journal.
        assert INTERNAL_ERROR_TEXT in msg.reply_texts
        assert not any("provider meltdown" in t for t in msg.reply_texts)

    async def test_error_after_tools_marker_names_tools(self):
        bot, fake = build(
            [
                tool_call_response(("parse_time", {"text": "now"})),
                RuntimeError("mid-loop failure"),
            ]
        )
        msg = FakeMessage("do it")
        await bot.pipeline.run(msg, "do it")
        hist = history_of(bot, str(msg.channel.id))
        assert "[Previous request used tools (parse_time)" in hist[-1][1]

    async def test_cancelled_error_removes_orphaned_user_turn_and_reraises(self):
        bot, fake = build()
        bot.tool_loop.run = AsyncMock(side_effect=asyncio.CancelledError())
        msg = FakeMessage("interrupted")
        bot.channel_state.pending_files[str(msg.channel.id)] = [(b"x", "leak.txt")]
        with pytest.raises(asyncio.CancelledError):
            await bot.pipeline.run(msg, "interrupted")
        assert history_of(bot, str(msg.channel.id)) == []
        assert str(msg.channel.id) not in bot.channel_state.pending_files

    @pytest.mark.parametrize("other_work", [False, True])
    async def test_cancel_running_handler_balances_presence(self, other_work):
        bot, fake = build()
        bot.delivery.change_presence = AsyncMock()
        if other_work:
            await bot.delivery.set_status("Working...", task_start=True)
        started = asyncio.Event()

        async def blocked_model(**kwargs):
            started.set()
            await asyncio.Event().wait()

        fake.chat_with_tools = blocked_model
        msg = FakeMessage("interrupted")
        handler = asyncio.create_task(bot.pipeline.run(msg, msg.content))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert bot.delivery.active_tasks == 1 + int(other_work)
            bot.delivery.change_presence.reset_mock()
        finally:
            handler.cancel()
            with pytest.raises(asyncio.CancelledError):
                await handler

        assert bot.delivery.active_tasks == int(other_work)
        bot.delivery.change_presence.assert_not_called()
        assert history_of(bot, str(msg.channel.id)) == []
        assert not msg.reply_texts

    async def test_cancel_before_task_start_preserves_another_handlers_presence(self):
        bot, _ = build()
        bot.delivery.change_presence = AsyncMock()
        await bot.delivery.set_status("Working...", task_start=True)
        bot.sessions.get_task_history = AsyncMock(side_effect=asyncio.CancelledError())
        msg = FakeMessage("interrupted")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(bot.pipeline.run(msg, msg.content))
        assert bot.delivery.active_tasks == 1

    async def test_reflection_receives_popped_op_details(self):
        bot, fake = build(
            [
                tool_call_response(("parse_time", {"text": "now"})),
                text_response("done"),
            ]
        )
        seen = {}
        reflected = asyncio.Event()

        async def spy_reflection(
            content, tools_used, response, is_error, user_id, tool_details=None
        ):
            seen["tool_details"] = tool_details
            seen["tools_used"] = tools_used
            reflected.set()

        bot.turn_recorder._operational_reflection = spy_reflection
        msg = FakeMessage("do it")
        await bot.pipeline.run(msg, "do it")
        await reflected.wait()
        assert seen["tools_used"] == ["parse_time"]
        assert seen["tool_details"] and seen["tool_details"][0]["tool"] == "parse_time"
        # And the per-channel stash was consumed
        assert str(msg.channel.id) not in bot.channel_state.last_op_details


class TestRouting:
    async def test_guest_tier_routes_to_chat_without_tools(self):
        bot, fake = build(chat=["guest-tier answer"])
        bot.permissions.is_guest = lambda uid: True
        msg = FakeMessage("hello")
        await bot.pipeline.run(msg, "hello")
        assert fake.calls == []  # no tool loop
        assert len(fake.chat_calls) == 1  # chat route
        assert msg.reply_texts == ["guest-tier answer"]

    async def test_no_llm_provider_notifies_and_removes_user_turn(self):
        bot, fake = build()
        bot.llm_gateway.codex_client = None  # llm_client property now resolves to None
        msg = FakeMessage("hello")
        await bot.pipeline.run(msg, "hello")
        assert LLM_SETUP_TEXT in msg.reply_texts  # neutral, model-agnostic
        assert history_of(bot, str(msg.channel.id)) == []

    async def test_skill_handoff_routes_result_through_chat(self):
        bot, fake = build(chat=["conversational wrap-up"])
        bot.tool_loop.run = AsyncMock(
            return_value=("raw skill output", False, False, ["myskill"], True),
        )
        msg = FakeMessage("use the skill")
        await bot.pipeline.run(msg, "use the skill")
        assert msg.reply_texts == ["conversational wrap-up"]
        # The handoff chat saw the tool result as an assistant message
        handoff_msgs = fake.chat_calls[0]["messages"]
        assert any("raw skill output" in str(m.get("content")) for m in handoff_msgs)

    async def test_skill_handoff_falls_back_to_skill_output_on_chat_failure(self):
        bot, fake = build(chat=[RuntimeError("chat down")])
        bot.tool_loop.run = AsyncMock(
            return_value=("raw skill output", False, False, ["myskill"], True),
        )
        msg = FakeMessage("use the skill")
        await bot.pipeline.run(msg, "use the skill")
        assert msg.reply_texts == ["raw skill output"]

class TestThreadInheritance:
    async def test_thread_seeds_summary_from_parent_channel(self):
        bot, fake = build([text_response("thread answer")])
        parent = FakeChannel(id=100, name="general")
        # Parent session with prior conversation
        bot.sessions.add_message("100", "user", "[tester]: earlier topic")
        bot.sessions.add_message("100", "assistant", "earlier reply")

        thread = MagicMock(spec=discord.Thread)
        thread.id = 200
        thread.parent = parent
        thread.name = "side-thread"
        thread.guild = None
        # Wire the fake channel behaviors the pipeline needs
        real = FakeChannel(id=200, name="side-thread")
        thread.send = real.send
        thread.typing = real.typing

        msg = FakeMessage("continue here", channel=thread)
        await bot.pipeline.run(msg, "continue here")

        thread_session = bot.sessions.get("200")
        assert thread_session.summary.startswith("[INHERITED FROM #general]")
        assert "earlier topic" in thread_session.summary

    async def test_thread_with_existing_session_not_reseeded(self):
        bot, fake = build([text_response("ok")])
        parent = FakeChannel(id=100, name="general")
        bot.sessions.add_message("100", "user", "[tester]: parent context")
        bot.sessions.add_message("200", "user", "[tester]: thread already active")

        thread = MagicMock(spec=discord.Thread)
        thread.id = 200
        thread.parent = parent
        thread.name = "side-thread"
        thread.guild = None
        real = FakeChannel(id=200)
        thread.send = real.send
        thread.typing = real.typing

        msg = FakeMessage("more", channel=thread)
        await bot.pipeline.run(msg, "more")
        assert not (bot.sessions.get("200").summary or "").startswith("[INHERITED")


class TestDeliveryHandoff:
    async def test_pending_files_delivered_with_response(self):
        bot, fake = build([text_response("here you go")])
        msg = FakeMessage("give me the file")
        bot.channel_state.pending_files[str(msg.channel.id)] = [(b"bytes", "gift.txt")]
        await bot.pipeline.run(msg, "give me the file")
        entry = msg.replies[0]
        assert entry["content"] == "here you go"
        assert [f.filename for f in entry["files"]] == ["gift.txt"]

    async def test_already_sent_response_posts_pending_files_separately(self):
        bot, fake = build()
        bot.tool_loop.run = AsyncMock(
            return_value=("streamed already", True, False, ["some_tool"], False),
        )
        msg = FakeMessage("stream it")
        bot.channel_state.pending_files[str(msg.channel.id)] = [(b"bytes", "late.txt")]
        await bot.pipeline.run(msg, "stream it")
        assert msg.replies == []  # not re-sent
        assert msg.channel.sent  # files posted on their own
        assert [f.filename for f in msg.channel.sent[0]["files"]] == ["late.txt"]
