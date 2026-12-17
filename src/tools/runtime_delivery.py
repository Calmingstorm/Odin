"""Delivery boundary shared by native, agent and deferred dispatchers."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager, nullcontext
from dataclasses import replace

from .media_result import MediaRejection, classify_native_media
from .output_delivery import (
    DeliveredOutput,
    deliver,
    delivery_scope,
    evidence_digest,
    get_delivery_budget,
)
from .output_retention import RetentionError, Snapshot
from .result_capture import result_capture
from .result_validator import ToolResult


@contextmanager
def execution_delivery_scope(owner, channel=None, *, allowed_tools=None):
    """Bind origin and full capture only for this invocation, including cancellation."""
    previous_owner, previous_channel = delivery_scope.get()
    token = delivery_scope.set((str(owner or previous_owner),
                                str(channel if channel is not None else previous_channel)))
    from .output_authorization import host_access_capture, request_tool_scope

    scope_token = request_tool_scope.set(
        allowed_tools if allowed_tools is not None else request_tool_scope.get())
    try:
        with result_capture(), host_access_capture():
            yield
    finally:
        request_tool_scope.reset(scope_token)
        delivery_scope.reset(token)


def deliver_runtime_output(executor, text, *, tool_name, tool_input, user_id,
                           channel_id=None, status="succeeded", budget=None):
    """Use the executor's authorization/store owner even for native tools."""
    method = getattr(type(executor), "deliver_output", None)
    if callable(method):
        options = {} if budget is None else {"budget": budget}
        return method(executor, text, tool_name=tool_name, tool_input=tool_input,
                      user_id=user_id, channel_id=channel_id, status=status, **options)
    # Embedded dispatchers may have no retention service. Never promise a
    # cursor or silently discard the middle in that configuration.
    return deliver(text, tool=tool_name, status=status,
                   budget=(get_delivery_budget(getattr(executor, "config", None))
                           if budget is None else budget))


def complete_output_text(executor, result: str | ToolResult, *, user_id: str,
                         channel_id: str | None = None) -> str | None:
    """Resolve scrubbed producer text for a predicate or parser, never for display.

    None means incomplete, not an empty result. Only follow the internal
    reference from delivery, under the same live fences as get_tool_output.
    """
    from .output_authorization import request_delivery_channel

    text = result.output if isinstance(result, ToolResult) else result
    retained_id = text.retained_text_id if isinstance(text, DeliveredOutput) else None
    if not retained_id:
        if (isinstance(result, ToolResult) and result.truncated) or (
            isinstance(text, DeliveredOutput) and text.truncated
        ):
            return None
        return text

    owner, channel = delivery_scope.get()
    owner = str(user_id or owner or "")
    channel = request_delivery_channel.get() or (channel if channel_id is None else channel_id)
    if not callable(getattr(executor, "_authorize_output", None)):
        return None  # Embedded executors without an authorized retrieval path.
    try:
        if not executor._authorize_output("get_tool_output", (), owner):
            return None
        snapshot, _ = executor._ensure_output_store().read(
            f"{retained_id}:0", owner=owner, channel=str(channel),
            authorize=lambda tool, hosts: executor._authorize_output(tool, hosts, owner),
        )
    except (RetentionError, OSError, sqlite3.Error, UnicodeError):
        return None
    return snapshot.text if isinstance(snapshot, Snapshot) else None


def deliver_runtime_result(executor, result, **kwargs):
    from .execution_outcome import ToolFailure, is_tool_failure

    if not isinstance(result, ToolResult) and is_tool_failure(result):
        result = ToolResult(
            output=result, ok=False, error="tool reported failure",
            uncertain_outcome=isinstance(result, ToolFailure) and result.uncertain_outcome,
        )
    if isinstance(result, ToolResult):
        from ..discord.tool_loop_helpers import ensure_failure_visible

        status = ("outcome_unknown" if result.uncertain_outcome
                  else "succeeded" if result.ok else "failed")
        text = result.output
        if result.attachments:
            # Binary retention assigns fresh manifest/blob IDs. Compare the
            # complete original evidence, including every byte, not references.
            # Reuse trusted full text identity, not RankedOutput's summary or
            # DeliveredOutput's fresh cursor-bearing presentation.
            evidence = hashlib.sha256(evidence_digest(text).encode("ascii"))
            for attachment in result.attachments:
                metadata = json.dumps({
                    "media_type": attachment.media_type,
                    "content_index": attachment.content_index,
                    "kind": attachment.kind,
                }, sort_keys=True).encode("utf-8")
                evidence.update(len(metadata).to_bytes(8, "big"))
                evidence.update(metadata)
                evidence.update(len(attachment.data).to_bytes(8, "big"))
                evidence.update(attachment.data)
            retain = getattr(type(executor), "retain_attachments", None)
            output_hold = getattr(type(executor), "output_hold", None)
            # Hold the bundle until its pointer is delivered with the text, so
            # neither this result's own text admission nor another writer can
            # evict it early in between.
            with (output_hold(executor) if callable(output_hold) else nullcontext()) as hold:
                try:
                    if not callable(retain):
                        raise RetentionError("Binary retention unavailable.")
                    reference = retain(
                        executor, result.attachments, tool_name=kwargs["tool_name"],
                        user_id=kwargs.get("user_id"), channel_id=kwargs.get("channel_id"),
                        status=status, **({} if hold is None else {"hold": hold}),
                    )
                except (RetentionError, OSError, sqlite3.Error, UnicodeError) as exc:
                    reference = {
                        "kind": "tool_attachment_manifest",
                        "attachment_count": len(result.attachments),
                        "retention": "failed", "cursor": None,
                        "error": (str(exc) if isinstance(exc, RetentionError)
                                  else "Binary retention storage unavailable.")
                                 + " No bytes retained; no continuation exists. "
                                 "Do not replay the tool.",
                    }
                # Bundle admission is atomic. Always reserve space for its one
                # discoverable manifest cursor, even if subsequent TEXT retention
                # can't make room. Never truncate file references into a lost middle.
                pointer = "\n[output retention] " + json.dumps(reference, ensure_ascii=True)
                budget = get_delivery_budget(getattr(executor, "config", None)) - len(pointer)
                text = deliver_runtime_output(
                    executor, ensure_failure_visible(text, result.ok), status=status,
                    budget=budget, **kwargs)
            output = DeliveredOutput(text + pointer, evidence_digest=evidence.hexdigest())
            output.truncated = bool(getattr(text, "truncated", False))
            if isinstance(text, DeliveredOutput):
                output.retained_text_id = text.retained_text_id
            return replace(result, attachments=(), output=output,
                           truncated=result.truncated or output.truncated)
        output = deliver_runtime_output(
            executor, ensure_failure_visible(text, result.ok), status=status, **kwargs)
        return replace(result, attachments=(), output=output,
                       truncated=result.truncated or bool(
                           isinstance(output, DeliveredOutput) and output.truncated))
    media = classify_native_media(result)
    if isinstance(media, MediaRejection):
        # A reserved image marker never reaches text delivery: str() would
        # copy its pixels into tool text, output retention and audit.
        return ToolResult(output=media.message(), ok=False, error="malformed_image_result",
                          tool_name=kwargs.get("tool_name", ""))
    if media is not None:
        return result
    return deliver_runtime_output(executor, result, **kwargs)
