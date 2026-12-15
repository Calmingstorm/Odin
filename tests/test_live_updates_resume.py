"""Live updates across real Discord turn suspension and checkpoint resume."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.discord import turn_resume
from src.discord.client import _callback_generation
from src.discord.live_updates import LIVE_UPDATES_SECTION, note_text
from src.llm.errors import LLMCapacityError
from src.llm.recovery import RecoveryPolicy
from src.scheduler.scheduler import ConnectionAvailability, ConnectionReason
from src.tools.result_validator import ToolResult
from src.turn_state import TurnKey, TurnStatus
from tests.fakes import (
    FakeChannel,
    FakeLLM,
    FakeMessage,
    make_bot,
    text_response,
    tool_call_response,
)
from tests.test_resume_admission import heal_capacity, rewrite_payload_with_valid_digest

HISTORICAL_NOTE = "Update: Checked the original time zone."
RESUMED_NOTE = "Update: Checking the revised time."
FINAL = "The revised time is noon tomorrow."


class Transport:
    def __init__(self):
        self.generation = 1

    def callback_generation(self):
        return self.generation

    def owns(self, generation, expected_transition=None):
        return self.generation == generation

    def connection_availability(self):
        return ConnectionAvailability(True, ConnectionReason.AVAILABLE, self.generation)


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(turn_resume, "_AUTO_POLL_SECONDS", 0)
    h = ResumeHarness(monkeypatch)
    try:
        yield h
    finally:
        tasks = list(h.manager._waiters.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class ResumeHarness:
    def __init__(self, monkeypatch):
        self.fake = FakeLLM(
            [
                tool_call_response(
                    ("run_command", {"host": "h", "command": "uptime"}), text=HISTORICAL_NOTE
                ),
                LLMCapacityError("scripted capacity outage", provider="codex", model="fake-model"),
            ]
        )
        # Global off is deliberate: the resume must consult the persisted guild
        # ID before fetch, and the original's guild/channel when rebuilding.
        self.bot = make_bot(
            fake_llm=self.fake, config_overrides={"discord": {"live_updates": False}}
        )
        self.transport = Transport()
        self.bot.bind_connection_supervisor(self.transport)
        self.bot.llm_gateway._recovery_policy_source = lambda: RecoveryPolicy(deadline_seconds=0)
        self.execute = AsyncMock(
            return_value=ToolResult(output="Host checked.", tool_name="run_command")
        )
        self.bot.tool_executor.execute = self.execute
        self.manager = self.bot.pipeline._turn_resume
        self.store = self.manager._store
        guild = SimpleNamespace(id=200, name="Test guild")
        self.channel = FakeChannel(guild=guild)
        self.original = FakeMessage("Check the scheduled time.", channel=self.channel, guild=guild)
        self.key = TurnKey("discord", str(self.channel.id), str(self.original.id))
        self.fetch = AsyncMock(return_value=self.original)
        monkeypatch.setattr(self.channel, "fetch_message", self.fetch, raising=False)
        monkeypatch.setattr(self.bot, "get_channel", {self.channel.id: self.channel}.get)
        self.resume_ready = asyncio.Event()
        waiter = self.manager._auto_resume_waiter

        async def gated_waiter(*args):
            # Registered by the real suspension, with its ContextVar inherited
            # at task creation. Do not let it poll until the test restores capacity.
            await self.resume_ready.wait()
            await waiter(*args)

        monkeypatch.setattr(self.manager, "_auto_resume_waiter", gated_waiter)

    def set_guild_updates(self, enabled):
        self.bot.channel_config.set_guild_config(str(self.original.guild.id), live_updates=enabled)

    async def suspend(self, *, enabled, callback_generation=None):
        self.set_guild_updates(enabled)
        context_token = _callback_generation.set(callback_generation)
        try:
            await self.bot.on_message(self.original)
        finally:
            _callback_generation.reset(context_token)
        row = self.store.load_resumable_sync(self.key)
        assert row is not None
        assert row["guild_id"] == str(self.original.guild.id)
        assert LIVE_UPDATES_SECTION not in row["payload"]["fields"]["system_prompt"]
        assert _overlay_counts(self.fake.calls) == [int(enabled)] * 2
        assert self.channel.sent_texts == ([note_text(HISTORICAL_NOTE)] if enabled else [])
        assert self.execute.await_count == 1
        self.channel.sent.clear()

    async def resume(self, via, *, expected_updates, enable_during_resume=False):
        start = len(self.fake.calls)
        assert self.execute.await_count == 1

        def resumed_batch():
            if enable_during_resume:
                self.bot.channel_config.set_channel_config(self.key.channel_id, live_updates=True)
            return tool_call_response(
                ("run_command", {"host": "h", "command": "date"}),
                text=RESUMED_NOTE,
                id_prefix="resumed",
            )

        heal_capacity(self, resumed_batch, text_response(FINAL))
        waiter = self.manager._waiters[self.key]
        if via == "explicit":
            reply_to = FakeMessage(
                "resume",
                channel=self.channel,
                author=self.original.author,
                guild=self.original.guild,
            )
            previous_replies = 0
            await self.bot.on_message(reply_to)
            assert waiter.cancelled()
        else:
            reply_to = self.original
            previous_replies = len(reply_to.replies)
            self.resume_ready.set()
            await asyncio.wait_for(waiter, timeout=5)

        self.fetch.assert_awaited_once_with(self.original.id)
        assert reply_to.reply_texts[previous_replies:] == [FINAL]
        assert self.store.turn_status_sync(self.key) == TurnStatus.TERMINAL_COMPLETED
        commands = [call.args[1]["command"] for call in self.execute.await_args_list]
        assert commands == ["uptime", "date"]
        resumed_calls = self.fake.calls[start:]
        assert _overlay_counts(resumed_calls) == [int(expected_updates)] * 2
        assert HISTORICAL_NOTE in json.dumps(resumed_calls[0]["messages"])
        assert not any(m["content"] == "resume" for m in resumed_calls[0]["messages"])
        assert self.channel.sent_texts == ([note_text(RESUMED_NOTE)] if expected_updates else [])
        if expected_updates:
            assert self.channel.sent[0]["silent"] is True
        session = self.bot.sessions.get(self.key.channel_id)
        assert session.messages[-1].content == FINAL
        assert RESUMED_NOTE not in [message.content for message in session.messages]
        return resumed_calls


def _overlay_counts(calls):
    return [call["system"].count(LIVE_UPDATES_SECTION) for call in calls]


@pytest.mark.parametrize("via", ["explicit", "auto"])
@pytest.mark.parametrize("initially_on", [False, True], ids=["off-to-on", "on-to-off"])
async def test_resume_takes_a_fresh_permission(harness, via, initially_on):
    await harness.suspend(enabled=initially_on)
    if initially_on:
        # The channel opts out despite the guild still being on. Turning it
        # back on after the first resumed request may not recruit this segment.
        harness.bot.channel_config.set_channel_config(harness.key.channel_id, live_updates=False)
    else:
        harness.set_guild_updates(True)
    await harness.resume(via, expected_updates=not initially_on, enable_during_resume=initially_on)


@pytest.mark.parametrize("via", ["explicit", "auto"])
async def test_attachment_change_during_original_fetch_suppresses_only_notes(harness, via):
    await harness.suspend(enabled=True)

    async def fetch(_id):
        await asyncio.sleep(0)
        harness.transport.generation += 1
        return harness.original

    harness.fetch.side_effect = fetch
    await harness.resume(via, expected_updates=False)


@pytest.mark.parametrize(
    ("has_callback", "reattach", "expected_updates"),
    [(True, False, True), (True, True, False), (False, True, True)],
    ids=["same-attachment", "stale-callback", "no-callback-falls-back"],
)
async def test_auto_resume_attachment(harness, has_callback, reattach, expected_updates):
    await harness.suspend(
        enabled=True, callback_generation=harness.transport.generation if has_callback else None
    )
    if reattach:
        # The waiter starts polling only after the parent left the old callback.
        # The replacement is already ready, including before the original fetch.
        harness.transport.generation += 1
    await harness.resume("auto", expected_updates=expected_updates)


@pytest.mark.parametrize("enabled", [False, True], ids=["off", "on"])
async def test_explicit_resume_of_legacy_checkpoint(harness, enabled):
    await harness.suspend(enabled=False)
    legacy = harness.store.load_resumable_sync(harness.key)["payload"]
    legacy["codec_version"] = 1
    del legacy["fields"]["wait_judgment_pending"]
    legacy["fields"]["system_prompt"] = "Legacy prompt without learned-context provenance."
    rewrite_payload_with_valid_digest(harness.store, json.dumps(legacy, sort_keys=True))

    harness.set_guild_updates(enabled)
    calls = await harness.resume("explicit", expected_updates=enabled)
    assert legacy["fields"]["system_prompt"] not in calls[0]["system"]
