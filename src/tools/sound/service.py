"""Orders sound, waits for it, and keeps the clip so it can be used again."""

from __future__ import annotations

import asyncio
import base64
import math
import re
import sqlite3
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ...async_utils import run_persist_settled
from ...odin_log import get_logger
from ..execution_outcome import order_begins, order_refused
from .files import Wav, WavError, join, read_unchanged, read_wav, write_wav
from .library import Clip, ClipLibrary, new_id
from .openai_backend import OpenAISoundBackend, RemoteFile, Reply, SoundError
from .voices import Voice

log = get_logger("sound")

MAX_SECONDS = 180.0
_POLL_SECONDS = 5.0
_WAIT_SECONDS = 240.0  # a tool call has 300 s by default
_CATALOG_SECONDS = 3600.0
_CATCH_UP_SECONDS = 5.0
_VOICE = re.compile(r"voice_[A-Za-z0-9_-]+")
_NO_SAMPLE = "A saved voice has no sample. Order a short line with it to hear it."
_INVALID_PREVIEW = "OpenAI Sound refused: McpServerError: get_voice received invalid arguments."


@dataclass(frozen=True, slots=True)
class Order:
    description: str
    seconds: float
    script: str = ""
    voice: str = ""
    continue_clip: str = ""
    sections: tuple[dict[str, Any], ...] = ()
    style: tuple[tuple[str, Any], ...] = ()  # genres, instruments, keywords, language
    seed: int | None = None
    guidance: float | None = None

    @classmethod
    def read(cls, inp: dict) -> Order:
        """The tool's fields. A blank or zero in an optional one means it was not given."""
        def text(name: str) -> str:
            value = inp.get(name)
            return value.strip() if isinstance(value, str) else ""

        description, seconds = text("description"), _number(inp.get("seconds"))
        if not description:
            raise SoundError("Give a description of what to hear.")
        if seconds is None or not 0.1 <= round(seconds, 1) <= MAX_SECONDS:
            raise SoundError("Give seconds from 0.1 to 180.")
        style: list[tuple[str, Any]] = []
        for name in ("genres", "instruments", "keywords"):
            value = inp.get(name)
            words = [value] if isinstance(value, str) else value if isinstance(value, list) else []
            words = [word.strip() for word in words if isinstance(word, str) and word.strip()]
            if words:
                style.append((name, words[:5]))
        if text("language"):
            style.append(("language", text("language")))
        sections = []
        for item in inp.get("sections") or []:
            what = item.get("description") if isinstance(item, dict) else None
            if not isinstance(what, str) or not what.strip():
                continue
            start, end = _number(item.get("start")), _number(item.get("end"))
            if start is None or end is None or not 0 <= start < end:
                raise SoundError("Every section needs a start and a later end, in seconds.")
            section: dict[str, Any] = {"description": _lines(what), "start": start, "end": end}
            label = item.get("label")
            if isinstance(label, str) and (label := re.sub(r"[\[\]\r\n]", " ", label).strip()):
                section["label"] = label
            sections.append(section)
        seed, guidance = _number(inp.get("seed")), _number(inp.get("guidance"))
        return cls(
            description, round(seconds, 1), _lines(text("script")), text("voice"),
            text("continue_clip"), tuple(sections), tuple(style),
            int(seed) if seed and seed >= 1 else None,
            guidance if guidance and 0 < guidance <= 5 else None,
        )

    def arguments(self) -> dict[str, Any]:
        """The order in the service's own fields, without the voice or clip it starts from."""
        caption = {"description": self.description, **dict(self.style)}
        arguments: dict[str, Any] = {"seconds": self.seconds, "caption": caption}
        if self.sections:
            arguments["sections"] = list(self.sections)
        if self.script:
            # Timed on purpose: the service cannot continue speech without times.
            arguments["transcript"] = [{"text": self.script, "start": 0.0, "end": self.seconds}]
        if self.seed is not None:
            arguments["seed"] = self.seed
        if self.guidance is not None:
            arguments["sampling"] = {"audio_guidance": self.guidance}
        return arguments


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def file_name(description: str) -> str:
    """The first words of a description as a plain file name, without an ending."""
    plain = unicodedata.normalize("NFKD", description).encode("ascii", "ignore").decode()
    name = ""
    for word in re.findall(r"[a-z0-9]+", plain.lower())[:6]:
        if len(name) + len(word) > 40:
            break
        name += f"-{word}" if name else word
    return name or "audio"


class SoundStudio:
    def __init__(self, *, backend: OpenAISoundBackend, library: ClipLibrary,
                 get_config: Callable, get_workspace: Callable[[], str]) -> None:
        self._backend = backend
        self._library = library
        self._get_config = get_config
        self._get_workspace = get_workspace
        self._catalog: tuple[float, list[Voice]] = (0.0, [])
        self._catching_up: asyncio.Task | None = None

    async def close(self) -> None:
        if self._catching_up is not None:
            self._catching_up.cancel()
        try:
            await asyncio.to_thread(self._library.catch_up)
        except (OSError, sqlite3.Error) as error:
            log.warning("sound: the clip list lacks what was made last (%s)", type(error).__name__)
        await self._backend.close()

    def available(self) -> bool:
        """Whether there is a ChatGPT login to use: without one the tools do not exist.

        One that is resting counts, so OpenAI's limits do not make them come and go.
        """
        return self._get_config().openai_codex.enabled and self._backend.is_configured()

    def _check(self) -> None:
        if not self.available():
            raise SoundError("OpenAI Sound needs a ChatGPT login, and Odin has none switched on.")

    async def _new_path(self, clip_id: str, description: str) -> str:
        """Where the clip will be saved. Asked before an order: no folder, no order."""
        def folder() -> Path:
            path = Path(self._get_workspace()) / "sound"
            path.mkdir(mode=0o700, exist_ok=True)
            return path

        try:
            directory = await asyncio.to_thread(folder)
        except (OSError, RuntimeError) as error:
            raise SoundError(f"There is no place to save audio: {error}") from None
        return str(directory / f"{file_name(description)}-{clip_id}.wav")

    async def _order(self, function: str, arguments: dict[str, Any],
                     account: str | None = None) -> Reply:
        """Send an order, once. A scheduled run is not started over after it."""
        if not await order_begins():
            raise SoundError("The scheduled run this belongs to failed and is being repeated, so "
                             "nothing was ordered here.")
        try:
            return await self._backend.call(function, arguments, account=account)
        except SoundError as error:
            if not error.sent:
                await order_refused()
            raise

    async def _list(self, use: Callable[..., Any], *what: Any) -> Any:
        """Use the clip list before anything is ordered: without it nothing is."""
        try:
            return await asyncio.to_thread(use, *what)
        except (OSError, sqlite3.Error) as error:
            raise SoundError(f"The clip list cannot be used ({type(error).__name__}), so nothing "
                             "was done.") from None

    async def _remember(self, write: Callable[..., None], *what: Any) -> None:
        """Note what was made. It exists by now, so a failure here must not hide it."""
        # Shutdown cancels dispatches before it drains the library. Even a queued
        # write must reach SQLite or the library's retry buffer before we unwind.
        error, cancelled = await run_persist_settled(lambda: write(*what))
        if isinstance(error, (OSError, sqlite3.Error)):
            log.warning("sound: the clip list cannot be written now (%s)", type(error).__name__)
            if self._catching_up is None or self._catching_up.done():
                self._catching_up = asyncio.create_task(self._catch_up())
        elif error is not None:
            raise error
        if cancelled:
            raise asyncio.CancelledError

    async def _catch_up(self) -> None:
        """Write what the list still lacks as soon as it can be, also if nobody uses it."""
        pause = _CATCH_UP_SECONDS
        while True:
            await asyncio.sleep(pause)
            try:
                return await asyncio.to_thread(self._library.catch_up)
            except (OSError, sqlite3.Error):
                pause = min(pause * 2, 300.0)

    # --- clips -------------------------------------------------------------

    async def make(self, order: Order) -> Clip:
        """One order, sent once. Everything that can be checked is checked before it."""
        self._check()
        clip_id = new_id()
        path = await self._new_path(clip_id, order.description)
        arguments = order.arguments()
        function, speech, voice = "generate_audio", bool(order.script), order.voice
        account: str | None = None
        tasks: tuple[str, ...] = ()
        before: tuple[Wav, float] | None = None
        if order.continue_clip:
            try:
                base, before, state = await self._clip_to_continue(order)
            except SoundError as error:
                raise SoundError(f"{error} Nothing was ordered.") from None
            function, account, tasks = "extend_audio", base.account, base.tasks
            speech, voice = speech or base.speech, base.voice
            arguments["source_state"] = {
                "file_id": state.file_id, "download_url": state.url, "file_name": state.name,
                "mime_type": "application/octet-stream",
            }
        elif order.script:
            if not order.voice:
                raise SoundError(
                    "Speech needs a voice: find one with audio_library, action voices, and give "
                    "its ID as voice. Nothing was ordered.")
            function = "extend_audio"  # the service speaks "after" a voice
            account = await self._list(self._library.voice_owner, order.voice)
            arguments["voice_id"] = order.voice
        elif order.voice:
            raise SoundError("Give the words to speak as script. Nothing was ordered.")

        clip = Clip(clip_id, time.time(), account, (), order.description, path, speech, voice)
        await self._list(self._library.add, clip)
        started = time.monotonic()
        try:
            reply = await self._order(function, arguments, account)
        except SoundError as error:
            if error.sent:
                raise SoundError(
                    f"{error} The clip may have been made, but it cannot be fetched. A new order "
                    "would make another one.", sent=True) from None
            if error.category == "not_found" and order.voice:
                raise SoundError(f"{error} Check the voice ID with audio_library.") from None
            raise
        task = reply.task
        if task is None:
            raise SoundError("OpenAI Sound answered without a clip.", sent=True)
        clip = replace(clip, account=reply.account, tasks=(*tasks, task))
        await self._remember(self._library.save, clip)
        try:
            clip = await self._keep(clip, reply, before, started + _WAIT_SECONDS)
        except SoundError as error:
            raise SoundError(f"{error} It is ordered: try audio_library, action get_clip, before "
                             "ordering it again.") from None
        log.info("sound made: %.1f s, %d part(s), speech=%s, finished=%s, took %.1f s",
                 clip.seconds, len(clip.tasks), speech, clip.ready, time.monotonic() - started)
        return clip

    async def _clip_to_continue(
        self, order: Order,
    ) -> tuple[Clip, tuple[Wav, float], RemoteFile]:
        """The clip, its audio, and what the service needs to go on from its end."""
        base = await self._find(order.continue_clip)
        if not base.ready:
            base = await self._keep(base)
        if not base.ready:
            raise SoundError(f"Clip {base.id} is still being made.")
        room = math.floor((MAX_SECONDS - base.seconds) * 10 + 1e-6) / 10
        if order.seconds > room:
            raise SoundError(
                f"Clip {base.id} is {base.seconds:.1f} seconds long and a clip can have 180, so "
                f"at most {max(room, 0):.1f} can be added.")
        if base.speech and not order.script:
            raise SoundError("This clip speaks: give the words of the new part as script.")
        if order.voice and order.voice != base.voice:
            raise SoundError(
                "A continued clip keeps the voice it has. For another voice make a new clip and "
                "join the two files.")
        latest = await self._result(base.tasks[-1], base.account)
        if latest.continuation is None:
            raise SoundError(f"OpenAI Sound can no longer continue clip {base.id}.")
        audio = await asyncio.to_thread(read_unchanged, Path(base.path), base.digest)
        before = (audio, base.gain) if audio else await self._parts(base, base.tasks)
        return base, before, latest.continuation

    async def _find(self, clip_id: str) -> Clip:
        clip = await self._list(self._library.get, clip_id)
        if clip is None:
            raise SoundError(f"There is no clip {clip_id!r}. audio_library, action clips, "
                             "lists them.")
        return clip

    async def clip(self, clip_id: str) -> Clip:
        """An earlier clip with its file: ours, or fetched again when it is gone or edited."""
        self._check()
        clip = await self._find(clip_id)
        if clip.ready:
            copy = await asyncio.to_thread(read_unchanged, Path(clip.path), clip.digest)
            if copy is not None:
                return clip
            clip = replace(clip, digest="")  # what is at its path now is not the clip
        return await self._keep(clip)

    async def clips(self) -> list[Clip]:
        self._check()
        return await self._list(self._library.clips)

    async def _result(self, task: str, account: str | None) -> Reply:
        return await self._backend.call("get_audio_result", {"task_id": task}, account=account)

    async def _keep(self, clip: Clip, reply: Reply | None = None,
                    before: tuple[Wav, float] | None = None,
                    deadline: float | None = None) -> Clip:
        """Wait for the newest part, join it to the earlier ones, save the file.

        The order is in the list by now: whatever goes wrong here, get_clip tries again.
        """
        deadline = deadline or time.monotonic() + _WAIT_SECONDS
        try:
            while reply is None or reply.wav is None:
                if reply is not None:
                    if time.monotonic() >= deadline:
                        return clip
                    await asyncio.sleep(_POLL_SECONDS)
                reply = await self._result(clip.tasks[-1], clip.account)
            if before is None and len(clip.tasks) > 1:
                before = await self._parts(clip, clip.tasks[:-1])
            audio, gain = await self._add(before, clip, clip.tasks[-1], reply)
            digest = await asyncio.to_thread(write_wav, Path(clip.path), audio)
        except SoundError as error:
            raise SoundError(f"{error} Clip {clip.id} could not be fetched.") from None
        except OSError as error:
            raise SoundError(
                f"Clip {clip.id} could not be saved here ({error.strerror}).") from None
        clip = replace(clip, seconds=audio.seconds, gain=gain, digest=digest)
        await self._remember(self._library.save, clip)
        return clip

    async def _parts(self, clip: Clip, tasks: tuple[str, ...]) -> tuple[Wav, float]:
        """These parts of a clip, fetched again and joined."""
        whole: tuple[Wav, float] | None = None
        for task in tasks:
            whole = await self._add(whole, clip, task, None)
        assert whole is not None
        return whole

    async def _add(self, whole: tuple[Wav, float] | None, clip: Clip, task: str,
                   reply: Reply | None) -> tuple[Wav, float]:
        """Fetch one part and put it after the others. Links expire: ask for fresh ones once."""
        for attempt in (1, 2):
            if reply is None:
                reply = await self._result(task, clip.account)
            if reply.wav is None:
                raise SoundError("OpenAI Sound no longer has this audio.")
            try:
                data = await self._backend.fetch(reply.wav)
                break
            except SoundError:
                if attempt == 2:
                    raise
                reply = None
        base, gain = whole or (None, 1.0)
        try:
            return await asyncio.to_thread(lambda: join(read_wav(data), base, gain))
        except WavError as error:
            raise SoundError(f"OpenAI Sound sent audio that cannot be read ({error}).") from None

    # --- voices ------------------------------------------------------------

    async def voices(self) -> list[Voice]:
        """The ready-made voices, then those saved with any connected login."""
        self._check()
        return await self._ready_voices() + await self._personal_voices()

    async def _ready_voices(self) -> list[Voice]:
        read, ready = self._catalog
        if not ready or time.monotonic() - read > _CATALOG_SECONDS:
            reply = await self._backend.call("list_voices", {"source": "voicecaster"})
            ready = [Voice(voice, words) for voice, words in _listed(reply)]
            self._catalog = (time.monotonic(), ready)
        return ready

    async def _personal_voices(self, only: str | None = None) -> list[Voice]:
        saved = await asyncio.gather(
            *(self._saved_voices(account, only) for account in self._backend.accounts()),
            return_exceptions=True)
        return [voice for found in saved if isinstance(found, list) for voice in found]

    async def _saved_voices(self, account: str, only: str | None) -> list[Voice]:
        found: list[Voice] = []
        page: dict[str, Any] = {"source": "personal", "limit": 10}
        for _ in range(20):
            reply = await self._backend.call("list_voices", page, account=account)
            found += [Voice(voice, words, saved=True) for voice, words in _listed(reply)
                      if only is None or voice == only]
            if only is not None and found:
                break
            after = reply.data.get("next_after")
            if not isinstance(after, str) or not after:
                break
            page = {**page, "after": after}
        if found:
            await self._remember(
                self._library.own_voices, account, [voice.id for voice in found])
        return found

    async def try_voice(self, voice_id: str) -> Clip:
        """The sample of a ready-made voice, saved as a file."""
        self._check()
        owner = await self._list(self._library.voice_owner, voice_id)
        if owner is not None:
            if owner not in self._backend.accounts():
                raise SoundError("The ChatGPT login that made this is no longer connected to Odin.")
            raise SoundError(_NO_SAMPLE)
        try:
            ready = await self._ready_voices()
        except SoundError:
            ready = []  # A failed list must not prevent a working preview.
        ready_made = any(voice.id == voice_id for voice in ready)
        if not ready_made and await self._personal_voices(voice_id):
            raise SoundError(_NO_SAMPLE)

        clip_id = new_id()
        path = await self._new_path(clip_id, "voice sample")
        clip = Clip(clip_id, time.time(), None, (), "voice sample", path, True, voice_id)
        await self._list(self._library.add, clip)
        try:
            reply = await self._backend.call(
                "get_voice", {"voice_id": voice_id, "include_preview": True})
        except SoundError as error:
            if ready_made or str(error) != _INVALID_PREVIEW:
                raise
            # A personal list may be incomplete. Check the ID without the preview
            # before attributing an invalid argument to a saved voice.
            try:
                await self._backend.call("get_voice", {"voice_id": voice_id})
            except SoundError:
                raise error from None
            raise SoundError(_NO_SAMPLE) from None
        return await self._keep_sample(reply, replace(clip, account=reply.account))

    async def _keep_sample(self, reply: Reply, clip: Clip) -> Clip:
        encoded = next((part.get("data") for part in reply.content if part.get("type") == "audio"),
                       None)
        if not isinstance(encoded, str):
            raise SoundError("This voice has no sample. Order a short line with it to hear it.")

        def save() -> Clip:
            audio, gain = join(read_wav(base64.b64decode(encoded)))
            return replace(clip, seconds=audio.seconds, gain=gain,
                           digest=write_wav(Path(clip.path), audio))

        try:
            sample = await asyncio.to_thread(save)
        except (ValueError, OSError) as error:
            raise SoundError(f"The sample could not be saved ({type(error).__name__}).") from None
        await self._remember(self._library.save, sample)
        return sample

    async def save_voice(self, description: str, script: str) -> str:
        """Make and keep a voice. The service cannot delete one for us, so this is asked once."""
        self._check()
        try:
            reply = await self._order(
                "create_voice", {"description": description, "script_hint": _lines(script)})
        except SoundError as error:
            if error.sent:
                raise SoundError(f"{error} The voice may have been saved: look with audio_library, "
                                 "action voices, before trying again.", sent=True) from None
            raise
        found = _VOICE.search(str(reply.data.get("voice_id") or "")) or _VOICE.search(reply.text)
        if found is None:
            raise SoundError("OpenAI Sound gave no voice ID. Look with audio_library, action "
                             "voices, before trying again.", sent=True)
        await self._remember(self._library.own_voices, reply.account, [found.group(0)])
        return found.group(0)


def _listed(reply: Reply) -> list[tuple[str, str]]:
    listed = reply.data.get("voices")
    return [
        (item["voice_id"], " ".join(str(item.get("description") or "").split()))
        for item in (listed if isinstance(listed, list) else [])
        if isinstance(item, dict) and _VOICE.fullmatch(str(item.get("voice_id") or ""))
    ]
