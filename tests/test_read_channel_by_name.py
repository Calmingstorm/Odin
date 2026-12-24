"""#892: read_channel reads the channel that was asked for, by number, mention or name.

The server, its channels and their messages are real discord.py objects built from
gateway payloads; only Discord's message-history request is answered here.
"""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import discord
from src.discord.native_tools.channel_ops import ChannelOpsTools
from src.tools.execution_outcome import ToolFailure
from src.tools.registry import TOOLS
from tests.fakes import FakeLLM, make_bot

HEADER = (
    "[Channel history: 1 messages read. Oldest first, times in UTC. "
    "This is context for YOU — do not paste or echo these messages. "
    "Respond with your own summary, analysis, or action.]\n"
)
SAM = {"id": "9", "username": "sam", "discriminator": "0", "avatar": None, "global_name": "sam"}
# discord.py reads a message's time from its id.
MESSAGE_ID = discord.utils.time_snowflake(datetime(2026, 12, 23, 20, 0, tzinfo=UTC))


def _channel(cid, name, kind=0, parent=None):
    return {"id": str(cid), "name": name, "type": kind, "position": cid, "nsfw": False,
            "parent_id": parent and str(parent), "permission_overwrites": [],
            "bitrate": 64000, "user_limit": 0}


def _thread(cid, name, parent):
    return {"id": str(cid), "type": 11, "name": name, "parent_id": str(parent), "owner_id": "9",
            "message_count": 1, "member_count": 1, "thread_metadata": {
                "archived": False, "auto_archive_duration": 60, "locked": False,
                "archive_timestamp": "2026-12-01T00:00:00+00:00"}}


def _said(cid):
    return f"[2026-12-23 20:00:00] sam: said in {cid}"


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bot = make_bot(fake_llm=FakeLLM([]))
    state = bot._connection
    guild = discord.Guild(state=state, data={
        "id": "11", "name": "home", "member_count": 2,
        "channels": [
            _channel(20, "Sales", 4), _channel(21, "Support", 4),
            _channel(1, "random"), _channel(2, "announcements", 5),
            _channel(3, "general", 0, 20), _channel(4, "General", 2),
            _channel(5, "help", 0, 20), _channel(6, "help", 0, 21), _channel(7, "Lounge", 2),
        ],
        "threads": [_thread(8, "Release notes", 5)],
    })
    state._add_guild(guild)
    elsewhere = discord.Guild(state=state, data={
        "id": "12", "name": "other", "member_count": 2, "channels": [_channel(30, "plans")]})
    state._add_guild(elsewhere)

    async def logs_from(channel_id, limit, **_):
        return [{"id": str(MESSAGE_ID), "channel_id": str(channel_id), "author": SAM,
                 "content": f"said in {channel_id}", "timestamp": "2026-12-23T20:00:00+00:00",
                 "edited_timestamp": None, "tts": False, "mention_everyone": False,
                 "mentions": [], "mention_roles": [], "attachments": [], "embeds": [],
                 "pinned": False, "type": 0}]

    state.http.logs_from = logs_from
    tools = ChannelOpsTools(sessions=MagicMock(), permissions=MagicMock(),
                            get_channel=bot.get_channel)

    async def read(channel_id, *, at=1):
        current = at if not isinstance(at, int) else bot.get_channel(at)
        inp = {} if channel_id is ... else {"channel_id": channel_id}
        return await tools._handle_read_channel(SimpleNamespace(channel=current), inp)

    return SimpleNamespace(bot=bot, state=state, guild=guild, read=read)


@pytest.mark.parametrize("channel_id", [..., None, "", "  "])
async def test_no_channel_reads_the_current_one_exactly_as_before(server, channel_id):
    assert await server.read(channel_id) == HEADER + _said(1)


@pytest.mark.parametrize("channel_id", ["2", "<#2>", " <#2> ", "announcements", "#announcements",
                                        "Announcements"])
async def test_number_mention_and_name_read_the_channel_that_was_asked_for(server, channel_id):
    assert await server.read(channel_id) == HEADER + _said(2)


@pytest.mark.parametrize("name,read", [
    ("general", 3),        # every new server has a text "general" and a voice "General"
    ("lounge", 7),         # a voice channel's own text chat
    ("release notes", 8),  # an open thread
])
async def test_a_name_finds_text_channels_first_then_the_others(server, name, read):
    assert await server.read(name) == HEADER + _said(read)


@pytest.mark.parametrize("name", ["anouncements", "Sales"])  # "Sales" is a category
async def test_a_name_that_fits_nothing_reads_the_current_channel_and_says_so(server, name):
    assert await server.read(name) == (
        f"[No readable channel here is named '{name}', so this is the current channel, "
        "#random.]\n" + HEADER + _said(1))


async def test_a_name_of_another_server_is_not_searched(server):
    out = await server.read("plans")
    assert out.startswith("[No readable channel here is named 'plans'") and _said(1) in out
    assert await server.read("30") == HEADER + _said(30)  # its number still works


async def test_a_name_that_fits_several_channels_lists_them(server):
    assert await server.read("help") == (
        "[2 channels here are named 'help': <#5> in Sales, <#6> in Support. To read one of "
        "them, pass its number. This is the current channel, #random.]\n" + HEADER + _said(1))
    # Asked from one of them, that one is meant.
    assert await server.read("help", at=6) == HEADER + _said(6)


@pytest.mark.parametrize("channel_id", ["999", "<#999>"])
async def test_a_channel_odin_cannot_see_is_an_error_not_the_current_channel(server, channel_id):
    out = await server.read(channel_id)
    assert isinstance(out, ToolFailure)
    assert out == "Channel 999 not found or not accessible."


async def test_a_direct_message_has_no_channels_to_name(server):
    dm = discord.DMChannel(me=server.state.user or MagicMock(), state=server.state, data={
        "id": "55", "type": 1, "recipients": [SAM]})
    assert await server.read("random", at=dm) == (
        "[No readable channel here is named 'random', so this is the current channel.]\n"
        + HEADER + _said(55))
    assert await server.read("<#2>", at=dm) == HEADER + _said(2)


async def test_an_empty_current_channel_still_says_which_one_was_read(server):
    server.state.http.logs_from = AsyncMock(return_value=[])
    assert await server.read("nowhere") == (
        "[No readable channel here is named 'nowhere', so this is the current channel, "
        "#random.]\nNo messages found in channel.")
    assert await server.read(...) == "No messages found in channel."


async def test_a_web_chat_takes_a_mention_but_no_name(server):
    chat = SimpleNamespace(id="Admin", reads_stored_session=True, guild=None)
    assert await server.read("<#2>", at=chat) == HEADER + _said(2)
    out = await server.read("announcements", at=chat)
    assert isinstance(out, ToolFailure) and "pass a Discord channel's numeric ID" in out


def test_the_tool_text_says_how_to_read_another_channel():
    tool = next(t for t in TOOLS if t["name"] == "read_channel")
    assert (
        "Leave channel_id empty to read the channel the message came from. To read another "
        "channel, pass the number from its mention (<#123>) or its name."
    ) in tool["description"]
    assert "Do NOT pass channel_id" not in tool["description"]
