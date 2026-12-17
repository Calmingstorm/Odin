"""Replacement proofs using the pinned discord.py HTTP client, without sockets."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio
from discord.ext import commands

import discord
from src.discord import turn_resume
from src.discord.attachments import AttachmentResult
from src.discord.channel_state import ChannelStateRegistry
from src.discord.client import OdinBot
from src.discord.connection_supervisor import ConnectionSupervisor
from src.discord.delivery import ResponseDelivery
from src.discord.intake_pipeline import MessageIntake, MessageIntakeDeps
from src.discord.live_updates import note_text
from src.discord.tool_loop import ToolLoopRunner
from src.discord.turn_resume import TurnKey, TurnResumeManager
from tests.fakes import FakeAuthor, FakeMessage

_CHANNEL = 123
_TIMEOUT = 3


class _Response:
    def __init__(self, status, body, **headers):
        self.status = status
        self.headers = {"content-type": "application/json", **headers}
        self.body = body

    async def text(self, *, encoding):
        return json.dumps(self.body)


class _Session:
    """Only aiohttp is faked: routes, buckets, retries and payloads are real."""

    def __init__(self):
        self.closed = False
        self.posts = []
        self.responses = {}

    @asynccontextmanager
    async def request(self, method, url, *, data, **kwargs):
        assert not self.closed, "a request reached the closed session"
        assert method == "POST" and url.endswith(f"/channels/{_CHANNEL}/messages")
        payload = json.loads(data)
        self.posts.append(payload)
        content = payload["content"]
        yield self.responses.pop(content, None) or _Response(
            200, {"id": str(1000 + len(self.posts)), "type": 0, "content": content}
        )

    async def close(self):
        self.closed = True

    def contents(self):
        return [payload["content"] for payload in self.posts]


class _GlobalGate(asyncio.Event):
    """An actual asyncio global gate, with observable wait and cancellation."""

    def __init__(self):
        super().__init__()
        self.waiters = asyncio.Queue()
        self.cancelled = []
        self.writes = []
        super().set()

    async def wait(self):
        task = asyncio.current_task()
        self.waiters.put_nowait(task)
        try:
            return await super().wait()
        except asyncio.CancelledError:
            self.cancelled.append(task)
            raise

    def clear(self):
        self.writes.append("clear")
        super().clear()

    def set(self):
        self.writes.append("set")
        super().set()


class _RetryBarrier:
    """Park discord.py inside its real retry branch until the test releases it."""

    GLOBAL_RETRY = 47

    def __init__(self, monkeypatch):
        self.entered = asyncio.Queue()
        self.release = asyncio.Event()
        self.resumed = []
        self.cancelled = []

        async def sleep(delay):
            if delay not in (1, self.GLOBAL_RETRY):
                return await asyncio.sleep(delay)
            task = asyncio.current_task()
            self.entered.put_nowait((delay, task))
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.append(task)
                raise
            self.resumed.append(task)

        # Do not replace asyncio.sleep globally, including for Odin or pytest.
        class AsyncioProxy:
            def __getattr__(self, name):
                return getattr(asyncio, name)

        proxy = AsyncioProxy()
        proxy.sleep = sleep
        monkeypatch.setattr(discord.http, "asyncio", proxy)


@pytest_asyncio.fixture
async def attachment(monkeypatch):
    async def no_network(*args, **kwargs):
        pytest.fail("attempted real network I/O in a Discord adapter test")

    monkeypatch.setattr(discord.Client, "login", no_network)
    monkeypatch.setattr(aiohttp.ClientSession, "_request", no_network)
    monkeypatch.setattr(aiohttp.ClientSession, "_ws_connect", no_network)

    # Real discord.py client and Odin event scheduling, without constructing
    # Odin's application services, loading config, or starting its gateway.
    bot = OdinBot.__new__(OdinBot)
    commands.Bot.__init__(bot, command_prefix="?", intents=discord.Intents(guilds=True))
    await discord.Client._async_setup_hook(bot)
    bot.channel_state = ChannelStateRegistry()
    bot.scheduler = SimpleNamespace(set_connection_state_provider=lambda _: None)
    supervisor = ConnectionSupervisor(bot)
    bot.bind_connection_supervisor(supervisor)
    delivery = ResponseDelivery(channel_state=bot.channel_state, change_presence=AsyncMock())
    starts = asyncio.Queue()
    tracked = []
    retry = _RetryBarrier(monkeypatch)

    async def fake_gateway(_credential):
        session, gate = _Session(), _GlobalGate()
        bot.http._HTTPClient__session = session
        bot.http._global_over = gate
        supervisor.transport_ready(supervisor.callback_generation())
        starts.put_nowait((session, gate))
        await asyncio.Event().wait()

    async def attach():
        await asyncio.wait_for(supervisor.attach("local-fixture"), _TIMEOUT)
        return await asyncio.wait_for(starts.get(), _TIMEOUT)

    monkeypatch.setattr(bot, "start", fake_gateway)
    channel = bot.get_partial_messageable(_CHANNEL)
    message = channel.get_partial_message(42)
    hub = bot.channel_state.live_updates
    try:
        yield SimpleNamespace(
            attach=attach, bot=bot, channel=channel, message=message, hub=hub,
            retry=retry, delivery=delivery, tracked=tracked,
        )
    finally:
        for task in tracked:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tracked, return_exceptions=True)
        await asyncio.wait_for(supervisor.close(), _TIMEOUT)
        # Also drain outstanding sends if the retirement hook is regressed.
        await hub.retire_sends()


def _offer(attachment, text):
    hub = attachment.hub
    segment = hub.open_segment(
        channel=attachment.channel, generation=hub.current_generation(),
        live=lambda: True, turn_id="adapter-test",
    )
    assert segment is not None
    segment.request_prompt("SYSTEM", has_tools=True)
    segment.stage(text, steer_mark=0)
    segment.arm()
    segment.release()
    return segment


async def _next_turn(attachment, note, final, *, attempting_lock=None, ready=None):
    if attempting_lock is not None:
        attempting_lock.set()
    async with attachment.bot.channel_state.lock_for(str(_CHANNEL)):
        if ready is not None:
            await ready.wait()
        segment = _offer(attachment, note)
        # Prove the note was sent before closing its segment and delivering.
        await segment._worker
        assert segment.stats["confirmed"] == 1
        await segment.finish(wait_for_started_send=True, reason="end")
        await attachment.delivery.send_chunked(attachment.message, final)


async def test_replacement_joins_inline_final_and_note_in_real_502_backoff(attachment):
    a = attachment
    old, old_gate = await a.attach()
    note, final = "Update: old attachment", "Old inline final"
    for content in (note_text(note), final):  # what each request posts
        # Give both requests a slot in the same real per-channel rate bucket.
        old.responses[content] = _Response(502, {}, **{
            "X-Ratelimit-Limit": "5", "X-Ratelimit-Remaining": "4",
            "X-Ratelimit-Reset-After": "60",
        })

    segment = _offer(a, note)
    assert await asyncio.wait_for(a.retry.entered.get(), _TIMEOUT) == (1, segment._send)
    callback = a.bot._schedule_event(a.delivery.send_chunked, "on_message", a.message, final)
    a.tracked.append(callback)
    assert await asyncio.wait_for(a.retry.entered.get(), _TIMEOUT) == (1, callback)
    assert old.contents() == [note_text(note), final]

    new, new_gate = await a.attach()  # replacement, not an explicit detach first
    # Release the original library backoff only after a new session exists.
    # If retirement missed a task, it will retry through that session.
    a.retry.release.set()
    await asyncio.wait_for(_next_turn(a, "Update: new attachment", "New final"), _TIMEOUT)
    assert new.contents() == ["new attachment", "New final"]
    # Client._run_event consumes cancellation; observe it inside HTTP instead.
    assert callback.done() and segment._send.cancelled()
    assert set(a.retry.cancelled) == {callback, segment._send}
    assert segment.stats["unresolved"] == 1
    assert a.retry.resumed == []
    assert old.closed and old.contents() == [note_text(note), final]
    assert old_gate.writes == new_gate.writes == []


async def test_cancelled_detach_keeps_notes_fenced_through_retirement(attachment, monkeypatch):
    a = attachment
    old, gate = await a.attach()
    supervisor = a.bot.connection_supervisor
    gate.clear()
    segment = _offer(a, "Update: blocked on old gate")
    assert await asyncio.wait_for(gate.waiters.get(), _TIMEOUT) is segment._send
    _original = supervisor.adapter.close_transport
    retiring, release = asyncio.Event(), asyncio.Event()

    async def close_transport():
        retiring.set()
        await release.wait()
        await _original()

    monkeypatch.setattr(supervisor.adapter, "close_transport", close_transport)
    detach = asyncio.create_task(supervisor.detach())
    a.tracked.append(detach)
    try:
        await asyncio.wait_for(retiring.wait(), _TIMEOUT)
        detach.cancel()
        with pytest.raises(asyncio.CancelledError):
            await detach
        assert not segment._send.done()  # transport not closed yet
        assert not a.hub.owns(a.hub.current_generation())
    finally:
        release.set()
    new, _new_gate = await a.attach()
    assert old.closed and segment._send.cancelled()
    assert segment.stats["unresolved"] == 1
    await asyncio.wait_for(_next_turn(a, "Update: new owner", "New final"), _TIMEOUT)
    assert old.contents() == [] and new.contents() == ["new owner", "New final"]


async def test_replacement_unstrands_auto_resume_waiting_on_real_global_429(attachment):
    a = attachment
    old, old_gate = await a.attach()
    old.responses["Global limit trigger"] = _Response(
        429, {"global": True, "retry_after": a.retry.GLOBAL_RETRY}, Via="local-fake"
    )
    limiter = a.bot._schedule_event(
        a.delivery.send_chunked, "on_message", a.message, "Global limit trigger"
    )
    a.tracked.append(limiter)
    retry = await asyncio.wait_for(a.retry.entered.get(), _TIMEOUT)
    assert retry == (a.retry.GLOBAL_RETRY, limiter)
    assert not old_gate.is_set()

    # Drive the real auto-resume lock, guarded finish and delivery. Stub the
    # checkpoint/model work; the segment uses the real hub and discord.py send.
    finishing = asyncio.Queue()

    key = TurnKey("discord", str(_CHANNEL), str(a.message.id))

    async def validate_and_rebuild(_key, _row):
        state = SimpleNamespace(
            _ch_id=key.channel_id, _req_id=key.message_id, _cancel=asyncio.Event(),
            durability=SimpleNamespace(settle_terminal=AsyncMock(return_value=True)),
        )
        return state, a.message, None

    runner = ToolLoopRunner.__new__(ToolLoopRunner)
    runner._channel_state = a.bot.channel_state

    async def run_iterations(st):
        segment = _offer(a, "Update: auto-resumed on old attachment")
        st._live_updates = segment
        assert await asyncio.wait_for(old_gate.waiters.get(), _TIMEOUT) is segment._send
        finishing.put_nowait(segment)
        return "", False, False, [], False  # intentionally silent final

    runner._run_chat_iterations = run_iterations
    sessions = SimpleNamespace(
        mutation_revision=lambda _: 1, add_message=lambda *_: None, prune=lambda: None,
    )
    manager = TurnResumeManager(
        store=None, tool_loop=SimpleNamespace(run_resumed=runner._run_with_guards),
        llm_gateway=None,
        channel_state=a.bot.channel_state, sessions=sessions, delivery=a.delivery,
        permissions=None, tool_catalog=None, get_config=None, fetch_message=None,
    )
    manager._validate_and_rebuild = validate_and_rebuild
    turn = asyncio.create_task(manager._run_auto_resume(key, {}, {1}))
    a.tracked.append(turn)
    segment = await asyncio.wait_for(finishing.get(), _TIMEOUT)
    assert a.bot.channel_state.lock_for(str(_CHANNEL)).locked()
    assert not turn.done()
    assert old.contents() == ["Global limit trigger"]

    attempting_lock, ready = asyncio.Event(), asyncio.Event()
    next_turn = asyncio.create_task(_next_turn(
        a, "Update: next turn in same channel", "Next turn final",
        attempting_lock=attempting_lock, ready=ready,
    ))
    a.tracked.append(next_turn)
    await asyncio.wait_for(attempting_lock.wait(), _TIMEOUT)
    assert not next_turn.done()  # the resume really is holding up this turn

    new, new_gate = await a.attach()
    ready.set()
    a.retry.release.set()
    await asyncio.wait_for(next_turn, _TIMEOUT)
    await asyncio.wait_for(turn, _TIMEOUT)  # child cancel must not cancel the turn
    assert old_gate.cancelled == [segment._send] and segment._send.cancelled()
    assert segment.stats["unresolved"] == 1
    assert limiter.done() and a.retry.cancelled == [limiter]
    assert not old_gate.is_set() and old_gate.writes == ["clear"]
    assert new_gate.is_set() and new_gate.writes == []
    assert a.retry.resumed == [] and not a.hub.has_sends()
    assert old.closed and old.contents() == ["Global limit trigger"]
    assert new.contents() == ["next turn in same channel", "Next turn final"]


async def _start_resume(a, monkeypatch, final, *, ready=None):
    """Real registered waiter and delivery; no database or model required."""
    monkeypatch.setattr(turn_resume, "_AUTO_POLL_SECONDS", 0)
    key = TurnKey("discord", str(_CHANNEL), str(a.message.id))
    breaker = SimpleNamespace(acquire_attempt=object, abandon=lambda _: None)

    async def run_resumed(_state):
        if ready is not None:
            await ready.wait()
        return final, False, False, [], False

    manager = TurnResumeManager(
        store=SimpleNamespace(load_resumable_sync=lambda _: {"generation": "checkpoint"}),
        tool_loop=SimpleNamespace(run_resumed=run_resumed),
        llm_gateway=SimpleNamespace(capacity_breaker_for=lambda: breaker),
        channel_state=a.bot.channel_state,
        sessions=SimpleNamespace(
            mutation_revision=lambda _: 1, add_message=lambda *_: None, prune=lambda: None,
        ),
        delivery=a.delivery, permissions=None, tool_catalog=None,
        get_config=None, fetch_message=None,
    )
    manager._validate_and_rebuild = AsyncMock(return_value=(object(), a.message, None))

    async def suspend():
        manager.on_turn_suspended(key, "checkpoint")

    await a.bot._schedule_event(suspend, "on_message")
    a.tracked.append(manager._waiters[key])
    return manager._waiters[key]


def _bot_intake(a):
    """Real debounce and flush, with only the model pipeline stubbed out."""
    config = SimpleNamespace(discord=SimpleNamespace(
        ignore_bot_ids=[], respond_to_bots=True, require_mention=False,
        allowed_users=[], channels=[],
    ))

    async def run(message, content, **kwargs):
        await a.delivery.send_chunked(a.message, content)

    intake = MessageIntake(MessageIntakeDeps(
        get_config=lambda: config, get_user=lambda: None,
        channel_logger=SimpleNamespace(log_message=lambda *args, **kw: None),
        channel_config=SimpleNamespace(
            is_enabled=lambda *_: True, should_respond_to_bots=lambda *_: True,
            should_require_mention=lambda *_: False,
        ),
        channel_state=a.bot.channel_state, sessions=None, pipeline=SimpleNamespace(run=run),
    ))
    intake._process_attachments = AsyncMock(return_value=AttachmentResult())
    return intake


async def _buffer(a, intake, text):
    message = FakeMessage(text, channel=a.channel, author=FakeAuthor(id=555, bot=True))
    await a.bot._schedule_event(intake.handle, "on_message", message)
    task = a.bot.channel_state.bot_msg_tasks[str(_CHANNEL), "555"]
    a.tracked.append(task)
    return task


@pytest.mark.parametrize("source", ["auto-resume", "buffered-bot"])
@pytest.mark.parametrize("status", [502, 429])
async def test_replacement_joins_background_delivery_before_http_reset(
    attachment, monkeypatch, source, status,
):
    a = attachment
    old, old_gate = await a.attach()
    final = f"old {source} final"
    old.responses[final] = (
        _Response(429, {"global": True, "retry_after": a.retry.GLOBAL_RETRY}, Via="local-fake")
        if status == 429 else _Response(502, {})
    )
    if source == "auto-resume":
        owner = await _start_resume(a, monkeypatch, final)
    else:
        a.bot.channel_state.bot_msg_buffer_delay = 0
        owner = await _buffer(a, _bot_intake(a), final)
    delay, sending = await asyncio.wait_for(a.retry.entered.get(), _TIMEOUT)
    assert delay == (a.retry.GLOBAL_RETRY if status == 429 else 1)
    assert not a.bot.channel_state.bot_msg_tasks  # the flush has already popped itself
    assert old.contents() == [final]

    adapter = a.bot.connection_supervisor.adapter
    reset = adapter._reset_http_resources
    joined = []

    async def observe_reset():
        joined.append(sending.done())
        await reset()

    monkeypatch.setattr(adapter, "_reset_http_resources", observe_reset)
    new, new_gate = await a.attach()
    a.retry.release.set()
    await asyncio.wait_for(asyncio.gather(owner, return_exceptions=True), _TIMEOUT)
    assert new.contents() == [] and new_gate.writes == []
    assert joined == [True] and a.retry.cancelled == [sending]
    assert old.closed and old_gate.writes == (["clear"] if status == 429 else [])
    assert not a.bot.channel_state.lock_for(str(_CHANNEL)).locked()
    await a.delivery.send_chunked(a.message, "fresh final")
    assert new.contents() == ["fresh final"]


async def test_replacement_discards_unflushed_bot_parts_not_the_next_batch(attachment):
    a = attachment
    old, _ = await a.attach()
    state = a.bot.channel_state
    state.bot_msg_buffer_delay = 60
    intake = _bot_intake(a)
    timer = await _buffer(a, intake, "old part")
    new, _ = await a.attach()
    assert timer.cancelled()
    assert not state.bot_msg_tasks and not state.bot_msg_buffer
    state.bot_msg_buffer_delay = 0
    fresh = await _buffer(a, intake, "new part")
    await asyncio.wait_for(fresh, _TIMEOUT)
    assert old.contents() == [] and new.contents() == ["new part"]


async def test_resumed_delivery_cannot_enter_after_retirement_snapshot(attachment, monkeypatch):
    a = attachment
    old, _ = await a.attach()
    ready = asyncio.Event()
    waiter = await _start_resume(a, monkeypatch, "too late", ready=ready)
    adapter = a.bot.connection_supervisor.adapter
    reset = adapter._reset_http_resources
    send = AsyncMock()
    monkeypatch.setattr(a.delivery, "send_chunked", send)

    async def finish_during_reset():
        a.bot.channel_state.pending_files[str(_CHANNEL)] = [(b"old", "old.txt")]
        ready.set()
        await asyncio.wait_for(waiter, _TIMEOUT)
        await reset()

    with monkeypatch.context() as patch:
        patch.setattr(adapter, "_reset_http_resources", finish_during_reset)
        new, _ = await a.attach()
    send.assert_not_awaited()
    assert not a.bot.channel_state.pending_files
    assert old.contents() == new.contents() == []


async def test_resume_binds_when_delivering_and_retires_on_that_global_gate(
    attachment, monkeypatch,
):
    a = attachment
    await a.attach()
    ready = asyncio.Event()
    waiter = await _start_resume(a, monkeypatch, "blocked", ready=ready)
    session, gate = await a.attach()
    assert not waiter.done()  # no HTTP send yet; model work must survive retirement
    gate.clear()
    ready.set()
    sending = await asyncio.wait_for(gate.waiters.get(), _TIMEOUT)
    new, _ = await a.attach()
    assert gate.cancelled == [sending] and sending.done()
    assert not a.bot.channel_state.lock_for(str(_CHANNEL)).locked()
    assert session.contents() == new.contents() == []
