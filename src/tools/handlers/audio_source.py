"""Bounded source selection for analyze_audio. Media probing is owned by src.audio."""

from __future__ import annotations

import asyncio
import math
import mimetypes
import re
import sqlite3
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

import aiohttp

from ..input_defaults import default_if_empty
from ..output_authorization import (
    request_delivery_channel,
    request_host_authorizer,
    request_scope_id,
    tool_scope_allows,
)
from ..output_delivery import delivery_scope
from ..output_retention import RetentionError
from ..retained_files import read_retained_file, retained_filename
from ..safe_fetch import BlockedAddressError, ResponseTooLargeError, SafeFetchError, safe_fetch
from ..windows_host import runs_windows
from ..windows_host.windows_read import file_name, path_problem
from .binary_regular import HOST_AUDIO_MAX_BYTES, read_regular_binary

if TYPE_CHECKING:
    from ...audio import AudioEvidence
    from ..executor import ToolExecutor

WEB_AUDIO_MAX_BYTES = 50 * 1024 * 1024
_SOURCES = frozenset({"host", "path", "url", "clip", "attachment"})
_OPTIONS = frozenset({
    "question", "start_s", "end_s", "sample_rate_hz", "extract_audio", "track", "sha256",
})
_NOT_MEDIA = {
    "application/dash+xml", "application/vnd.apple.mpegurl", "application/x-mpegurl",
    "audio/mpegurl", "audio/x-mpegurl", "application/pls+xml", "audio/x-scpls",
}
_PRIVATE_LABELS = {
    "host": "managed recording", "url": "public recording",
    "clip": "uploaded recording", "attachment": "retained recording",
}


def _is_blank(value: object) -> bool:
    """Only blank strings are omitted here; other invalid types still fail validation."""
    return isinstance(value, str) and not value.strip()


def validate_audio_args(inp: dict, *, windows: bool = False) -> str:
    """Validate the complete request with no I/O; return the selected source kind.

    ``windows``: the named host is a Windows PC.
    """
    if inp.keys() - (_SOURCES | _OPTIONS):
        raise ValueError("Unknown analyze_audio argument.")
    sources = {key for key in inp.keys() & _SOURCES if not _is_blank(inp[key])}
    if sources == {"host", "path"}:
        source = "host"
    elif len(sources) == 1 and not sources & {"host", "path"}:
        source = next(iter(sources))
    else:
        raise ValueError("Choose one source: host and path, url, clip, or attachment.")
    for key in sources:
        value = inp[key]
        if (not isinstance(value, str) or len(value) > 8192
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ValueError(f"Invalid audio source argument: {key}.")
    if source == "host" and windows:
        if problem := path_problem(inp["path"]):
            raise ValueError(f"Use an absolute regular-file path on the managed host: {problem}.")
    elif source == "host" and (not PurePosixPath(inp["path"]).is_absolute()
                              or not PurePosixPath(inp["path"]).name):
        raise ValueError("Use an absolute regular-file path on the managed host.")
    if source == "url":
        try:
            parsed = urlsplit(inp["url"])
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.fragment or "\\" in parsed.netloc
                    or parsed.port == 0 or any(c.isspace() for c in inp["url"])):
                raise ValueError
        except ValueError:
            raise ValueError(
                "Use a direct public HTTPS URL with no embedded credentials or fragment."
            ) from None
    if source == "attachment" and not inp["attachment"].endswith(":0"):
        raise ValueError("Use a retained file entry cursor ending in ':0'.")
    if "question" in inp and (not isinstance(inp["question"], str) or len(inp["question"]) > 2000):
        raise ValueError("Question must be text of at most 2000 characters.")
    for key in ("start_s", "end_s"):
        if key in inp:
            value = inp[key]
            # Reject bools and enormous integers before math.isfinite coerces to float.
            if (type(value) not in (int, float) or value < 0 or value > 1e308
                    or not math.isfinite(value)):
                raise ValueError(f"{key} must be a finite, non-negative number of seconds.")
    if "end_s" in inp and inp["end_s"] <= inp.get("start_s", 0):
        raise ValueError("end_s must be greater than start_s.")
    if "sample_rate_hz" in inp:
        value = inp["sample_rate_hz"]
        if type(value) is not int or not 8000 <= value <= 48000:
            raise ValueError("sample_rate_hz must be an integer between 8000 and 48000.")
    if "extract_audio" in inp and type(inp["extract_audio"]) is not bool:
        raise ValueError("extract_audio must be true or false.")
    if inp.get("extract_audio") and "track" in inp:
        value = inp["track"]
        if type(value) is not int or value < 0:
            raise ValueError("track must be a zero-based audio stream ordinal.")
    if "sha256" in inp:
        value = inp["sha256"]
        if not _is_blank(value) and (
            not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value)
        ):
            raise ValueError("sha256 must be a 64-digit hexadecimal source digest.")
    return source


def _authorize_host(executor: ToolExecutor, alias: str) -> None:
    resolver = request_host_authorizer.get()
    if resolver is not None and not resolver(alias):
        raise ValueError("Unknown or disallowed managed host.")
    access = executor._host_access
    owner = executor._current_user_id
    if access and (not owner or not access.is_host_allowed(owner, alias)):
        raise ValueError("Unknown or disallowed managed host.")


async def _read_public(url: str) -> tuple[bytes, str, str]:
    try:
        response = await safe_fetch(
            url, max_bytes=WEB_AUDIO_MAX_BYTES, follow_redirects=False,
            headers={"Accept-Encoding": "identity"}, auto_decompress=False,
            resolve_dns_preflight=False,
        )
    except BlockedAddressError:
        raise ValueError("Audio URL did not resolve to an allowed public address.") from None
    except ResponseTooLargeError:
        raise ValueError("Public audio exceeds the 50 MiB download limit.") from None
    except (SafeFetchError, aiohttp.ClientError, TimeoutError, ValueError, OSError):
        raise ValueError("Unable to fetch the public audio URL over HTTPS.") from None
    if response.status != 200:
        raise ValueError("Audio URL must serve the file directly (HTTP 200; no redirects).")
    if any(key.lower() == "content-encoding" and value.strip().lower() != "identity"
           for key, value in response.headers.items()):
        raise ValueError("Audio URL must serve the original media bytes without HTTP compression.")
    media_type = response.content_type.partition(";")[0].strip().lower()
    if media_type.startswith("text/") or media_type in _NOT_MEDIA:
        raise ValueError("Audio URL must point to a media file, not a page or playlist.")
    filename = PurePosixPath(unquote(urlsplit(url).path)).name or "recording"
    return response.body, filename, media_type


async def read_audio_source(
    executor: ToolExecutor, source: str, inp: dict,
) -> tuple[bytes, str, str]:
    if source == "url":
        return await _read_public(inp["url"])
    if source == "clip":
        from ...audio.store import read_clip

        owner, channel = delivery_scope.get()
        owner = executor._current_user_id or owner
        channel = request_delivery_channel.get() or channel
        if not owner or not channel:
            raise ValueError("Upload recording unavailable for this requester and channel.")
        try:
            return await asyncio.to_thread(
                read_clip, inp["clip"], user_id=str(owner), channel_id=str(channel),
                credential=request_scope_id.get(),
            )
        except (ValueError, OSError):
            raise ValueError(
                "Upload recording unavailable for this requester and channel."
            ) from None
    try:
        snapshot = await asyncio.to_thread(read_retained_file, executor, inp["attachment"])
    except (RetentionError, OSError, sqlite3.Error, ValueError):
        raise ValueError(
            "Retained recording unavailable. Use an authorized whole-file entry cursor."
        ) from None
    return snapshot.data, retained_filename(snapshot), str(snapshot.media_type or "")


async def prepare_audio(executor: ToolExecutor, inp: dict, source: str) -> AudioEvidence:
    if source != "host":
        return await _prepare_source(
            executor, inp, source, await read_audio_source(executor, source, inp),
        )

    alias = inp["host"]
    _authorize_host(executor, alias)
    lease = executor.acquire_host_for_user(alias, executor._current_user_id)
    if lease is None:
        raise ValueError("Unknown or disallowed managed host.")

    async def read_and_prepare() -> AudioEvidence:
        path = inp["path"]
        data = await read_regular_binary(lease.target, path)
        filename = file_name(path) if runs_windows(lease.target) else PurePosixPath(path).name
        return await _prepare_source(
            executor, inp, source, (data, filename, mimetypes.guess_type(filename)[0] or ""),
        )

    # Keep the generation fence across preparation. A forced revoke during
    # decoding cancels it; a concurrent settle must still check explicitly.
    with lease:
        item = await lease.run(read_and_prepare)
        if lease.revoked:
            raise ValueError("Managed audio host access was revoked.")
        return item


async def _prepare_source(
    executor: ToolExecutor, inp: dict, source: str, raw: tuple[bytes, str, str],
) -> AudioEvidence:
    from ...audio import evidence

    data, filename, media_type = raw
    if not executor._audio_available() or not tool_scope_allows("analyze_audio"):
        raise ValueError("Audio input is unavailable here.")
    if source == "host":
        _authorize_host(executor, inp["host"])
    limit = HOST_AUDIO_MAX_BYTES if source == "host" else WEB_AUDIO_MAX_BYTES
    if not data or len(data) > limit:
        raise ValueError("Audio source is empty or exceeds its byte limit.")
    extract_audio = inp.get("extract_audio", False)
    expected_sha256 = default_if_empty(inp.get("sha256"))
    item = await evidence(
        data, filename=filename, media_type=media_type, label=_PRIVATE_LABELS[source],
        question=default_if_empty(inp.get("question"), ""),
        start_s=inp.get("start_s", 0.0), end_s=inp.get("end_s"),
        sample_rate_hz=inp.get("sample_rate_hz"), extract_audio=extract_audio,
        track=inp.get("track") if extract_audio else None,
        expected_sha256=expected_sha256.lower() if expected_sha256 is not None else None,
        owner=str(executor._current_user_id or delivery_scope.get()[0] or ""),
        clip=inp["clip"] if source == "clip" else "",
    )
    if source == "host":
        _authorize_host(executor, inp["host"])
    if not executor._audio_available() or not tool_scope_allows("analyze_audio"):
        raise ValueError("Audio input is unavailable here.")
    return item
