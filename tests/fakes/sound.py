"""A stand-in for the OpenAI Sound service behind OpenAISoundBackend's interface."""

from __future__ import annotations

import asyncio
import base64
import io
import wave
from collections.abc import Callable

import numpy as np

from src.tools.sound.openai_backend import RemoteFile, Reply, SoundError

RATE = 1000  # small files; the code reads the rate from the file
LEVEL = 0.05  # as quiet as the real speech


def wav(seconds: float, level: float = LEVEL) -> bytes:
    samples = np.sin(np.arange(round(seconds * RATE)) * 0.3) * level * 32767
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setparams((2, 2, RATE, 0, "NONE", ""))
        out.writeframes(np.repeat(np.rint(samples).astype("<i2"), 2).tobytes())
    return buffer.getvalue()


class FakeSound:
    """Keeps each order's audio by task. ``fail[function]`` holds errors to raise first,
    ``slow`` is how often a clip is reported as still being made, and an answer to
    ``hold[function]`` comes when that event is set."""

    def __init__(self, logins: tuple[str, ...] = ("one", "two")) -> None:
        self.logins = logins
        self.asked: list[tuple[str, dict, str | None]] = []
        self.fetched: list[str] = []
        self.audio: dict[str, tuple[str, bytes]] = {}  # task -> (login, WAV)
        self.fail: dict[str, list[Exception]] = {}
        self.slow = 0
        self.hold: dict[str, asyncio.Event] = {}
        self.saved: dict[str, dict[str, str]] = {login: {} for login in logins}
        self.closed = False
        self.before: Callable[[str], None] = lambda _function: None

    def is_configured(self) -> bool:
        return bool(self.logins)

    def accounts(self) -> list[str]:
        return list(self.logins)

    def orders(self) -> list[dict]:
        return [arguments for function, arguments, _ in self.asked
                if function in ("generate_audio", "extend_audio")]

    async def close(self) -> None:
        self.closed = True

    async def call(self, function: str, arguments: dict, *, account: str | None = None) -> Reply:
        self.asked.append((function, arguments, account))
        self.before(function)
        if self.fail.get(function):
            raise self.fail[function].pop(0)
        login = account or self.logins[0]
        reply = getattr(self, f"_{function}")(login, arguments)
        if function in self.hold:
            await self.hold[function].wait()
        return reply

    def _generate_audio(self, login: str, arguments: dict) -> Reply:
        task = f"ag_{len(self.audio) + 1:032x}"
        self.audio[task] = (login, wav(arguments["seconds"]))
        return self._clip(login, task)

    _extend_audio = _generate_audio

    def _get_audio_result(self, login: str, arguments: dict) -> Reply:
        task = arguments["task_id"]
        if task not in self.audio or self.audio[task][0] != login:
            raise SoundError("OpenAI Sound refused: not found.", category="not_found")
        return self._clip(login, task)

    def _clip(self, login: str, task: str) -> Reply:
        content: list[dict] = [{"type": "text", "text": f"Task ID: {task}"}]
        if self.slow:
            self.slow -= 1
            return Reply(login, content, {})
        for name, media_type in (("wav", "audio/wav"), ("dat", "application/octet-stream")):
            content.append({
                "type": "resource_link", "name": f"{task}.{name}", "mimeType": media_type,
                "uri": f"sediment://{task}.{name}",
                "_meta": {"openai/downloadUrl": f"https://x/{task}/{len(self.asked)}"}})
        return Reply(login, content, {})

    async def fetch(self, file: RemoteFile) -> bytes:
        self.fetched.append(file.url)
        if self.fail.get("fetch"):
            raise self.fail["fetch"].pop(0)
        return self.audio[file.file_id.removesuffix(".wav")][1]

    def _list_voices(self, login: str, arguments: dict) -> Reply:
        if arguments["source"] == "voicecaster":
            return Reply(login, [], {"voices": [
                {"voice_id": "voice_vc_old", "description": "A calm man in his seventies, bass."},
                {"voice_id": "voice_vc_young", "description": "A woman of twenty,  bright tone."},
                {"voice_id": "not a voice", "description": "broken entry"}]})
        voices = list(self.saved[login].items())
        start = int(arguments.get("after", 0))
        more = start + arguments["limit"]
        return Reply(login, [], {
            "voices": [{"voice_id": voice, "description": words}
                       for voice, words in voices[start:more]],
            "next_after": str(more) if more < len(voices) else None})

    def _get_voice(self, login: str, arguments: dict) -> Reply:
        return Reply(login, [
            {"type": "audio", "data": base64.b64encode(wav(1.5)).decode()}], {})

    def _create_voice(self, login: str, arguments: dict) -> Reply:
        voice = f"voice_own_{len(self.saved[login]) + 1}"
        self.saved[login][voice] = arguments["description"]
        return Reply(login, [{"type": "text", "text": f"Saved as {voice}."}], {})
