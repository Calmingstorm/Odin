"""Coverage for src/discord/native_tools/channel_ops.py (RFC-006 P5).

Drives the Discord-native channel-op handlers (purge / read / react / poll /
set-permission) directly on ChannelOpsTools with faked discord objects. No
gateway is touched — messages, channels, and discord.Forbidden/NotFound are all
fakes; the handlers return plain strings we assert on.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import discord
from src.discord.native_tools.channel_ops import ChannelOpsTools
from src.tools.execution_outcome import ToolFailure


def _forbidden():
    return discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "denied")  # type: ignore[arg-type]


def _not_found():
    return discord.NotFound(
        SimpleNamespace(status=404, reason="Not Found"), "missing")  # type: ignore[arg-type]


class _AsyncIter:
    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        self._it = iter(self._items)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration from None


def _hist_msg(content="hi", author="alice", bot=False, attachments=(), embeds=(),
              created_at=datetime(2026, 11, 9, 12, 0, 0, tzinfo=UTC)):
    return SimpleNamespace(
        created_at=created_at,
        author=SimpleNamespace(display_name=author, bot=bot),
        content=content, attachments=list(attachments), embeds=list(embeds),
    )


def _channel(history_msgs=None, cid=42):
    ch = MagicMock()
    ch.id = cid
    ch.purge = AsyncMock(return_value=[object(), object()])
    ch.send = AsyncMock()
    ch.fetch_message = AsyncMock()
    if history_msgs is not None:
        ch.history = lambda limit=10: _AsyncIter(history_msgs)
    return ch


def _message(channel=None, mid=7):
    msg = MagicMock()
    msg.id = mid
    msg.channel = channel or _channel()
    return msg


def _tools(get_channel=None):
    return ChannelOpsTools(
        sessions=MagicMock(),
        permissions=MagicMock(),
        get_channel=get_channel or (lambda cid: None),
    )


# --------------------------------------------------------------------------- #
# purge
# --------------------------------------------------------------------------- #
class TestPurge:
    async def test_success_resets_session(self):
        t = _tools()
        msg = _message()
        out = await t._handle_purge(msg, {"count": 5})
        assert "Deleted 2 messages" in out
        t.sessions.reset.assert_called_once_with(str(msg.channel.id))

    async def test_forbidden(self):
        t = _tools()
        msg = _message()
        msg.channel.purge = AsyncMock(side_effect=_forbidden())
        assert "don't have permission" in await t._handle_purge(msg, {})

    async def test_generic_error(self):
        t = _tools()
        msg = _message()
        msg.channel.purge = AsyncMock(side_effect=RuntimeError("boom"))
        assert "Failed to purge" in await t._handle_purge(msg, {})


# --------------------------------------------------------------------------- #
# read_channel
# --------------------------------------------------------------------------- #
class TestReadChannel:
    async def test_reads_and_formats(self):
        embed = SimpleNamespace(title="T", description="D" * 300)
        msgs = [
            _hist_msg("hello", "alice"),
            _hist_msg("", "botty", bot=True,
                      attachments=[SimpleNamespace(filename="a.png")], embeds=[embed]),
        ]
        t = _tools()
        msg = _message(channel=_channel(history_msgs=msgs))
        out = await t._handle_read_channel(msg, {"limit": 10})
        assert "2 messages read" in out
        assert "alice" in out and "[BOT]" in out
        assert "[attachment: a.png]" in out and "[embed:" in out

    async def test_each_line_carries_its_date_and_the_header_names_the_zone(self):
        """#766: lines were "[HH:MM:SS]" in UTC with no date and no zone, so
        a read spanning days could not say which day a message was sent."""
        new_york = timezone(timedelta(hours=-5))
        newest_first = [
            _hist_msg("sent on the ninth", created_at=datetime(2026, 11, 9, 2, 30, tzinfo=UTC)),
            # 23:30 on the 7th in New York is already the 8th in UTC.
            _hist_msg("late on the seventh in New York",
                      created_at=datetime(2026, 11, 7, 23, 30, tzinfo=new_york)),
            _hist_msg("just before UTC midnight",
                      created_at=datetime(2026, 11, 7, 23, 59, 59, tzinfo=UTC)),
            _hist_msg("sent on the fifth", created_at=datetime(2026, 11, 5, 2, 30, tzinfo=UTC)),
        ]
        msg = _message(channel=_channel(history_msgs=newest_first))
        out = await _tools()._handle_read_channel(msg, {"limit": 10})
        header, *lines = out.split("\n")
        assert header == (
            "[Channel history: 4 messages read. Oldest first, times in UTC. "
            "This is context for YOU — do not paste or echo these messages. "
            "Respond with your own summary, analysis, or action.]"
        )
        assert lines == [
            "[2026-11-05 02:30:00] alice: sent on the fifth",
            "[2026-11-07 23:59:59] alice: just before UTC midnight",
            "[2026-11-08 04:30:00] alice: late on the seventh in New York",
            "[2026-11-09 02:30:00] alice: sent on the ninth",
        ]

    async def test_resolve_by_channel_id(self):
        ch = _channel(history_msgs=[_hist_msg("yo")])
        t = _tools(get_channel=lambda cid: ch)
        out = await t._handle_read_channel(_message(), {"channel_id": "99"})
        assert "1 messages read" in out

    async def test_channel_id_not_found(self):
        t = _tools(get_channel=lambda cid: None)
        out = await t._handle_read_channel(_message(), {"channel_id": "99"})
        assert "not found or not accessible" in out

    async def test_no_channel_context(self):
        t = _tools()
        msg = SimpleNamespace(channel=None)
        assert "No channel context" in await t._handle_read_channel(msg, {})

    async def test_no_messages(self):
        t = _tools()
        msg = _message(channel=_channel(history_msgs=[]))
        assert "No messages found" in await t._handle_read_channel(msg, {})

    async def test_forbidden_and_error(self):
        t = _tools()
        ch = MagicMock()
        ch.history = MagicMock(side_effect=_forbidden())
        assert "Permission denied" in await t._handle_read_channel(
            SimpleNamespace(channel=ch), {})
        ch.history = MagicMock(side_effect=RuntimeError("x"))
        assert "Failed to read channel" in await t._handle_read_channel(
            SimpleNamespace(channel=ch), {})


# --------------------------------------------------------------------------- #
# add_reaction
# --------------------------------------------------------------------------- #
class TestAddReaction:
    async def test_missing_emoji(self):
        assert "'emoji' is required" in await _tools()._handle_add_reaction(_message(), {})

    async def test_success_resolves_this(self):
        t = _tools()
        msg = _message()
        target = MagicMock()
        target.add_reaction = AsyncMock()
        msg.channel.fetch_message = AsyncMock(return_value=target)
        out = await t._handle_add_reaction(msg, {"emoji": "👍", "message_id": "this"})
        assert out == "Reaction added."
        msg.channel.fetch_message.assert_awaited_once_with(int(msg.id))

    async def test_not_found_forbidden_error(self):
        t = _tools()
        msg = _message()
        msg.channel.fetch_message = AsyncMock(side_effect=_not_found())
        assert "not found" in await t._handle_add_reaction(msg, {"emoji": "x", "message_id": "5"})
        msg.channel.fetch_message = AsyncMock(side_effect=_forbidden())
        assert "Permission denied" in await t._handle_add_reaction(
            msg, {"emoji": "x", "message_id": "5"})
        msg.channel.fetch_message = AsyncMock(side_effect=RuntimeError("e"))
        assert "Failed to add reaction" in await t._handle_add_reaction(
            msg, {"emoji": "x", "message_id": "5"})


# --------------------------------------------------------------------------- #
# create_poll
# --------------------------------------------------------------------------- #
class TestCreatePoll:
    async def test_validation(self):
        t = _tools()
        assert "required" in await t._handle_create_poll(_message(), {"question": "q"})
        assert "maximum of 10" in await t._handle_create_poll(
            _message(), {"question": "q", "options": [str(i) for i in range(11)]})

    @pytest.mark.parametrize("asked,hours", [
        (5, 5), (168, 168), (336, 336), (768, 768),
        (0, 24),  # a placeholder for "not given", as null and "" are
        (24.0, 24),
    ])
    async def test_stays_open_as_long_as_asked_and_says_when_it_closes(self, asked, hours):
        """#899: anything over 7 days was cut to 7 and reported as created."""
        t = _tools()
        msg = _message()
        before = datetime.now(UTC)
        out = await t._handle_create_poll(
            msg, {"question": "Pick", "options": ["a", "b"], "duration_hours": asked})
        after = datetime.now(UTC)
        poll = msg.channel.send.await_args.kwargs["poll"]
        assert poll._to_dict()["duration"] == hours  # what Discord is sent
        closes = datetime.strptime(out, "Poll created. It closes %Y-%m-%d %H:%M UTC.")
        closes = closes.replace(tzinfo=UTC)
        length = timedelta(hours=hours)
        assert before + length - timedelta(minutes=1) < closes <= after + length

    @pytest.mark.parametrize("asked", [768.5, 0.5, 1.9])
    async def test_a_part_of_an_hour_is_refused_not_cut_off(self, asked):
        msg = _message()
        out = await _tools()._handle_create_poll(
            msg, {"question": "Pick", "options": ["a", "b"], "duration_hours": asked})
        assert isinstance(out, ToolFailure)
        assert out == "duration_hours must be a whole number. No poll was posted."
        msg.channel.send.assert_not_awaited()

    @pytest.mark.parametrize("asked", [769, 100_000, -3])
    async def test_a_length_discord_does_not_allow_is_refused_with_the_limit(self, asked):
        msg = _message()
        out = await _tools()._handle_create_poll(
            msg, {"question": "Pick", "options": ["a", "b"], "duration_hours": asked})
        assert isinstance(out, ToolFailure)
        assert out == "duration_hours must be from 1 to 768 (32 days). No poll was posted."
        msg.channel.send.assert_not_awaited()

    async def test_send_error(self):
        t = _tools()
        msg = _message()
        msg.channel.send = AsyncMock(side_effect=RuntimeError("nope"))
        assert "Failed to create poll" in await t._handle_create_poll(
            msg, {"question": "q", "options": ["a"]})


# --------------------------------------------------------------------------- #
# set_permission
# --------------------------------------------------------------------------- #
class TestSetPermission:
    async def test_denied_for_non_admin(self):
        t = _tools()
        t.permissions.is_admin.return_value = False
        assert "Permission denied" in await t._handle_set_permission(
            "u1", {"user_id": "u2", "tier": "user"})

    async def test_success(self):
        t = _tools()
        t.permissions.is_admin.return_value = True
        t.permissions.async_set_tier = AsyncMock()
        out = await t._handle_set_permission("admin", {"user_id": "u2", "tier": "admin"})
        assert "set to **admin**" in out

    async def test_invalid_tier(self):
        t = _tools()
        t.permissions.is_admin.return_value = True
        t.permissions.async_set_tier = AsyncMock(side_effect=ValueError("bad tier"))
        assert "bad tier" in await t._handle_set_permission(
            "admin", {"user_id": "u2", "tier": "nope"})

    async def test_corrupt_store_is_reported_without_mutation(self):
        from src.json_store import StoreCorruptError

        t = _tools()
        t.permissions.is_admin.return_value = True
        t.permissions.async_set_tier = AsyncMock(side_effect=StoreCorruptError("bad store"))
        output = await t._handle_set_permission(
            "admin", {"user_id": "u2", "tier": "guest"}
        )
        assert "corrupt" in output.lower()
