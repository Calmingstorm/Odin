"""Private chat-turn audio sidecars. The only reload source is upload storage."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable
from typing import Any, TypeGuard

from ..llm.secret_scrubber import scrub_output_secrets
from . import AudioEvidence, evidence, store

FIELD = "__audio_checkpoint"
_DIGEST = re.compile(r"[a-f0-9]{64}")
_CLIP = re.compile(r"clip_[a-f0-9]{64}")
_MEDIA_TEXT = re.compile(r"(?:data:audio/|https?://)[^\s<>\])]+", re.IGNORECASE)
_UNAVAILABLE = "[Audio gap: preserved audio is unavailable. Ask for reattachment if needed.]"
_UNKNOWN = "[Audio gap: prior audio delivery is unknown. Do not replay it automatically.]"
_DELIVERED = (
    "[Audio gap: heard earlier; audio no longer attached; call analyze_audio to listen again.]"
)
_OBSERVATION_LIMIT = 48000
_QUESTION_LIMIT = 4096
_META = {"key", "receipt", "fingerprint", "delivered", "start_s", "end_s", "sha256",
         "clip", "voice", "extract_audio"}


def _safe_text(text: str, limit: int) -> str:
    return scrub_output_secrets(_MEDIA_TEXT.sub("[redacted media URL]", text))[:limit]


def _scope_digest(credential: str) -> str:
    return hashlib.sha256(credential.encode()).hexdigest()


def _valid_metadata(data: object) -> TypeGuard[dict[str, Any]]:
    return (
        isinstance(data, dict) and data.keys() == _META
        and isinstance(data["key"], str) and 0 < len(data["key"]) <= 128
        and isinstance(data["receipt"], str) and 0 < len(data["receipt"]) <= 1024
        and all(isinstance(data[k], str) and _DIGEST.fullmatch(data[k])
                for k in ("fingerprint", "sha256"))
        and isinstance(data["clip"], str)
        and (not data["clip"] or _CLIP.fullmatch(data["clip"]) is not None)
        and all(type(data[k]) is bool for k in ("delivered", "voice", "extract_audio"))
        and all(type(data[k]) in (int, float) for k in ("start_s", "end_s"))
        and 0 <= data["start_s"] < data["end_s"] < float("inf")
    )


def _pack(item: object, *, owner: str, scope: str) -> dict | None:
    if not isinstance(item, AudioEvidence) or not owner or item.owner != owner:
        return None
    data = {k: item.get(k) for k in _META}
    if not _valid_metadata(data):
        return None
    data["receipt"] = _safe_text(data["receipt"], 1024)
    return {
        "metadata": data,
        "owner": owner,
        "scope": scope,
        "question": _safe_text(item.question, _QUESTION_LIMIT),
        "observation": _safe_text(item.observation, _OBSERVATION_LIMIT),
        "in_flight": getattr(item, "in_flight", False) is True,
    }


def snapshot_messages(
    messages: list[dict], *, start: int, owner: str, credential: str,
) -> list[dict]:
    """Pack active audio before the general scrub drops process-private attrs.

    Older readers get text receipts, not an unfamiliar transport block. No
    prepared object, raw audio bytes, or source locator enters the sidecar.
    """
    scope = _scope_digest(credential)
    out = []
    for idx, message in enumerate(messages):
        content = message.get("content")
        if not isinstance(content, list):
            out.append(message)
            continue
        blocks = []
        for block in content:
            row = {k: v for k, v in block.items() if k not in (FIELD, "audio_blocks")}
            kind = row.get("type")
            active = idx >= start and message.get("role") == "user"
            if kind in ("audio", "input_audio"):
                item = row.get("audio")
                packed = (
                    _pack(item, owner=owner, scope=scope) if active and kind == "audio" else None
                )
                row = {"type": "text", "text": _UNAVAILABLE}
                if packed is not None:
                    row["text"] = packed["metadata"]["receipt"]
                    row[FIELD] = [packed]
            elif kind == "tool_result" and "audio_blocks" in block:
                text = row.get("content")
                row["content"] = _MEDIA_TEXT.sub("[redacted media URL]", text) if isinstance(
                    text, str,
                ) else _UNAVAILABLE
                packed_results = []
                missing = False
                items = block["audio_blocks"]
                if isinstance(items, (tuple, list)):
                    for item in items:
                        packed = _pack(item, owner=owner, scope=scope) if active else None
                        if packed is not None:
                            packed_results.append(packed)
                        else:
                            missing = True
                else:
                    missing = True
                if missing:
                    _append_gap(row, _UNAVAILABLE)
                if packed_results:
                    row[FIELD] = packed_results
            blocks.append(row)
        out.append({**message, "content": blocks})
    return out


def _receipt_with_gap(record: Any, gap: str = _UNAVAILABLE) -> str:
    meta = record.get("metadata") if isinstance(record, dict) else None
    receipt = _safe_text(meta["receipt"], 1024) if _valid_metadata(meta) else ""
    return f"{receipt}\n{gap}" if receipt else gap


def _append_gap(block: dict, text: str) -> None:
    current = block.get("content")
    block["content"] = f"{current}\n{text}" if isinstance(current, str) and current else text


def _records(block: dict) -> list:
    raw = block.pop(FIELD, None)
    return raw if isinstance(raw, list) and raw else [None]


def discard_unrestored(messages: list[dict]) -> None:
    """Generic codec callers have no live audio authorization."""
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if FIELD not in block:
                continue
            records = _records(block)
            if block.get("type") == "tool_result":
                for record in records:
                    _append_gap(block, _receipt_with_gap(record))
            else:
                block["text"] = _receipt_with_gap(records[0])


async def _restore(
    record: Any, *, owner: str, channel: str, credential: str, allowed: Callable[[], bool],
    tool_origin: bool,
) -> tuple[AudioEvidence | None, str]:
    if not isinstance(record, dict) or not allowed():
        return None, _UNAVAILABLE
    data = record.get("metadata")
    question = record.get("question")
    observation = record.get("observation")
    if (not _valid_metadata(data) or not owner or record.get("owner") != owner
            or record.get("scope") != _scope_digest(credential)
            or not isinstance(question, str) or len(question) > _QUESTION_LIMIT
            or not isinstance(observation, str) or len(observation) > _OBSERVATION_LIMIT
            or type(record.get("in_flight")) is not bool):
        return None, _UNAVAILABLE

    clip = data["clip"]
    if data["delivered"] or observation:
        if not observation:
            return None, _DELIVERED
        try:
            if clip:
                await asyncio.to_thread(
                    store.authorize_clip, clip, user_id=owner, channel_id=channel,
                    credential=credential, expected_sha256=data["sha256"],
                )
            elif tool_origin:
                # Host/artifact grants can be narrower than the tool grant.
                return None, _UNAVAILABLE
        except (OSError, ValueError):
            return None, _UNAVAILABLE
        if not allowed():
            return None, _UNAVAILABLE
        item = AudioEvidence.from_checkpoint(
            data, owner=owner, question=question,
            observation=_safe_text(observation, _OBSERVATION_LIMIT),
        )
        item.delivered = data["delivered"]
        return item, ""

    if record["in_flight"]:
        return None, _UNKNOWN
    if not clip:
        return None, _UNAVAILABLE
    try:
        original, filename, mime = await asyncio.to_thread(
            store.read_clip, clip, user_id=owner, channel_id=channel, credential=credential,
        )
        if not allowed():
            return None, _UNAVAILABLE
        item = await evidence(
            original, filename=filename, media_type=mime, voice=data["voice"], question=question,
            start_s=data["start_s"], end_s=data["end_s"], expected_sha256=data["sha256"],
            clip=clip, owner=owner, extract_audio=data["extract_audio"],
        )
    except (OSError, ValueError):
        return None, _UNAVAILABLE
    identity = ("sha256", "fingerprint", "start_s", "end_s")
    if not allowed() or any(item[k] != data[k] for k in identity):
        return None, _UNAVAILABLE
    item.update(key=data["key"], receipt=data["receipt"])
    return item, ""


async def restore_messages(
    messages: list[dict], *, start: int, owner: str, channel: str, credential: str,
    allowed: Callable[[str | None], bool],
) -> None:
    """Reauthorize each piece and rebuild it in place, never rerunning a tool."""
    calls: dict[str, str] = {}
    for idx, message in enumerate(messages):
        content = message.get("content")
        if not isinstance(content, list):
            continue
        role = message.get("role")
        for block in content:
            kind = block.get("type")
            if kind == "tool_use" and role == "assistant" and idx >= start:
                call, name = block.get("id"), block.get("name")
                if isinstance(call, str) and isinstance(name, str):
                    calls[call] = name if call not in calls else ""
            call = block.get("tool_use_id")
            tool_origin = kind == "tool_result"
            tool = calls.pop(call, "") if tool_origin and isinstance(call, str) else ""
            if FIELD not in block:
                continue
            records = _records(block)
            eligible = (idx >= start and role == "user"
                        and (bool(tool) if tool_origin else kind == "text" and len(records) == 1))
            restored = []
            for record in records:
                if eligible:
                    item, gap = await _restore(
                        record, owner=owner, channel=channel, credential=credential,
                        allowed=lambda: allowed(tool if tool_origin else None),
                        tool_origin=tool_origin,
                    )
                else:
                    item, gap = None, _UNAVAILABLE
                if item is not None:
                    restored.append(item)
                elif tool_origin:
                    _append_gap(block, _receipt_with_gap(record, gap))
                else:
                    block["text"] = _receipt_with_gap(record, gap)
            if restored and tool_origin:
                block["audio_blocks"] = tuple(restored)
            elif restored:
                block.update(type="audio", audio=restored[0], text=restored[0].receipt)
