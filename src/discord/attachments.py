"""Discord attachment processor.

Handles file attachments sent via Discord messages. Policy:
- Attachments are current-task context by default.
- Knowledge ingestion happens only when explicitly requested.
- Archives are unpacked/listed safely into a temp workspace.
- Large files are previewed (head+tail) and saved, not shoved
  wholesale into the model context.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import shutil
import tarfile
import time
import uuid
import zipfile
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import discord

from ..llm.secret_scrubber import scrub_output_secrets
from ..odin_log import get_logger
from ..tools.media_result import BinaryAttachment
from ..tools.pdf_library import load_pdf_library
from ..tools.text_content import decode_text_file, is_binary

if TYPE_CHECKING:
    from ..audio import AudioEvidence

log = get_logger("attachments")

_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
_IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
#: Intake's image size limit when the config has no attachments section.
DEFAULT_IMAGE_MAX_BYTES = 5 * 1024 * 1024
MAX_CHAT_AUDIO_BYTES = 50 * 1024 * 1024
_AUDIO_TOO_LARGE = "The attachment exceeds 50 MiB. Send a smaller file."
_MediaKind = Literal["audio", "video"]
_AUDIO_EXTENSIONS = frozenset({
    ".aac", ".aif", ".aiff", ".amr", ".flac", ".m4a", ".m4b", ".mp3", ".oga",
    ".ogg", ".opus", ".wav", ".wave", ".wma",
})
_VIDEO_EXTENSIONS = frozenset({".avi", ".m4v", ".mkv", ".mov", ".mp4", ".webm"})
_DISCORD_CDN = frozenset({"cdn.discordapp.com", "media.discordapp.net"})

_TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".yml", ".yaml", ".json", ".toml", ".ini",
    ".cfg", ".conf", ".py", ".sh", ".bash", ".js", ".ts",
    ".html", ".css", ".xml", ".csv", ".log", ".env",
    ".service", ".timer", ".sql", ".php", ".rb", ".go",
    ".rs", ".java", ".c", ".h", ".cpp", ".hpp", ".lua",
    ".mk", ".makefile", ".dockerfile", ".gitignore",
    ".patch", ".diff", ".properties", ".gradle",
})

_ARCHIVE_EXTENSIONS = frozenset({".zip", ".tar", ".tar.gz", ".tgz"})

_INGEST_PATTERNS = re.compile(
    r"\b(ingest|index|add to knowledge|remember this|save.*(for later|to knowledge))\b",
    re.IGNORECASE,
)
_TASK_PATTERNS = re.compile(
    r"\b(debug|analyze|review|look at|check|here are the|logs?|config|fix|help|explain"
    r"|what.*(wrong|happening))\b",
    re.IGNORECASE,
)


class AttachmentIntent(str, Enum):  # noqa: UP042 — str(member) output differs under StrEnum; deferred to a typed-verification pass
    CURRENT_TASK = "current_task"
    INGEST_KNOWLEDGE = "ingest_knowledge"
    STORE_ONLY = "store_only"


@dataclass
class SavedAttachment:
    filename: str
    path: str
    size: int
    sha256: str
    content_type: str | None = None
    kind: str = "binary"


@dataclass
class AttachmentResult:
    inline_text: str = ""
    media_blocks: list[dict] = field(default_factory=list, repr=False)
    saved_files: list[SavedAttachment] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    processing_ms: int = 0
    retained_content: list[BinaryAttachment] = field(default_factory=list, repr=False)
    audio_receipts: list[AudioAttachmentReceipt] = field(default_factory=list, repr=False)
    video_failures: set[int] = field(default_factory=set)

    @property
    def image_blocks(self) -> list[dict]:
        return [block for block in self.media_blocks if block["type"] == "image"]

    @property
    def audio_failures(self) -> dict[int, str]:
        return {receipt.index: receipt.error for receipt in self.audio_receipts if receipt.error}


@dataclass(frozen=True)
class AudioAttachmentReceipt:
    index: int
    filename: str
    item: AudioEvidence | None = field(default=None, repr=False)
    error: str = ""

    def public(self) -> dict:
        """Project metadata only. Listener observations may contain private speech."""
        result: dict = {"index": self.index, "filename": self.filename, "status": "unavailable"}
        if self.error:
            result["reason"] = self.error
        if self.item is None:
            return result
        part = self.item.prepared
        result.update(duration_s=part.total_s, start_s=part.start_s, end_s=part.end_s)
        if self.item.delivered:
            result["status"] = "sent"
            if part.deferred:
                result["deferred_start_s"] = part.end_s
        elif self.item.observation.startswith("[Audio deferred:"):
            result["status"] = "deferred"
        return result


@dataclass(frozen=True)
class ChatAudioIntake:
    """Admission and provenance for one original chat message's attachments."""

    enabled: bool
    user_id: str
    credential: str
    source_message_id: str
    caption: str = ""
    voice: bool = False


def infer_attachment_intent(
    message_content: str,
    recent_assistant_text: str | None = None,
) -> AttachmentIntent:
    if _INGEST_PATTERNS.search(message_content):
        return AttachmentIntent.INGEST_KNOWLEDGE
    if _TASK_PATTERNS.search(message_content):
        return AttachmentIntent.CURRENT_TASK
    if recent_assistant_text and re.search(
        r"\b(attach|upload|send|share|paste|provide).*(file|log|config|output)\b",
        recent_assistant_text, re.IGNORECASE,
    ):
        return AttachmentIntent.CURRENT_TASK
    return AttachmentIntent.CURRENT_TASK


def _safe_filename(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]", "_", name)[:200]


def _audio_label(filename: str) -> str:
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    return _safe_filename(scrub_output_secrets(name)) or "audio"


def _media_type(att: Any) -> str:
    return (att.content_type or "").partition(";")[0].strip().lower()


def _media_kind(att: Any, *, voice: bool) -> _MediaKind | None:
    """Cheap metadata hints, before fetch; they never establish playability."""
    if voice:
        return "audio"
    media_type = _media_type(att)
    ext = _get_ext(att.filename)
    if media_type.startswith("video/") or (
        ext in _VIDEO_EXTENSIONS and not media_type.startswith("audio/")
        and not is_still_image(att)
    ):
        return "video"
    duration = getattr(att, "duration", None)
    if (
        (isinstance(duration, (int, float)) and not isinstance(duration, bool))
        or media_type.startswith("audio/") or ext in _AUDIO_EXTENSIONS
    ):
        return "audio"
    return None


def is_voice_note(message: Any) -> bool:
    return getattr(getattr(message, "flags", None), "voice", False) is True


def _sniff_audio(data: bytes) -> str:
    """Recognize strong header hints on otherwise generic files, not validity."""
    if data[:4] in (b"RIFF", b"RF64", b"RIFX") and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"OggS") and any(
        mark in data[:128] for mark in (b"OpusHead", b"\x01vorbis", b"Speex   ", b"FLAC")
    ):
        return "audio/ogg"
    if data.startswith(b"fLaC"):
        return "audio/flac"
    if data.startswith(b"ID3") and len(data) >= 10:
        return "audio/mpeg"
    if data[:4] == b"FORM" and data[8:12] in (b"AIFF", b"AIFC"):
        return "audio/aiff"
    if data[4:12] in (b"ftypM4A ", b"ftypM4B "):
        return "audio/mp4"
    return ""


async def _read_chat_binary(att: Any) -> bytes:
    if isinstance(att, discord.Attachment):
        from ..tools.safe_fetch import safe_fetch

        url = att.url
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in _DISCORD_CDN or parsed.port not in (
            None, 443,
        ) or parsed.username is not None or parsed.password is not None:
            raise ValueError("Could not read the attachment.")
        # A larger Discord file is still an ordinary attachment. Bound that
        # download by its declared size; it is never passed to the listener.
        response = await safe_fetch(
            url, follow_redirects=False, max_bytes=max(att.size, MAX_CHAT_AUDIO_BYTES),
        )
        if response.status != 200:
            raise ValueError("Could not read the attachment.")
        return response.body
    # A staged WebUI upload already has a bounded, verified size from admission.
    return await att.read()


@dataclass(frozen=True)
class _Fetched:
    """An attachment already downloaded to see what it is; reading it again is free."""

    filename: str
    size: int
    content_type: str | None
    data: bytes = field(repr=False)

    async def read(self) -> bytes:
        return self.data


async def _tell_typescript_from_video(att: Any) -> tuple[Any, bool]:
    """Whether a ``.ts`` file declared as a video is source code, and the file.

    Windows and macOS call every ``.ts`` file an MPEG transport stream, so only
    its bytes can tell. A failed download is left to the video path to report.
    """
    try:
        data = await _read_chat_binary(att)
    except Exception:
        return att, False
    is_source = not is_binary(att.content_type, data)
    content_type = "text/plain" if is_source else att.content_type
    return _Fetched(att.filename, att.size, content_type, data), is_source


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _detect_image_type(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _preview_text(text: str, ext: str, max_chars: int = 12000) -> str:
    if len(text) <= max_chars:
        return text
    if ext in (".log", ".csv"):
        head_chars = max_chars // 2
        tail_chars = max_chars // 2
        omitted = len(text) - max_chars
        return (
            text[:head_chars]
            + f"\n\n[... {omitted:,} chars omitted — showing head and tail ...]\n\n"
            + text[-tail_chars:]
        )
    return text[:max_chars] + f"\n\n[... truncated at {max_chars:,} chars ...]"


def _is_text_file(filename: str, content_type: str | None) -> bool | str | None:
    # Truthiness contract: both call sites only test the result; the
    # and/or chain legitimately yields "" / None for falsy inputs.
    ext = _get_ext(filename)
    return ext in _TEXT_EXTENSIONS or (content_type and "text" in content_type)


def _get_ext(filename: str) -> str:
    lower = filename.lower()
    if lower.endswith(".tar.gz"):
        return ".tar.gz"
    return "." + lower.rsplit(".", 1)[-1] if "." in lower else ""


def _is_archive(filename: str) -> bool:
    return _get_ext(filename) in _ARCHIVE_EXTENSIONS


def is_still_image(att: Any) -> bool:
    """Whether intake treats an attachment as an image (extension or media type)."""
    return _get_ext(att.filename) in _IMAGE_EXTENSIONS or bool(
        att.content_type and att.content_type in _IMAGE_MEDIA_TYPES
    )


def image_block(data: bytes, att: Any, ext: str) -> dict:
    """The vision block for an image attachment's bytes, typed as intake types it."""
    media_type = _detect_image_type(data) or att.content_type or f"image/{ext.lstrip('.')}"
    if media_type == "image/jpg":
        media_type = "image/jpeg"
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": base64.b64encode(data).decode("ascii"),
        },
    }


# Workspaces of messages still being handled, as (channel id, message id):
# saved while they download, then read by the turn. Cleanup skips them
# whatever their age, so a short retention never removes a file in use.
_PINNED_WORKSPACES: Counter[tuple[str, str]] = Counter()


def hold_workspace_pins(channel_id: str, message_ids: Iterable[str]) -> list[tuple[str, str]]:
    """Take pins that outlive the caller (an auto-steered message's own pins,
    held from enqueue until it is dropped or its consuming turn ends)."""
    keys = [(str(channel_id), str(message_id)) for message_id in message_ids]
    _PINNED_WORKSPACES.update(keys)
    return keys


def release_workspace_pins(keys: Iterable[tuple[str, str]]) -> None:
    """Release pins taken by :func:`hold_workspace_pins`, once."""
    keys = list(keys)
    _PINNED_WORKSPACES.subtract(keys)
    for key in keys:
        if _PINNED_WORKSPACES[key] <= 0:
            del _PINNED_WORKSPACES[key]


@contextmanager
def pin_workspaces(channel_id: str, message_ids: Iterable[str]) -> Iterator[None]:
    """Keep these messages' workspaces out of cleanup while they are handled."""
    keys = [(str(channel_id), str(message_id)) for message_id in message_ids]
    _PINNED_WORKSPACES.update(keys)
    try:
        yield
    finally:
        _PINNED_WORKSPACES.subtract(keys)
        for key in keys:
            if _PINNED_WORKSPACES[key] <= 0:
                del _PINNED_WORKSPACES[key]


class AttachmentProcessor:
    def __init__(
        self,
        temp_dir: str = "/tmp/odin-attachments",
        inline_max_bytes: int = 100_000,
        preview_max_chars: int = 12_000,
        large_preview_chars: int = 4_000,
        archive_max_bytes: int = 50 * 1024 * 1024,
        archive_max_files: int = 500,
        archive_extract_max_bytes: int = 200 * 1024 * 1024,
        archive_preview_total_chars: int = 20_000,
        archive_preview_file_max_bytes: int = 64_000,
        image_max_bytes: int = DEFAULT_IMAGE_MAX_BYTES,
        pdf_max_bytes: int = 25 * 1024 * 1024,
        retention_hours: int = 24,
    ) -> None:
        self.temp_dir = Path(temp_dir)
        self.inline_max_bytes = inline_max_bytes
        self.preview_max_chars = preview_max_chars
        self.large_preview_chars = large_preview_chars
        self.archive_max_bytes = archive_max_bytes
        self.archive_max_files = archive_max_files
        self.archive_extract_max_bytes = archive_extract_max_bytes
        self.archive_preview_total_chars = archive_preview_total_chars
        self.archive_preview_file_max_bytes = archive_preview_file_max_bytes
        self.image_max_bytes = image_max_bytes
        self.pdf_max_bytes = pdf_max_bytes
        self.retention_hours = retention_hours

    def _workspace(self, channel_id: str, message_id: str) -> Path:
        ws = self.temp_dir / channel_id / message_id
        ws.mkdir(parents=True, exist_ok=True)
        return ws

    def _save(self, att: Any, data: bytes, channel_id: str, message_id: str) -> Path:
        """Exclusive, per-attachment paths, even after sanitization or reprocessing."""
        ws = self._workspace(channel_id, message_id)
        safe = _safe_filename(att.filename) or "attachment"
        while True:
            path = ws / (uuid.uuid4().hex + "-" + safe)
            try:
                with path.open("xb") as saved:
                    saved.write(data)
                return path
            except FileExistsError:
                continue

    async def process(
        self,
        attachments: list[Any],
        channel_id: str,
        message_id: str,
        intent: AttachmentIntent = AttachmentIntent.CURRENT_TASK,
        *,
        audio: ChatAudioIntake | None = None,
    ) -> AttachmentResult:
        t0 = time.monotonic()
        result = AttachmentResult()
        text_parts: list[str] = []
        if audio is not None and not audio.enabled:
            audio = None

        for index, att in enumerate(attachments):
            filename = att.filename
            ext = _get_ext(filename)
            kind = _media_kind(att, voice=audio.voice) if audio is not None else None
            if kind == "video" and ext == ".ts":
                att, is_source = await _tell_typescript_from_video(att)
                kind = None if is_source else kind
            if kind is not None:
                await self._handle_binary(
                    att, channel_id, message_id, text_parts, result,
                    audio=audio, index=index, kind=kind,
                )
                continue

            # Images
            if is_still_image(att):
                await self._handle_image(att, ext, channel_id, message_id, text_parts, result)
                continue

            # PDFs
            if ext == ".pdf":
                await self._handle_pdf(att, channel_id, message_id, text_parts, result)
                continue

            # Archives
            if _is_archive(filename):
                await self._handle_archive(att, channel_id, message_id, text_parts, result)
                continue

            # Text files
            if _is_text_file(filename, att.content_type):
                await self._handle_text(
                    att,
                    ext,
                    intent,
                    channel_id,
                    message_id,
                    text_parts,
                    result,
                )
                continue

            # Unknown binary
            await self._handle_binary(
                att, channel_id, message_id, text_parts, result, audio=audio, index=index,
            )

        result.inline_text = "\n\n".join(text_parts) if text_parts else ""
        result.processing_ms = int((time.monotonic() - t0) * 1000)
        return result

    @staticmethod
    def _omit_media(
        kind: _MediaKind, index: int, filename: str, reason: str,
        text_parts: list[str], result: AttachmentResult,
    ) -> None:
        if kind == "video":
            result.video_failures.add(index)
            text_parts.append(f"[Video: {filename}; sound not extracted; {reason}]")
        else:
            result.audio_receipts.append(AudioAttachmentReceipt(index, filename, error=reason))
            text_parts.append(f"[Audio omitted: {filename}. {reason}]")

    async def _handle_video(
        self, data: bytes, filename: str, channel_id: str, index: int, media_type: str,
        audio: ChatAudioIntake, text_parts: list[str], result: AttachmentResult,
    ) -> None:
        from ..audio.store import store_clip

        if not media_type.startswith("video/"):
            media_type = "application/octet-stream"
        try:
            clip = await asyncio.to_thread(
                store_clip, data, filename=filename, media_type=media_type,
                user_id=audio.user_id, channel_id=channel_id, credential=audio.credential,
                message_id=audio.source_message_id, index=index,
            )
        except (ValueError, OSError):
            self._omit_media("video", index, filename,
                             "Could not retain the video for later audio analysis.",
                             text_parts, result)
            return
        text_parts.append(
            f"[Video: {filename}; sound not extracted; "
            f"analyze_audio clip={clip} extract_audio=true]"
        )

    async def _handle_audio(
        self, data: bytes, filename: str, channel_id: str, index: int, media_type: str,
        audio: ChatAudioIntake, text_parts: list[str], result: AttachmentResult,
    ) -> None:
        from ..audio import upload

        try:
            block = await upload(
                data, filename=filename, media_type=media_type or "application/octet-stream",
                user_id=audio.user_id, channel_id=channel_id, credential=audio.credential,
                message_id=audio.source_message_id, index=index, voice=audio.voice,
                question=audio.caption,
            )
        except ValueError as exc:
            self._omit_media("audio", index, filename, scrub_output_secrets(str(exc)),
                             text_parts, result)
            return
        # Keep the same scrubbed text in history and the block so request
        # conversion can de-duplicate the receipt without touching captions.
        receipt = scrub_output_secrets(block["text"])
        result.media_blocks.append({**block, "text": receipt})
        result.audio_receipts.append(AudioAttachmentReceipt(index, filename, item=block["audio"]))
        text_parts.append(receipt)

    async def _save_over_limit(
        self, att: Any, kind: str, limit: int, purpose: str, channel_id: str, message_id: str,
        text_parts: list[str], result: AttachmentResult,
    ) -> None:
        """Too large to show or unpack here, but saved so tools can work on it."""
        text_parts.append(
            f"[{kind}: {att.filename} ({att.size / 1024 / 1024:.1f} MB, over the "
            f"{limit / 1024 / 1024:.1f} MB limit for {purpose})]"
        )
        await self._handle_binary(att, channel_id, message_id, text_parts, result)

    async def _handle_image(
        self, att: Any, ext: str, channel_id: str, message_id: str,
        text_parts: list[str], result: AttachmentResult,
    ) -> None:
        if att.size > self.image_max_bytes:
            await self._save_over_limit(
                att, "Image", self.image_max_bytes, "showing it directly",
                channel_id, message_id, text_parts, result,
            )
            return
        try:
            data = await att.read()
            result.media_blocks.append(image_block(data, att, ext))
            text_parts.append(f"[User shared image: {att.filename}]")
            log.info("Processed image: %s (%d KB)", att.filename, att.size // 1024)
        except Exception as e:
            text_parts.append(f"[Image: {att.filename} (failed: {e})]")

    async def _handle_pdf(
        self, att: Any, channel_id: str, message_id: str,
        text_parts: list[str], result: AttachmentResult,
    ) -> None:
        if att.size > self.pdf_max_bytes:
            await self._save_over_limit(
                att, "PDF", self.pdf_max_bytes, "reading it directly",
                channel_id, message_id, text_parts, result,
            )
            return
        try:
            pdf = load_pdf_library()
            data = await att.read()
            doc = pdf.open(stream=data, filetype="pdf")
            try:
                pages = [f"Page {i+1}: {p.get_text()}" for i, p in enumerate(doc)]
                full = "\n".join(pages)
                preview = _preview_text(full, ".pdf", self.preview_max_chars)
                if len(full) > self.preview_max_chars:
                    save_path = self._save(att, data, channel_id, message_id)
                    result.saved_files.append(SavedAttachment(
                        filename=att.filename, path=str(save_path), size=len(data),
                        sha256=_sha256(data), content_type="application/pdf", kind="pdf",
                    ))
                    result.retained_content.extend([
                        BinaryAttachment(len(result.retained_content),
                                         f"PDF source: {att.filename}", "application/pdf", data),
                        BinaryAttachment(len(result.retained_content) + 1,
                                         f"PDF extracted text: {att.filename}; "
                                         "page-labelled PyMuPDF",
                                         "text/plain; charset=utf-8", full.encode("utf-8")),
                    ])
                    text_parts.append(f"[Full PDF source saved: `{save_path}`. "
                                      "Full page-labelled extraction retained with source below.]")
                text_parts.append(
                    f"**Attached PDF: {att.filename}** ({doc.page_count} pages)\n"
                    f"```\n{preview}\n```\n"
                    f"[PDF text extracted for current task.]"
                )
            finally:
                doc.close()
        except Exception as e:
            text_parts.append(f"[PDF: {att.filename} (failed: {e})]")

    async def _handle_text(
        self, att: Any, ext: str, intent: AttachmentIntent,
        channel_id: str, message_id: str,
        text_parts: list[str], result: AttachmentResult,
    ) -> None:
        try:
            data = await att.read()
            text, encoding = decode_text_file(data, att.content_type)
            digest = _sha256(data)

            # Named so that a wrong guess can be seen and corrected.
            read_as = f" Read as {encoding}, not UTF-8." if encoding else ""
            intent_note = ""
            if intent == AttachmentIntent.INGEST_KNOWLEDGE:
                intent_note = (" User requested knowledge ingestion; use ingest_document if "
                               "appropriate.")

            if len(data) <= self.inline_max_bytes and len(text) <= self.preview_max_chars:
                preview = _preview_text(text, ext, self.preview_max_chars)
                text_parts.append(
                    f"**Attached file: {att.filename}**\n```\n{preview}\n```\n"
                    f"[File read for current task.{read_as}{intent_note}]"
                )
            else:
                save_path = self._save(att, data, channel_id, message_id)
                result.retained_content.append(BinaryAttachment(
                    len(result.retained_content), f"Original text file: {att.filename}",
                    att.content_type or "text/plain", data,
                ))

                preview = _preview_text(text, ext, self.large_preview_chars)
                text_parts.append(
                    f"**Attached file: {att.filename}** ({att.size:,} bytes)\n"
                    f"Saved to: `{save_path}`\n"
                    f"SHA256: `{digest[:16]}...`\n"
                    f"```\n{preview}\n```\n"
                    f"[Large file previewed for current task.{read_as} "
                    f"Full file available at the saved path for read_file.{intent_note}]"
                )
                result.saved_files.append(SavedAttachment(
                    filename=att.filename, path=str(save_path),
                    size=att.size, sha256=digest,
                    content_type=att.content_type, kind="text",
                ))
            log.info("Processed text: %s (%d bytes)", att.filename, att.size)
        except Exception as e:
            text_parts.append(f"[Attachment: {att.filename} (failed: {e})]")

    async def _handle_archive(
        self, att: Any, channel_id: str, message_id: str,
        text_parts: list[str], result: AttachmentResult,
    ) -> None:
        if att.size > self.archive_max_bytes:
            await self._save_over_limit(
                att, "Archive", self.archive_max_bytes, "unpacking it directly",
                channel_id, message_id, text_parts, result,
            )
            return
        try:
            data = await att.read()
            digest = _sha256(data)
            archive_path = self._save(att, data, channel_id, message_id)

            ext = _get_ext(att.filename)
            manifest_lines: list[str] = []
            extract_dir = archive_path.with_name(archive_path.name + ".extracted")

            if ext == ".zip":
                manifest_lines, extracted = await asyncio.to_thread(
                    self._extract_zip, archive_path, extract_dir,
                )
            elif ext in (".tar", ".tar.gz", ".tgz", ".gz"):
                manifest_lines, extracted = await asyncio.to_thread(
                    self._extract_tar, archive_path, extract_dir,
                )
            else:
                manifest_lines = ["Unknown archive format"]
                extracted = False

            manifest = "\n".join(manifest_lines[:50])
            extract_note = (f"Extracted to: `{extract_dir}`"
                if extracted else "Not extracted (limits exceeded or unsupported)")

            # Preview small text files from the archive
            file_previews = ""
            if extracted:
                file_previews = self._preview_archive_files(extract_dir)

            text_parts.append(
                f"**Attached archive: {att.filename}** ({att.size:,} bytes)\n"
                f"Saved: `{archive_path}`\n"
                f"{extract_note}\n"
                f"SHA256: `{digest[:16]}...`\n"
                f"```\n{manifest}\n```"
                + (f"\n{file_previews}" if file_previews else "")
                + "\n[Archive processed for current task. Use shell tools to inspect further.]"
            )
            result.saved_files.append(SavedAttachment(
                filename=att.filename, path=str(archive_path),
                size=att.size, sha256=digest,
                content_type=att.content_type, kind="archive",
            ))
            log.info(
                "Processed archive: %s (%d bytes, extracted=%s)",
                att.filename,
                att.size,
                extracted,
            )
        except Exception as e:
            text_parts.append(f"[Archive: {att.filename} (failed: {e})]")

    def _extract_zip(self, archive_path: Path, extract_dir: Path) -> tuple[list[str], bool]:
        manifest = []
        with zipfile.ZipFile(archive_path) as zf:
            entries = zf.infolist()
            manifest.append(f"Entries: {len(entries)}")
            total_uncompressed = sum(e.file_size for e in entries)
            manifest.append(f"Uncompressed: {total_uncompressed / 1024 / 1024:.1f} MB")

            if len(entries) > self.archive_max_files:
                manifest.append(f"Too many files ({len(entries)} > {self.archive_max_files})")
                return manifest, False
            if total_uncompressed > self.archive_extract_max_bytes:
                manifest.append(f"Too large uncompressed ({total_uncompressed:,} > "
                                f"{self.archive_extract_max_bytes:,})")
                return manifest, False

            top_dirs = sorted({e.filename.split("/")[0] for e in entries if "/" in e.filename})
            manifest.append(f"Top-level: {', '.join(top_dirs[:10])}")

            extract_dir.mkdir(parents=True, exist_ok=True)
            base = extract_dir.resolve()
            for entry in entries:
                from pathlib import PurePosixPath
                parts = PurePosixPath(entry.filename).parts
                if entry.filename.startswith("/") or ".." in parts:
                    manifest.append(f"BLOCKED: unsafe path '{entry.filename}'")
                    shutil.rmtree(extract_dir, ignore_errors=True)
                    return manifest, False
                target = (extract_dir / entry.filename).resolve()
                if target != base and base not in target.parents:
                    manifest.append(f"BLOCKED: path escapes workspace '{entry.filename}'")
                    shutil.rmtree(extract_dir, ignore_errors=True)
                    return manifest, False
                zf.extract(entry, extract_dir)
            return manifest, True

    def _extract_tar(self, archive_path: Path, extract_dir: Path) -> tuple[list[str], bool]:
        manifest = []
        mode = "r:gz" if str(archive_path).endswith((".tar.gz", ".tgz")) else "r"
        # mode is always one of the literal read modes; the ternary widens
        # it to plain str, which the Literal-only stub overloads reject.
        with tarfile.open(archive_path, mode) as tf:  # type: ignore[call-overload]
            members = tf.getmembers()
            manifest.append(f"Entries: {len(members)}")
            total_size = sum(m.size for m in members if m.isfile())
            manifest.append(f"Uncompressed: {total_size / 1024 / 1024:.1f} MB")

            if len(members) > self.archive_max_files:
                manifest.append(f"Too many files ({len(members)} > {self.archive_max_files})")
                return manifest, False
            if total_size > self.archive_extract_max_bytes:
                manifest.append("Too large uncompressed")
                return manifest, False

            top_dirs = sorted({m.name.split("/")[0] for m in members if "/" in m.name})
            manifest.append(f"Top-level: {', '.join(top_dirs[:10])}")

            extract_dir.mkdir(parents=True, exist_ok=True)
            base = extract_dir.resolve()
            for m in members:
                from pathlib import PurePosixPath
                parts = PurePosixPath(m.name).parts
                if m.name.startswith("/") or ".." in parts or m.issym() or m.islnk():
                    manifest.append(f"BLOCKED: unsafe entry '{m.name}'")
                    shutil.rmtree(extract_dir, ignore_errors=True)
                    return manifest, False
                target = (extract_dir / m.name).resolve()
                if target != base and base not in target.parents:
                    manifest.append(f"BLOCKED: path escapes workspace '{m.name}'")
                    shutil.rmtree(extract_dir, ignore_errors=True)
                    return manifest, False
                tf.extract(m, extract_dir, filter="data")
            return manifest, True

    def _preview_archive_files(self, extract_dir: Path) -> str:
        previews = []
        total_chars = 0
        for p in sorted(extract_dir.rglob("*")):
            if not p.is_file():
                continue
            if not _is_text_file(p.name, None):
                continue
            if p.stat().st_size > self.archive_preview_file_max_bytes:
                continue
            try:
                text, encoding = decode_text_file(p.read_bytes())
                content = text.replace("\r\n", "\n").replace("\r", "\n")[:2000]
                read_as = f" (read as {encoding}, not UTF-8)" if encoding else ""
                rel = p.relative_to(extract_dir)
                preview = f"--- {rel}{read_as} ---\n{content}"
                if total_chars + len(preview) > self.archive_preview_total_chars:
                    break
                previews.append(preview)
                total_chars += len(preview)
            except Exception:
                continue
        if not previews:
            return ""
        return "**File previews:**\n```\n" + "\n\n".join(previews) + "\n```"

    async def _handle_binary(
        self, att: Any, channel_id: str, message_id: str,
        text_parts: list[str], result: AttachmentResult,
        *, audio: ChatAudioIntake | None = None, index: int = 0, kind: _MediaKind | None = None,
    ) -> None:
        from ..tools.safe_fetch import ResponseTooLargeError

        try:
            data = await _read_chat_binary(att) if audio is not None else await att.read()
        except Exception as exc:
            # Never include a signed CDN URL from a failed download.
            filename = _audio_label(att.filename)
            too_large = isinstance(exc, ResponseTooLargeError)
            if kind is not None:
                reason = _AUDIO_TOO_LARGE if too_large else "Could not read the attachment."
                self._omit_media(kind, index, filename, reason, text_parts, result)
            else:
                reason = "exceeds 50 MiB" if too_large else "read failed"
                text_parts.append(f"[Attachment: {filename} ({reason})]")
            return

        # File tools always get the original. Listening and clip retention are
        # additive and share the download, not the lifetime of the workspace.
        self._save_binary(att, data, channel_id, message_id, text_parts, result)
        if audio is None:
            return
        media_type = _media_type(att)
        if kind is None:
            media_type = _sniff_audio(data)
            if not media_type:
                return
            kind = "audio"
        filename = _audio_label(att.filename)
        if max(att.size, len(data)) > MAX_CHAT_AUDIO_BYTES:
            self._omit_media(kind, index, filename, _AUDIO_TOO_LARGE, text_parts, result)
            return
        handler = self._handle_video if kind == "video" else self._handle_audio
        await handler(data, filename, channel_id, index, media_type, audio, text_parts, result)

    def _save_binary(
        self, att: Any, data: bytes, channel_id: str, message_id: str,
        text_parts: list[str], result: AttachmentResult,
    ) -> None:
        try:
            digest = _sha256(data)
            save_path = self._save(att, data, channel_id, message_id)

            text_parts.append(
                f"[Attachment saved: `{save_path}` "
                f"({att.content_type or 'binary'}, {att.size:,} bytes, "
                f"SHA256: `{digest[:16]}...`)]"
            )
            result.saved_files.append(SavedAttachment(
                filename=att.filename, path=str(save_path),
                size=att.size, sha256=digest,
                content_type=att.content_type, kind="binary",
            ))
            log.info("Saved binary: %s (%d bytes)", att.filename, att.size)
        except Exception as e:
            text_parts.append(f"[Attachment: {att.filename} (failed: {e})]")

    def cleanup_old_workspaces(self) -> int:
        if not self.temp_dir.exists():
            return 0
        cutoff = time.time() - self.retention_hours * 3600
        removed = 0
        for channel_dir in self.temp_dir.iterdir():
            if not channel_dir.is_dir():
                continue
            for msg_dir in channel_dir.iterdir():
                if not msg_dir.is_dir():
                    continue
                if (channel_dir.name, msg_dir.name) in _PINNED_WORKSPACES:
                    continue  # a message still being handled uses it
                try:
                    if msg_dir.stat().st_mtime < cutoff:
                        shutil.rmtree(msg_dir)
                        removed += 1
                except Exception:
                    continue
            try:
                if not any(channel_dir.iterdir()):
                    channel_dir.rmdir()
            except Exception:
                continue
        if removed:
            log.info("Cleaned up %d old attachment workspace(s)", removed)
        return removed
