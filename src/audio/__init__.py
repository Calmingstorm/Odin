"""Request-local audio evidence. Only receipts may cross text/storage boundaries."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .prepare import Prepared

consumer_provider: ContextVar[str | None] = ContextVar("audio_consumer", default=None)
loop_heard: ContextVar[set[str] | None] = ContextVar("loop_heard", default=None)
checkpoint_hook: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar(
    "audio_checkpoint", default=None
)


async def checkpoint_if_active() -> None:
    hook = checkpoint_hook.get()
    if hook is not None:
        await hook()


def _codex_route(route: object) -> bool:
    """Require the actual active provider, not a model name or dormant credentials."""
    if consumer_provider.get() not in (None, "codex"):
        return False
    if isinstance(route, str):
        return route == "codex"
    return getattr(route, "provider_name", None) == "codex"


def enabled(route: object) -> bool:
    if not _codex_route(route):
        return False
    from ._capability import available

    return available()


async def enabled_async(route: object) -> bool:
    if not _codex_route(route):
        return False
    from ._capability import available_async

    return await available_async()


class AudioEvidence(dict):
    """A receipt with process-private media, shared across copies of one turn.

    The normal JSON encoder, redactors and repr only see safe dict entries.
    Transport accepts this concrete type, never a dict from a model or a tool.
    The private checkpoint codec handles observations separately.
    """

    __slots__ = ("prepared", "question", "owner", "observation", "in_flight")

    def __init__(
        self, prepared: Prepared, receipt: str, question: str = "", voice: bool = False,
        owner: str = "", key: str = "", fingerprint: str = "", delivered: bool = False,
        observation: str = "", *, sha256: str = "", clip: str = "", extract_audio: bool = False,
    ) -> None:
        super().__init__(
            key=key or secrets.token_hex(8), receipt=receipt, voice=voice,
            fingerprint=fingerprint, delivered=delivered, start_s=prepared.start_s,
            end_s=prepared.end_s, sha256=sha256, clip=clip, extract_audio=extract_audio,
        )
        self.prepared = prepared
        self.question = question
        self.owner = owner
        self.observation = observation
        self.in_flight = False

    def __deepcopy__(self, memo: dict) -> AudioEvidence:
        # Compaction/recovery must not fork the delivery state or copy buffers.
        return self

    @property
    def delivered(self) -> bool:
        return self["delivered"]

    @delivered.setter
    def delivered(self, value: bool) -> None:
        self["delivered"] = value
        heard = loop_heard.get()
        if value and heard is not None:
            heard.add(self.fingerprint)

    @property
    def receipt(self) -> str:
        return self["receipt"]

    @property
    def voice(self) -> bool:
        return self["voice"]

    @property
    def key(self) -> str:
        return self["key"]

    @property
    def fingerprint(self) -> str:
        return self["fingerprint"]

    @classmethod
    def from_checkpoint(cls, metadata: dict, *, owner: str, question: str,
                        observation: str) -> AudioEvidence:
        """Rehydrate text only, never use checkpoint data as a media payload."""
        from .prepare import Prepared

        empty = Prepared(data=b"", media_type="", start_s=metadata["start_s"],
                         end_s=metadata["end_s"], total_s=metadata["end_s"], conversion="")
        return cls(empty, metadata["receipt"], question, metadata["voice"], owner,
                   metadata["key"], metadata["fingerprint"], metadata["delivered"], observation,
                   sha256=metadata["sha256"], clip=metadata.get("clip", ""),
                   extract_audio=metadata.get("extract_audio", False))


def display_label(name: str) -> str:
    leaf = re.split(r"[/\\]", name.partition("?")[0].partition("#")[0])[-1]
    return re.sub(r"[^\w .+()-]", "_", leaf)[:96].strip() or "recording"


async def evidence(
    data: bytes, *, filename: str = "", media_type: str = "", question: str = "",
    start_s: float = 0.0, end_s: float | None = None, sample_rate_hz: int | None = None,
    extract_audio: bool = False, track: int | None = None, expected_sha256: str | None = None,
    label: str = "", owner: str = "", voice: bool = False, clip: str = "",
) -> AudioEvidence:
    """Prepare exactly one source window; continuation is an explicit new read."""
    from ._worker import _StartError
    from .prepare import prepare

    digest = (await asyncio.to_thread(hashlib.sha256, data)).hexdigest()
    if expected_sha256 and digest != expected_sha256.lower():
        raise ValueError("Audio source changed; do not combine these ranges. Start again.")
    try:
        part = await prepare(
            data, filename=filename, media_type=media_type, start_s=start_s,
            end_s=end_s, sample_rate_hz=sample_rate_hz, extract_audio=extract_audio,
            track=track, voice=voice,
        )
    except _StartError:
        raise ValueError("Audio input is unavailable here.") from None
    end = part.total_s if end_s is None else end_s
    # Keep exact offsets for continuation, without requesting a second listen
    # for a fractional frame the packet cutter could never include.
    next_range = ""
    if part.deferred:
        next_range = f"; deferred to {end}s, continue with start_s={part.end_s} and sha256"
    elif part.end_s < end:
        next_range = f"; covered to {end}s within one frame"
    source = display_label(label or filename)
    kind = "Voice note" if voice else "Audio"
    receipt = (f"[{kind}: {source}; prepared {part.start_s}–{part.end_s}s of "
               f"{part.total_s}s; {part.conversion}; sha256={digest}{next_range}]")
    identity = (digest, part.start_s, part.end_s, track, sample_rate_hz, question, voice)
    fingerprint = hashlib.sha256(repr(identity).encode()).hexdigest()
    return AudioEvidence(part, receipt, question, voice, owner, fingerprint=fingerprint,
                         sha256=digest, clip=clip, extract_audio=extract_audio)


async def upload(
    data: bytes, *, filename: str, media_type: str, user_id: str, channel_id: str,
    credential: str, message_id: str, index: int, voice: bool = False, question: str = "",
    extract_audio: bool = False,
) -> dict:
    """Claim a scoped original before the caller consumes its staged upload."""
    from .store import store_clip

    if len(data) > 50 * 1024 * 1024:
        raise ValueError("Audio upload exceeds 50 MiB. Send a smaller export.")
    item = await evidence(data, filename=filename, media_type=media_type, voice=voice,
                          owner=user_id, question=question, extract_audio=extract_audio)
    try:
        clip = await asyncio.to_thread(
            store_clip, data, filename=display_label(filename), media_type=media_type,
            user_id=user_id, channel_id=channel_id, credential=credential,
            message_id=message_id, index=index,
        )
    except (ValueError, OSError):
        retention = "one turn only; reattach to listen again"
    else:
        item["clip"] = clip
        retention = f"clip={clip}"
    item["receipt"] = (f"{item.receipt[:-1]}; author={display_label(user_id)}; "
                       f"message={display_label(message_id)}; item={index}; {retention}]")
    return {"type": "audio", "audio": item, "text": item.receipt}
