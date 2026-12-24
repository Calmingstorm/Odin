"""Channel-operation native tool handlers (RFC-001 Phase 5b).

Verbatim moves from OdinBot: purge, read_channel, add_reaction,
create_poll, set_permission. ``get_channel`` is the bot's bound method
(stable for the process lifetime — discord.py resolves live gateway state
internally).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import discord

from ...json_store import StoreCorruptError
from ...llm.secret_scrubber import scrub_output_secrets
from ...odin_log import get_logger
from ...sessions.reply_files import owns_reply_channel
from ...tools.execution_outcome import ToolFailure
from ...tools.input_defaults import default_if_empty, int_or_default
from ..reply_context import message_snapshots
from ..response_guards import scrub_response_secrets

log = get_logger("discord")

_STORED_HISTORY_NOTICE = (
    "This is not live channel history or a full record of tool calls and progress. It may "
    "include the unsaved current request; the reply in progress is not stored yet."
)
_COMPACTED_NOTICE = (
    " Older messages were compacted into a summary, which is not reproduced here."
)
_CONTEXT_ONLY = (
    " This is context for YOU — do not paste or echo these messages. "
    "Respond with your own summary, analysis, or action."
)
# A channel as Discord writes it inside a message.
_CHANNEL_MENTION = re.compile(r"<#(\d+)>")
# Discord keeps a poll open for at most 32 days.
_MAX_POLL_HOURS = 32 * 24


def _requested_channel(value) -> str:
    """The channel a call names, as a number or a name; "" for the current one."""
    requested = str(default_if_empty(value, "")).strip()
    mention = _CHANNEL_MENTION.fullmatch(requested)
    return mention.group(1) if mention else requested


async def _can_read(channel) -> bool:
    """Whether Odin may read this channel's messages. discord.py lists hidden ones too."""
    me = channel.guild.me
    try:
        may = channel.permissions_for(me)
    except discord.ClientException:  # a thread whose channel is gone
        return False
    if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) and not may.connect:
        return False
    if not (may.view_channel and may.read_message_history):
        return False
    if isinstance(channel, discord.Thread) and channel.is_private() and not may.manage_threads:
        # Only its members read it. discord.py also lists threads that Odin was removed
        # from, so Discord is asked. Any other error than these two is no answer.
        try:
            await channel.fetch_member(me.id)
        except (discord.Forbidden, discord.NotFound):
            return False
    return True


async def _channels_named(current, name: str) -> list:
    """The channels with this name that Odin can read on the current one's server.

    Upper and lower case are alike, and "#general" is also a way to write "general". A text
    channel goes before all others: a new server has a text channel "general" and a voice
    channel "General". The current channel counts too if it has the name, so that no other
    is read in its place.
    """
    literal = name.strip().casefold()
    wanted = {literal, literal.removeprefix("#").strip()}
    guild = getattr(current, "guild", None)

    async def readable(*kinds: str) -> list:
        return [ch for kind in kinds for ch in getattr(guild, kind, ())
                if ch.name.casefold() in wanted and await _can_read(ch)]

    named = (await readable("text_channels")
             or await readable("voice_channels", "stage_channels", "threads"))
    own_name = getattr(current, "name", None)
    if own_name and own_name.casefold() in wanted and current not in named:
        named.append(current)
    return named


def _current_channel_note(requested: str, named: list, current) -> str:
    """Says that a read is of the current channel, not of the one that was named (#892)."""
    name = getattr(current, "name", None)
    here = "the current channel" + (f", #{name}" if name else "")
    if not named:
        # A forum or a category can have the name, but holds no messages itself.
        return f"[No readable channel here is named '{requested}', so this is {here}.]\n"
    places = []
    for ch in named[:10]:
        parent = ch.parent if isinstance(ch, discord.Thread) else getattr(ch, "category", None)
        places.append(ch.mention + (f" in {parent}" if parent else ""))
    return (
        f"[{len(named)} channels here are named '{requested}': {', '.join(places)}. To read one "
        f"of them, pass its number. This is {here}.]\n"
    )


def _stored_record_line(record, attachments=()) -> str:
    """One stored session message, with its stored role and identity."""
    stamp = getattr(record, "timestamp", None)
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        try:
            when = datetime.fromtimestamp(stamp, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            when = "unknown time"
    else:
        when = "unknown time"
    role = getattr(record, "role", "")
    if role == "assistant":
        author = "Odin [BOT]"
    elif role == "post":  # posted after its turn, by a loop or a background task
        author = "Odin [BOT] (later post)"
    elif role == "user":
        user_id = getattr(record, "user_id", None)
        author = f"user {user_id}" if user_id else "user"
    else:
        author = str(role or "unknown")
    content = getattr(record, "content", "")
    if not isinstance(content, str):
        body = "(non-text content omitted)"
    else:
        body = content or " ".join(f"[attachment: {f['filename']}]" for f in attachments)
        body = body or "(empty message)"
    return f"[{when}] {author}: {body}"


def _readable_parts(source, *, fields: bool = False) -> list[str]:
    """A message's (or a forwarded snapshot's) text, attachments and embeds.

    ``fields`` adds the embeds' fields, which can be all that a forwarded alert has.
    """
    parts = [source.content] if source.content else []
    for att in source.attachments:
        parts.append(f"[attachment: {att.filename}]")
    for embed in source.embeds:
        embed_parts = []
        if embed.title:
            embed_parts.append(f"title: {embed.title}")
        if embed.description:
            embed_parts.append(embed.description[:200])
        if fields:
            embed_parts += [f"{field.name}: {field.value}"[:200] for field in embed.fields]
        if embed_parts:
            parts.append(f"[embed: {'; '.join(embed_parts)}]")
    return parts


class ChannelOpsTools:
    def __init__(self, *, sessions, permissions, get_channel: Callable) -> None:
        self.sessions = sessions
        self.permissions = permissions
        self.get_channel = get_channel

    async def _handle_purge(self, message, inp: dict) -> str:
        """Delete recent messages in the channel."""
        try:
            count = min(int_or_default(inp.get("count"), 100), 500)
        except ValueError:
            return ToolFailure("count must be a whole number.")
        try:
            deleted = await message.channel.purge(limit=count)
            self.sessions.reset(str(message.channel.id))
            return f"Deleted {len(deleted)} messages and reset conversation history."
        except discord.Forbidden:
            return ToolFailure("I don't have permission to delete messages in this channel.")
        except Exception as e:
            return ToolFailure(f"Failed to purge messages: {e}")

    async def _handle_read_channel(self, message, inp: dict) -> str:
        """Read recent messages from a Discord channel.

        Returns formatted channel history including messages from all users
        and bots — not just the bot's own session history. ``channel_id`` is
        a channel's number, its mention or its name on this server. A web or
        API chat has no Discord history: there, omitting ``channel_id`` (or
        naming this chat) reads this chat's stored session instead, and
        nothing else ever reads a stored session.
        """
        requested = _requested_channel(inp.get("channel_id"))
        current = getattr(message, "channel", None)
        if current is not None and getattr(current, "reads_stored_session", False) is True:
            if not requested or requested == str(current.id):
                return await self._read_stored_session(current, inp.get("limit"))
            if not requested.isdigit():
                return ToolFailure(
                    f"Channel {requested} not found. In this chat, omit channel_id to read "
                    "this conversation, or pass a Discord channel's numeric ID."
                )
        try:
            limit = min(int_or_default(inp.get("limit"), 10), 100)
        except ValueError:
            return ToolFailure("limit must be a whole number.")

        note = ""
        if requested.isdigit():
            channel = self.get_channel(int(requested))
            if not channel:
                return ToolFailure(f"Channel {requested} not found or not accessible.")
        else:
            channel = current
            if not channel:
                return ToolFailure("No channel context available.")
            if requested:
                try:
                    named = await _channels_named(channel, requested)
                except Exception:
                    # The error can name a private thread that Odin is not in.
                    log.warning("Could not look up a channel by its name", exc_info=True)
                    return ToolFailure(
                        "Could not look up the channel by its name, so none was read. "
                        "Try again, or pass its number."
                    )
                # A name that fits no channel, or several, reads the current one and says so.
                if len(named) == 1:
                    channel = named[0]
                else:
                    note = _current_channel_note(requested, named, channel)

        try:
            messages = []
            async for msg in channel.history(limit=limit):
                # Timestamp, in UTC whatever zone the value carries. A read
                # can span days, so each line carries its date (#766).
                ts = msg.created_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
                # Author
                author = (
                    msg.author.display_name
                    if hasattr(msg.author, "display_name")
                    else str(msg.author)
                )
                is_bot = getattr(msg.author, "bot", False)
                bot_tag = " [BOT]" if is_bot else ""
                parts = _readable_parts(msg)
                # A forwarded message keeps all of it in its snapshots (#897).
                for snapshot in message_snapshots(msg):
                    carried = " ".join(_readable_parts(snapshot, fields=True))
                    parts.append(f"[forwarded] {carried or '(nothing readable)'}")

                body = " ".join(parts) if parts else "(empty message)"
                messages.append(f"[{ts}] {author}{bot_tag}: {body}")

            if not messages:
                return note + "No messages found in channel."

            # Reverse so oldest is first (channel.history returns newest first)
            messages.reverse()
            result = "\n".join(messages)

            # Scrub secrets
            result = scrub_output_secrets(result)

            # Prefix with instruction — these messages are context, not output
            return (
                f"{note}[Channel history: {len(messages)} messages read. "
                "Oldest first, times in UTC. "
                "This is context for YOU — do not paste or echo these messages. "
                "Respond with your own summary, analysis, or action.]\n" + result
            )

        except discord.Forbidden:
            return ToolFailure("Permission denied — cannot read this channel.")
        except Exception as e:
            return ToolFailure(f"Failed to read channel: {e}")

    async def _read_stored_session(self, channel, raw_limit) -> str:
        """This web or API chat's stored session: the newest records, oldest first.

        Read-only: a session is looked up, never created, restored, pruned or
        saved, and the records are copied before anything else happens.
        Summaries are announced, never reproduced.
        """
        limit = default_if_empty(raw_limit, 10)
        if isinstance(limit, bool):
            return ToolFailure("limit must be a whole number from 1 to 100.")
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            return ToolFailure("limit must be a whole number from 1 to 100.")
        limit = 10 if limit == 0 else max(1, min(limit, 100))
        try:
            session = self.sessions.get(str(channel.id))
            if session is None:
                return (
                    "This chat has no stored session in memory (it may have expired or "
                    "been reset), so no history was read."
                )
            # Later posts read like posts in a Discord channel's history.
            records = sorted(
                [*session.messages, *getattr(session, "posts", [])],
                key=lambda record: getattr(record, "timestamp", 0) or 0,
            )[-limit:]
            compacted = session.has_summary
        except Exception as e:
            return ToolFailure(f"Stored history for this chat is unavailable: {e}")
        notice = _COMPACTED_NOTICE if compacted else ""
        if not records:
            return scrub_output_secrets(
                "[Stored session: no messages are stored in this chat's conversation yet."
                f"{notice}]"
            )
        owner = getattr(channel, "owner_id", None)
        files = {}
        if (getattr(channel, "keeps_later_files", False) is True and session.source == "web"
                and owns_reply_channel(owner, str(channel.id))
                and any(r.role == "post" and r.message_id and not r.content for r in records)):
            files = await asyncio.to_thread(
                self.sessions.reply_files.descriptors, owner, str(channel.id),
            )
            if self.sessions.get(str(channel.id)) is not session:
                return "This chat was reset while reading its stored history. No history was read."
        lines = "\n".join(_stored_record_line(
            record, files.get(record.message_id, ()) if record.role == "post" else (),
        ) for record in records)
        return scrub_output_secrets(
            f"[Stored session: {len(records)} message(s) from this chat's saved "
            f"conversation, oldest first, times in UTC. {_STORED_HISTORY_NOTICE}{notice}"
            f"{_CONTEXT_ONLY}]\n{lines}"
        )

    async def _handle_add_reaction(self, message, inp: dict) -> str:
        """Add an emoji reaction to a message."""
        message_id = inp.get("message_id")
        emoji = inp.get("emoji")
        if not emoji:
            return ToolFailure("'emoji' is required.")
        # Resolve "this"/"current"/empty to the triggering message
        if not message_id or str(message_id).lower() in ("this", "current", "self"):
            message_id = str(message.id)
        try:
            msg = await message.channel.fetch_message(int(message_id))
            await msg.add_reaction(emoji)
            return "Reaction added."
        except discord.NotFound:
            return ToolFailure(f"Message {message_id} not found in this channel.")
        except discord.Forbidden:
            return ToolFailure("Permission denied to add reaction.")
        except Exception as e:
            return ToolFailure(f"Failed to add reaction: {e}")

    async def _handle_create_poll(self, message, inp: dict) -> str:
        """Create a Discord native poll in the current channel."""
        question = inp.get("question")
        options = inp.get("options", [])
        if not question or not options:
            return ToolFailure("Both 'question' and 'options' are required.")
        if len(options) > 10:
            return ToolFailure("Discord polls support a maximum of 10 options.")
        # Scrub secrets from poll content before sending to Discord
        question = scrub_response_secrets(str(question))
        options = [scrub_response_secrets(str(opt)) for opt in options]
        hours = inp.get("duration_hours")
        try:
            if isinstance(hours, float) and not hours.is_integer():
                raise ValueError
            # Models fill an optional field with 0 as well as with nothing.
            duration_hours = int_or_default(hours, 24) or 24
        except ValueError:
            return ToolFailure("duration_hours must be a whole number. No poll was posted.")
        if not 1 <= duration_hours <= _MAX_POLL_HOURS:
            return ToolFailure(
                f"duration_hours must be from 1 to {_MAX_POLL_HOURS} (32 days). No poll was posted."
            )
        multiple = inp.get("multiple", False)
        try:
            poll = discord.Poll(
                question=question,
                duration=timedelta(hours=duration_hours),
                multiple=multiple,
            )
            for opt in options:
                poll.add_answer(text=opt)
            await message.channel.send(poll=poll)
            closes = datetime.now(UTC) + timedelta(hours=duration_hours)
            return f"Poll created. It closes {closes:%Y-%m-%d %H:%M} UTC."
        except Exception as e:
            return ToolFailure(f"Failed to create poll: {e}")

    async def _handle_set_permission(self, caller_id: str, inp: dict) -> str:
        """Set a user's permission tier. Only admins can call this."""
        if not self.permissions.is_admin(caller_id):
            return ToolFailure("Permission denied. Only admins can change permission tiers.")
        target_user_id = inp["user_id"]
        tier = inp["tier"]
        try:
            await self.permissions.async_set_tier(target_user_id, tier)
        except ValueError as e:
            return ToolFailure(str(e))
        except StoreCorruptError:
            return ToolFailure("Permission store is corrupt; refusing to modify it.")
        return f"Permission tier for user {target_user_id} set to **{tier}**."
