"""Message intake and pipeline orchestration (RFC-001 P9, RFC-002 P4).

``MessageIntake.handle`` is the ``on_message`` gating chain (secret scrub
→ cog commands → bot/webhook gates → allowlists → channel enablement →
mention gate → dedup → bot-message buffering → attachments).
``MessagePipeline.run`` is the old ``_handle_message``
(per-channel lock + thread-context inheritance) and ``_run_inner`` the old
``_handle_message_inner`` (guest/tool routing, skill handoff, history
persistence + error sanitization, reflection dispatch, delivery hand-off).

Narrow-deps since RFC-002 P4: live roots (config, the bot user — None
until login) come in as provider callables; the LLM surface as the
gateway; components as themselves. The intake owns the secret patterns,
the allowlist checks, and attachment processing; the pipeline hands
housekeeping to the Housekeeping component. Patch seams live on the
owning components now (``bot.pipeline.run``, ``bot.intake
._process_attachments``), not on bot delegates.
"""

from __future__ import annotations

import asyncio
import io
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord

from ..async_utils import fire_and_forget
from ..credential_redaction import SECRET_SCRUB_PATTERNS as SECRET_SCRUB_PATTERNS
from ..credential_redaction import check_for_secrets as check_for_secrets
from ..credential_redaction import redact_credentials
from ..error_presentation import (
    INCOMPLETE_RESPONSE_NOTE,
    LLM_SETUP_TEXT,
    TURN_TIME_LIMIT_TEXT,
    format_user_facing_error,
    user_facing_llm_failure,
)
from ..llm.cache_session import (
    bind_session,
    capture_turn_sessions,
    channel_session_id,
    current_session_id,
    in_new_session,
)
from ..llm.secret_scrubber import scrub_output_secrets
from ..odin_log import get_logger
from ..sessions.manager import CHAT_RESPONSE_MAX_CHARS
from . import auto_steer
from .delivery import DISCORD_MAX_FILES
from .response_guards import combine_bot_messages, scrub_response_secrets
from .typing_keeper import turn_typing

if TYPE_CHECKING:
    from ..permissions.manager import PermissionManager
    from ..sessions.manager import SessionManager
    from .attachments import AttachmentResult
    from .channel_config import ChannelConfigManager
    from .channel_logger import ChannelLogger
    from .channel_state import ChannelStateRegistry
    from .delivery import ResponseDelivery
    from .housekeeping import Housekeeping
    from .llm_gateway import LLMGateway
    from .prompts import PromptBuilder
    from .tool_loop import ToolLoopRunner
    from .turn_recorder import TurnRecorder
    from .turn_resume import TurnResumeManager

log = get_logger("discord")

@dataclass(frozen=True)
class MessageIntakeDeps:
    """The true dependency surface of the intake gating chain."""

    get_config: Callable  # live root — replaced by config hot-reload
    get_user: Callable  # live — None until the gateway login completes
    channel_logger: ChannelLogger
    channel_config: ChannelConfigManager
    channel_state: ChannelStateRegistry
    sessions: SessionManager
    pipeline: MessagePipeline  # the post-gate hand-off
    tool_executor: Any = None  # authorized full attachment output retention


def _reply_kwargs(reply_context: str | None) -> dict[str, Any]:
    """A reply's quoted history as a keyword, or none: other calls stay as before."""
    return {"reply_context": reply_context} if reply_context else {}


def _live_update_kwargs(tool_loop: Any, message: Any) -> dict[str, Any]:
    """The live-updates capability while they are on for this channel (its
    override, its guild's, else ``discord.live_updates``), or none: with them
    off the call is exactly as before."""
    enabled = getattr(tool_loop, "live_updates_enabled_for", None)
    if not callable(enabled):
        return {}
    guild = getattr(message, "guild", None)
    guild_id = str(guild.id) if guild is not None else None
    return {"live_updates": True} if enabled(guild_id, str(message.channel.id)) else {}


def history_row(message: Any, content: str) -> tuple[str, dict[str, Any]]:
    """A person's message as the session stores it: the tagged text and the
    add_message keywords (shared by a turn's own request and an auto-steered
    follow-up)."""
    # Prefix with display name so the LLM knows who's talking
    display_name = message.author.display_name or message.author.name
    is_dm = getattr(message.channel, "guild", None) is None
    channel_name = (f"DM with {display_name}" if is_dm else getattr(message.channel, "name", None))
    return f"[{display_name}]: {content}", {
        "user_id": str(message.author.id), "message_id": str(message.id),
        "channel_name": channel_name, "is_dm": is_dm,
    }


def with_current_media(
    history: list[dict[str, str]], message_id: str, text: str, blocks: list[dict],
) -> list[dict]:
    """Project only the identified current user row as multimodal.

    The tool loop marks the last row as the current request. Keep the identified
    row there even if history projection put other rows after it or omitted it.
    Never modify a different user's historical message or pass IDs to the LLM.
    """
    if not blocks:
        return history
    prior: list[dict] = []
    for row in history:
        if row.get("message_id") == message_id and row["role"] == "user":
            text = row["content"]
        else:
            prior.append(row)
    return [*prior, {"role": "user", "content": [*blocks, {"type": "text", "text": text}]}]


def _voice_only_failure(typed: str, number_of_files: int, reasons: list[str]) -> str | None:
    """Only failed voice notes can leave a spoken request with nothing to act on."""
    if typed.strip() or not reasons or len(reasons) != number_of_files:
        return None
    return "Could not process the audio. " + " ".join(dict.fromkeys(reasons))


async def process_message_attachments(
    message: Any, content: str = "", *, config: Any, sessions: Any, tool_executor: Any = None,
    audio_provider: Any = None, workspace_id: str | None = None,
) -> AttachmentResult:
    """Process a message's attachments via AttachmentProcessor.

    Returns inline text and ordered typed media. Discord intake and web chat share it:
    ``message`` needs ``attachments`` (filename, size, content_type, read()),
    ``channel.id``, ``id`` and ``author.id``. (Moved verbatim from the bot,
    RFC-002 P4, then out of MessageIntake.)
    """
    from .attachments import (
        AttachmentProcessor,
        AttachmentResult,
        ChatAudioIntake,
        infer_attachment_intent,
        is_voice_note,
    )

    if not message.attachments:
        return AttachmentResult()

    from ..audio import enabled_async
    from ..tools.output_authorization import request_scope_id

    cfg = config.attachments if hasattr(config, "attachments") else None
    processor = AttachmentProcessor(
        **({"temp_dir": cfg.temp_directory,
            "inline_max_bytes": cfg.inline_text_max_bytes,
            "preview_max_chars": cfg.preview_max_chars,
            "large_preview_chars": cfg.large_preview_chars,
            "archive_max_bytes": cfg.archive_max_bytes,
            "archive_max_files": cfg.archive_max_files,
            "archive_extract_max_bytes": cfg.archive_extract_max_bytes,
            "archive_preview_total_chars": cfg.archive_preview_total_chars,
            "archive_preview_file_max_bytes": cfg.archive_preview_file_max_bytes,
            "image_max_bytes": cfg.image_max_bytes,
            "pdf_max_bytes": cfg.pdf_max_bytes,
            "retention_hours": cfg.retention_hours,
            } if cfg else {})
    )

    recent_assistant = None
    session = sessions.get(str(message.channel.id))
    if session and session.messages:
        for m in reversed(session.messages):
            if m.role == "assistant":
                recent_assistant = m.content
                break

    intent = infer_attachment_intent(content, recent_assistant)

    result = await processor.process(
        message.attachments,
        channel_id=str(message.channel.id),
        message_id=workspace_id or str(message.id),
        intent=intent,
        audio=ChatAudioIntake(
            enabled=await enabled_async(audio_provider), user_id=str(message.author.id),
            credential=request_scope_id.get(), source_message_id=str(message.id),
            caption=scrub_output_secrets(content),
            voice=is_voice_note(message),
        ),
    )

    if result.warnings:
        for w in result.warnings:
            log.warning("Attachment warning: %s", w)

    retained = result.retained_content
    if retained and tool_executor is not None:
        try:
            manifest = tool_executor.retain_attachments(
                retained, tool_name="get_tool_output", user_id=str(message.author.id),
                channel_id=str(message.channel.id),
            )
            result.inline_text += (
                "\n[Full attachment contents, in labelled source order. "
                "Retrieve via the existing authorized get_tool_output path; "
                "decode and concatenate binary pages before ingestion.]\n" + json.dumps(manifest)
            )
        except Exception:
            log.exception("Attachment output retention failed")
            result.inline_text += (
                "\n[Full-content output retrieval unavailable; no cursor was issued.]"
            )
    return result


class MessageIntake:
    def __init__(self, deps: MessageIntakeDeps) -> None:
        self._get_config = deps.get_config
        self._get_user = deps.get_user
        self._channel_logger = deps.channel_logger
        self._channel_config = deps.channel_config
        self._channel_state = deps.channel_state
        self._sessions = deps.sessions
        self._pipeline = deps.pipeline
        self._tool_executor = getattr(deps, "tool_executor", None)

    def is_allowed_user(self, user: discord.User | discord.Member) -> bool:
        if not self._get_config().discord.allowed_users:
            return True
        return str(user.id) in self._get_config().discord.allowed_users

    def is_allowed_channel(self, channel_id: int) -> bool:
        if not self._get_config().discord.channels:
            return True
        return str(channel_id) in self._get_config().discord.channels

    async def _process_attachments(
        self, message: discord.Message, content: str = ""
    ) -> AttachmentResult:
        """Process attachments via AttachmentProcessor (see process_message_attachments)."""
        return await process_message_attachments(
            message, content, config=self._get_config(), sessions=self._sessions,
            tool_executor=self._tool_executor, audio_provider=self._pipeline.active_client,
        )

    async def handle(self, message: discord.Message) -> None:
        from .attachments import is_voice_note, pin_workspaces
        from .tool_loop_helpers import _ALLOWED_WEBHOOK_IDS

        # Passive channel log — every guild message, including our own, before any filtering
        self._channel_logger.log_message(
            message, content=redact_credentials(message.content or ""),
        )

        # Never respond to our own messages
        if message.author == self._get_user():
            return

        # Secret scrubbing runs BEFORE anything that inspects the message
        # content (the executor flow). If a user posts a
        # credential, we delete + scrub first so nothing else sees it.
        pre_content = (message.content or "").strip()
        if pre_content and check_for_secrets(pre_content):
            try:
                self._sessions.scrub_secrets(str(message.channel.id), pre_content)
            except Exception:
                log.exception("scrub_secrets failed in early pre-filter")
            try:
                await message.delete()
                deleted = True
            except discord.NotFound:
                # Message already gone (user deleted it, auto-mod beat us, …).
                # Not a failure — just skip the delete and still warn the author.
                deleted = True
            except discord.Forbidden:
                deleted = False
            except discord.HTTPException:
                # Rate limits, network glitches — treat as "could not delete"
                # so the user sees the fallback notice and we don't crash
                # on_message and skip the notification.
                deleted = False
            try:
                if deleted:
                    await message.channel.send(
                        f"{message.author.mention} I detected a secret/credential in "
                        "your message. I've deleted it and scrubbed it from my history."
                    )
                else:
                    await message.channel.send(
                        f"{message.author.mention} I detected a secret/credential in "
                        "your message. I've scrubbed it from my history. "
                        "I couldn't delete the message — please delete it manually."
                    )
            except Exception:
                log.exception("Failed to send secret-scrub notice (non-fatal)")
            return

        from_another_bot = False
        if message.author.bot:
            # Ignore specific bot IDs unless they explicitly @mention us in message text
            if str(message.author.id) in self._get_config().discord.ignore_bot_ids:
                mention_str = f"<@{self._get_user().id}>" if self._get_user() else ""
                if mention_str not in (message.content or ""):
                    return
            # Allow specific webhooks (via ALLOWED_WEBHOOK_IDS env var)
            is_allowed_webhook = (
                message.webhook_id and str(message.webhook_id) in _ALLOWED_WEBHOOK_IDS
            )
            _bot_gid = str(message.guild.id) if message.guild else None
            _bot_cid = str(message.channel.id)
            _respond_bots = self._channel_config.should_respond_to_bots(
                _bot_gid,
                _bot_cid,
                self._get_config().discord.respond_to_bots,
            )
            if not is_allowed_webhook and not _respond_bots:
                return
            # Snapshot intake admission. Buffering and channel locks can
            # outlive a live config change; provenance must not rejudge it.
            from_another_bot = True

        is_test_webhook = message.webhook_id and str(message.webhook_id) in _ALLOWED_WEBHOOK_IDS
        if not is_test_webhook and not self.is_allowed_user(message.author):
            return
        if not self.is_allowed_channel(message.channel.id):
            return

        # Per-channel enabled check (channel override > guild default > global)
        guild_id = str(message.guild.id) if message.guild else None
        channel_id_str = str(message.channel.id)
        if not self._channel_config.is_enabled(guild_id, channel_id_str):
            return

        # Per-channel require_mention check (channel override > guild default > global)
        # Bot messages skip this gate — they go into the buffer and the mention
        # check happens after all segments are collected.
        _require_mention = self._channel_config.should_require_mention(
            guild_id,
            channel_id_str,
            self._get_config().discord.require_mention,
        )
        if _require_mention:
            is_dm = not hasattr(message.channel, "guild") or message.channel.guild is None
            is_bot_buffered = message.author.bot and self._channel_config.should_respond_to_bots(
                guild_id,
                channel_id_str,
                self._get_config().discord.respond_to_bots,
            )
            if not is_dm and not is_bot_buffered:
                is_mentioned = self._get_user() and (
                    self._get_user().mentioned_in(message)
                    or f"<@{self._get_user().id}>" in (message.content or "")
                )
                if not is_mentioned:
                    return

        log.info(
            "on_message fired: msg_id=%s channel=%s content=%r",
            message.id,
            message.channel.id,
            message.content[:80],
        )

        # Dedup: skip if we've already processed this exact message
        if self._channel_state.seen_message(message.id):
            log.warning("Duplicate on_message for msg_id=%s, skipping", message.id)
            return

        # Buffer rapid-fire bot messages (e.g. code blocks split across messages)
        # Wait 2s after each bot message to see if more follow, then process all
        # at once. Use the per-channel override (not the raw global flag) so this
        # agrees with the mention gate above — otherwise a channel that opts out
        # of bot replies still gets its bot messages buffered and answered.
        if message.author.bot and self._channel_config.should_respond_to_bots(
            guild_id,
            channel_id_str,
            self._get_config().discord.respond_to_bots,
        ):
            buf_key = (str(message.channel.id), str(message.author.id))
            if buf_key not in self._channel_state.bot_msg_buffer:
                self._channel_state.bot_msg_buffer[buf_key] = []
            buf = self._channel_state.bot_msg_buffer[buf_key]
            if len(buf) >= self._channel_state.bot_msg_buffer_max:
                log.warning("Bot buffer full (%d msgs) for %s, dropping oldest", len(buf), buf_key)
                buf.pop(0)
            buf.append(message)

            # Cancel previous timer for this bot+channel
            if buf_key in self._channel_state.bot_msg_tasks:
                self._channel_state.bot_msg_tasks[buf_key].cancel()

            # Set new timer — process after delay of silence
            async def _flush_bot_buffer(key, orig_msg):
                await asyncio.sleep(self._channel_state.bot_msg_buffer_delay)
                parts = self._channel_state.bot_msg_buffer.pop(key, [])
                self._channel_state.bot_msg_tasks.pop(key, None)
                if not parts:
                    return
                contents = [scrub_output_secrets(part.content or "") for part in parts]
                combined = combine_bot_messages(contents)
                log.info(
                    "Bot buffer flushed: %d messages from %s combined", len(parts), orig_msg.author
                )
                # require_mention for bots: check if ANY buffered part mentions us
                _bot_guild_id = str(orig_msg.guild.id) if orig_msg.guild else None
                _bot_channel_id = str(orig_msg.channel.id)
                _bot_require = self._channel_config.should_require_mention(
                    _bot_guild_id,
                    _bot_channel_id,
                    self._get_config().discord.require_mention,
                )
                if _bot_require:
                    # This delayed path can run while the gateway is detaching
                    # or before it has supplied bot.user. A missing identity
                    # cannot establish a mention, so fail closed.
                    bot_user = self._get_user()
                    if bot_user is None:
                        log.warning(
                            "Bot buffer discarded: mention required but bot identity "
                            "is unavailable for %s", orig_msg.channel.id,
                        )
                        return
                    mention_str = f"<@{bot_user.id}>"
                    mention_nick = f"<@!{bot_user.id}>"
                    if not any(mention_str in p or mention_nick in p for p in contents):
                        log.info(
                            "Bot buffer discarded: no mention found in %d messages from %s",
                            len(parts),
                            orig_msg.author,
                        )
                        return
                # Strip mention from combined content
                if self._get_user():
                    combined = combined.replace(f"<@{self._get_user().id}>", "").strip()
                    combined = combined.replace(f"<@!{self._get_user().id}>", "").strip()
                media_blocks: list[dict] = []
                voice_errors: list[str] = []
                number_of_files = sum(len(part.attachments) for part in parts)
                caption = combined
                # The saved attachments stay until the turn that reads them ends.
                with pin_workspaces(
                    str(orig_msg.channel.id), [str(part.id) for part in parts]
                ):
                    for part in parts:
                        result = await self._process_attachments(part, caption)
                        if result.inline_text:
                            combined = "\n\n".join(filter(None, (
                                combined, scrub_output_secrets(result.inline_text),
                            )))
                        media_blocks.extend(result.media_blocks)
                        if is_voice_note(part):
                            voice_errors.extend(result.audio_failures.values())
                    audio_error = _voice_only_failure(caption, number_of_files, voice_errors)
                    if audio_error:
                        await orig_msg.channel.send(audio_error)
                    elif combined or media_blocks:
                        await self._pipeline.run(
                            orig_msg,
                            combined or "(see attached image)",
                            media_blocks=media_blocks,
                            from_another_bot=True,
                        )

            # The debounce index stops owning this task as soon as it wakes.
            # Retirement must still find it throughout attachments and delivery.
            task = asyncio.create_task(_flush_bot_buffer(buf_key, message))
            self._channel_state.bot_msg_tasks[buf_key] = task

            def discard_unflushed(done: asyncio.Task) -> None:
                # A superseded timer must leave the new timer's parts alone.
                if self._channel_state.bot_msg_tasks.get(buf_key) is done:
                    self._channel_state.bot_msg_tasks.pop(buf_key)
                    self._channel_state.bot_msg_buffer.pop(buf_key, None)

            task.add_done_callback(discard_unflushed)
            track = self._channel_state.track_delivery_task
            if track is not None and not track(task, buffered=True):
                task.cancel()
            return

        content = message.content
        # Strip the bot mention from the message if present
        if self._get_user() and self._get_user().mentioned_in(message):
            content = content.replace(f"<@{self._get_user().id}>", "").strip()
            content = content.replace(f"<@!{self._get_user().id}>", "").strip()

        from .reply_context import forwarded_snapshots, reply_reference

        # A person's reply to an earlier message gets that message as quoted
        # history (#745); so does a message they forward, whose text and files
        # Discord keeps outside its content (#897). Every other message takes
        # the unchanged path.
        reference = reply_reference(
            message, self._get_user(),
            enabled=getattr(self._get_config().discord, "reply_context", True),
        )
        forwarded = forwarded_snapshots(message)

        # The saved attachments stay until the turn that reads them ends.
        with pin_workspaces(str(message.channel.id), [str(message.id)]):
            # Handle file attachments — append file contents to the message
            result = await self._process_attachments(message, content)
            media_blocks = result.media_blocks
            if reference is None and is_voice_note(message) and (audio_error := _voice_only_failure(
                content, len(message.attachments), list(result.audio_failures.values()),
            )):
                await message.channel.send(audio_error)
                return
            if result.inline_text:
                attachment_text = scrub_output_secrets(result.inline_text)
                content = f"{content}\n\n{attachment_text}" if content else attachment_text

            # A reply with no text of its own (just the mention) still asks
            # about the message it points at, and a forward about what it carries.
            if not content and not media_blocks and reference is None and not forwarded:
                return

            if not content and media_blocks:
                content = "(see attached image)"

            # Check for secrets, scrub from history and delete the message.
            if check_for_secrets(content):
                self._sessions.scrub_secrets(str(message.channel.id), content)
                # Deletion can fail for more than just Forbidden — the message may
                # already be gone (NotFound) or we may be rate-limited
                # (HTTPException). Catching only Forbidden let those propagate out
                # of on_message, so the user never even got the scrub notice.
                deleted = False
                try:
                    await message.delete()
                    deleted = True
                except discord.NotFound:
                    deleted = True  # already gone — treat as deleted
                except (discord.Forbidden, discord.HTTPException) as e:
                    log.warning("Could not delete secret-bearing message: %s", e)
                note = (
                    "I've deleted it and scrubbed it from my history."
                    if deleted
                    else "I've scrubbed it from my history. I couldn't delete the "
                    "message — please delete it manually."
                )
                try:
                    await message.channel.send(
                        f"{message.author.mention} I detected a secret/credential "
                        f"in your message. {note}"
                    )
                except discord.HTTPException:
                    pass  # best-effort notice; the scrub already happened
                return

            # Added after the secret check, which judges the reply's own text:
            # a credential quoted from an old message is masked, never a reason
            # to delete the new reply.
            reply_context = None
            if reference is not None or forwarded:
                content, media_blocks, reply_context = await self._with_reply_context(
                    message, reference, forwarded, content, media_blocks
                )

            await self._pipeline.run(
                message,
                content,
                media_blocks=media_blocks,
                from_another_bot=from_another_bot,
                **_reply_kwargs(reply_context),
            )

    async def _with_reply_context(
        self, message: discord.Message, reference: Any, forwarded: list[Any],
        content: str, media_blocks: list[dict],
    ) -> tuple[str, list[dict], str]:
        """The message's text and images, with the message it replies to (or
        what it forwards) added; and the quoted history itself."""
        from .attachments import DEFAULT_IMAGE_MAX_BYTES
        from .reply_context import (
            NO_FORWARD_TEXT,
            NO_OWN_TEXT,
            build_forward_context,
            build_reply_context,
            compose_reply_turn,
        )

        attachments = getattr(self._get_config(), "attachments", None)
        image_max_bytes = getattr(attachments, "image_max_bytes", None) or DEFAULT_IMAGE_MAX_BYTES
        images: list[dict] = []
        try:
            if reference is not None:
                context, images = await build_reply_context(
                    message, reference, bot_user=self._get_user(), image_max_bytes=image_max_bytes,
                )
            else:
                context, images = await build_forward_context(
                    message, forwarded, image_max_bytes=image_max_bytes,
                )
        except Exception:
            # The message's own text and files are never lost to its reference.
            log.exception("Reply context failed for message %s", message.id)
            context = (
                f"[Replying to message {reference.message_id}, which could not be loaded.]"
                if reference is not None else "[A forwarded message, which could not be read.]"
            )
        no_text = NO_OWN_TEXT if reference is not None else NO_FORWARD_TEXT
        return (
            compose_reply_turn(context, content, no_text), [*media_blocks, *images], context,
        )


def preserved_turn_marker(tools_used: list[str], turn_resume) -> str:
    """The history note left for a turn a capacity outage preserved.

    It names the resume paths that really exist: with automatic resume off
    (the manager's own setting) it does not claim the turn resumes by itself.
    With it on, the long-standing text is unchanged.
    """
    tools_note = f" after using tools ({', '.join(tools_used[:5])})" if tools_used else ""
    try:
        auto_resume = bool(turn_resume.resume_settings()[0])
    except Exception:
        auto_resume = True
    paths = (
        "it auto-resumes when capacity returns, or the user can say 'resume'."
        if auto_resume
        else "automatic resume is off, so the user can say 'resume' to continue it."
    )
    return (
        "[Previous request was interrupted by a model-capacity "
        f"outage{tools_note}. Its work is PRESERVED and resumable — {paths}]"
    )


@dataclass(frozen=True)
class MessagePipelineDeps:
    """The true dependency surface of the message pipeline."""

    channel_state: ChannelStateRegistry  # per-channel locks, pending files, ops
    sessions: SessionManager
    permissions: PermissionManager  # guest-tier routing
    llm_gateway: LLMGateway  # owns the swappable provider clients
    prompt_builder: PromptBuilder
    turn_recorder: TurnRecorder  # context traces + operational reflection
    tool_loop: ToolLoopRunner  # the tools route
    delivery: ResponseDelivery  # status, retries, chunked sends
    housekeeping: Housekeeping  # post-turn cache maintenance
    # Suspended-turn resume manager (None = feature off). Default keeps every
    # existing construction working; wiring passes the real manager.
    turn_resume: TurnResumeManager | None = None


class MessagePipeline:
    def __init__(self, deps: MessagePipelineDeps) -> None:
        self._channel_state = deps.channel_state
        self._sessions = deps.sessions
        self._permissions = deps.permissions
        self._llm_gateway = deps.llm_gateway
        self._prompt_builder = deps.prompt_builder
        self._turn_recorder = deps.turn_recorder
        self._tool_loop = deps.tool_loop
        self._delivery = deps.delivery
        self._housekeeping = deps.housekeeping
        self._turn_resume = deps.turn_resume

    @property
    def active_client(self) -> Any:
        return self._llm_gateway.active_client

    async def run(
        self,
        message: discord.Message,
        content: str,
        *,
        media_blocks: list[dict] | None = None,
        from_another_bot: bool | None = None,
        reply_context: str | None = None,
    ) -> None:
        channel_id = str(message.channel.id)

        # Acquire per-channel lock — messages queue naturally via the lock
        lock = self._channel_state.channel_locks.setdefault(channel_id, asyncio.Lock())
        ticket = None
        if lock.locked():
            # Auto-steer: a requester's follow-up goes into their running
            # turn. Off, or not eligible: None, and the message waits below.
            offered = await self._offer_to_running_turn(
                message, content, media_blocks, from_another_bot
            )
            if offered == "duplicate":
                return
            ticket = offered
            # The current lock: cleanup may replace an idle channel's lock
            # while the offer awaited (admission rechecked it synchronously).
            lock = self._channel_state.channel_locks.setdefault(channel_id, asyncio.Lock())

        async with self._channel_state.auto_claim_held(ticket), lock:
            if ticket is not None and ticket.consumed:
                # The running turn took it; never run it a second time. Not
                # consumed (the turn ended first): it runs once, below.
                return
            if ticket is None and self._channel_state.auto_steer_claimed(str(message.id)):
                # A copy may have passed intake dedup before another delivery
                # claimed the id, then yielded for attachments, the ledger or
                # this lock. Only the ticket holder may run a fallback.
                return
            # Thread context inheritance: if this is a thread with no session yet,
            # seed it with the parent channel's summary so context carries over.
            # Must be inside the lock to prevent two concurrent messages from
            # both seeding the thread and to safely access parent session state.
            if isinstance(message.channel, discord.Thread) and message.channel.parent:
                parent_id = str(message.channel.parent.id)
                parent_name = getattr(message.channel.parent, "name", parent_id)
                thread_session = self._sessions.get_or_create(channel_id)
                if not thread_session.messages:
                    parent_session = self._sessions.get_or_create(parent_id)
                    if parent_session.messages or parent_session.summary:
                        # Copy the parent's summary and last few messages for context
                        # Mark as inherited so the LLM distinguishes thread-native
                        # context from parent-channel context
                        _inherited_tag = f"[INHERITED FROM #{parent_name}]"
                        if parent_session.summary:
                            thread_session.summary = f"{_inherited_tag} {parent_session.summary}"
                        else:
                            thread_session.summary = ""
                        # Include recent parent messages as additional context
                        recent = parent_session.messages[-6:]
                        if recent:
                            parent_context = "\n".join(
                                f"{m.role}: {m.content[:300]}" for m in recent
                            )
                            _ctx_block = (
                                f"{_inherited_tag} Parent channel context:\n{parent_context}"
                            )
                            if thread_session.summary:
                                thread_session.summary += f"\n{_ctx_block}"
                            else:
                                thread_session.summary = _ctx_block
                        log.info(
                            "Thread %s inherited context from parent #%s (%s)",
                            channel_id,
                            parent_name,
                            parent_id,
                        )

            # One cache conversation per channel session, around the whole
            # request: history compaction, guest chat, the tool loop and a
            # skill hand-off reply all carry the channel's session ID.
            with bind_session(channel_session_id(channel_id)):
                # Whether this invocation's turn absorbs an auto-steered
                # follow-up decides how a rollback removes its request row.
                absorption = auto_steer.ABSORPTION.set(
                    auto_steer.Absorption(owner=asyncio.current_task())
                )
                try:
                    await self._run_inner(
                        message,
                        content,
                        channel_id,
                        media_blocks=media_blocks,
                        from_another_bot=from_another_bot,
                        reply_context=reply_context,
                    )
                finally:
                    auto_steer.ABSORPTION.reset(absorption)

    async def _offer_to_running_turn(
        self,
        message: discord.Message,
        content: str,
        media_blocks: list[dict] | None,
        from_another_bot: bool | None,
    ) -> Any:
        """Auto-steer (``discord.auto_steer``): offer a person's follow-up to
        their running Discord chat turn.

        Returns a MessageTicket, ``"duplicate"`` (another copy of this
        Discord message is already claimed: drop this one) or None (today's
        path). The live setting is read first; with it off nothing else runs.
        """
        enabled = getattr(self._tool_loop, "auto_steer_enabled_for", None)
        if not callable(enabled):
            return None
        guild = getattr(message, "guild", None)
        guild_id = str(guild.id) if guild is not None else None
        channel_id = str(message.channel.id)
        if not enabled(guild_id, channel_id):
            return None
        if (
            from_another_bot
            or getattr(message.author, "bot", None) is not False
            or getattr(message, "webhook_id", None) is not None
            or self._is_resume_command(message, media_blocks)
        ):
            return None
        message_id = str(message.id)
        if self._channel_state.auto_steer_claimed(message_id):
            return "duplicate"
        if not await self._tool_loop.auto_steer_admissible(message):
            return None
        # Everything again after the await, in one synchronous step with the
        # admission: the turn, the setting and the lock may have changed.
        lock = self._channel_state.channel_locks.get(channel_id)
        if lock is None or not lock.locked() or not enabled(guild_id, channel_id):
            return None
        from ..turn_state.codec import compute_content_digest

        tagged, row = history_row(message, content)
        sessions = self._sessions

        def record() -> None:
            sessions.add_message(channel_id, "user", tagged, **row)

        display_name = message.author.display_name or message.author.name
        user_id = str(message.author.id)
        # The "everyone" sub-setting widens admission from the requester to
        # anyone who may /steer the turn on purpose (an admin), text only.
        everyone_for = getattr(self._tool_loop, "auto_steer_everyone_for", None)
        # The global sub-setting can be inherited by a guild, never by a DM.
        everyone = bool(guild_id and callable(everyone_for) and everyone_for(guild_id, channel_id))
        return self._channel_state.admit_message(
            channel_id,
            user_id=user_id,
            message_id=message_id,
            display_name=str(display_name),
            text=content,
            media_blocks=list(media_blocks or ()),
            content_digest=compute_content_digest(getattr(message, "content", "") or ""),
            workspace_ids=[message_id] if getattr(message, "attachments", None) else [],
            record=record,
            everyone=everyone,
            sender_may_steer=everyone and bool(self._permissions.is_admin(user_id)),
            has_attachments=bool(getattr(message, "attachments", None)),
        )

    def _is_resume_command(self, message: discord.Message, media_blocks: list[dict] | None) -> bool:
        """The intake's own resume test: a bare ``resume``/``continue`` with a
        resume manager and no media is a command, never a follow-up."""
        if self._turn_resume is None or media_blocks:
            return False
        try:
            return bool(self._turn_resume.is_resume_command(getattr(message, "content", "") or ""))
        except Exception:
            log.exception("Resume-command check failed; the message keeps its own turn")
            return True

    def _drop_request_row(self, channel_id: str, message: discord.Message) -> None:
        """Roll back this invocation's own request row. After an absorbed
        follow-up it is no longer the last row: remove it by its id and keep
        the follow-ups. Otherwise exactly the old last-row removal."""
        marker = auto_steer.ABSORPTION.get()
        if marker is not None and marker.absorbed:
            self._sessions.remove_user_message(channel_id, str(message.id))
        else:
            self._sessions.remove_last_message(channel_id, "user")

    async def _run_inner(
        self,
        message: discord.Message,
        content: str,
        channel_id: str,
        *,
        media_blocks: list[dict] | None = None,
        from_another_bot: bool | None = None,
        reply_context: str | None = None,
    ) -> None:
        from .tool_loop_helpers import _EMPTY_RESPONSE_FALLBACK

        user_id = str(message.author.id)
        display_name = message.author.display_name or message.author.name
        tagged_content, row = history_row(message, content)
        self._sessions.add_message(channel_id, "user", tagged_content, **row)

        # Preserve result-scoped accounting before string scrubbing/fallbacks.
        # Transport failures are not accepted generations; partial replies are.
        direct_response = None
        direct_started_ns = 0
        direct_duration_ms = 0
        direct_history = []
        direct_prompt = ""
        direct_message_id = str(message.id)
        history_kwargs = {"current_message_id": direct_message_id} if media_blocks else {}
        try:
            is_guest = self._permissions.is_guest(str(message.author.id))
            already_sent = False
            is_error = False
            tools_used: list[str] = []
            handoff = False

            if is_guest:
                # Guest tier: chat only, no tools
                log.info("Guest tier user %s, chat route (no tools)", message.author.id)
                # Guests use full history (with compaction)
                text_history = await self._sessions.get_history_with_compaction(
                    channel_id, **history_kwargs,
                )
                history = with_current_media(
                    text_history, direct_message_id, tagged_content, media_blocks or [],
                )
                if self._llm_gateway.active_client:
                    chat_prompt = self._prompt_builder.build_chat_prompt(
                        channel=message.channel,
                        user_id=user_id,
                        query=content,
                    )
                    try:
                        direct_started_ns = time.monotonic_ns()
                        response = await self._llm_gateway.chat(
                            messages=history,
                            system=chat_prompt,
                        )
                        direct_response = response
                        direct_history = text_history
                        direct_prompt = chat_prompt
                        direct_duration_ms = (time.monotonic_ns() - direct_started_ns) // 1_000_000
                        if not response:
                            response = _EMPTY_RESPONSE_FALLBACK
                        log.info("LLM response: %r", response[:200])
                    except Exception as e:
                        log.warning("LLM chat failed: %s", e, exc_info=e)
                        response = user_facing_llm_failure(e)
                        from ..llm.errors import LLMIncompleteResponseError

                        if isinstance(e, LLMIncompleteResponseError):
                            direct_response = e.partial_text
                            direct_history = text_history
                            direct_prompt = chat_prompt
                            direct_duration_ms = (
                                time.monotonic_ns() - direct_started_ns
                            ) // 1_000_000
                            response = (
                                e.partial_text + "\n\n" + INCOMPLETE_RESPONSE_NOTE
                            )
                        is_error = True
                else:
                    log.info("No chat backend configured for guest user")
                    response = LLM_SETUP_TEXT
                    is_error = True
            else:
                # Everyone else: Codex with ALL tools
                if not self._llm_gateway.active_client:
                    await self._delivery.send_with_retry(message, LLM_SETUP_TEXT)
                    self._sessions.remove_last_message(channel_id, "user")
                    return
                # A bare `resume`/`continue` with preserved work in this
                # channel resumes the suspended turn instead of starting a
                # fresh one — the trigger is consumed as a command and never
                # enters the frozen transcript. Checked BEFORE prompt/history
                # assembly (round-3 deviation #6, PR #242): get_task_history
                # can trigger compaction's LLM call, and a resume that halts
                # on unresolved operations must be a genuine zero-LLM path.
                _resumed = None
                _resumed_turn_ids: list[str] = []
                if self._turn_resume is not None and not media_blocks:
                    try:
                        with capture_turn_sessions() as _resumed_turn_ids:
                            _resumed = await self._turn_resume.try_explicit_resume(message)
                    except Exception:
                        log.exception(
                            "Explicit resume attempt failed — falling through "
                            "to a normal turn"
                        )
                        _resumed = None
                _trace = None
                _sp = None
                task_history: list = []
                if _resumed is None:
                    _trace = self._turn_recorder._new_context_trace()
                    if _trace is not None:
                        with _trace.phase("system_prompt"):
                            _sp = self._prompt_builder.build_full_prompt(
                                channel=message.channel,
                                user_id=user_id,
                                query=content,
                                trace=_trace,
                            )
                    else:
                        _sp = self._prompt_builder.build_full_prompt(
                            channel=message.channel,
                            user_id=user_id,
                            query=content,
                        )
                    log.info("Routing to Codex with tools")
                    # Use abbreviated history to reduce poisoning from stale
                    # responses (get_task_history handles compaction
                    # internally). Pass current message content for relevance
                    # scoring — older messages unrelated to the current
                    # query are dropped
                    if _trace is not None:
                        with _trace.phase("history"):
                            task_history = await self._sessions.get_task_history(
                                channel_id,
                                max_messages=160,
                                current_query=content,
                                trace=_trace,
                                **history_kwargs,
                            )
                    else:
                        task_history = await self._sessions.get_task_history(
                            channel_id,
                            max_messages=160,
                            current_query=content,
                            **history_kwargs,
                        )
                    task_history = with_current_media(
                        task_history, direct_message_id, tagged_content, media_blocks or [],
                    )
                try:
                    if _resumed is not None:
                        (
                            response,
                            already_sent,
                            is_error,
                            tools_used,
                            handoff,
                        ) = _resumed
                    else:
                        (
                            response,
                            already_sent,
                            is_error,
                            tools_used,
                            handoff,
                        ) = await self._tool_loop.run(
                            message,
                            task_history,
                            system_prompt_override=_sp,
                            trace=_trace,
                            from_another_bot=from_another_bot,
                            **_reply_kwargs(reply_context),
                            **_live_update_kwargs(self._tool_loop, message),
                        )
                except TimeoutError as codex_err:
                    _err = format_user_facing_error(codex_err)
                    log.warning("Codex tool loop timed out: %s", _err, exc_info=codex_err)
                    response = TURN_TIME_LIMIT_TEXT
                    is_error = True
                except Exception as codex_err:
                    # exc_info carries the full traceback; the message arg is
                    # bounded so upstream HTML bodies aren't duplicated into
                    # the journal — and never reach chat.
                    _err = format_user_facing_error(codex_err)
                    log.error("Codex tool loop unexpected error: %s", _err, exc_info=True)
                    response = user_facing_llm_failure(codex_err)
                    is_error = True
                    handoff = False
                # Skill requested Codex handoff — route skill result to Codex for response
                if handoff and self._llm_gateway.active_client and not is_error:
                    log.info("Skill handoff to Codex for response")
                    _skill_response = response  # Save before overwriting
                    chat_prompt = self._prompt_builder.build_chat_prompt(
                        channel=message.channel,
                        user_id=user_id,
                        query=content,
                    )
                    # Fetch full history for handoff (compaction already ran in get_task_history)
                    history = self._sessions.get_history(channel_id)
                    codex_messages = list(history) + [
                        {"role": "assistant", "content": f"[Tool result: {response}]"},
                        {
                            "role": "user",
                            "content": (
                                "Respond to the user based on the tool result above. "
                                "Be conversational and helpful."
                            ),
                        },
                    ]
                    # A resumed turn's hand-off reply keeps that turn's cache ID;
                    # a fresh turn's already matches the channel binding.
                    _handoff_id = (
                        _resumed_turn_ids[-1]
                        if _resumed is not None and _resumed_turn_ids
                        else current_session_id()
                    )
                    try:
                        direct_started_ns = time.monotonic_ns()
                        with bind_session(_handoff_id):
                            async with turn_typing(message.channel):
                                response = await self._llm_gateway.chat(
                                    messages=codex_messages,
                                    system=chat_prompt,
                                )
                        direct_response = response
                        direct_history = codex_messages
                        direct_prompt = chat_prompt
                        direct_duration_ms = (time.monotonic_ns() - direct_started_ns) // 1_000_000
                        # The tool-loop turn is already saved under message.id.
                        direct_message_id = f"{message.id}:handoff"
                        if not response:
                            log.warning("Codex handoff returned empty, using skill result directly")
                            response = _skill_response
                        already_sent = False
                    except Exception as e:
                        log.warning(
                            "Codex handoff failed, using skill result directly: %s", e, exc_info=e
                        )
                        response = _skill_response
                        from ..llm.errors import LLMIncompleteResponseError

                        if isinstance(e, LLMIncompleteResponseError):
                            direct_response = e.partial_text
                            direct_history = codex_messages
                            direct_prompt = chat_prompt
                            direct_message_id = f"{message.id}:handoff"
                            direct_duration_ms = (
                                time.monotonic_ns() - direct_started_ns
                            ) // 1_000_000
                            response = (
                                e.partial_text + "\n\n" + INCOMPLETE_RESPONSE_NOTE
                            )
                            is_error = True
                        already_sent = False
        except (TimeoutError, discord.HTTPException, discord.Forbidden) as e:
            # Same raw-interpolation disease as the tool-loop catch: str() on
            # a discord.HTTPException carries the raw HTTP body (HTML pages).
            _err = format_user_facing_error(e)
            await self._delivery.set_status(None, task_end=True)
            log.error("Discord/network error processing message: %s", _err, exc_info=True)
            leaked = self._channel_state.pending_files.pop(channel_id, None)
            if leaked:
                log.warning(
                    "Cleaned %d leaked pending file(s) for channel %s", len(leaked), channel_id
                )
            # A timeout here is Odin's own (history, setup), not a Discord
            # delivery error: it gets the neutral sentence. Discord's errors
            # keep their text.
            reply = (
                user_facing_llm_failure(e) if isinstance(e, TimeoutError)
                else f"Something went wrong: {_err}"
            )
            await self._delivery.send_with_retry(message, scrub_response_secrets(reply))
            self._drop_request_row(channel_id, message)
            return
        except asyncio.CancelledError:
            # CancelledError is a BaseException, so it bypasses the Exception
            # handlers here — without this the just-appended user turn is left
            # orphaned in history (no assistant reply). Clean up synchronously
            # (no awaits, which could re-raise mid-cancellation) and re-raise so
            # the cancellation still propagates.
            self._delivery.end_presence_task(only_if_started=True)
            self._channel_state.pending_files.pop(channel_id, None)
            self._drop_request_row(channel_id, message)
            raise
        except Exception as e:
            _err = format_user_facing_error(e)
            await self._delivery.set_status(None, task_end=True)
            log.error("Unexpected error processing message: %s", _err, exc_info=True)
            leaked = self._channel_state.pending_files.pop(channel_id, None)
            if leaked:
                log.warning(
                    "Cleaned %d leaked pending file(s) for channel %s", len(leaked), channel_id
                )
            await self._delivery.send_with_retry(
                message, scrub_response_secrets(user_facing_llm_failure(e))
            )
            self._drop_request_row(channel_id, message)
            return

        await self._delivery.set_status(None, task_end=True)

        # Scrub secrets from LLM response before logging, saving, or sending.
        # Tool output is already scrubbed (scrub_output_secrets in _run_tool),
        # but the LLM may echo, reconstruct, or hallucinate secrets in its
        # natural-language response text.
        response = scrub_response_secrets(response)

        if direct_response is not None:
            await self._turn_recorder._save_direct_chat_trajectory(
                message_id=direct_message_id, channel_id=channel_id,
                user_id=user_id, user_name=display_name, user_content=content,
                system_prompt=direct_prompt, history=direct_history,
                response=direct_response, final_response=response, is_error=is_error,
                duration_ms=direct_duration_ms,
            )

        log.info("Final response to send: %r", response[:200])
        if not is_error:
            if tools_used:
                # Stored as written, however many tools ran: the next turn
                # has to be able to read its own answer back. A reply that
                # was cut to its last paragraph kept "start with #1 and #2"
                # and lost what #1 and #2 were (#768).
                history_response = response
            else:
                # Save text-only (chat) responses too — the LLM needs to
                # remember what it said.  Truncate to keep history lean.
                history_response = (
                    response[:CHAT_RESPONSE_MAX_CHARS]
                    if len(response) > CHAT_RESPONSE_MAX_CHARS
                    else response
                )
            self._sessions.add_message(channel_id, "assistant", history_response)
            self._sessions.prune()
            self._housekeeping.maybe_cleanup()
            try:
                await asyncio.to_thread(self._sessions.save)
            except Exception as save_err:
                log.warning("Session save failed: %s", save_err)
        else:
            # Save a sanitized error marker instead of the full error response.
            # The user sees the full error on Discord, but raw refusals and
            # fabrications are NOT persisted to prevent context poisoning.
            _preserved = False
            if self._turn_resume is not None:
                try:
                    _preserved = await self._turn_resume.is_suspended(
                        channel_id, str(message.id)
                    )
                except Exception:
                    _preserved = False
            if _preserved:
                sanitized = preserved_turn_marker(tools_used, self._turn_resume)
            elif tools_used:
                sanitized = (
                    f"[Previous request used tools ({', '.join(tools_used[:5])}) "
                    f"but encountered an error. The user may ask to retry.]"
                )
            else:
                sanitized = "[Previous request encountered an error before tool execution.]"
            self._sessions.add_message(channel_id, "assistant", sanitized)
            self._sessions.prune()
            try:
                await asyncio.to_thread(self._sessions.save)
            except Exception as save_err:
                log.warning("Session save failed: %s", save_err)

        # Post-operation reflection — learn from what actually happened, including
        # failures. Must run for both the success and error paths (previously this
        # was nested under the success branch, so is_error was never observed).
        if tools_used:
            # Pop synchronously inside the channel-locked request body so a
            # fast follow-up request can never swap details under the
            # fire-and-forget reflection task.
            op_details = self._channel_state.last_op_details.pop(channel_id, None)
            fire_and_forget(
                in_new_session(
                    self._turn_recorder._operational_reflection(
                        content,
                        tools_used,
                        response,
                        is_error,
                        user_id,
                        tool_details=op_details,
                    )
                ),
                name="operational_reflection",
            )

        if not already_sent:
            # _send_chunked picks up pending files and attaches them to the
            # first message — text + file arrive as one Discord message.
            await self._delivery.send_chunked(message, response)
        else:
            # Streamed response already on Discord — post pending files separately
            pending = self._channel_state.pending_files.pop(channel_id, [])
            # A full message at a time: Discord refuses more files at once.
            for start in range(0, len(pending), DISCORD_MAX_FILES):
                discord_files = [
                    discord.File(io.BytesIO(data), filename=fname)
                    for data, fname in pending[start : start + DISCORD_MAX_FILES]
                ]
                try:
                    await message.channel.send(files=discord_files)
                except Exception as e:
                    log.warning("Failed to send pending skill files: %s", e)
