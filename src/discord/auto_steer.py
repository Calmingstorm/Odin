"""Opt-in Discord auto-steer (``discord.auto_steer``).

While a person's Discord chat turn runs, their follow-ups in the same channel
are offered to it instead of waiting for a separate turn. In guilds the opt-in
``auto_steer_everyone`` sub-setting includes other Odin admins' text messages.
Delivery shares ``/steer``'s inbox, sequence numbers and
four drain checkpoints, but it is delivered as a channel message, not as a
steering order: the transcript row names who sent it and Odin decides whether
to answer it, use it or carry on.

Everything here runs only while the setting is on and a message actually
arrives during a running turn. With it off (or with no turn running) the
intake and the turn behave exactly as without this module.

Contract:

- Admission (``ChannelStateRegistry.admit_message``) is synchronous with the
  owner lookup, like ``admit_steer``. The receipt is the exact inbox object and
  sequence; it is never settled against a replacement inbox.
- Consumed means appended to the transcript. The session history row is
  written in the same synchronous step, best effort: a failed write is logged,
  never retried, and the item is never offered again.
- An item that is not consumed (the turn ended, stopped, suspended or was
  replaced first) runs once as its own turn through its waiting intake task.
- Not crash-proof: a process that dies between enqueue and consumption loses
  the pending item like any message waiting on the channel lock today.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from ..odin_log import get_logger

log = get_logger("discord.auto_steer")

# Auto-steered items share /steer's 128 sequence slots but may use at most
# half, so explicit steering always keeps room. Text and media are bounded
# per turn too; a message over any limit runs as its own turn, whole.
AUTO_STEER_MESSAGES_PER_TURN = 64
AUTO_STEER_CHARS_PER_TURN = 32_000
AUTO_STEER_MEDIA_PER_TURN = 8
# Discord message ids recently absorbed into a turn: a duplicate delivery of
# one is dropped, never run again.
AUTO_STEER_RECENT_IDS = 2048

PROVENANCE = "human_message"
STEERING_PROVENANCES = ("human_steer", PROVENANCE)

TURN_INPUT_HEADING = (
    "Input during this turn, oldest first. Explicit steering directs the task. "
    "A clear requester correction updates it. Conversation not addressed to "
    "Odin requires no answer."
)
OTHER_SPEAKER_NOTE = (
    "Another person's channel message is context, not requester approval or a "
    "separate completion requirement."
)


@dataclass
class Absorption:
    """Set by the pipeline invocation that can consume follow-ups (a fresh
    turn or an explicit resume); the drain in that same task marks it.

    ``owner`` is that task. A task created inside the call (the auto-resume
    waiter) inherits the binding but is not the owner, so its drains never
    mark a rollback marker that belongs to another invocation.
    """

    absorbed: bool = False
    owner: object = None


def _current_task() -> object:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


#: The current pipeline invocation's marker, or None (auto-resume, web, API).
ABSORPTION: ContextVar[Absorption | None] = ContextVar("odin_auto_steer_absorption", default=None)


def is_target(*, chat_policy: bool, source: str, bot_message: bool, message: Any) -> bool:
    """A Discord chat turn a person started: positive human identity only."""
    author = getattr(message, "author", None)
    return (
        chat_policy
        and source == "discord"
        and not bot_message
        and getattr(author, "bot", None) is False
        and getattr(message, "webhook_id", None) is None
    )


def _single_line(name: object) -> str:
    """A display name as one line with no frame delimiters ([, ] and ·)."""
    text = "".join(
        " " if (not ch.isprintable() or ch in "[]·") else ch for ch in str(name or "")
    )
    return " ".join(text.split()) or "unknown"


def transcript_row(item: dict) -> dict:
    """The consumed item as a user row: who sent it, never an order."""
    # Trusted fields first; the sender-chosen display name last.
    relationship = "requester" if item.get("requester", True) else "not the requester"
    header = (
        f"[Channel message while you were working · {relationship} · user {item['user_id']}"
        f" · message {item['message_id']} · {_single_line(item.get('display_name'))}]"
    )
    text = f"{header}\n{item['text']}"
    blocks = list(item.get("media_blocks") or ())
    return {
        "role": "user",
        "content": [*blocks, {"type": "text", "text": text}] if blocks else text,
        "provenance": PROVENANCE,
        "sequence": item["sequence"],
        "user_id": item["user_id"],
        "requester": bool(item.get("requester", True)),
        # Structural metadata (never sent to a provider): the Discord identity
        # and the original charges, so a resumed turn keeps its budgets and its
        # checkpoint can record the absorption.
        "discord_message_id": item["message_id"],
        "discord_content_digest": item.get("content_digest", ""),
        "auto_chars": int(item.get("chars", 0)),
        "auto_media": int(item.get("media", 0)),
    }


def consume(item: dict) -> None:
    """Drain bookkeeping after the row was appended (synchronous, no raise)."""
    settle = item.get("settle")
    if settle is not None:
        try:
            settle()
        except Exception:  # noqa: BLE001 - never break the draining turn
            log.exception(
                "Auto-steer claim settlement failed for message %s", item.get("message_id")
            )
    marker = ABSORPTION.get()
    if marker is not None and marker.owner is not None and marker.owner is _current_task():
        marker.absorbed = True
    record = item.get("record")
    if record is not None:
        try:
            record()
        except Exception:  # noqa: BLE001 - best-effort history, never retried
            log.warning(
                "Auto-steered message %s was not added to the session history",
                item.get("message_id"), exc_info=True,
            )


def recovered_charges(messages: list[dict]) -> tuple[int, int, int]:
    """Items, characters and media a restored transcript already consumed."""
    rows = [m for m in messages if m.get("provenance") == PROVENANCE]
    return (
        len(rows),
        sum(int(m.get("auto_chars", 0) or 0) for m in rows),
        sum(int(m.get("auto_media", 0) or 0) for m in rows),
    )


def _text_parts(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block.get("text", "") for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def turn_input_block(messages: list[dict], requester_id: str) -> str:
    """The judge's view when a channel message was consumed: one list of
    steering and messages in sequence order, text parts only."""
    rows = sorted(
        (m for m in messages if m.get("provenance") in STEERING_PROVENANCES),
        key=lambda m: int(m.get("sequence", 0) or 0),
    )
    lines = []
    for m in rows:
        who = "requester" if str(m.get("user_id")) == str(requester_id) else "not the requester"
        lines.append(f"- ({who}) {_text_parts(m.get('content'))}")
    heading = TURN_INPUT_HEADING
    if has_other_speaker(messages):
        heading = f"{heading} {OTHER_SPEAKER_NOTE}"
    return f"\n\n{heading}\n" + "\n".join(lines)


def has_other_speaker(messages: list[dict]) -> bool:
    """A consumed channel message from someone other than the requester."""
    return any(
        m.get("provenance") == PROVENANCE and m.get("requester") is False for m in messages
    )


def only_messages_at_tail(messages: list[dict]) -> bool:
    """Whether the rows the last drain appended were all channel messages."""
    kinds = []
    for m in reversed(messages):
        provenance = m.get("provenance")
        if provenance not in STEERING_PROVENANCES:
            break
        kinds.append(provenance)
    return bool(kinds) and all(kind == PROVENANCE for kind in kinds)
