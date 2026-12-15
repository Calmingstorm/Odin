"""Discord live updates with the setting on: note rules, the sender, the off
switch, steering, /stop, the transport fence and reconnect cleanup.

The off path is pinned separately against master (test_live_updates_off_parity).
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

import discord
from src.discord import live_updates as lu
from src.discord.channel_state import ChatTurnInbox
from src.tools.result_validator import ToolResult
from tests.fakes import (
    FakeLLM,
    FakeMessage,
    make_bot,
    parse_error_call,
    text_response,
    tool_call_response,
)

# Aaron's approved wording (2026-12-15), word for word.
APPROVED_SECTION = (
    "## Live Updates\n"
    "Only with tool calls in the same response, add one short public Discord line starting with "
    '"Update: " when you start each stage of the work (for example gathering information, making '
    "changes, checking results), before a step that may take more than about 30 seconds, and for "
    "a verified finding or a change of plan. Several notes per task are normal; only these notes "
    "may announce work and exceed one update per task. Don't add one to every tool call, and "
    "respect requests for silence. No reasoning, private details, questions or unverified claims. "
    "Never send a note alone. Finish the work and answer as usual."
)


class Transport:
    """The connection supervisor's ownership surface."""

    def __init__(self, generation: int = 1) -> None:
        self.generation = generation
        self.closed = False

    def callback_generation(self) -> int:
        return self.generation

    def connection_availability(self):
        return SimpleNamespace(available=not self.closed)

    def owns(self, generation, transition=None) -> bool:
        return not self.closed and generation == self.generation


class Channel:
    """Records note sends; a send can be held open or made to fail."""

    def __init__(self, id: int = 77) -> None:
        self.id = id
        self.sends: list[dict] = []
        self.hold: asyncio.Event | None = None
        self.entered = asyncio.Event()
        self.fail: BaseException | None = None

    async def send(self, content=None, **kwargs):
        self.entered.set()
        if self.hold is not None:
            await self.hold.wait()
        if self.fail is not None:
            raise self.fail
        self.sends.append({"content": content, **kwargs})
        return SimpleNamespace(id=len(self.sends))


class Setting:
    def __init__(self, on: bool = True) -> None:
        self.on = on

    def __call__(self) -> bool:
        return self.on


def _segment(*, channel=None, setting=None, transport=None, inbox=None, cancel=None):
    hub = lu.LiveUpdateHub()
    transport = transport or Transport()
    hub.bind_transport(transport)
    channel = channel or Channel()
    setting = setting or Setting()
    segment = hub.open_segment(
        channel=channel, generation=transport.generation, live=setting, turn_id="t1"
    )
    assert segment is not None
    inbox = inbox or ChatTurnInbox()
    segment.bind(lambda: inbox, cancel or asyncio.Event())
    return hub, segment, channel, setting, transport, inbox


def _offer(segment, text: str, *, steer_mark: int = 0) -> None:
    """One batch: the request carried the section, the response had tool calls."""
    segment.request_started()
    segment.request_prompt("SYSTEM", has_tools=True)
    segment.stage(text, steer_mark=steer_mark)
    segment.arm()
    segment.release()
    segment.disarm()


async def _drain(segment) -> None:
    for _ in range(50):
        await asyncio.sleep(0)
        worker, send = segment._worker, segment._send
        if (worker is None or worker.done()) and (send is None or send.done()):
            return


# -- the section and the note rule ------------------------------------------


def test_prompt_section_is_the_approved_text():
    assert lu.LIVE_UPDATES_SECTION == APPROVED_SECTION
    assert len(lu.LIVE_UPDATES_SECTION) == 625


@pytest.mark.parametrize(
    ("text", "note"),
    [
        ("Update: Checking the uptime now.", "Update: Checking the uptime now."),
        ("  Update: Trimmed.\n", "Update: Trimmed."),
        ("Checking the uptime now.", None),
        ("update: lower case label", None),
        ("**Update:** bold label", None),
        ("Update: one line\nand private reasoning", None),
        ("Update: one line second line", None),
        ("Update:   ", None),
        ("I think so. Update: mined from prose", None),
        ("", None),
        (None, None),
    ],
)
def test_only_a_whole_single_marked_line_is_a_note(text, note):
    assert lu.public_note(text) == note


def test_merge_keeps_newest_whole_notes_and_drops_oversized():
    small = ["Update: a", "Update: b", "Update: c"]
    kept, oversized, overflow = lu.merge_notes(small)
    assert kept == small and oversized == 0 and overflow == 0

    long_note = "Update: " + "x" * 1200
    kept, oversized, overflow = lu.merge_notes([long_note, "Update: newer", long_note])
    assert kept == ["Update: newer", long_note]
    assert overflow == 1 and oversized == 0

    too_big = "Update: " + "y" * 2100
    kept, oversized, overflow = lu.merge_notes([too_big, "Update: fits"])
    assert kept == ["Update: fits"] and oversized == 1 and overflow == 0


def test_merge_counts_utf16_units_with_separators():
    emoji = "Update: " + "\U0001f680" * 996  # 8 + 1992 = 2000 UTF-16 units
    kept, _, overflow = lu.merge_notes([emoji])
    assert kept == [emoji]
    kept, _, overflow = lu.merge_notes(["Update: a", emoji])
    assert kept == [emoji] and overflow == 1


# -- request overlay ---------------------------------------------------------


def test_section_only_on_requests_with_tools_while_on():
    _hub, segment, _channel, setting, _t, _inbox = _segment()
    assert segment.request_prompt("BASE", has_tools=True) == f"BASE\n\n{APPROVED_SECTION}"
    assert segment.attempt_carried is True
    assert segment.request_prompt("BASE", has_tools=False) == "BASE"
    assert segment.attempt_carried is False
    setting.on = False
    assert segment.request_prompt("BASE", has_tools=True) == "BASE"
    assert segment.attempt_carried is False
    setting.on = True
    segment.request_prompt("BASE", has_tools=True)
    segment.request_started()
    assert segment.attempt_carried is False


async def test_a_note_needs_a_request_that_carried_the_section():
    _hub, segment, channel, setting, _t, _inbox = _segment()
    setting.on = False
    segment.request_started()
    segment.request_prompt("SYSTEM", has_tools=True)
    setting.on = True  # ON returns before the response: still no note
    segment.stage("Update: prepared without the section", steer_mark=0)
    segment.arm()
    segment.release()
    await _drain(segment)
    assert channel.sends == []
    assert segment.stats["generated"] == 0


# -- posting -----------------------------------------------------------------


async def test_a_note_is_posted_once_silent_without_pings_or_previews():
    _hub, segment, channel, _s, _t, _inbox = _segment()
    segment.request_started()
    segment.request_prompt("SYSTEM", has_tools=True)
    segment.stage("Update: Stopping the server first.", steer_mark=0)
    segment.arm()
    segment.release()
    segment.release()  # a second sibling: the note goes out once
    segment.disarm()
    await _drain(segment)
    assert len(channel.sends) == 1
    sent = channel.sends[0]
    assert sent["content"] == "Stopping the server first."
    assert sent["silent"] is True and sent["suppress_embeds"] is True
    mentions = sent["allowed_mentions"]
    assert isinstance(mentions, discord.AllowedMentions)
    assert mentions.everyone is False and mentions.users is False and mentions.roles is False
    assert segment.stats["confirmed"] == 1 and segment.stats["submitted"] == 1


async def test_unreleased_or_rejected_batches_post_nothing():
    _hub, segment, channel, _s, _t, _inbox = _segment()
    segment.request_started()
    segment.request_prompt("SYSTEM", has_tools=True)
    segment.stage("Update: never dispatched", steer_mark=0)
    segment.arm()
    segment.disarm()  # no sibling reached dispatch
    segment.stage("Update: batch rejected", steer_mark=0)
    segment.discard("rejected_batch")
    await _drain(segment)
    assert channel.sends == []
    assert segment.stats["dropped_not_dispatched"] == 1
    assert segment.stats["dropped_rejected_batch"] == 1


async def test_secrets_are_scrubbed_and_a_scrub_failure_drops(monkeypatch):
    _hub, segment, channel, _s, _t, _inbox = _segment()
    _offer(segment, "Update: the password=hunter2hunter2 works")
    await _drain(segment)
    assert len(channel.sends) == 1
    assert "hunter2" not in channel.sends[0]["content"]

    def broken(_text):
        raise RuntimeError("scrubber down")

    monkeypatch.setattr(lu, "scrub_response_secrets", broken)
    _offer(segment, "Update: second note")
    await _drain(segment)
    assert len(channel.sends) == 1
    assert segment.stats["dropped_scrub_failed"] == 1


async def test_waiting_text_is_bounded_while_the_library_is_blocked():
    _hub, segment, channel, _s, _t, inbox = _segment()
    channel.hold = asyncio.Event()
    _offer(segment, "Update: first")
    await channel.entered.wait()
    try:
        _offer(segment, "Update: stale")
        inbox.inbox_sequence += 1
        _offer(segment, "Update: " + "x" * 5000, steer_mark=1)
        _offer(segment, "Update: malformed \ud800", steer_mark=1)
        notes = [f"Update: {i} " + "a" * 900 for i in range(10)]
        for note in notes:
            _offer(segment, note, steer_mark=1)
        assert [c.text for c in segment._pending] == [lu.note_text(n) for n in notes[-2:]]
        assert segment.stats["dropped_steered"] == 1
        assert segment.stats["dropped_oversized"] == 1
        assert segment.stats["dropped_invalid_text"] == 1
        assert segment.stats["dropped_overflow"] == 8
    finally:
        channel.hold.set()
        await _drain(segment)
    assert [s["content"] for s in channel.sends] == [
        "first",
        "\n".join(lu.note_text(n) for n in notes[-2:]),
    ]


async def test_notes_waiting_behind_a_send_go_out_as_one_message():
    _hub, segment, channel, _s, _t, _inbox = _segment()
    channel.hold = asyncio.Event()
    _offer(segment, "Update: first")
    await channel.entered.wait()
    _offer(segment, "Update: second")
    _offer(segment, "Update: third")
    channel.hold.set()
    await _drain(segment)
    await _drain(segment)
    assert [s["content"] for s in channel.sends] == [
        "first",
        "second\nthird",
    ]
    assert segment.stats["submitted"] == 3 and segment.stats["sends"] == 2


# -- steering, the off switch, /stop -----------------------------------------


async def test_a_note_older_than_the_newest_steer_is_dropped():
    inbox = ChatTurnInbox()
    _hub, segment, channel, _s, _t, _inbox = _segment(inbox=inbox)
    inbox.inbox_sequence = 1  # a steer was admitted after this generation began
    _offer(segment, "Update: I'll use the full dataset next.", steer_mark=0)
    await _drain(segment)
    assert channel.sends == [] and segment.stats["dropped_steered"] == 1

    # A note from a generation that consumed the steer goes out.
    _offer(segment, "Update: Using the sample as asked.", steer_mark=1)
    await _drain(segment)
    assert [s["content"] for s in channel.sends] == ["Using the sample as asked."]


async def test_steer_between_worker_and_library_drops_the_whole_stale_send():
    _hub, segment, channel, _s, _t, inbox = _segment()
    _offer(segment, "Update: first stale line")
    _offer(segment, "Update: second stale line")
    await asyncio.sleep(0)
    assert segment._send is not None and not channel.entered.is_set()
    inbox.inbox_sequence += 1
    await _drain(segment)
    assert channel.sends == []
    assert segment.stats["dropped_steered"] == 2
    assert segment.stats["submitted"] == 0


async def test_a_backlogged_note_is_dropped_when_a_steer_arrives():
    inbox = ChatTurnInbox()
    _hub, segment, channel, _s, _t, _inbox = _segment(inbox=inbox)
    channel.hold = asyncio.Event()
    _offer(segment, "Update: first")
    await channel.entered.wait()
    _offer(segment, "Update: stale plan", steer_mark=0)
    inbox.inbox_sequence = 1
    _offer(segment, "Update: fresh after the steer", steer_mark=1)
    channel.hold.set()
    await _drain(segment)
    await _drain(segment)
    assert [s["content"] for s in channel.sends] == [
        "first",
        "fresh after the steer",
    ]
    assert segment.stats["dropped_steered"] == 1


async def test_off_pauses_notes_and_on_lets_the_segment_continue():
    _hub, segment, channel, setting, _t, _inbox = _segment()
    channel.hold = asyncio.Event()
    _offer(segment, "Update: first")
    await channel.entered.wait()
    _offer(segment, "Update: queued while on")
    setting.on = False  # turned off while the note waits in the backlog
    channel.hold.set()
    await _drain(segment)
    await _drain(segment)
    assert [s["content"] for s in channel.sends] == ["first"]
    assert segment.stats["dropped_paused"] == 1

    _offer(segment, "Update: while off")
    await _drain(segment)
    assert segment.request_prompt("SYSTEM", has_tools=True) == "SYSTEM"
    assert len(channel.sends) == 1

    setting.on = True
    _offer(segment, "Update: back on")
    await _drain(segment)
    assert channel.sends[-1]["content"] == "back on"


async def test_off_between_admission_and_the_send_drops_it():
    hub, segment, channel, setting, transport, _inbox = _segment()
    _offer(segment, "Update: admitted while on")
    setting.on = False  # before the worker submits it
    await _drain(segment)
    assert channel.sends == [] and segment.stats["dropped_paused"] == 1

    # The send task's own check, immediately before the library.
    setting.on = True
    send = hub.start_send(segment, "Update: already handed to the sender", 1)
    setting.on = False
    await asyncio.wait({send})
    assert channel.sends == [] and segment.stats["dropped_before_send"] == 1
    setting.on = True
    transport.generation = 2
    send = hub.start_send(segment, "Update: attachment retired", 1)
    await asyncio.wait({send})
    assert channel.sends == [] and segment.stats["dropped_before_send"] == 2


async def test_stop_closes_the_segment():
    cancel = asyncio.Event()
    _hub, segment, channel, _s, _t, _inbox = _segment(cancel=cancel)
    cancel.set()
    _offer(segment, "Update: after stop")
    await _drain(segment)
    assert channel.sends == []
    assert segment.stats["dropped_closed"] == 1


# -- turn end ----------------------------------------------------------------


@pytest.mark.parametrize("ending", ["final", "incomplete", "suspend", "cap", "error"])
async def test_terminal_persistence_cannot_flush_a_waiting_note(ending):
    from src.discord.channel_state import ChannelStateRegistry
    from src.discord.tool_loop import ToolLoopRunner

    _hub, segment, channel, _s, _t, _i = _segment()
    channel.hold = asyncio.Event()
    _offer(segment, "Update: started")
    await channel.entered.wait()
    _offer(segment, "Update: no longer relevant")

    class SavedError(Exception):
        pass

    async def persist(*args, **kwargs):
        # The terminal trajectory/suspension save yields while the first
        # send settles. Admission must already have closed at this point.
        channel.hold.set()
        await _drain(segment)
        raise SavedError

    runner = ToolLoopRunner.__new__(ToolLoopRunner)
    runner._channel_state = ChannelStateRegistry()
    runner._turn_recorder = SimpleNamespace(_save_turn_trajectory=persist)
    st = SimpleNamespace(
        _ch_id="77", _req_id="t", _live_updates=segment, _cancel=asyncio.Event(),
        _trajectory=None, trace=None, chat_cap=1, tools_used_in_loop=["sample"],
        _validation_required=False, continuation_count=0, max_continuations=0,
        durability=SimpleNamespace(suspend=persist), fabrication_retried=True,
        promise_retried=True, unavail_retried=True, hedging_retried=True,
        code_hedging_retried=True, premature_failure_retried=True,
    )
    with pytest.raises(SavedError):
        if ending == "suspend":
            await runner._suspend_turn(st, RuntimeError("capacity"))
        elif ending == "cap":
            await runner._finalize_cap_hit(st)
        elif ending == "error":
            await runner._llm_error_done(st, RuntimeError("error"))
        else:
            await runner._finalize_or_retry(st, SimpleNamespace(text="Done.", stop_reason=ending))
    assert [s["content"] for s in channel.sends] == ["started"]


async def test_ordinary_finish_waits_only_for_the_started_send():
    _hub, segment, channel, _s, _t, _inbox = _segment()
    channel.hold = asyncio.Event()
    _offer(segment, "Update: started")
    await channel.entered.wait()
    _offer(segment, "Update: still queued")
    finishing = asyncio.create_task(segment.finish(wait_for_started_send=True, reason="end"))
    await asyncio.sleep(0)
    assert not finishing.done()
    channel.hold.set()
    await finishing
    assert [s["content"] for s in channel.sends] == ["started"]
    assert segment.stats["dropped_closed_end"] == 1


async def test_close_before_library_entry_accounts_for_the_unsent_handoff(caplog):
    _hub, segment, channel, _s, _t, _inbox = _segment()
    _offer(segment, "Update: unsent")
    await asyncio.sleep(0)
    assert segment._send is not None and not channel.entered.is_set()
    with caplog.at_level(logging.INFO, logger="odin.discord"):
        await segment.finish(wait_for_started_send=False, reason="interrupted")
        await _drain(segment)
    assert not channel.sends
    assert len(caplog.messages) == 1
    assert "dropped_before_send=1" in caplog.messages[0]
    assert "outstanding=0" in caplog.messages[0]
    assert "submitted=0" in caplog.messages[0]


async def test_completed_send_is_in_summary_even_before_its_callback(caplog):
    _hub, segment, channel, _s, _t, _inbox = _segment()
    _offer(segment, "Update: done")
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert segment._send.done()
    with caplog.at_level(logging.INFO, logger="odin.discord"):
        segment.close("end")
        segment.summarize()
        await asyncio.sleep(0)
    assert len(caplog.messages) == 1
    assert "confirmed=1" in caplog.messages[0] and "outstanding=0" in caplog.messages[0]


async def test_interrupted_finish_does_not_wait_and_never_cancels_the_send(caplog):
    _hub, segment, channel, _s, _t, _inbox = _segment()
    channel.hold = asyncio.Event()
    body = "Checking the late-settlement sample."
    _offer(segment, f"Update: {body}")
    await channel.entered.wait()
    with caplog.at_level(logging.INFO, logger="odin.discord"):
        await segment.finish(wait_for_started_send=False, reason="interrupted")
        assert not segment._send.done()
        channel.hold.set()
        await asyncio.wait({segment._send})
        await asyncio.sleep(0)
    assert [s["content"] for s in channel.sends] == [body]
    assert any("settled late: confirmed=1" in r.getMessage() for r in caplog.records)
    assert all("turn=t1 segment=1 send=1" in line for line in caplog.messages)
    assert "Update:" not in caplog.text
    assert body not in caplog.text


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (SimpleNamespace(kind="http", status=403), "rejected"),
        (SimpleNamespace(kind="http", status=503), "unknown"),
        (SimpleNamespace(kind="connector"), "rejected"),
        (SimpleNamespace(kind="reset"), "unknown"),
    ],
)
async def test_send_outcomes(error, outcome):
    _hub, segment, channel, _s, _t, _inbox = _segment()
    if error.kind == "http":
        response = SimpleNamespace(status=error.status, reason="x")
        channel.fail = discord.HTTPException(response, "refused")
    elif error.kind == "connector":
        key = SimpleNamespace(host="discord.com", port=443, ssl=True)
        channel.fail = aiohttp.ClientConnectorError(key, OSError("refused"))
    else:
        channel.fail = ConnectionResetError("reset")
    _offer(segment, "Update: one")
    await _drain(segment)
    assert channel.sends == []
    assert segment.stats[outcome] == 1


# -- transport fence and reconnect cleanup -----------------------------------


async def test_only_a_ready_owned_gateway_can_open_or_submit():
    from src.discord.connection_supervisor import ConnectionSupervisor

    started = asyncio.Event()

    async def start(_token):
        await started.wait()

    supervisor = ConnectionSupervisor(SimpleNamespace(start=start), adapter=SimpleNamespace())
    hub = lu.LiveUpdateHub()
    hub.bind_transport(supervisor)
    channel = Channel()
    generation = (await supervisor.attach("fake")).generation

    def open_segment():
        return hub.open_segment(channel=channel, generation=generation, live=Setting(), turn_id="t")

    try:
        assert supervisor.owns(generation)  # also true while connecting or disconnected
        assert open_segment() is None
        supervisor.transport_ready(generation)
        segment = open_segment()
        assert segment is not None
        _offer(segment, "Update: still connecting")
        await asyncio.sleep(0)  # the worker handed it to the send task
        supervisor.transport_disconnected(generation)
        await _drain(segment)
        assert channel.sends == [] and open_segment() is None
        supervisor.transport_ready(generation)
        _offer(segment, "Update: ready again")
        await _drain(segment)
        assert [s["content"] for s in channel.sends] == ["ready again"]
    finally:
        started.set()
        await supervisor._task


async def test_no_segment_and_no_send_once_the_attachment_changes():
    hub, segment, channel, _s, transport, _inbox = _segment()
    transport.generation = 2  # a detach began
    _offer(segment, "Update: old attachment")
    await _drain(segment)
    assert channel.sends == [] and segment.stats["dropped_transport"] == 1
    assert hub.open_segment(channel=channel, generation=1, live=Setting(), turn_id="t2") is None


async def test_shutdown_closes_admission_permanently():
    hub, segment, channel, _s, _t, _inbox = _segment()
    hub.close_permanently()
    _offer(segment, "Update: during shutdown")
    await _drain(segment)
    assert channel.sends == []
    assert hub.current_generation() is None


async def test_a_later_segment_waits_for_an_earlier_segments_send():
    hub, first, channel, setting, transport, _inbox = _segment()
    channel.hold = asyncio.Event()
    _offer(first, "Update: from the first segment")
    await channel.entered.wait()
    second = hub.open_segment(channel=channel, generation=1, live=setting, turn_id="t1")
    second.bind(lambda: ChatTurnInbox(), asyncio.Event())
    _offer(second, "Update: from the resumed segment")
    await _drain(second)
    assert second.stats["dropped_earlier_segment"] == 1
    channel.hold.set()
    await _drain(first)
    _offer(second, "Update: after it settled")
    await _drain(second)
    assert [s["content"] for s in channel.sends] == [
        "from the first segment",
        "after it settled",
    ]


async def test_retirement_cancels_note_sends_and_unblocks_waiters():
    """A send stranded in the library (a 5xx sleep, an old global event) is
    cancelled at retirement; a turn waiting on it finishes; later notes in the
    channel are not blocked."""
    hub, segment, channel, setting, transport, _inbox = _segment()
    channel.hold = asyncio.Event()  # never set: the old transport is gone
    _offer(segment, "Update: stranded")
    await channel.entered.wait()
    finishing = asyncio.create_task(segment.finish(wait_for_started_send=True, reason="end"))
    await asyncio.sleep(0)
    assert not finishing.done()
    transport.generation = 2
    assert hub.has_sends()
    await hub.retire_sends()
    await asyncio.wait_for(finishing, 1)
    assert segment.stats["unresolved"] == 1
    assert not hub.has_sends()
    later = hub.open_segment(channel=channel, generation=2, live=setting, turn_id="t3")
    later.bind(lambda: ChatTurnInbox(), asyncio.Event())
    channel.hold = None
    _offer(later, "Update: on the new attachment")
    await _drain(later)
    assert channel.sends[-1]["content"] == "on the new attachment"


async def test_adapter_retirement_cancels_inline_finals_and_notes_before_http_reset():
    """Neither an inline final (a gateway callback) nor a detached note send can
    retry through the session the next attachment installs."""
    from src.discord.discordpy_adapter import DiscordPyReattachmentAdapter

    hub = lu.LiveUpdateHub()
    transport = Transport()
    hub.bind_transport(transport)
    library_sleep = asyncio.Event()  # the library's 502 back-off, never ending here
    final_started = asyncio.Event()

    async def inline_final():
        final_started.set()
        await library_sleep.wait()

    final_task = asyncio.create_task(inline_final())
    channel = Channel()
    channel.hold = library_sleep
    segment = hub.open_segment(channel=channel, generation=1, live=Setting(), turn_id="t")
    segment.bind(lambda: ChatTurnInbox(), asyncio.Event())
    _offer(segment, "Update: in the 502 sleep")
    await channel.entered.wait()
    await final_started.wait()
    note_task = segment._send

    state = SimpleNamespace(_ready_task=None, _ready_tasks={}, _chunk_requests={})
    bot = SimpleNamespace(
        _connection=state,
        _gateway_event_tasks={1: {final_task}},
        channel_state=SimpleNamespace(live_updates=hub),
    )
    adapter = DiscordPyReattachmentAdapter.__new__(DiscordPyReattachmentAdapter)
    adapter.bot = bot
    transport.generation = 2
    await adapter._cancel_gateway_work()
    assert final_task.cancelled() and note_task.done()
    assert segment.stats["unresolved"] == 1
    library_sleep.set()  # the old back-off ends: nothing is left to retry
    await asyncio.sleep(0)
    assert channel.sends == []


# -- end to end through the Discord intake -------------------------------------


@pytest.fixture
def _cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _bot(script, *, on: bool):
    fake = FakeLLM(script)
    bot = make_bot(fake_llm=fake, config_overrides={"discord": {"live_updates": on}})
    bot.channel_state.live_updates.bind_transport(Transport())
    bot.tool_executor.execute = AsyncMock(
        return_value=ToolResult(output="up 3 days", tool_name="run_command")
    )
    return bot, fake


@pytest.mark.usefixtures("_cwd")
async def test_discord_turn_posts_the_note_before_the_final_reply():
    bot, fake = _bot(
        [
            tool_call_response(
                ("run_command", {"host": "h", "command": "uptime"}),
                text="Update: Checking the uptime now.",
            ),
            text_response("All good: up 3 days."),
        ],
        on=True,
    )
    msg = FakeMessage("check the server please", id=5150)
    await bot.on_message(msg)
    assert [s["content"] for s in msg.channel.sent] == ["Checking the uptime now."]
    assert msg.channel.sent[0]["silent"] is True
    assert msg.reply_texts == ["All good: up 3 days."]
    assert all(lu.LIVE_UPDATES_SECTION in call["system"] for call in fake.calls)
    # The stored transcript and the next request keep the note as written.
    assert fake.calls[1]["messages"][-2]["content"][0] == {
        "type": "text",
        "text": "Update: Checking the uptime now.",
    }


@pytest.mark.usefixtures("_cwd")
@pytest.mark.parametrize("on", [True, False])
async def test_a_reply_that_starts_with_update_keeps_its_label(on):
    """Only a note's posted copy loses the label (4.35.2). Odin's own replies, in a
    turn with notes or without tools at all, reach the channel exactly as written."""
    bot, _fake = _bot(
        [
            tool_call_response(
                ("run_command", {"host": "h", "command": "uptime"}),
                text="Update: Checking the uptime now.",
            ),
            text_response("Update: the server is healthy, up 3 days."),
        ],
        on=on,
    )
    msg = FakeMessage("check the server please", id=5161)
    await bot.on_message(msg)
    notes = [s["content"] for s in msg.channel.sent if s.get("silent")]
    assert notes == (["Checking the uptime now."] if on else [])
    assert msg.reply_texts == ["Update: the server is healthy, up 3 days."]

    bot, _fake = _bot([text_response("Update: nothing needed checking.")], on=on)
    msg = FakeMessage("anything to check?", id=5162)
    await bot.on_message(msg)
    assert [s for s in msg.channel.sent if s.get("silent")] == []
    assert msg.reply_texts == ["Update: nothing needed checking."]


@pytest.mark.usefixtures("_cwd")
async def test_discord_turn_without_a_marked_note_posts_nothing():
    bot, _fake = _bot(
        [
            tool_call_response(
                ("run_command", {"host": "h", "command": "uptime"}), text="Looking now."
            ),
            text_response("All good."),
        ],
        on=True,
    )
    msg = FakeMessage("check the server please", id=5151)
    await bot.on_message(msg)
    assert msg.channel.sent == []
    assert msg.reply_texts == ["All good."]


@pytest.mark.usefixtures("_cwd")
async def test_an_all_parse_error_batch_posts_nothing():
    bot, _fake = _bot(
        [
            tool_call_response(("run_command", {}), text="Update: never runs"),
            text_response("Done."),
        ],
        on=True,
    )
    bad = parse_error_call("run_command")
    bad.text = "Update: never runs"
    bot.llm_gateway.codex_client.responses[0] = bad
    msg = FakeMessage("check the server please", id=5152)
    await bot.on_message(msg)
    assert msg.channel.sent == []


@pytest.mark.usefixtures("_cwd")
@pytest.mark.parametrize("admission", ["mixed", "denied", "duplicate_ids", "failed_running"])
async def test_only_the_first_dispatchable_sibling_releases_a_note(admission, monkeypatch):
    note = "Update: Checking both hosts."
    batch = tool_call_response(
        ("run_command", {"host": "h", "command": "uptime"}),
        ("run_command", {"host": "h2", "command": "uptime"}),
        text=note,
    )
    if admission == "duplicate_ids":
        batch.tool_calls[1].id = batch.tool_calls[0].id
    if admission == "mixed":
        batch.tool_calls.insert(0, parse_error_call("run_command").tool_calls[0])
        denied = tool_call_response(("denied", {}), id_prefix="deny")
        batch.tool_calls.insert(1, denied.tool_calls[0])
    bot, _fake = _bot([batch, text_response("Done.")], on=True)
    monkeypatch.setattr(
        bot.tool_executor, "check_permission",
        lambda name, uid: "denied" if name == "denied" or admission == "denied" else None,
    )
    if admission == "failed_running":
        from src.turn_state.durability import TurnDurability

        monkeypatch.setattr(TurnDurability, "before_tool", AsyncMock(side_effect=OSError("full")))
    msg = FakeMessage("Check both hosts", id=5155)
    await bot.on_message(msg)
    assert [s["content"] for s in msg.channel.sent if s.get("silent")] == (
        [lu.note_text(note)] if admission == "mixed" else []
    )
    assert bot.tool_executor.execute.await_count == (2 if admission == "mixed" else 0)


@pytest.mark.usefixtures("_cwd")
async def test_setting_off_adds_no_section_and_posts_nothing():
    bot, fake = _bot(
        [
            tool_call_response(
                ("run_command", {"host": "h", "command": "uptime"}),
                text="Update: Checking the uptime now.",
            ),
            text_response("All good: up 3 days."),
        ],
        on=False,
    )
    msg = FakeMessage("check the server please", id=5153)
    await bot.on_message(msg)
    assert msg.channel.sent == []
    assert all(lu.LIVE_UPDATES_SECTION not in call["system"] for call in fake.calls)


@pytest.mark.usefixtures("_cwd")
async def test_a_turn_from_a_retired_attachment_gets_no_notes():
    bot, fake = _bot(
        [
            tool_call_response(
                ("run_command", {"host": "h", "command": "uptime"}),
                text="Update: Checking the uptime now.",
            ),
            text_response("All good."),
        ],
        on=True,
    )
    bot.channel_state.live_updates.bind_transport(Transport(generation=9))
    from src.discord.client import _callback_generation

    token = _callback_generation.set(8)  # delivered by an attachment since retired
    try:
        msg = FakeMessage("check the server please", id=5154)
        await bot.on_message(msg)
    finally:
        _callback_generation.reset(token)
    assert msg.channel.sent == []
    assert all(lu.LIVE_UPDATES_SECTION not in call["system"] for call in fake.calls)


# -- per-server and per-channel settings ---------------------------------------


def test_channel_override_beats_server_beats_global(tmp_path):
    from src.discord.channel_config import ChannelConfigManager

    cc = ChannelConfigManager(str(tmp_path / "channel_config.json"))
    assert cc.should_post_live_updates("g1", "c1", False) is False
    assert cc.should_post_live_updates("g1", "c1", True) is True
    cc.set_guild_config("g1", live_updates=True)
    assert cc.should_post_live_updates("g1", "c1", False) is True
    cc.set_channel_config("c1", live_updates=False)
    assert cc.should_post_live_updates("g1", "c1", True) is False
    assert cc.should_post_live_updates("g1", "c2", False) is True
    # A DM has no guild and no override: it follows the global setting.
    assert cc.should_post_live_updates(None, "dm-1", True) is True
    assert cc.should_post_live_updates(None, "dm-1", False) is False
    # The admin API can store an override for any channel ID, including a DM.
    for on in (True, False):
        cc.set_channel_config("dm-1", live_updates=not on)
        assert cc.should_post_live_updates(None, "dm-1", on) is on
        assert cc.should_post_live_updates("", "dm-1", on) is on  # persisted resume row
    cc.set_channel_config("c1", clear=True)
    assert cc.should_post_live_updates("g1", "c1", False) is True
    reloaded = ChannelConfigManager(str(tmp_path / "channel_config.json"))
    assert reloaded.should_post_live_updates("g1", "c2", False) is True


def _guild_message(content: str, *, msg_id: int, guild_id: int | None, channel_id: int = 77):
    from tests.fakes.discord_objects import FakeChannel

    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    channel = FakeChannel(id=channel_id, guild=guild)
    return FakeMessage(content, id=msg_id, channel=channel, guild=guild)


def _note_script():
    return [
        tool_call_response(
            ("run_command", {"host": "h", "command": "uptime"}),
            text="Update: Checking the uptime now.",
        ),
        text_response("All good."),
    ]


@pytest.mark.usefixtures("_cwd")
async def test_global_off_channel_on_posts_only_in_that_channel():
    bot, _fake = _bot(_note_script(), on=False)
    bot.channel_config.set_channel_config("77", live_updates=True)
    msg = _guild_message("check the server please", msg_id=6001, guild_id=5, channel_id=77)
    await bot.on_message(msg)
    assert [s["content"] for s in msg.channel.sent] == ["Checking the uptime now."]

    bot2, fake2 = _bot(_note_script(), on=False)
    bot2.channel_config.set_channel_config("77", live_updates=True)
    other = _guild_message("check the server please", msg_id=6002, guild_id=5, channel_id=78)
    await bot2.on_message(other)
    assert other.channel.sent == []
    assert all(lu.LIVE_UPDATES_SECTION not in call["system"] for call in fake2.calls)


@pytest.mark.usefixtures("_cwd")
async def test_dms_follow_the_global_setting():
    bot, _fake = _bot(_note_script(), on=True)
    bot.channel_config.set_guild_config("5", live_updates=False)  # a server says off
    dm = _guild_message("check the server please", msg_id=6003, guild_id=None, channel_id=91)
    await bot.on_message(dm)
    assert [s["content"] for s in dm.channel.sent] == ["Checking the uptime now."]


@pytest.mark.usefixtures("_cwd")
async def test_server_off_overrides_global_on_and_a_channel_can_turn_it_back_on():
    bot, _fake = _bot(_note_script(), on=True)
    bot.channel_config.set_guild_config("5", live_updates=False)
    off = _guild_message("check the server please", msg_id=6004, guild_id=5, channel_id=80)
    await bot.on_message(off)
    assert off.channel.sent == []

    bot2, _fake2 = _bot(_note_script(), on=True)
    bot2.channel_config.set_guild_config("5", live_updates=False)
    bot2.channel_config.set_channel_config("81", live_updates=True)
    on = _guild_message("check the server please", msg_id=6005, guild_id=5, channel_id=81)
    await bot2.on_message(on)
    assert [s["content"] for s in on.channel.sent] == ["Checking the uptime now."]


@pytest.mark.usefixtures("_cwd")
async def test_turning_the_channel_off_mid_turn_pauses_its_notes():
    script = [
        tool_call_response(
            ("run_command", {"host": "h", "command": "uptime"}), text="Update: First step."
        ),
        tool_call_response(
            ("run_command", {"host": "h", "command": "df -h"}),
            text="Update: Second step.",
            id_prefix="b",
        ),
        text_response("All good."),
    ]
    bot, fake = _bot(script, on=False)
    bot.channel_config.set_channel_config("82", live_updates=True)
    calls = 0

    msg = _guild_message("check the server please", msg_id=6006, guild_id=5, channel_id=82)

    async def execute(tool_name, tool_input, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:  # once the first note is out, the channel is switched off
            for _ in range(50):
                if msg.channel.sent:
                    break
                await asyncio.sleep(0)
            bot.channel_config.set_channel_config("82", live_updates=False)
        return ToolResult(output="ok", tool_name=tool_name)

    bot.tool_executor.execute = AsyncMock(side_effect=execute)
    await bot.on_message(msg)
    assert [s["content"] for s in msg.channel.sent] == ["First step."]
    # The paused segment's later requests no longer carry the section.
    assert lu.LIVE_UPDATES_SECTION in fake.calls[0]["system"]
    assert lu.LIVE_UPDATES_SECTION not in fake.calls[1]["system"]


# -- turn lifecycle and resume admission ----------------------------------------


def _segments_of(bot) -> list:
    """Record every segment the hub opens."""
    hub = bot.channel_state.live_updates
    opened = []
    original = hub.open_segment

    def recording(**kwargs):
        segment = original(**kwargs)
        opened.append(segment)
        return segment

    hub.open_segment = recording
    return opened


@pytest.mark.usefixtures("_cwd")
async def test_a_cancelled_turn_closes_its_segment_without_waiting():
    bot, _fake = _bot(_note_script(), on=True)
    opened = _segments_of(bot)

    async def cancelled(_st):
        raise asyncio.CancelledError()

    bot.tool_loop._run_chat_iterations = cancelled
    msg = FakeMessage("check the server please", id=6101)
    with pytest.raises(asyncio.CancelledError):
        await bot.tool_loop.run(msg, [{"role": "user", "content": msg.content}], live_updates=True)
    assert len(opened) == 1 and opened[0]._closed is True
    assert opened[0]._summarized is True


@pytest.mark.usefixtures("_cwd")
async def test_an_escaping_error_closes_its_segment():
    bot, _fake = _bot(_note_script(), on=True)
    opened = _segments_of(bot)

    async def broken(_st):
        raise RuntimeError("iteration failure")

    bot.tool_loop._run_chat_iterations = broken
    msg = FakeMessage("check the server please", id=6102)
    with pytest.raises(RuntimeError):
        await bot.tool_loop.run(msg, [{"role": "user", "content": msg.content}], live_updates=True)
    assert len(opened) == 1 and opened[0]._closed is True


@pytest.mark.usefixtures("_cwd")
async def test_a_rejected_batch_posts_no_note():
    from src.llm.types import LLMResponse, ToolCall

    duplicate_ids = LLMResponse(
        text="Update: never runs",
        tool_calls=[
            ToolCall(id="same", name="run_command", input={"host": "h", "command": "uptime"}),
            ToolCall(id="same", name="run_command", input={"host": "h", "command": "df -h"}),
        ],
        stop_reason="tool_use",
    )
    bot, _fake = _bot([duplicate_ids, text_response("Done.")], on=True)
    opened = _segments_of(bot)
    msg = FakeMessage("check the server please", id=6103)
    await bot.on_message(msg)
    assert msg.channel.sent == []
    assert opened[0].stats["dropped_rejected_batch"] == 1


def test_without_the_override_method_the_global_setting_applies(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bot, _fake = _bot([], on=True)
    bot.tool_loop._channel_config = SimpleNamespace()  # an older manager
    assert bot.tool_loop.live_updates_enabled_for("5", "77") is True
    bot.channel_state.live_updates.close_permanently()
    assert (
        bot.tool_loop.open_live_updates(Channel(), guild_id=None, generation=None, turn_id="t")
        is None
    )


async def _suspended_turn(tmp_path, *, on: bool):
    """A real turn suspended by a capacity outage, with its resume manager."""
    from src.discord.turn_resume import TurnKey, TurnResumeManager
    from src.llm.errors import LLMCapacityError
    from src.llm.recovery import RecoveryPolicy
    from src.turn_state import TurnStateStore, TurnStatus

    def outage():
        fake.responses.append(outage)
        raise LLMCapacityError("Codex capacity: overloaded", provider="codex", model="fake-model")

    fake = FakeLLM([tool_call_response(("parse_time", {"text": "tomorrow"}))])
    bot = make_bot(fake_llm=fake, config_overrides={"discord": {"live_updates": on}})
    transport = Transport()
    bot.channel_state.live_updates.bind_transport(transport)
    store = TurnStateStore(tmp_path / "ts" / "turns.sqlite3")
    bot.tool_loop._turn_store = store
    bot.llm_gateway._recovery_policy_source = lambda: RecoveryPolicy(
        deadline_seconds=0.15, backoff_base=0.01, backoff_cap=0.02, retry_after_cap=0.05
    )
    messages = {}
    fetch_hook = []

    async def fetch(channel_id, message_id):
        for hook in fetch_hook:
            hook()
        return messages.get((channel_id, message_id))

    manager = TurnResumeManager(
        store=store,
        tool_loop=bot.tool_loop,
        llm_gateway=bot.llm_gateway,
        channel_state=bot.channel_state,
        sessions=bot.sessions,
        delivery=bot.delivery,
        permissions=bot.permissions,
        tool_catalog=bot.tool_catalog,
        get_config=lambda: bot.config,
        fetch_message=fetch,
        release_workload=lambda *_: None,
    )
    bot.tool_loop._on_turn_suspended = manager.on_turn_suspended
    fake.responses.append(outage)
    original = _guild_message("do the long thing", msg_id=6200, guild_id=5, channel_id=77)
    messages[(str(original.channel.id), str(original.id))] = original
    _text, _sent, is_error, *_ = await bot.tool_loop.run(
        original, [{"role": "user", "content": original.content}]
    )
    assert is_error is True
    assert store._conn.execute("SELECT status FROM turns").fetchone()[0] == TurnStatus.SUSPENDED
    for task in list(manager._waiters.values()):
        task.cancel()
    await asyncio.sleep(0)
    key = TurnKey("discord", str(original.channel.id), str(original.id))
    return SimpleNamespace(
        manager=manager,
        store=store,
        key=key,
        transport=transport,
        hooks=fetch_hook,
        bot=bot,
        fake=fake,
        original=original,
    )


async def test_resume_opens_a_segment_on_the_owned_attachment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    t = await _suspended_turn(tmp_path, on=True)
    rebuilt, _message, reason = await t.manager._validate_and_rebuild(
        t.key, t.store.load_resumable_sync(t.key)
    )
    assert reason is None and rebuilt._live_updates is not None
    assert rebuilt._live_updates.generation == t.transport.generation


async def test_resume_gets_no_notes_when_the_attachment_changes_during_the_fetch(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    t = await _suspended_turn(tmp_path, on=True)
    t.hooks.append(lambda: setattr(t.transport, "generation", t.transport.generation + 1))
    rebuilt, _message, reason = await t.manager._validate_and_rebuild(
        t.key, t.store.load_resumable_sync(t.key)
    )
    assert reason is None and rebuilt._live_updates is None


async def test_resume_with_the_setting_off_opens_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    t = await _suspended_turn(tmp_path, on=False)
    rebuilt, _message, reason = await t.manager._validate_and_rebuild(
        t.key, t.store.load_resumable_sync(t.key)
    )
    assert reason is None and rebuilt._live_updates is None


async def test_an_explicitly_resumed_turn_posts_through_its_own_segment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    t = await _suspended_turn(tmp_path, on=True)
    t.fake.responses.clear()
    t.fake.responses.extend(
        [
            tool_call_response(
                ("parse_time", {"text": "tomorrow"}),
                text="Update: Picking up where I left off.",
                id_prefix="r",
            ),
            text_response("Finished what I started."),
        ]
    )
    breaker = t.bot.llm_gateway.capacity_breaker_for()
    token = breaker.acquire_attempt()
    if isinstance(token, float):  # still pacing: open the probe window for the test
        breaker._opened_at = 0.0
        token = breaker.acquire_attempt()
    if not isinstance(token, float):
        breaker.attempt_succeeded(token)
    resume = FakeMessage("resume", author=t.original.author, channel=t.original.channel)
    result = await t.manager.try_explicit_resume(resume)
    assert result is not None and result[0] == "Finished what I started."
    assert [s["content"] for s in t.original.channel.sent] == [
        "Picking up where I left off."
    ]


# -- worker edge paths ------------------------------------------------------------


async def test_a_note_admitted_after_off_is_dropped_at_admission():
    _hub, segment, channel, setting, _t, _inbox = _segment()
    segment.request_started()
    segment.request_prompt("SYSTEM", has_tools=True)
    segment.stage("Update: prepared while on", steer_mark=0)
    segment.arm()
    setting.on = False
    segment.release()
    await _drain(segment)
    assert channel.sends == [] and segment.stats["dropped_paused"] == 1


async def test_backlog_dropped_when_the_attachment_changes_or_a_steer_covers_it():
    inbox = ChatTurnInbox()
    _hub, segment, channel, _s, transport, _inbox = _segment(inbox=inbox)
    channel.hold = asyncio.Event()
    _offer(segment, "Update: in flight")
    await channel.entered.wait()
    _offer(segment, "Update: queued")
    transport.generation = 2
    channel.hold.set()
    await _drain(segment)
    await _drain(segment)
    assert [s["content"] for s in channel.sends] == ["in flight"]
    assert segment.stats["dropped_transport"] == 1


async def test_a_backlog_that_is_entirely_steered_sends_nothing():
    inbox = ChatTurnInbox()
    _hub, segment, channel, _s, _t, _inbox = _segment(inbox=inbox)
    channel.hold = asyncio.Event()
    _offer(segment, "Update: in flight")
    await channel.entered.wait()
    _offer(segment, "Update: old plan one", steer_mark=0)
    _offer(segment, "Update: old plan two", steer_mark=0)
    inbox.inbox_sequence = 1
    channel.hold.set()
    await _drain(segment)
    await _drain(segment)
    assert [s["content"] for s in channel.sends] == ["in flight"]
    assert segment.stats["dropped_steered"] == 2


async def test_an_oversized_note_is_dropped_never_cut():
    _hub, segment, channel, _s, _t, _inbox = _segment()
    _offer(segment, "Update: " + "x" * 2100)
    await _drain(segment)
    assert channel.sends == [] and segment.stats["dropped_oversized"] == 1


async def test_the_combined_payload_is_scrubbed_again(monkeypatch):
    calls = []
    real = lu.scrub_response_secrets

    def scrub(text):
        calls.append(text)
        if len(calls) == 2:  # the worker's recheck of the merged payload
            raise RuntimeError("scrubber down")
        return real(text)

    _hub, segment, channel, _s, _t, _inbox = _segment()
    monkeypatch.setattr(lu, "scrub_response_secrets", scrub)
    _offer(segment, "Update: one")
    await _drain(segment)
    assert channel.sends == [] and segment.stats["dropped_scrub_failed"] == 1

    calls.clear()

    def growing(text):
        calls.append(text)
        return text if len(calls) == 1 else text * 400  # the merged payload grows

    monkeypatch.setattr(lu, "scrub_response_secrets", growing)
    _offer(segment, "Update: grows past the limit when scrubbed")
    await _drain(segment)
    assert channel.sends == [] and segment.stats["dropped_oversized"] == 1


async def test_failures_in_the_owner_surface_and_settings_fail_closed(caplog, monkeypatch):
    class Broken(Transport):
        def owns(self, generation, transition=None):
            raise RuntimeError("supervisor gone")

    hub = lu.LiveUpdateHub()
    hub.bind_transport(Broken())
    assert hub.owns(1) is False

    def raising_setting():
        raise RuntimeError("config unavailable")

    _hub, segment, _channel, _s, _t, _inbox = _segment(setting=raising_setting)
    assert segment.live() is False

    hub2, segment2, _channel2, _s2, _t2, _inbox2 = _segment()

    def boom(*_args, **_kwargs):
        raise ValueError("send start failed")

    monkeypatch.setattr(hub2, "start_send", boom)
    with caplog.at_level(logging.WARNING, logger="odin.discord"):
        _offer(segment2, "Update: one")
        await _drain(segment2)
        await asyncio.sleep(0)
    assert any("Live updates worker failed: ValueError" in r.getMessage() for r in caplog.records)


async def test_a_send_started_by_an_earlier_segment_blocks_a_queued_note():
    hub, first, channel, setting, _t, _inbox = _segment()
    later = hub.open_segment(channel=channel, generation=1, live=setting, turn_id="t2")
    later.bind(lambda: ChatTurnInbox(), asyncio.Event())
    channel.hold = asyncio.Event()
    _offer(later, "Update: queued before the earlier send started")
    hub.start_send(first, "from the earlier segment", 1)  # a payload is posted text
    await _drain(later)
    assert later.stats["dropped_earlier_segment"] == 1
    channel.hold.set()
    await _drain(first)
    assert [s["content"] for s in channel.sends] == ["from the earlier segment"]


async def test_a_resume_that_fails_to_start_closes_its_segment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    t = await _suspended_turn(tmp_path, on=True)
    rebuilt, _message, reason = await t.manager._validate_and_rebuild(
        t.key, t.store.load_resumable_sync(t.key)
    )
    assert reason is None and rebuilt._live_updates is not None

    async def failing_status(*_args, **_kwargs):
        raise RuntimeError("presence update failed")

    monkeypatch.setattr(t.bot.tool_loop._delivery, "set_status", failing_status)
    with pytest.raises(RuntimeError):
        await t.bot.tool_loop.run_resumed(rebuilt)
    assert rebuilt._live_updates._closed is True
    assert rebuilt._live_updates._summarized is True
