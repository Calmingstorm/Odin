"""Native tool handlers for OpenAI Sound: generate_audio and audio_library.

``src/tools/sound`` orders and keeps the clips; this layer reads the tool's
fields, posts files in a size the chat takes, and words the results.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

from discord.utils import DEFAULT_FILE_SIZE_LIMIT_BYTES

import discord

from ...async_utils import to_thread_settled
from ...audio.encode import wav_to_mp3
from ...odin_log import get_logger
from ...sessions.reply_files import MAX_FILE_BYTES as WEB_FILE_BYTES
from ...tools.execution_outcome import ToolFailure
from ...tools.result_validator import ToolResult
from ...tools.sound import (
    KEEP_DAYS,
    Clip,
    Order,
    SoundError,
    SoundStudio,
    file_name,
    find_voices,
)
from .media import _UNDELIVERABLE_FILE, _can_deliver_files, _DeliveryError, _send_file

log = get_logger("discord")

_VOICES_SHOWN = 15
_CLIPS_SHOWN = 25


def _text(inp: dict, name: str) -> str:
    value = inp.get(name)
    return value.strip() if isinstance(value, str) else ""


def _size_limit(channel) -> int:
    """The largest file this chat takes."""
    if callable(getattr(type(channel), "can_deliver_files", None)):
        return WEB_FILE_BYTES
    limit = getattr(getattr(channel, "guild", None), "filesize_limit", None)
    return limit if isinstance(limit, int) else DEFAULT_FILE_SIZE_LIMIT_BYTES


def _page(rows: list, after: str, size: int) -> tuple[list, int]:
    """(the rows from ``after`` on, how many come before them)."""
    start = int(after) if after.isdecimal() else 0
    return rows[start:start + size], start


class SoundTools:
    def __init__(self, *, studio: SoundStudio, tool_executor) -> None:
        self.studio = studio
        self.tool_executor = tool_executor

    async def _handle_generate_audio(self, message, inp: dict) -> str | ToolResult:
        """Order one clip and post it. ``post`` false only saves it."""
        post = inp.get("post") is not False
        if post and not _can_deliver_files(message.channel):
            return ToolFailure(_UNDELIVERABLE_FILE)
        try:
            order = Order.read(inp)
            clip = await self.studio.make(order)
        except SoundError as error:
            return ToolFailure(str(error), uncertain_outcome=error.sent)
        made = f"Made {clip.id}: {clip.seconds:.1f} seconds"
        if order.continue_clip:
            made += f", {order.continue_clip} and {order.seconds:.1f} new seconds"
        return await self._delivered(message, clip, post, made, "generate_audio")

    async def _handle_audio_library(self, message, inp: dict) -> str | ToolResult:
        action, voice = _text(inp, "action"), _text(inp, "voice")
        try:
            if action == "voices":
                return await self._voices(_text(inp, "search"), _text(inp, "after"))
            if action == "clips":
                return await self._clips(_text(inp, "search"), _text(inp, "after"))
            if action == "save_voice":
                description, script = _text(inp, "description"), _text(inp, "script")
                if not description or not script:
                    return ToolFailure("save_voice needs a description of the voice and a script.")
                saved = await self.studio.save_voice(description, script)
                return f"Saved the voice {saved}. Use it as voice in generate_audio."
            post = inp.get("post") is True
            if post and not _can_deliver_files(message.channel):
                return ToolFailure(_UNDELIVERABLE_FILE)
            if action == "try_voice":
                if not voice:
                    return ToolFailure("try_voice needs the voice ID as voice.")
                clip = await self.studio.try_voice(voice)
                told = f"Sample of {voice}, {clip.seconds:.1f} seconds"
            elif action == "get_clip":
                if not _text(inp, "clip"):
                    return ToolFailure("get_clip needs the clip ID as clip.")
                clip = await self.studio.clip(_text(inp, "clip"))
                told = f"Clip {clip.id}, {clip.seconds:.1f} seconds"
            else:
                return ToolFailure(
                    "Unknown action. Use voices, try_voice, save_voice, clips or get_clip.")
        except SoundError as error:
            return ToolFailure(str(error), uncertain_outcome=error.sent)
        return await self._delivered(message, clip, post, told, "audio_library")

    async def _voices(self, search: str, after: str) -> str:
        every = await self.studio.voices()
        found = find_voices(every, search)
        shown, start = _page(found, after, _VOICES_SHOWN)
        if not shown:
            return (f"No {'more ' if start else ''}voice matches {search!r}. Try other words (age, "
                    "woman or man, pitch, accent, mood), or no search to go through all of them.")
        lines = [f"{voice.id}{' (saved)' if voice.saved else ''}: {voice.description}"
                 for voice in shown]
        end = start + len(shown)
        head = f"Voices {start + 1} to {end} of {len(found)}"
        head += f" for {search!r}, best first:" if search else ":"
        if end < len(found):
            lines.append(f"More: after={end}.")
        return "\n".join([head, *lines])

    async def _clips(self, search: str, after: str) -> str:
        words = search.lower().split()
        found = [clip for clip in await self.studio.clips()
                 if all(word in clip.description.lower() for word in words)]
        shown, start = _page(found, after, _CLIPS_SHOWN)
        if not shown:
            return "No earlier clip found." if words or start else "No clips were made yet."
        lines = []
        for clip in shown:
            made = datetime.fromtimestamp(clip.created, UTC).strftime("%Y-%m-%d %H:%M UTC")
            state = f"{clip.seconds:.1f} s" if clip.ready else "not fetched yet, use get_clip"
            what = " ".join(clip.description.split())
            lines.append(f"{clip.id}, {made}, {state}{', speech' if clip.speech else ''}: "
                         f"{what[:160]}{'…' if len(what) > 160 else ''}")
        end = start + len(shown)
        if end < len(found):
            lines.append(f"More: after={end}.")
        return "\n".join([f"Clips {start + 1} to {end} of {len(found)}, newest first:", *lines])

    async def _delivered(self, message, clip: Clip, post: bool, told: str,
                         tool: str) -> str | ToolResult:
        """Post the clip when asked to, and say where our copy is."""
        meta: dict = {
            "backend": "openai", "speech": clip.speech, "seconds": round(clip.seconds, 1),
            "parts": len(clip.tasks),
        }
        if not clip.ready:
            meta["delivery_status"] = "unfinished"
            return ToolResult(
                output=f"Clip {clip.id} is still being made. Fetch it in a minute with "
                f"audio_library, action get_clip, clip {clip.id}. Don't order it again.",
                tool_name=tool, audit_metadata=meta)
        until = datetime.fromtimestamp(clip.created, UTC) + timedelta(days=KEEP_DAYS)
        where = f"Saved until {until:%Y-%m-%d}: {self._host(message)}{clip.path}"
        if not post:
            meta["delivery_status"] = "saved"
            return ToolResult(output=f"{told}, not posted.\n{where}", tool_name=tool,
                              audit_metadata=meta)
        try:
            posted = await self._post(message.channel, clip)
        except Exception as error:  # whatever it was, the clip exists
            meta["delivery_status"] = "upload_failed"
            log.info("audio clip made but not delivered: %s", type(error).__name__)
            reason = str(error).rstrip(".") or type(error).__name__
            return ToolResult(
                output=f"{told}, but posting it failed: {reason}. The clip exists, don't order it "
                f"again.\n{where}",
                ok=False, error="audio_delivery_failed", tool_name=tool, audit_metadata=meta)
        meta["delivery_status"] = "posted"
        meta["format"] = posted.rsplit(".", 1)[-1]
        return ToolResult(output=f"{told}, posted as {posted}.\n{where}", tool_name=tool,
                          audit_metadata=meta)

    async def _post(self, channel, clip: Clip) -> str:
        """The WAV, or an MP3 where the WAV is over the chat's limit. Returns the file name."""
        limit = _size_limit(channel)
        path, name = Path(clip.path), file_name(clip.description)
        data = await to_thread_settled(path.read_bytes)
        if len(data) <= limit:
            try:
                await _send_file(channel, discord.File(io.BytesIO(data), filename=f"{name}.wav"))
                return f"{name}.wav"
            except discord.HTTPException as error:
                if error.status != 413:
                    raise
        mp3 = await wav_to_mp3(path, max_bytes=limit)
        if mp3 is None:
            raise _DeliveryError(
                f"The WAV has {len(data) / 1024 ** 2:.1f} MB, this chat takes {limit // 1024 ** 2} "
                "MB, and this machine could not make an MP3 (FFmpeg 6.1 or newer and bubblewrap "
                "are needed).")
        await _send_file(channel, discord.File(io.BytesIO(mp3), filename=f"{name}.mp3"))
        return f"{name}.mp3"

    def _host(self, message) -> str:
        """The alias of the machine our copy is on, where this user may use it."""
        access = self.tool_executor._host_access
        user_id = str(getattr(getattr(message, "author", None), "id", ""))
        for alias, target in self.tool_executor.host_registry.snapshot().items():
            if target.local and (
                not access or (user_id and access.is_host_allowed(user_id, alias))
            ):
                return f"{alias}:"
        return ""
