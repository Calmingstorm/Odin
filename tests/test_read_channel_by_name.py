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
ODIN = {"id": "7", "username": "odin", "discriminator": "0", "avatar": None, "global_name": None}
MAY = discord.Permissions(view_channel=True, read_message_history=True, connect=True)
# discord.py reads a message's time from its id.
MESSAGE_ID = discord.utils.time_snowflake(datetime(2026, 12, 23, 20, 0, tzinfo=UTC))


def _channel(cid, name, kind=0, parent=None):
    return {"id": str(cid), "name": name, "type": kind, "position": cid, "nsfw": False,
            "parent_id": parent and str(parent), "permission_overwrites": [],
            "bitrate": 64000, "user_limit": 0}


def _thread(cid, name, parent, kind=11, **more):
    return {"id": str(cid), "type": kind, "name": name, "parent_id": str(parent), "owner_id": "9",
            "message_count": 1, "member_count": 1, "thread_metadata": {
                "archived": False, "auto_archive_duration": 60, "locked": False,
                "archive_timestamp": "2026-12-01T00:00:00+00:00"}, **more}


def _said(cid):
    return f"[2026-12-23 20:00:00] sam: said in {cid}"


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bot = make_bot(fake_llm=FakeLLM([]))
    state = bot._connection
    state.user = discord.ClientUser(state=state, data=ODIN)
    everyone = {"id": "11", "name": "@everyone", "permissions": str(MAY.value), "position": 0,
                "color": 0, "hoist": False, "managed": False, "mentionable": False}
    guild = discord.Guild(state=state, data={
        "id": "11", "name": "home", "member_count": 2, "roles": [everyone],
        "members": [{"user": ODIN, "roles": [], "joined_at": "2026-01-01T00:00:00+00:00",
                     "deaf": False, "mute": False, "flags": 0}],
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

    def deny(channel_id, **rights):
        bot.get_channel(channel_id)._fill_overwrites({"permission_overwrites": [
            {"id": "11", "type": 0, "allow": "0",
             "deny": str(discord.Permissions(**rights).value)}]})

    return SimpleNamespace(bot=bot, state=state, guild=guild, read=read, deny=deny)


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


@pytest.mark.parametrize("at,called", [(1, "#random"), (6, "#help")])
async def test_a_name_that_fits_several_channels_lists_them(server, at, called):
    assert await server.read("help", at=at) == (
        "[2 channels here are named 'help': <#5> in Sales, <#6> in Support. To read one of "
        f"them, pass its number. This is the current channel, {called}.]\n" + HEADER + _said(at))


async def test_the_current_channels_own_name_never_reads_another_one(server):
    # The text channel "general" goes first, but this was asked in the voice channel "General".
    assert await server.read("General", at=4) == (
        "[2 channels here are named 'General': <#3> in Sales, <#4>. To read one of them, pass "
        "its number. This is the current channel, #General.]\n" + HEADER + _said(4))
    assert await server.read("random") == HEADER + _said(1)


async def test_a_title_that_begins_with_a_number_sign(server):
    """"#general" is the text channel "general", and here also the title of a thread."""
    server.state.parse_thread_list_sync({"guild_id": "11", "members": [], "threads": [
        _thread(23, "#general", 5), _thread(24, "#931 Release", 5), _thread(25, "931 release", 6)]})
    assert await server.read("#general") == HEADER + _said(3)
    assert await server.read("#general", at=23) == (
        "[2 channels here are named '#general': <#3> in Sales, <#23> in help. To read one of "
        "them, pass its number. This is the current channel, ##general.]\n" + HEADER + _said(23))
    for at, called in ((24, "##931 Release"), (1, "#random")):
        assert await server.read("#931 Release", at=at) == (
            "[2 channels here are named '#931 Release': <#24> in help, <#25> in help. To read one "
            f"of them, pass its number. This is the current channel, {called}.]\n"
            + HEADER + _said(at))
    assert await server.read("931 Release") == HEADER + _said(25)


async def test_two_channels_that_are_no_text_channels_are_both_listed(server):
    """Only a text channel goes first. Of the others none is read in place of another."""
    server.guild._add_channel(discord.StageChannel(
        guild=server.guild, state=server.state, data=_channel(31, "Lounge", 13)))
    server.guild._add_thread(discord.Thread(
        guild=server.guild, state=server.state, data=_thread(32, "lounge", 5, kind=12)))
    server.state.http.get_thread_member = AsyncMock(return_value=JOINED)
    for places in ("<#7>, <#31>, <#32> in help", "<#7>, <#31>"):
        assert await server.read("Lounge") == (
            f"[{places.count('<')} channels here are named 'Lounge': {places}. To read one of "
            "them, pass its number. This is the current channel, #random.]\n"
            + HEADER + _said(1))
        server.state.http.get_thread_member.side_effect = discord.Forbidden(
            MagicMock(status=403, reason="Forbidden"), "Missing Access")
    server.deny(31, connect=True)
    assert await server.read("Lounge") == HEADER + _said(7)


@pytest.mark.parametrize("rights", [{"view_channel": True}, {"read_message_history": True}])
async def test_a_channel_that_odin_cannot_read_does_not_count_and_is_not_named(server, rights):
    """discord.py lists the hidden channels of a server too."""
    server.deny(6, **rights)
    assert await server.read("help") == HEADER + _said(5)
    server.deny(5, **rights)
    assert await server.read("help") == (
        "[No readable channel here is named 'help', so this is the current channel, #random.]\n"
        + HEADER + _said(1))
    server.deny(7, connect=True)  # Discord gives a voice channel's text only to who may join it
    assert (await server.read("lounge")).startswith("[No readable channel here is named 'lounge'")


JOINED = {"id": "18", "user_id": "7", "join_timestamp": "2026-12-01T00:00:00+00:00", "flags": 0}


async def test_a_private_thread_counts_only_while_odin_is_in_it(server):
    """discord.py's own list is behind: it keeps a thread after Odin's removal from it, and
    after a new connection it does not know which ones he is in. So Discord is asked."""
    asked, answer = [], JOINED

    async def get_thread_member(thread_id, user_id):
        asked.append((thread_id, user_id))
        if isinstance(answer, Exception):
            raise answer
        return answer

    server.state.http.get_thread_member = get_thread_member
    threads = [_thread(18, "project", 5, kind=12), _thread(19, "Project", 6)]
    server.state.parse_thread_list_sync({
        "guild_id": "11", "threads": threads, "members": [JOINED]})
    thread = server.guild.get_thread(18)
    assert thread.me is None  # though the sync says that he is a member
    assert await server.read("project") == (
        "[2 channels here are named 'project': <#18> in help, <#19> in help. To read one of "
        "them, pass its number. This is the current channel, #random.]\n" + HEADER + _said(1))
    assert asked == [(18, 7)]  # nothing is asked about a public one

    # Without an answer nobody knows which channel is meant: none is read, and the thread
    # is not given away.
    for answer in (
        discord.DiscordServerError(MagicMock(status=503, reason="Service Unavailable"), ""),
        TimeoutError("Connection timeout to host https://discord.com/api/v10/channels/18/thread"),
    ):
        failed = await server.read("project")
        assert isinstance(failed, ToolFailure)
        assert failed == ("Could not look up the channel by its name, so none was read. "
                          "Try again, or pass its number.")

    server.state.parse_thread_members_update({
        "guild_id": "11", "id": "18", "member_count": 1, "added_members": [JOINED]})
    server.state.parse_thread_members_update({
        "guild_id": "11", "id": "18", "member_count": 0, "removed_member_ids": ["7"]})
    answer = discord.Forbidden(MagicMock(status=403, reason="Forbidden"),
                               {"code": 50001, "message": "Missing Access"})
    assert server.guild.get_thread(18) is thread and thread.me is not None  # it still lists him
    assert await server.read("project") == HEADER + _said(19)

    server.state.parse_thread_delete({"guild_id": "11", "id": "19", "parent_id": "6", "type": 11})
    assert (await server.read("project")).startswith("[No readable channel here is named 'project'")


async def test_a_thread_whose_channel_is_gone_does_not_count(server):
    server.guild._add_thread(discord.Thread(
        guild=server.guild, state=server.state, data=_thread(18, "project", 99)))
    assert (await server.read("project")).startswith("[No readable channel here is named 'project'")


async def test_who_may_manage_threads_reads_private_ones_without_being_in_them(server):
    rights = discord.Permissions(MAY.value, manage_threads=True)
    server.guild.default_role._permissions = rights.value
    server.state.http.get_thread_member = AsyncMock(side_effect=AssertionError("not needed"))
    server.guild._add_thread(discord.Thread(
        guild=server.guild, state=server.state, data=_thread(18, "project", 5, kind=12)))
    assert await server.read("project") == HEADER + _said(18)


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
    assert (await server.read("#", at=dm)).startswith("[No readable channel here is named '#'")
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
