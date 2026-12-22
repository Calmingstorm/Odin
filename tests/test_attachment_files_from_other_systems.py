"""Attached files that are not UTF-8, TypeScript that a browser calls a video, and
files over a size limit (#889, #890, #891)."""
from __future__ import annotations

import io
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.discord.attachments import AttachmentProcessor, ChatAudioIntake

GERMAN = "Kunde;Straße\nMüller;Königsallee 5\n"
CODE = b"export const retries = 3;\n"
# An MPEG transport stream: 188-byte packets that start with 0x47.
STREAM = (b"\x47\x40\x00\x10\x00\x00\xb0\x0d" + b"\xff" * 180) * 3


class Upload(SimpleNamespace):
    reads = 0

    async def read(self):
        self.reads += 1
        return self.data


def _upload(name, data, content_type=None):
    return Upload(filename=name, data=data, size=len(data), content_type=content_type)


async def _process(tmp_path, upload, *, audio=None, **limits):
    processor = AttachmentProcessor(temp_dir=str(tmp_path / "work"), **limits)
    return await processor.process([upload], "1", "2", audio=audio)


class TestTextEncodings:
    @pytest.mark.parametrize("end", ["é", "雪", "😀"])
    async def test_truncated_utf8_log_keeps_the_last_complete_accent(self, tmp_path, end):
        data = ("Café opened\nCaf" + end).encode()[:-1]
        upload = _upload("service.log", data, "text/plain; charset=utf-8")
        result = await _process(tmp_path, upload)
        assert "Café opened\nCaf�" in result.inline_text
        assert "Windows-1252" not in result.inline_text

    @pytest.mark.parametrize("encoding, name", [("utf-16", "UTF-16"), ("cp1252", "Windows-1252")])
    async def test_a_windows_file_is_readable_and_its_encoding_named(
        self, tmp_path, encoding, name,
    ):
        data = GERMAN.encode(encoding)
        result = await _process(tmp_path, _upload("orders.csv", data, "text/csv"))
        assert result.inline_text == (
            f"**Attached file: orders.csv**\n```\n{GERMAN}\n```\n"
            f"[File read for current task. Read as {name}, not UTF-8.]"
        )

    async def test_a_utf8_file_is_presented_exactly_as_before(self, tmp_path):
        result = await _process(tmp_path, _upload("orders.csv", GERMAN.encode(), "text/csv"))
        assert result.inline_text == (
            f"**Attached file: orders.csv**\n```\n{GERMAN}\n```\n[File read for current task.]"
        )

    async def test_a_large_file_names_it_too_and_keeps_the_original(self, tmp_path):
        data = (GERMAN * 50).encode("utf-16")
        upload = _upload("big.csv", data, "text/csv")
        result = await _process(tmp_path, upload, inline_max_bytes=100)
        assert "Müller;Königsallee 5" in result.inline_text
        assert ("[Large file previewed for current task. Read as UTF-16, not UTF-8. "
                "Full file available at the saved path for read_file.]") in result.inline_text
        assert Path(result.saved_files[0].path).read_bytes() == data
        assert result.retained_content[0].data == data

    async def test_previews_of_files_in_an_archive(self, tmp_path):
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as archive:
            archive.writestr("services.txt", "Name: Spooler\r\nStatus: läuft\r\n".encode("utf-16"))
            archive.writestr("utf8.txt", "größer\r\nzwei\r\n".encode())
        result = await _process(tmp_path, _upload("logs.zip", packed.getvalue(), "application/zip"))
        assert ("--- services.txt (read as UTF-16, not UTF-8) ---\nName: Spooler\nStatus: läuft\n"
                in result.inline_text)
        assert "--- utf8.txt ---\ngrößer\nzwei\n" in result.inline_text


class TestTypeScript:
    @pytest.fixture
    def intake(self):
        return ChatAudioIntake(enabled=True, user_id="1", credential="", source_message_id="2")

    @pytest.fixture
    def stored_clips(self, monkeypatch):
        clips = []
        monkeypatch.setattr("src.audio.store.store_clip",
                            lambda data, **kwargs: clips.append(data) or "clip-1")
        return clips

    @pytest.mark.parametrize("declared", ["video/mp2t", "video/vnd.dlna.mpeg-tts", "text/plain"])
    async def test_source_code_is_read_as_text(self, tmp_path, intake, stored_clips, declared):
        upload = _upload("retry.ts", CODE, declared)
        result = await _process(tmp_path, upload, audio=intake)
        assert result.inline_text == (
            f"**Attached file: retry.ts**\n```\n{CODE.decode()}\n```\n[File read for current task.]"
        )
        assert not stored_clips and not result.video_failures and upload.reads == 1

    async def test_large_source_code_is_retained_as_text(self, tmp_path, intake, stored_clips):
        result = await _process(tmp_path, _upload("retry.ts", CODE * 40, "video/mp2t"),
                                audio=intake, inline_max_bytes=100)
        assert result.retained_content[0].media_type == "text/plain"
        assert not stored_clips

    async def test_a_transport_stream_stays_a_video(self, tmp_path, intake, stored_clips):
        upload = _upload("recording.ts", STREAM, "video/mp2t")
        result = await _process(tmp_path, upload, audio=intake)
        assert "[Video: recording.ts; sound not extracted; analyze_audio clip=clip-1" in (
            result.inline_text)
        assert stored_clips == [STREAM] and upload.reads == 1
        assert Path(result.saved_files[0].path).read_bytes() == STREAM

    async def test_a_failed_download_is_reported_as_for_any_video(self, tmp_path, intake):
        upload = _upload("retry.ts", CODE, "video/mp2t")

        async def fail():
            raise OSError("connection reset")

        upload.read = fail
        result = await _process(tmp_path, upload, audio=intake)
        assert result.inline_text == (
            "[Video: retry.ts; sound not extracted; Could not read the attachment.]")


class TestOverALimit:
    @pytest.mark.parametrize("name, declared, limit, purpose", [
        ("Image: shot.png", "image/png", "image_max_bytes", "showing it directly"),
        ("PDF: manual.pdf", "application/pdf", "pdf_max_bytes", "reading it directly"),
        ("Archive: backup.zip", "application/zip", "archive_max_bytes", "unpacking it directly"),
    ])
    async def test_the_file_is_saved_and_named_by_path(
        self, tmp_path, name, declared, limit, purpose,
    ):
        megabyte = 1024 * 1024
        data = b"\x00" * (2 * megabyte)
        result = await _process(tmp_path, _upload(name.split(": ")[1], data, declared),
                                **{limit: megabyte})
        [saved] = result.saved_files
        assert Path(saved.path).read_bytes() == data
        first, second = result.inline_text.split("\n\n")
        assert first == f"[{name} (2.0 MB, over the 1.0 MB limit for {purpose})]"
        assert second.startswith(
            f"[Attachment saved: `{saved.path}` ({declared}, 2,097,152 bytes, ")
        assert not result.media_blocks

    async def test_a_file_that_cannot_be_downloaded_says_so(self, tmp_path):
        upload = _upload("shot.png", b"\x00" * 20, "image/png")

        async def fail():
            raise OSError("connection reset")

        upload.read = fail
        result = await _process(tmp_path, upload, image_max_bytes=10)
        assert result.inline_text.endswith("[Attachment: shot.png (read failed)]")
        assert not result.saved_files

    async def test_a_file_within_its_limit_is_shown_as_before(self, tmp_path):
        png = b"\x89PNG\r\n\x1a\n" + bytes(64)
        result = await _process(tmp_path, _upload("shot.png", png, "image/png"))
        assert result.inline_text == "[User shared image: shot.png]"
        assert len(result.image_blocks) == 1 and not result.saved_files
