"""Bridge typed results into the actual model turn, never a second tool call."""

from __future__ import annotations

import math
from dataclasses import replace
from typing import TYPE_CHECKING

from . import AudioEvidence, enabled, evidence, loop_heard

if TYPE_CHECKING:
    from ..tools.result_validator import ToolResult


def audio_tokens(messages: list[dict]) -> int:
    """Account for occurrences, not identities. Never tokenize encoded bytes."""
    total = 0
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            items: tuple | list
            if block.get("type") == "audio":
                items = (block.get("audio"),)
            elif block.get("type") == "tool_result":
                items = block.get("audio_blocks") or ()
            else:
                continue
            for item in items:
                if isinstance(item, AudioEvidence):
                    if item.observation:
                        total += math.ceil(len(item.observation) / 2) + 64
                    elif not item.delivered:
                        part = item.prepared
                        total += math.ceil(30 * (part.end_s - part.start_s)) + 128
    return total


def text_only(result: ToolResult) -> ToolResult:
    if not (result.audio_blocks or result.audio_sources):
        return result
    return replace(result, audio_blocks=(), audio_sources=(),
                   output=f"{result.output}\n[Audio omitted from text output; not heard.]")


async def for_model(result: ToolResult, client: object, owner: str) -> ToolResult:
    """Explicit MCP audio shares the upload validator, not the host/URL reader.

    Original binary retention is independent. Every omission is local to its
    part and cannot change the originating operation's status.
    """
    if not enabled(client):
        return text_only(result) if result.audio_blocks else replace(result, audio_sources=())
    parts = list(result.audio_blocks)
    notes = []
    remaining = 64 * 1024 * 1024
    for source in result.audio_sources:
        label = f"MCP content item {source.content_index}"
        if remaining <= 0:
            notes.append(f"[{label}: deferred; use the retained file.]")
            continue
        try:
            item = await evidence(source.data, media_type=source.media_type, label=label,
                                  owner=owner)
        except (ValueError, OSError):
            notes.append(f"[{label}: audio unavailable; see binary retrieval status.]")
            continue
        remaining -= len(item.prepared.data)
        if remaining < 0:
            notes.append(f"[{label}: deferred; use the retained file.]")
            continue
        parts.append(item)
        notes.append(item.receipt)
    heard = loop_heard.get()
    if heard and any(item.fingerprint in heard for item in parts):
        parts = [item for item in parts if item.fingerprint not in heard]
        notes.append("[Unchanged audio range and question skipped; not heard again.]")
    return replace(result, audio_sources=(), audio_blocks=tuple(parts),
                   output="\n".join([result.output, *notes]) if notes else result.output)
