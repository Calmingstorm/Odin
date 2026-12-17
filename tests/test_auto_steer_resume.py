"""Auto-steer across real Discord turn suspension and resume.

A turn absorbs B, suspends on a capacity outage, and is resumed explicitly
(``resume``) or by the registered auto-resume waiter; the resumed turn absorbs
C. History must hold each follow-up exactly once, in order; the durable ledger
must hold one absorbed row each, under the original turn; a resumed owner never
re-inserts what its checkpoint already committed.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.discord import auto_steer, turn_resume
from src.discord.attachments import _PINNED_WORKSPACES
from src.llm.errors import LLMCapacityError
from src.llm.recovery import RecoveryPolicy
from src.tools.result_validator import ToolResult
from src.turn_state import TurnKey, TurnStatus
from tests.fakes import (
    FakeAuthor,
    FakeChannel,
    FakeLLM,
    FakeMessage,
    make_bot,
    text_response,
    tool_call_response,
)
from tests.test_resume_admission import heal_capacity

BOT_ID = 999_000
FINAL = "Everything is checked."


class _ClientUser:
    def __init__(self) -> None:
        self.id = BOT_ID
        self.bot = True

    def mentioned_in(self, message) -> bool:
        return f"<@{self.id}>" in (message.content or "")


def _capacity() -> LLMCapacityError:
    return LLMCapacityError("scripted capacity outage", provider="codex", model="fake-model")


def _batch(command: str, prefix: str) -> object:
    return tool_call_response(("run_command", {"host": "h", "command": command}), id_prefix=prefix)


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(turn_resume, "_AUTO_POLL_SECONDS", 0)
    _PINNED_WORKSPACES.clear()
    h = SteerResumeHarness(monkeypatch)
    try:
        yield h
    finally:
        tasks = [*h.manager._waiters.values(), *h.tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        _PINNED_WORKSPACES.clear()


class SteerResumeHarness:
    def __init__(self, monkeypatch):
        self.fake = FakeLLM([_batch("uptime", "a"), _capacity()])
        self.bot = make_bot(fake_llm=self.fake, config_overrides={"discord": {"auto_steer": True}})
        self.bot._connection.user = _ClientUser()
        self.bot.llm_gateway._recovery_policy_source = lambda: RecoveryPolicy(deadline_seconds=0)
        self.during_batch: list = []
        self.tasks: list[asyncio.Task] = []
        self.bot.tool_executor.execute = self._execute
        self.manager = self.bot.pipeline._turn_resume
        self.store = self.manager._store
        self.guild = SimpleNamespace(id=200, name="Test guild")
        self.channel = FakeChannel(guild=self.guild)
        self.author = FakeAuthor(id=12345, name="aaron")
        self.original = self.message("Check the scheduled time.", 7001)
        self.key = TurnKey("discord", str(self.channel.id), str(self.original.id))
        self.fetch = AsyncMock(return_value=self.original)
        monkeypatch.setattr(self.channel, "fetch_message", self.fetch, raising=False)
        monkeypatch.setattr(self.bot, "get_channel", {self.channel.id: self.channel}.get)
        # Only the first registered auto-resume waiter may run; later ones
        # (re-registered by a second suspension) wait for an explicit resume.
        self.auto_resume_allowed = asyncio.Event()
        self.auto_resumes = 0
        waiter = self.manager._auto_resume_waiter

        async def gated_waiter(*args):
            await self.auto_resume_allowed.wait()
            self.auto_resume_allowed.clear()
            self.auto_resumes += 1
            await waiter(*args)

        monkeypatch.setattr(self.manager, "_auto_resume_waiter", gated_waiter)

    def message(self, content: str, id: int) -> FakeMessage:
        return FakeMessage(
            content, author=self.author, channel=self.channel, guild=self.guild, id=id
        )

    async def _execute(self, tool_name, tool_input, **_kwargs):
        while self.during_batch:
            await self.during_batch.pop(0)()
        return ToolResult(output="Host checked.", tool_name=tool_name)

    def arrive_during_batch(self, message) -> None:
        async def deliver():
            task = asyncio.ensure_future(self.bot.on_message(message))
            self.tasks.append(task)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 5
            while True:
                lock = self.bot.channel_state.channel_locks.get(str(self.channel.id))
                if task.done() or (lock is not None and getattr(lock, "_waiters", None)):
                    return
                assert loop.time() < deadline, "the follow-up never settled"
                await asyncio.sleep(0.001)

        self.during_batch.append(deliver)

    async def settle_tasks(self) -> None:
        tasks, self.tasks = self.tasks, []
        await asyncio.gather(*tasks)

    def history(self) -> list[str]:
        session = self.bot.sessions.get(self.key.channel_id)
        return [m.content for m in session.messages]

    def absorbed(self) -> dict[str, tuple]:
        con = sqlite3.connect(Path("data/turn_state/turns.sqlite3"))
        try:
            return {
                row[0]: row[1:]
                for row in con.execute(
                    "SELECT message_id, status, session_snapshot FROM turns "
                    "WHERE turn_generation='absorbed'"
                )
            }
        finally:
            con.close()

    async def suspend_after_absorbing(self, follow_up: FakeMessage) -> None:
        self.arrive_during_batch(follow_up)
        await self.bot.on_message(self.original)
        await self.settle_tasks()
        assert self.store.load_resumable_sync(self.key) is not None


def _rows(call: dict) -> list[str]:
    out = []
    for m in call["messages"]:
        if m.get("provenance") == auto_steer.PROVENANCE:
            out.append(m["content"].split("\n", 1)[1])
    return out


async def test_follow_ups_survive_suspension_and_explicit_resume_once(harness):
    h = harness
    await h.suspend_after_absorbing(h.message("B: also check the date", 7002))
    assert h.history()[:2] == [
        "[aaron]: Check the scheduled time.",
        "[aaron]: B: also check the date",
    ]
    assert h.absorbed()["7002"][0] == TurnStatus.TERMINAL_COMPLETED

    heal_capacity(h, _batch("date", "resumed"), text_response(FINAL))
    h.arrive_during_batch(h.message("C: and the year", 7004))
    await h.bot.on_message(h.message("resume", 7003))
    await h.settle_tasks()

    history = h.history()
    assert history.count("[aaron]: B: also check the date") == 1
    assert history.count("[aaron]: C: and the year") == 1
    assert (
        history.index("[aaron]: B: also check the date")
        < history.index("[aaron]: C: and the year")
        < history.index(FINAL)
    )
    assert history[-1] == FINAL
    assert h.store.turn_status_sync(h.key) == TurnStatus.TERMINAL_COMPLETED
    rows = h.absorbed()
    assert set(rows) == {"7002", "7004"}
    assert all('"absorbed_into": "7001"' in row[1] for row in rows.values())
    # The resumed generation saw B (restored) and then C, never B twice.
    assert _rows(h.fake.calls[-1]) == ["B: also check the date", "C: and the year"]


async def test_resume_after_housekeeping_cleared_the_absorbed_row(harness):
    """Proof of parentage may expire; the resumed owner never re-inserts B."""
    h = harness
    await h.suspend_after_absorbing(h.message("B: also check the date", 7102))
    con = sqlite3.connect(Path("data/turn_state/turns.sqlite3"))
    with con:
        con.execute(
            "UPDATE turns SET payload=NULL, payload_digest=NULL, session_snapshot=NULL "
            "WHERE message_id='7102'"
        )
    con.close()

    heal_capacity(h, _batch("date", "resumed"), text_response(FINAL))
    h.arrive_during_batch(h.message("C: and the year", 7104))
    await h.bot.on_message(h.message("resume", 7103))
    await h.settle_tasks()

    assert h.store.turn_status_sync(h.key) == TurnStatus.TERMINAL_COMPLETED
    assert set(h.absorbed()) == {"7102", "7104"}
    assert h.history()[-1] == FINAL
    # B still refuses independent execution.
    h.bot.channel_state.processed_messages.clear()
    h.bot.channel_state._auto_recent.clear()
    calls = len(h.fake.calls)
    await h.bot.on_message(h.message("B: also check the date", 7102))
    assert len(h.fake.calls) == calls


async def test_cancelled_explicit_resume_removes_only_the_resume_row(harness):
    h = harness
    await h.bot.on_message(h.original)  # suspends with no follow-up
    assert h.store.load_resumable_sync(h.key) is not None

    heal_capacity(h, _batch("date", "resumed"), asyncio.CancelledError())
    h.arrive_during_batch(h.message("D: and the weekday", 7204))
    with pytest.raises(asyncio.CancelledError):
        await h.bot.on_message(h.message("resume", 7203))
    await h.settle_tasks()

    assert h.bot.delivery.active_tasks == 0
    history = h.history()
    assert "[aaron]: resume" not in history  # R rolled back by its own id
    assert history.count("[aaron]: D: and the weekday") == 1  # D kept
    assert history[0] == "[aaron]: Check the scheduled time."  # A untouched


async def test_two_suspensions_through_the_real_waiter(harness):
    h = harness
    await h.suspend_after_absorbing(h.message("B: also check the date", 7302))
    first_waiter = h.manager._waiters[h.key]
    assert len(h.original.reply_texts) == 1
    assert "PRESERVED" in h.history()[-1]

    # The registered waiter resumes; the resumed turn absorbs C and is
    # suspended again by a second outage.
    heal_capacity(h, _batch("date", "auto"), _capacity())
    h.arrive_during_batch(h.message("C: and the year", 7304))
    h.auto_resume_allowed.set()
    await asyncio.wait_for(first_waiter, timeout=5)
    await h.settle_tasks()
    assert h.auto_resumes == 1
    assert h.store.load_resumable_sync(h.key) is not None
    assert len(h.original.reply_texts) == 2
    assert all("preserved" in text for text in h.original.reply_texts)
    assert sum("PRESERVED" in body for body in h.history()) == 2
    assert h.bot.sessions.get(h.key.channel_id).messages[-1].role == "assistant"
    assert "PRESERVED" in h.history()[-1]
    successor = h.manager._waiters[h.key]
    assert successor is not first_waiter and not successor.done()

    # An explicit resume finishes the job.
    heal_capacity(h, text_response(FINAL))
    await h.bot.on_message(h.message("resume", 7305))
    assert successor.cancelled()

    history = h.history()
    assert history.count("[aaron]: B: also check the date") == 1
    assert history.count("[aaron]: C: and the year") == 1
    assert history.index("[aaron]: B: also check the date") < history.index(
        "[aaron]: C: and the year"
    )
    assert history[-1] == FINAL
    assert set(h.absorbed()) == {"7302", "7304"}
    assert h.store.turn_status_sync(h.key) == TurnStatus.TERMINAL_COMPLETED
    # No replay: B and C each reached the model as one row in the final call.
    assert _rows(h.fake.calls[-1]) == ["B: also check the date", "C: and the year"]
    assert h.bot.channel_state._auto_claims == {}


async def test_resumed_turn_keeps_its_budgets(harness):
    h = harness
    budget = auto_steer.AUTO_STEER_CHARS_PER_TURN
    big = "x" * (budget - 10)
    await h.suspend_after_absorbing(h.message(big, 7402))

    heal_capacity(h, _batch("date", "resumed"), text_response(FINAL), text_response("own turn"))
    # 20 more characters would cross the per-turn budget the first segment
    # used: this follow-up keeps its own turn.
    h.arrive_during_batch(h.message("y" * 20, 7404))
    await h.bot.on_message(h.message("resume", 7403))
    await h.settle_tasks()

    assert "7404" not in h.absorbed()
    assert h.history()[-2:] == ["[aaron]: " + "y" * 20, "own turn"]


async def test_everyone_follow_up_across_suspension_keeps_owners_apart(harness):
    """B (another admin) is absorbed, A suspends, widening is switched off,
    A resumes: B appears once, B's new message runs as B, and B cannot
    resume A's work."""
    h = harness
    h.bot.config.discord.auto_steer_everyone = True
    jess = FakeAuthor(id=23456, name="jess")
    b_message = FakeMessage("B: which host?", author=jess, channel=h.channel, guild=h.guild,
                            id=7502)
    await h.suspend_after_absorbing(b_message)
    assert h.history().count("[jess]: B: which host?") == 1

    h.bot.config.discord.auto_steer_everyone = False
    # B cannot resume A's suspended work.
    heal_capacity(h, text_response("Jess's own turn."))
    await h.bot.on_message(FakeMessage("resume", author=jess, channel=h.channel, guild=h.guild,
                                       id=7503))
    assert h.store.load_resumable_sync(h.key) is not None

    heal_capacity(h, _batch("date", "resumed"), text_response(FINAL), text_response("For Jess."))
    h.arrive_during_batch(FakeMessage("B: and now?", author=jess, channel=h.channel,
                                      guild=h.guild, id=7505))
    await h.bot.on_message(h.message("resume", 7504))
    await h.settle_tasks()

    history = h.history()
    assert history.count("[jess]: B: which host?") == 1
    assert "[jess]: B: and now?" in history  # ran as its own turn, after A finished
    assert history[-1] == "For Jess."
    assert set(h.absorbed()) == {"7502"}
    assert h.store.turn_status_sync(h.key) == TurnStatus.TERMINAL_COMPLETED
