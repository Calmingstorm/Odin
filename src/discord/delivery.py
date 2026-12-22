"""Response delivery (RFC-001 Phase 6).

Verbatim moves from OdinBot: presence/status updates (with the active-task
counter + debounce), send-with-retry, and the code-fence-aware chunker with
its long-response file fallback and pending-file attachment. Pending files
live in the ChannelStateRegistry (same objects the bot aliases).

``change_presence`` is the bot's bound method (stable for the process
lifetime; gateway state resolves internally).
"""

from __future__ import annotations

import asyncio
import io
import os
import time
from collections.abc import Callable
from weakref import WeakSet

import aiohttp

import discord

from ..odin_log import get_logger

log = get_logger("discord")

DISCORD_MAX_LEN = 2000
# Discord refuses a message with more attachments, text and all.
DISCORD_MAX_FILES = 10
SEND_MAX_RETRIES = 3
# Discord's documented "Unknown Message" API error. A reply to a deleted
# source message reaches this as an invalid message-reference response.
_UNKNOWN_MESSAGE_CODE = 10008
_INVALID_FORM_BODY_CODE = 50035
# Codes a ``message_reference`` field error may carry for a missing reply
# target. ``UNKNOWN_MESSAGE`` is what this module first assumed.
# ``REPLIES_UNKNOWN_MESSAGE`` is a candidate for what Discord really sends, not
# a confirmed one: the log that showed the failure prints only the item's
# message. Recognition does not depend on either code; see the message clause
# in _says_unknown_message.
_UNKNOWN_REFERENCE_CODES = frozenset({"UNKNOWN_MESSAGE", "REPLIES_UNKNOWN_MESSAGE"})


def _says_unknown_message(item: object) -> bool:
    """Whether one structured field error says the referenced message is unknown.

    Only ever called for an ``_errors`` item under the ``message_reference``
    field of a 50035. Inside that boundary an item counts by a known code, or
    by its own message being exactly "Unknown message".
    """
    if not isinstance(item, dict):
        return False
    code = item.get("code")
    message = item.get("message")
    return (isinstance(code, str) and code in _UNKNOWN_REFERENCE_CODES) or (
        isinstance(message, str) and message.strip().lower() == "unknown message"
    )


def _is_confirmed_invalid_reply_reference(error: discord.HTTPException) -> bool:
    """Whether Discord positively identified this reply's source as gone.

    Discord can return either top-level ``Unknown Message`` or an ``Invalid
    Form Body`` whose structured ``message_reference`` validation error says
    the message is unknown. That field error did not carry the bare code
    ``UNKNOWN_MESSAGE`` this check first required: a live refusal read "In
    message_reference: Unknown message" and was not recognised, so the reply
    was retried and dropped (#759).

    The boundary is the structured item, never rendered text: only an
    ``_errors`` item under ``message_reference`` of a 50035 is read. The same
    words in the top-level message, or under any other field, prove nothing,
    and a 50035 about another field is not proof that a plain send is safe.
    """
    if error.code == _UNKNOWN_MESSAGE_CODE:
        return True
    if error.code != _INVALID_FORM_BODY_CODE:
        return False

    def contains_unknown_message(node: object) -> bool:
        if isinstance(node, dict):
            errors = node.get("_errors")
            if isinstance(errors, list) and any(_says_unknown_message(item) for item in errors):
                return True
            return any(contains_unknown_message(value) for value in node.values())
        if isinstance(node, list):
            return any(contains_unknown_message(value) for value in node)
        return False

    errors = getattr(error, "_errors", None)
    return isinstance(errors, dict) and contains_unknown_message(errors.get("message_reference"))


def _reply_reference_error_codes(error: discord.HTTPException) -> list[str]:
    """The codes Discord gave for a refused ``message_reference``, for the log.

    Codes only (Discord's own constants, bounded): a refusal this module does
    not recognise is then visible in the journal by name.
    """
    if error.code != _INVALID_FORM_BODY_CODE:
        return []
    errors = getattr(error, "_errors", None)
    reference = errors.get("message_reference") if isinstance(errors, dict) else None
    codes: list[str] = []

    def collect(node: object) -> None:
        if isinstance(node, dict):
            items = node.get("_errors")
            if isinstance(items, list):
                for item in items:
                    code = item.get("code") if isinstance(item, dict) else None
                    if isinstance(code, str) and len(codes) < 5:
                        codes.append(code[:64])
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    collect(reference)
    return codes


def _prepare_owned_file_fallbacks(
    files: list[discord.File] | None,
) -> list[tuple[discord.File, int] | None] | None:
    """Prepare independent attachment streams before attempting a send.

    discord.py consumes and closes the supplied streams even when a reply is
    rejected.  Duplicating the already-open descriptor preserves the exact
    file object selected by the caller, rather than reopening a pathname that
    may now name something else.  The duplicate shares its offset until the
    send finishes; the saved position is restored only when a safe retry or
    plain-send fallback is actually attempted.
    """
    if not files:
        return []

    fallbacks: list[tuple[discord.File, int] | None] = []
    try:
        for file in files:
            original_pos = file.fp.tell()
            try:
                duplicate: io.BufferedIOBase = io.BufferedReader(
                    io.FileIO(os.dup(file.fp.fileno()), mode="rb", closefd=True)
                )
            except (AttributeError, OSError, ValueError):
                # BytesIO has no descriptor, but its immutable buffer can be
                # safely copied without borrowing or closing the caller's IO.
                if not isinstance(file.fp, io.BytesIO):
                    raise OSError("Discord file has no safe fallback stream")
                duplicate = io.BytesIO(file.fp.getvalue())
            fallbacks.append(
                (
                    discord.File(
                        duplicate,
                        filename=file.filename,
                        spoiler=file.spoiler,
                        description=file.description,
                    ),
                    original_pos,
                )
            )
    except (OSError, ValueError):
        for fallback in fallbacks:
            if fallback is not None:
                _close_generated_fallback_file(fallback[0])
        return None
    return fallbacks


def _fallback_files_after_reply_failure(
    files: list[discord.File] | None,
    prepared: list[tuple[discord.File, int] | None] | None,
) -> list[discord.File] | None:
    """Activate exactly one safe attachment set for a retry or fallback."""
    if not files:
        return []
    if prepared is None:
        return None

    fallback_files: list[discord.File] = []
    try:
        for index, replacement in enumerate(prepared):
            if replacement is not None:
                replacement_file, original_pos = replacement
                # Rewrap only after rewinding: discord.py records the starting
                # position in File.__init__ for its own multipart retries.
                replacement_file.fp.seek(original_pos)
                replacement_file.close()
                replacement_file = discord.File(
                    replacement_file.fp,
                    filename=replacement_file.filename,
                    spoiler=replacement_file.spoiler,
                    description=replacement_file.description,
                )
                prepared[index] = (replacement_file, original_pos)
                fallback_files.append(replacement_file)
    except (OSError, ValueError):
        _close_unused_fallback_files(prepared)
        return None
    return fallback_files


def _close_unused_fallback_files(files: list[tuple[discord.File, int] | None] | None) -> None:
    """Close prepared streams when the fallback was never needed."""
    for file in files or []:
        if file is not None:
            _close_generated_fallback_file(file[0])


def _close_generated_fallback_file(file: discord.File) -> None:
    """Close a wrapper and its duplicate stream, regardless of File ownership."""
    file.close()
    if not file.fp.closed:
        file.fp.close()


# Presence text per tool (moved from the OdinBot class attr, RFC-002 P4) —
# consumed by the tool loop's per-tool status updates.
TOOL_STATUS_LABELS: dict[str, str] = {
    "run_command": "Running a command",
    "run_script": "Executing a script",
    "run_command_multi": "Commanding multiple hosts",
    "read_file": "Reading a file",
    "apply_patch": "Applying a patch",
    "generate_file": "Forging an artifact",
    "post_file": "Delivering a file",
    "analyze_image": "Staring at a picture",
    "analyze_audio": "Listening to a recording",
    "analyze_pdf": "Suffering through a PDF",
    "web_search": "Googling it like a mortal",
    "fetch_url": "Fetching a URL",
    "http_probe": "Checking a pulse",
    "browser_read_page": "Reading a webpage",
    "browser_screenshot": "Screenshotting a page",
    "browser_read_table": "Parsing a table",
    "browser_click": "Clicking things",
    "browser_fill": "Filling out a form",
    "browser_evaluate": "Running browser JS",
    "manage_process": "Babysitting a process",
    "validate_action": "Checking if it's still alive",
    "schedule_task": "Scheduling a future problem",
    "list_schedules": "Reviewing pending regrets",
    "update_schedule": "Adjusting the timeline",
    "delete_schedule": "Cancelling a fate",
    "start_loop": "Starting a watch",
    "stop_loop": "Ending a watch",
    "list_loops": "Checking active watches",
    "parse_time": "Deciphering mortal time",
    "spawn_agent": "Delegating the suffering",
    "wait_for_agents": "Waiting on subordinates",
    "get_agent_results": "Collecting the findings",
    "list_agents": "Checking on the crew",
    "kill_agent": "Terminating a subordinate",
    "delegate_task": "Handing off work",
    "list_tasks": "Reviewing the queue",
    "cancel_task": "Killing a task",
    "send_to_agent": "Messaging a subordinate",
    "memory_manage": "Remembering, reluctantly",
    "search_audit": "Reviewing the audit log",
    "search_history": "Digging through history",
    "search_knowledge": "Consulting the knowledge base",
    "ingest_document": "Ingesting a document",
    "bulk_ingest_knowledge": "Bulk ingesting documents",
    "list_knowledge": "Listing known documents",
    "delete_knowledge": "Forgetting on purpose",
    "create_skill": "Teaching myself a new trick",
    "edit_skill": "Refining a skill",
    "delete_skill": "Unlearning",
    "list_skills": "Listing skills",
    "enable_skill": "Enabling a skill",
    "disable_skill": "Shelving a skill",
    "invoke_skill": "Running a skill",
    "install_skill": "Installing a skill",
    "export_skill": "Exporting a skill",
    "skill_status": "Checking a skill",
    "read_channel": "Reading the channel",
    "add_reaction": "Reacting",
    "create_poll": "Creating a poll",
    "purge_messages": "Purging messages",
    "generate_image": "Bothering the GPU",
    "manage_list": "Managing a list",
    "set_permission": "Adjusting permissions",
}


def close_open_fence(text: str) -> str:
    """Close a code block that a cut left open in a Discord-only copy.

    Uses the chunker's fence rule (a line starting with three backticks
    toggles a block); text with every block closed comes back unchanged.
    """
    if sum(1 for line in text.split("\n") if line.startswith("```")) % 2:
        return text + "\n```"
    return text


class ResponseDelivery:
    STATUS_DEBOUNCE: float = 5.0

    def __init__(self, *, channel_state, change_presence: Callable) -> None:
        self.channel_state = channel_state
        self.change_presence = change_presence
        self.active_tasks: int = 0
        self._presence_owners: WeakSet[asyncio.Task] = WeakSet()
        self.last_status_update: float = 0.0

    def end_presence_task(self, *, only_if_started: bool = False) -> None:
        """Release a slot synchronously, without touching the gateway."""
        owner = asyncio.current_task()
        if owner is not None and owner in self._presence_owners:
            self._presence_owners.discard(owner)
        elif only_if_started:
            # Guest chat and history loading can be cancelled before a start.
            return
        self.active_tasks = max(0, self.active_tasks - 1)

    async def set_status(
        self, text: str | None = None, task_start: bool = False, task_end: bool = False
    ) -> None:
        """Set Discord presence. Tracks active task count to avoid clearing while work remains."""
        if task_start:
            self.active_tasks += 1
            if (owner := asyncio.current_task()) is not None:
                self._presence_owners.add(owner)
        if task_end:
            self.end_presence_task()
        now = time.monotonic()
        is_finish = task_end and self.active_tasks == 0
        if not is_finish and now - self.last_status_update < self.STATUS_DEBOUNCE:
            return
        try:
            if self.active_tasks > 0 and text:
                activity = discord.Activity(type=discord.ActivityType.watching, name=text)
                await self.change_presence(activity=activity, status=discord.Status.online)
            elif self.active_tasks == 0:
                await self.change_presence(activity=None, status=discord.Status.online)
            self.last_status_update = now
        except Exception:
            log.debug("Presence update failed (non-fatal)", exc_info=True)

    async def send_with_retry(
        self,
        message,
        text: str,
        as_reply: bool = True,
        files: list[discord.File] | None = None,
    ) -> discord.Message | None:
        """Send with bounded retries and a narrow deleted-reply fallback.

        Only aiohttp's connector failures are retried: they prove a request
        never connected. Other transport failures have an unknown delivery
        outcome, so retrying could duplicate a message.
        """
        prepared_fallbacks = _prepare_owned_file_fallbacks(files) if as_reply else None
        # MultipartParameters closes File wrappers even on connector failure.
        # Reserve the bounded retry sets while the original is still open;
        # never reopen its pathname or reuse a consumed wrapper/stream.
        prepared_retries = [
            _prepare_owned_file_fallbacks(files) for _ in range(SEND_MAX_RETRIES - 1)
        ]
        fallback_files: list[discord.File] | None = None
        try:
            for attempt in range(SEND_MAX_RETRIES):
                attempt_files = files
                if attempt:
                    attempt_files = _fallback_files_after_reply_failure(
                        files, prepared_retries[attempt - 1]
                    )
                    if attempt_files is None:
                        log.error(
                            "Attachments cannot be safely replayed; not retrying the send"
                        )
                        return None
                try:
                    log.info(
                        "Sending message (attempt %d, reply=%s): %r",
                        attempt + 1,
                        as_reply,
                        text[:100],
                    )
                    kwargs: dict = {"files": attempt_files} if attempt_files else {}
                    if as_reply:
                        sent = await message.reply(text, **kwargs)
                    else:
                        sent = await message.channel.send(text, **kwargs)
                    log.info("Message sent successfully: msg_id=%s", sent.id if sent else "None")
                    return sent
                except discord.HTTPException as error:
                    if as_reply and _is_confirmed_invalid_reply_reference(error):
                        fallback_files = _fallback_files_after_reply_failure(
                            files, prepared_fallbacks
                        )
                        prepared_fallbacks = None
                        if fallback_files is None:
                            log.error(
                                "Reply target is gone, but attachments cannot be safely replayed; "
                                "not sending an incomplete fallback"
                            )
                            return None
                        log.info("Reply target is gone; sending one plain channel message")
                        try:
                            kwargs = {"files": fallback_files} if fallback_files else {}
                            sent = await message.channel.send(text, **kwargs)
                        except discord.HTTPException as fallback_error:
                            log.error(
                                "Plain-send fallback after invalid reply reference failed: %s",
                                fallback_error,
                            )
                            return None
                        except (ConnectionError, OSError) as fallback_error:
                            log.error(
                                "Plain-send fallback outcome is unknown; not retrying: %s",
                                fallback_error,
                            )
                            return None
                        log.info(
                            "Plain channel message sent: msg_id=%s", sent.id if sent else "None"
                        )
                        return sent
                    if as_reply:
                        reference_codes = _reply_reference_error_codes(error)
                        if reference_codes:
                            log.warning(
                                "Discord refused the reply's reference (%s); it is not a "
                                "missing message, so no plain-send fallback is made",
                                ", ".join(reference_codes),
                            )
                    # discord.py already handles its own HTTP retries. A server
                    # error can reach us even when the message was created.
                    log.error("Discord HTTP send failed; not retrying: %s", error)
                    return None
                except aiohttp.ClientConnectorError as error:
                    if attempt < SEND_MAX_RETRIES - 1:
                        log.warning(
                            "Discord connection failed before send (attempt %d): %s",
                            attempt + 1,
                            error,
                        )
                        await asyncio.sleep(1 + attempt)
                    else:
                        log.error(
                            "Discord connection failed after %d retries: %s",
                            SEND_MAX_RETRIES,
                            error,
                        )
                except (ConnectionError, OSError) as error:
                    log.error("Discord send outcome is unknown; not retrying: %s", error)
                    return None
            return None
        finally:
            _close_unused_fallback_files(prepared_fallbacks)
            for prepared in prepared_retries:
                _close_unused_fallback_files(prepared)
            for fallback_file in fallback_files or []:
                _close_generated_fallback_file(fallback_file)

    async def send_chunked(self, message, text: str) -> None:
        """Send a response, splitting into chunks if it exceeds Discord's limit.
        If the response is very long, send as a file attachment instead.
        Attaches any pending skill files to the first message; files past
        Discord's limit per message follow in further messages."""
        # Collect pending file attachments from skills (per-channel)
        pending = self.channel_state.pending_files.pop(str(message.channel.id), [])

        discord_files = [discord.File(io.BytesIO(data), filename=fname) for data, fname in pending]

        # A deliberately-silent turn (work done, nothing to add) delivers
        # nothing — Discord rejects empty content, and fabricating filler to
        # satisfy the API would be worse. Files still go out: an attachment
        # with no commentary is a complete reply.
        if not text.strip():
            if discord_files:
                await self.send_with_retry(message, "", files=discord_files[:DISCORD_MAX_FILES])
                await self._send_further_files(message, discord_files[DISCORD_MAX_FILES:])
            else:
                log.debug("Empty response with no files — nothing to send")
            return

        # If the response is extremely long, send as file
        if len(text) > DISCORD_MAX_LEN * 4:
            text_file = discord.File(
                io.BytesIO(text.encode("utf-8")),
                filename="response.md",
            )
            # The answer's own file always goes with its note.
            first = [*discord_files[: DISCORD_MAX_FILES - 1], text_file]
            await self.send_with_retry(
                message, "Response too long for chat, attached as file:", files=first
            )
            await self._send_further_files(message, discord_files[DISCORD_MAX_FILES - 1 :])
            return

        first_files = discord_files[:DISCORD_MAX_FILES]
        further_files = discord_files[DISCORD_MAX_FILES:]

        if len(text) <= DISCORD_MAX_LEN:
            if first_files:
                await self.send_with_retry(message, text, files=first_files)
            else:
                await self.send_with_retry(message, text)
            await self._send_further_files(message, further_files)
            return

        chunks: list[str] = []
        current = ""
        in_code_block = False
        code_block_lang = ""
        # Where the open block's own fence line starts in ``current`` while
        # that block has no content in this chunk yet; None otherwise.
        opener_at: int | None = None

        # Pre-split any lines longer than the chunk limit so the chunker
        # never encounters a single line that can't fit in one chunk.
        max_line_len = DISCORD_MAX_LEN - 20
        lines: list[str] = []
        for raw_line in text.split("\n"):
            while len(raw_line) > max_line_len:
                lines.append(raw_line[:max_line_len])
                raw_line = raw_line[max_line_len:]
            lines.append(raw_line)

        for line in lines:
            is_fence = line.startswith("```")
            # Decide the split with the fence state BEFORE this line: the
            # outgoing chunk must be closed/reopened for the block it is in.
            if len(current) + len(line) + 1 > DISCORD_MAX_LEN - 10:
                if (
                    in_code_block
                    and is_fence
                    and len(current) + len(line) + 1 <= DISCORD_MAX_LEN
                ):
                    # The closing fence fits the reserve kept for closing:
                    # it ends this chunk instead of opening the next one.
                    chunks.append(current + line + "\n")
                    current = ""
                    in_code_block = False
                    code_block_lang = ""
                    opener_at = None
                    continue
                if in_code_block and opener_at is not None:
                    # The block has no content here yet: move its opening
                    # fence to the next chunk instead of sending an empty block.
                    head, current = current[:opener_at], current[opener_at:]
                    if head.strip():
                        chunks.append(head)
                else:
                    if in_code_block:
                        current += "\n```"
                    if current.strip():
                        chunks.append(current)
                    current = ""
                    if in_code_block:
                        current = f"```{code_block_lang}\n"
                if in_code_block and len(current) + len(line) + 1 + 4 > DISCORD_MAX_LEN:
                    # A long language tag would push this chunk past the
                    # limit once closed: continue the block without it.
                    current = "```\n"
                opener_at = None
            if is_fence:
                if in_code_block:
                    in_code_block = False
                    code_block_lang = ""
                    opener_at = None
                else:
                    in_code_block = True
                    code_block_lang = line[3:].strip()
                    opener_at = len(current)
            elif in_code_block:
                opener_at = None
            current += line + "\n"

        if current.strip():
            chunks.append(current)

        for i, chunk in enumerate(chunks):
            if i == 0 and first_files:
                await self.send_with_retry(message, chunk, files=first_files)
            elif i == 0:
                await self.send_with_retry(message, chunk)
            else:
                await self.send_with_retry(message, chunk, as_reply=False)
        await self._send_further_files(message, further_files)

    async def _send_further_files(self, message, files: list[discord.File]) -> None:
        """Post the files a reply had no room for, a full message at a time."""
        for start in range(0, len(files), DISCORD_MAX_FILES):
            await self.send_with_retry(
                message, "", as_reply=False, files=files[start : start + DISCORD_MAX_FILES]
            )
