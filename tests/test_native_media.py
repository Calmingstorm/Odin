"""Coverage for src/discord/native_tools/media.py (RFC-006 P5).

Drives the media/file handlers on MediaTools with every external boundary faked
hard: no browser, no SSH subprocess, and no aiohttp fetch. discord.File
is real (BytesIO), channel.send is an AsyncMock; the handlers return strings (or
the __image_block__ marker dict for analyze_image).
"""
from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import discord
from src.discord.native_tools.media import MediaTools, _safe_discord_attachment_url
from src.tools.execution_outcome import ToolFailure
from src.tools.hosts import HostRegistry
from src.web.chat import WebChannelSendError, _WebChannel
from tests.fakes.stdlib import patch_module

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class TestSafeDiscordAttachmentUrl:
    def test_accepts_only_https_discord_attachment_hosts(self):
        url = "https://cdn.discordapp.com/attachments/1/2/image.png?ex=abc"
        assert _safe_discord_attachment_url(url) == url
        assert _safe_discord_attachment_url(
            "https://media.discordapp.net/attachments/1/2/image.png"
        ) == "https://media.discordapp.net/attachments/1/2/image.png"

    def test_rejects_invalid_values_and_unsafe_urls(self):
        assert _safe_discord_attachment_url(None) is None
        assert _safe_discord_attachment_url("x" * 4097) is None
        for url in (
            "http://cdn.discordapp.com/attachments/1/2/image.png",
            "https://discordapp.com/attachments/1/2/image.png",
            "https://cdn.discordapp.com.evil.example/image.png",
            "https://user@cdn.discordapp.com/image.png",
            "https://user:secret@cdn.discordapp.com/image.png",
            "https://[invalid-ipv6/image.png",
        ):
            assert _safe_discord_attachment_url(url) is None


def _http_exc(status=500):
    return discord.HTTPException(
        SimpleNamespace(status=status, reason="err"), "msg")  # type: ignore[arg-type]


def _config():
    return SimpleNamespace(
        tools=SimpleNamespace(ssh_key_path="/k", ssh_known_hosts_path="/kh"),
    )


def _executor(resolve=("1.2.3.4", "root", "linux"), exec_ret=(0, "")):
    ex = MagicMock()
    ex._resolve_host = MagicMock(return_value=resolve)
    if resolve is None:
        ex.acquire_host_for_user = MagicMock(return_value=None)
    else:
        ex.acquire_host_for_user = MagicMock(
            side_effect=lambda alias, _user_id=None: HostRegistry.unmanaged_lease(
                alias, resolve
            )
        )
    ex._exec_command = AsyncMock(return_value=exec_ret)
    return ex


def _tools(config=None, browser_manager=None, tool_executor=None, image_selector=None):
    return MediaTools(
        get_config=lambda: config or _config(),
        browser_manager=browser_manager,
        tool_executor=tool_executor or _executor(),
        image_selector=image_selector,
    )


def _message():
    m = MagicMock()
    m.channel.send = AsyncMock()
    return m


class _Resp:
    def __init__(self, status=200, ct="image/png", data=PNG):
        self.status = status
        self.headers = {"Content-Type": ct}
        self._data = data

    async def read(self):
        return self._data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    def __init__(self, resp):
        self._resp = resp

    def get(self, *a, **k):
        return self._resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class TestDetectImageType:
    def test_all_formats(self):
        assert MediaTools._detect_image_type(PNG) == "image/png"
        assert MediaTools._detect_image_type(b"\xff\xd8abc") == "image/jpeg"
        assert MediaTools._detect_image_type(b"GIF89a") == "image/gif"
        assert MediaTools._detect_image_type(b"RIFF" + b"\x00" * 4 + b"WEBP") == "image/webp"
        assert MediaTools._detect_image_type(b"nope1234") is None


class TestBrowserScreenshot:
    async def test_disabled(self):
        assert "not enabled" in await _tools()._handle_browser_screenshot(_message(), {})

    async def test_success_and_error(self):
        t = _tools(browser_manager=MagicMock())
        msg = _message()
        with patch("src.tools.browser.handle_browser_screenshot",
                   new=AsyncMock(return_value=("shot taken", PNG))):
            assert await t._handle_browser_screenshot(msg, {}) == "shot taken"
            msg.channel.send.assert_awaited_once()
        with patch("src.tools.browser.handle_browser_screenshot",
                   new=AsyncMock(side_effect=RuntimeError("x"))):
            assert "failed" in await t._handle_browser_screenshot(msg, {})


class TestGenerateFile:
    async def test_success(self):
        msg = _message()
        out = await _tools()._handle_generate_file(
            msg, {"filename": "a.txt", "content": "hello", "caption": "cap"})
        assert "`a.txt`" in out and "5 bytes" in out
        msg.channel.send.assert_awaited_once()

    async def test_send_failure(self):
        msg = _message()
        msg.channel.send = AsyncMock(side_effect=RuntimeError("nope"))
        assert "Failed to post file" in await _tools()._handle_generate_file(
            msg, {"content": "x"})


class TestPostFile:
    async def test_validation_and_unknown_host(self):
        assert "required" in await _tools()._handle_post_file(_message(), {"host": "h"})
        t = _tools(tool_executor=_executor(resolve=None))
        assert "Unknown or disallowed host" in await t._handle_post_file(
            _message(), {"host": "h", "path": "/p"})

    async def test_local_read(self, tmp_path):
        f = tmp_path / "f.bin"
        f.write_bytes(b"data")
        msg = _message()
        with patch("src.tools.ssh.is_local_address", return_value=True):
            out = await _tools()._handle_post_file(msg, {"host": "localhost", "path": str(f)})
        assert "Posted `f.bin`" in out

    async def test_local_missing_and_errors(self, tmp_path):
        with patch("src.tools.ssh.is_local_address", return_value=True):
            assert "File not found" in await _tools()._handle_post_file(
                _message(), {"host": "localhost", "path": str(tmp_path / "nope")})
            reader = "src.discord.native_tools.media._read_local_file"
            with patch(reader, side_effect=PermissionError):
                assert await _tools()._handle_post_file(
                    _message(), {"host": "localhost", "path": "/p"}
                ) == "Permission denied reading file: /p"
            with patch(reader, side_effect=OSError("io")):
                assert await _tools()._handle_post_file(
                    _message(), {"host": "localhost", "path": "/p"}
                ) == "Failed to read file: io"

    async def test_local_directory_keeps_its_error_text(self, tmp_path):
        with patch("src.tools.ssh.is_local_address", return_value=True):
            out = await _tools()._handle_post_file(
                _message(), {"host": "localhost", "path": str(tmp_path)})
        assert out == f"Failed to read file: [Errno 21] Is a directory: '{tmp_path}'"

    async def test_remote_ssh(self, tmp_path):
        b64 = base64.b64encode(b"remote-bytes")
        proc = MagicMock()
        proc.communicate = AsyncMock(return_value=(b64, b""))
        proc.returncode = 0
        with patch("src.tools.ssh.is_local_address", return_value=False), \
             patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)):
            out = await _tools()._handle_post_file(
                _message(), {"host": "srv", "path": "/etc/x"})
        assert "Posted `x`" in out

    async def test_remote_ssh_failure(self):
        proc = MagicMock()
        proc.communicate = AsyncMock(return_value=(b"", b"denied"))
        proc.returncode = 1
        with patch("src.tools.ssh.is_local_address", return_value=False), \
             patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)):
            assert "Failed to fetch file" in await _tools()._handle_post_file(
                _message(), {"host": "srv", "path": "/p"})

    async def test_remote_timeout_and_generic_error(self):
        with patch("src.tools.ssh.read_binary_file", side_effect=TimeoutError()):
            assert "timed out" in await _tools()._handle_post_file(
                _message(), {"host": "srv", "path": "/p"})
        proc = MagicMock()
        proc.communicate = AsyncMock(side_effect=TimeoutError())
        with patch("src.tools.ssh.is_local_address", return_value=False), \
             patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)):
            assert "timed out" in await _tools()._handle_post_file(
                _message(), {"host": "srv", "path": "/p"})
        proc.communicate = AsyncMock(side_effect=RuntimeError("boom"))
        with patch("src.tools.ssh.is_local_address", return_value=False), \
             patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)):
            assert "Failed to fetch file" in await _tools()._handle_post_file(
                _message(), {"host": "srv", "path": "/p"})

    async def test_empty_file(self, tmp_path):
        empty = tmp_path / "empty.bin"
        empty.write_bytes(b"")
        with patch("src.tools.ssh.is_local_address", return_value=True):
            assert "not found or empty" in await _tools()._handle_post_file(
                _message(), {"host": "localhost", "path": str(empty)})

    async def test_too_large(self, tmp_path):
        big = tmp_path / "big.bin"
        big.write_bytes(b"\x00" * (25 * 1024 * 1024 + 1))
        with patch("src.tools.ssh.is_local_address", return_value=True):
            out = await _tools()._handle_post_file(
                _message(), {"host": "localhost", "path": str(big)})
        assert "too large" in out

    async def test_oversized_local_file_costs_one_bounded_read_in_a_worker(self, tmp_path):
        """#760: the whole file used to be read, on the event loop, before the
        size check. An oversized file now costs one bounded read in a worker
        thread, and the refusal still reports its real size."""
        import threading

        from src.discord.native_tools import media

        big = tmp_path / "backup.tar"
        with big.open("wb") as handle:
            handle.truncate(30 * 1024 * 1024)  # sparse: 30 MiB apparent, no disk
        calls: list[tuple[str, int, threading.Thread]] = []
        real_read = media._read_local_file

        def recording_read(path, limit):
            calls.append((path, limit, threading.current_thread()))
            data, size = real_read(path, limit)
            assert len(data) == limit + 1
            return data, size

        msg = _message()
        with patch("src.tools.ssh.is_local_address", return_value=True), \
             patch.object(media, "_read_local_file", recording_read):
            out = await _tools()._handle_post_file(
                msg, {"host": "localhost", "path": str(big)})

        assert out == "File too large to post (30.0 MB). Discord limit is 25 MB."
        assert [(path, limit) for path, limit, _ in calls] == [(str(big), 25 * 1024 * 1024)]
        assert calls[0][2] is not threading.main_thread()
        msg.channel.send.assert_not_awaited()

    async def test_local_file_at_the_limit_is_posted(self, tmp_path):
        exact = tmp_path / "exact.bin"
        with exact.open("wb") as handle:
            handle.truncate(25 * 1024 * 1024)
        msg = _message()
        with patch("src.tools.ssh.is_local_address", return_value=True):
            out = await _tools()._handle_post_file(
                msg, {"host": "localhost", "path": str(exact)})
        assert out == "Posted `exact.bin` (25600.0 KB) to channel."
        msg.channel.send.assert_awaited_once()

    @staticmethod
    def _blocking_read_setup():
        """A local read that blocks in its worker until released, and a lease
        that records what had happened when it was released."""
        import threading

        from src.discord.native_tools import media

        started, release_worker, worker_done = (
            threading.Event(), threading.Event(), threading.Event())
        events: list[str] = []

        def blocking_read(_path, _limit):
            started.set()
            release_worker.wait(5)
            worker_done.set()
            return b"data", 4

        real = HostRegistry.unmanaged_lease("localhost", ("127.0.0.1", "root", "linux"))

        class RecordingLease:
            target = real.target
            run = staticmethod(real.run)
            revoke = staticmethod(real._revoked.set)

            @staticmethod
            def release():
                events.append("released after worker" if worker_done.is_set()
                              else "released while worker still running")
                real.release()

        executor = MagicMock()
        executor.acquire_host_for_user = MagicMock(return_value=RecordingLease)
        patched = patch.object(media, "_read_local_file", blocking_read)
        return executor, RecordingLease, patched, started, release_worker, events

    async def test_cancelling_during_the_read_settles_the_worker_before_the_lease(self):
        """The read is now an await: a cancelled call must not release the
        host lease, or go on to upload, while its worker is still running."""
        import asyncio

        executor, _lease, patched, started, release_worker, events = self._blocking_read_setup()
        msg = _message()
        with patch("src.tools.ssh.is_local_address", return_value=True), patched:
            task = asyncio.create_task(_tools(tool_executor=executor)._handle_post_file(
                msg, {"host": "localhost", "path": "/p"}))
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            await asyncio.sleep(0.05)
            assert not task.done()  # still waiting for its worker
            assert events == []
            release_worker.set()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert events == ["released after worker"]
        msg.channel.send.assert_not_awaited()

    async def test_a_revoke_during_the_read_stops_the_upload(self):
        import asyncio

        executor, lease, patched, started, release_worker, events = self._blocking_read_setup()
        msg = _message()
        with patch("src.tools.ssh.is_local_address", return_value=True), patched:
            task = asyncio.create_task(_tools(tool_executor=executor)._handle_post_file(
                msg, {"host": "localhost", "path": "/p"}))
            assert await asyncio.to_thread(started.wait, 5)
            lease.revoke()
            await asyncio.sleep(0.05)
            assert not task.done()  # the worker is settled first
            release_worker.set()
            out = await task

        assert out.startswith("Failed to read file: Host 'localhost' was force-revoked")
        assert events == ["released after worker"]
        msg.channel.send.assert_not_awaited()

    async def test_discord_http_error(self, tmp_path):
        f = tmp_path / "f.bin"
        f.write_bytes(b"data")
        msg = _message()
        msg.channel.send = AsyncMock(side_effect=_http_exc())
        with patch("src.tools.ssh.is_local_address", return_value=True):
            assert "Failed to upload to Discord" in await _tools()._handle_post_file(
                msg, {"host": "localhost", "path": str(f)})


class TestReadLocalFile:
    """The worker function behind post_file's local branch (#760)."""

    def test_within_the_limit_returns_the_file_and_its_size(self, tmp_path):
        from src.discord.native_tools.media import _read_local_file

        f = tmp_path / "small.bin"
        f.write_bytes(b"0123456789")
        assert _read_local_file(str(f), 10) == (b"0123456789", 10)
        assert _read_local_file(str(f), 100) == (b"0123456789", 10)

    def test_over_the_limit_reads_one_byte_past_it_and_reports_the_real_size(self, tmp_path):
        from src.discord.native_tools.media import _read_local_file

        f = tmp_path / "large.bin"
        f.write_bytes(b"x" * 100)
        data, size = _read_local_file(str(f), 10)
        assert data == b"x" * 11
        assert size == 100

    def test_reported_size_is_never_smaller_than_what_was_read(self, tmp_path, monkeypatch):
        """A file that shrinks after it was opened: the byte count decides."""
        import os
        import stat as stat_module
        from types import SimpleNamespace

        from src.discord.native_tools import media

        f = tmp_path / "shrinking.bin"
        f.write_bytes(b"x" * 100)
        patch_module(
            monkeypatch, media, "os",
            fstat=lambda _fd: SimpleNamespace(st_mode=stat_module.S_IFREG | 0o644, st_size=3),
        )
        data, size = media._read_local_file(str(f), 10)
        assert (len(data), size) == (11, 11)
        assert os.path.getsize(f) == 100

    def test_missing_file_and_directory_raise_their_usual_errors(self, tmp_path):
        from src.discord.native_tools.media import _read_local_file

        with pytest.raises(FileNotFoundError):
            _read_local_file(str(tmp_path / "nope"), 10)
        with pytest.raises(IsADirectoryError) as caught:
            _read_local_file(str(tmp_path), 10)
        assert str(caught.value) == f"[Errno 21] Is a directory: '{tmp_path}'"

    async def test_a_fifo_is_refused_at_once_instead_of_blocking_the_worker(self, tmp_path):
        import asyncio
        import os

        from src.discord.native_tools.media import _read_local_file

        pipe = tmp_path / "pipe"
        os.mkfifo(pipe)
        with pytest.raises(OSError, match="Not a regular file"):
            await asyncio.wait_for(asyncio.to_thread(_read_local_file, str(pipe), 10), timeout=5)

    def test_the_descriptor_is_closed_on_success_and_on_refusal(self, tmp_path, monkeypatch):
        import os

        from src.discord.native_tools import media

        f = tmp_path / "f.bin"
        f.write_bytes(b"data")
        opened: list[int] = []
        real_open = os.open

        def recording_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            return fd

        patch_module(monkeypatch, media, "os", open=recording_open)
        media._read_local_file(str(f), 10)
        with pytest.raises(IsADirectoryError):
            media._read_local_file(str(tmp_path), 10)
        assert len(opened) == 2
        for fd in opened:
            with pytest.raises(OSError):
                os.fstat(fd)


def _binary_image(data: bytes = b"", error: str = ""):
    """Patch the BINARY host-read path used by analyze_image.

    Host images used to arrive as base64 through the text pipeline, which
    truncates at 16,000 chars — so anything over ~12KB was corrupt on arrival
    (adversarial review of v3.65.1).
    """
    async def _read(address, path, **kwargs):
        return (None, error) if error else (data, "")

    return patch("src.tools.ssh.read_binary_file", _read)


class TestAnalyzeImage:
    @pytest.mark.parametrize("kind", ["Image/PNG", "IMAGE/png; name=chart.png"])
    async def test_analyze_accepts_the_mixed_case_image_fetch_url_recommends(self, kind):
        from src.tools.safe_fetch import SafeFetchResponse
        from src.tools.web import fetch_url

        url = "https://example.com/chart.png"
        response = SafeFetchResponse(200, {}, PNG, kind, url, "OK")
        with patch("src.tools.safe_fetch.safe_fetch", AsyncMock(return_value=response)):
            assert "analyze_image" in await fetch_url(url)
            result = await _tools()._handle_analyze_image(_message(), {"url": url})
        assert isinstance(result, dict) and "__image_block__" in result

    async def test_url_scheme_and_ssrf(self):
        assert "http://" in await _tools()._handle_analyze_image(_message(), {"url": "ftp://x"})
        with patch("src.tools.url_safety.is_url_blocked", return_value=True):
            assert "URL blocked" in await _tools()._handle_analyze_image(
                _message(), {"url": "http://169.254.169.254"})

    async def test_url_fetch_variants(self):
        # analyze_image now routes through the hardened safe_fetch transport
        # (follow_redirects=False); patch it to return canned responses.
        from src.tools.safe_fetch import SafeFetchResponse

        def _ff(status=200, ct="image/png", data=PNG):
            async def _f(url, **kw):
                return SafeFetchResponse(status, {}, data, ct, url, "")
            return _f

        async def _raise(url, **kw):
            raise RuntimeError("neterr")

        with patch("src.tools.safe_fetch.safe_fetch", _ff(status=404)):
            assert "HTTP 404" in await _tools()._handle_analyze_image(
                _message(), {"url": "http://ok/img"})
        with patch("src.tools.safe_fetch.safe_fetch", _ff(ct="text/html")):
            assert "does not point to an image" in await _tools()._handle_analyze_image(
                _message(), {"url": "http://ok/x"})
        with patch("src.tools.safe_fetch.safe_fetch", _ff()):
            out = await _tools()._handle_analyze_image(
                _message(), {"url": "http://ok/img", "prompt": "what?"})
            assert isinstance(out, dict) and "__image_block__" in out

        from src.tools.safe_fetch import ResponseTooLargeError

        async def _too_big(url, **kw):
            raise ResponseTooLargeError("big")

        with patch("src.tools.safe_fetch.safe_fetch", _too_big):
            assert "too large" in await _tools()._handle_analyze_image(
                _message(), {"url": "http://ok/img"})
            assert out["__prompt__"] == "what?"
        with patch("src.tools.safe_fetch.safe_fetch", _raise):
            assert "Failed to fetch image" in await _tools()._handle_analyze_image(
                _message(), {"url": "http://ok/x"})

    async def test_host_path(self):
        with _binary_image(PNG):
            out = await _tools(tool_executor=_executor())._handle_analyze_image(
                _message(), {"host": "srv", "path": "/img.png"})
        assert isinstance(out, dict) and "__image_block__" in out

    async def test_host_path_errors(self):
        assert "Unknown or disallowed host" in await _tools(
            tool_executor=_executor(resolve=None))._handle_analyze_image(
                _message(), {"host": "h", "path": "/p"})
        # Patched: without this the handler attempts a REAL ssh to the fake
        # host and the test waits out a connection timeout.
        with _binary_image(error="err"):
            assert "Failed to read image" in await _tools(
                tool_executor=_executor())._handle_analyze_image(
                    _message(), {"host": "srv", "path": "/p"})

    async def test_host_read_failure_and_empty(self):
        # A read failure is reported with its reason (base64 decoding is gone:
        # the binary path returns bytes, so there is nothing to mis-decode).
        with _binary_image(error="permission denied"):
            assert "Failed to read image from host" in await _tools(
                tool_executor=_executor())._handle_analyze_image(
                    _message(), {"host": "s", "path": "/p"})
        with _binary_image(b""):
            assert "No image data" in await _tools(
                tool_executor=_executor())._handle_analyze_image(
                    _message(), {"host": "s", "path": "/p"})

    async def test_host_image_larger_than_the_text_transport(self):
        """The defect: >12KB was truncated by the old base64-over-stdout path."""
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 60_000
        with _binary_image(png):
            out = await _tools(tool_executor=_executor())._handle_analyze_image(
                _message(), {"host": "s", "path": "/p"})
        assert "Failed to read" not in out and "No image data" not in out

    async def test_neither_source(self):
        assert "Provide either" in await _tools()._handle_analyze_image(_message(), {})

    async def test_size_and_format_limits(self):
        big = b"\x89PNG\r\n\x1a\n" + b"\x00" * (5 * 1024 * 1024)
        with _binary_image(big):
            assert "exceeds 5MB" in await _tools(
                tool_executor=_executor())._handle_analyze_image(
                    _message(), {"host": "s", "path": "/p"})
        with _binary_image(b"notanimage!!"):
            assert "Unsupported image format" in await _tools(
                tool_executor=_executor())._handle_analyze_image(
                    _message(), {"host": "s", "path": "/p"})


class TestGenerateImage:
    """The handler dispatches to the image selector and owns Discord posting;
    backend selection/wire behavior is covered in test_image_backends.py."""

    @staticmethod
    def _selector(result=None, error=None):
        sel = MagicMock()
        sel.generate = AsyncMock(return_value=result, side_effect=error)
        return sel

    @staticmethod
    def _result(backend="openai"):
        from src.tools.image import ImageResult

        return ImageResult(PNG, "image/png", 1024, 1024, backend, "gpt-image-2")

    async def test_no_selector_and_no_prompt(self):
        # No backend wired at all -> not available.
        no_sel = _tools()
        assert "not available" in await no_sel._handle_generate_image(_message(), {"prompt": "x"})
        # Selector present but missing prompt -> required.
        t = _tools(image_selector=self._selector(result=self._result()))
        assert "required" in await t._handle_generate_image(_message(), {})

    async def test_success_posts_attachment(self):
        sel = self._selector(result=self._result(backend="openai"))
        msg = _message()
        msg.channel.send.return_value = SimpleNamespace(attachments=[
            SimpleNamespace(url="https://cdn.discordapp.com/attachments/123/456/generated.png?ex=abc")
        ])
        out = await _tools(image_selector=sel)._handle_generate_image(msg, {"prompt": "a cat"})
        # Generic user-facing string — the backend name is NOT surfaced there...
        assert "Image generated (1024x1024" in str(out)
        assert "openai" not in str(out).lower()
        msg.channel.send.assert_awaited_once()
        # ...but IS recorded in the (non-model-facing) audit metadata.
        assert out.audit_metadata["backend"] == "openai"
        assert out.audit_metadata["delivery_status"] == "posted"
        assert "https://cdn.discordapp.com/attachments/123/456/generated.png?ex=abc" in str(out)
        assert out.audit_metadata["attachment_url_available"] is True

    async def test_success_does_not_expose_non_discord_attachment_url(self):
        sel = self._selector(result=self._result())
        msg = _message()
        msg.channel.send.return_value = SimpleNamespace(attachments=[
            SimpleNamespace(url="https://attacker.example/image.png?token=secret")
        ])
        out = await _tools(image_selector=sel)._handle_generate_image(msg, {"prompt": "x"})
        assert "attacker.example" not in str(out)
        assert "token=secret" not in str(out)
        assert out.audit_metadata["attachment_url_available"] is False

    async def test_attachment_url_guard_rejects_lookalikes_and_credentials(self):
        from src.discord.native_tools.media import _safe_discord_attachment_url

        assert _safe_discord_attachment_url("https://cdn.discordapp.com/a.png")
        assert _safe_discord_attachment_url("https://cdn.discordapp.com.evil/a.png") is None
        assert _safe_discord_attachment_url("https://user@cdn.discordapp.com/a.png") is None
        assert _safe_discord_attachment_url("http://cdn.discordapp.com/a.png") is None

    async def test_backend_failure_and_http_error(self):
        from src.tools.image import ImageGenError

        sel = self._selector(error=ImageGenError("no backend"))
        assert "failed" in await _tools(image_selector=sel)._handle_generate_image(
            _message(), {"prompt": "x"}
        )
        # Upload failure: generation ran, so the metadata still records the
        # backend with delivery_status=upload_failed.
        sel = self._selector(result=self._result(backend="openai"))
        msg = _message()
        msg.channel.send = AsyncMock(side_effect=_http_exc())
        out = await _tools(image_selector=sel)._handle_generate_image(msg, {"prompt": "x"})
        assert "Failed to upload generated" in str(out)
        assert out.audit_metadata["backend"] == "openai"
        assert out.audit_metadata["delivery_status"] == "upload_failed"
        assert not out.ok
        assert out.error == "image_delivery_failed"
        assert "do not regenerate" in out.output
        sel.generate.assert_awaited_once()

    async def test_removed_options_are_rejected_before_generation(self):
        sel = self._selector(result=self._result())
        out = await _tools(image_selector=sel)._handle_generate_image(
            _message(), {"prompt": "x", "size": "1024x1024", "negative": "blur"}
        )
        assert out == "Unsupported image generation option(s): negative, size"
        sel.generate.assert_not_awaited()

    async def test_unexpected_error_is_contained(self):
        # A non-ImageGenError must not leak a payload — generic catch-all.
        sel = self._selector(error=RuntimeError("raw provider blob"))
        out = await _tools(image_selector=sel)._handle_generate_image(
            _message(), {"prompt": "x"}
        )
        assert "unexpectedly" in out and "raw provider blob" not in out


class TestWebFileDelivery:
    async def test_detached_refuses_before_work_but_after_validation(self):
        turn, posts = _WebChannel('chat'), []
        turn.detach(posts.append)
        msg = SimpleNamespace(channel=turn)
        selector = TestGenerateImage._selector(result=TestGenerateImage._result())
        tools = _tools(browser_manager=SimpleNamespace(allowed_urls=[]), image_selector=selector)
        assert 'required' in await tools._handle_post_file(msg, {})
        denied = _tools(tool_executor=_executor(resolve=None))
        inp = {'host': 'remote', 'path': '/f', 'caption': 'not delivered'}
        assert 'disallowed' in await denied._handle_post_file(msg, inp)
        assert 'required' in await tools._handle_generate_image(msg, {})
        assert 'failed' in await tools._handle_browser_screenshot(msg, {'url': 'invalid'})
        with (patch('src.tools.ssh.read_binary_file', return_value=(PNG, None)) as read,
              patch('socket.getaddrinfo', return_value=[]),
              patch('src.tools.browser.handle_browser_screenshot',
                    return_value=('shot', PNG)) as shot):
            results = [
                await tools._handle_post_file(msg, inp),
                await tools._handle_generate_file(msg, {'content': 'x', 'caption': 'no'}),
                await tools._handle_generate_image(msg, {'prompt': 'x'}),
                await tools._handle_browser_screenshot(msg, {'url': 'https://example.invalid/'}),
            ]
            for result in results:
                assert isinstance(result, ToolFailure) and 'can no longer receive files' in result
            read.assert_not_called()
            shot.assert_not_called()
            selector.generate.assert_not_called()
        assert not posts and not turn.captured_files

    @pytest.mark.parametrize('local', [True, False])
    async def test_detach_during_host_read(self, local):
        turn, posts = _WebChannel('chat'), []
        turn.bind_later_posts(posts.append)
        msg = SimpleNamespace(channel=turn.later_posts())

        def read(*args, **kwargs):
            turn.detach(posts.append)
            return PNG, len(PNG) if local else None

        path = ('src.discord.native_tools.media._read_local_file' if local
                else 'src.tools.ssh.read_binary_file')
        with (patch('src.tools.ssh.is_local_address', return_value=local),
              patch(path, side_effect=read)):
            out = await _tools()._handle_post_file(msg, {'host': 'h', 'path': '/f', 'caption': 'x'})
        assert isinstance(out, ToolFailure) and 'can no longer receive files' in out
        assert not posts and not turn.captured_files

    async def test_live_view_and_capture_failure(self):
        turn, posts = _WebChannel('chat'), []
        turn.bind_later_posts(posts.append)
        msg = SimpleNamespace(channel=turn.later_posts())
        out = await _tools()._handle_generate_file(msg, {'content': 'hello', 'caption': 'cap'})
        assert 'attached' in out and posts == ['cap']
        assert base64.b64decode(turn.captured_files[0]['data']) == b'hello'
        with (patch('src.tools.ssh.read_binary_file', return_value=(PNG, None)),
              patch.object(_WebChannel, 'send', side_effect=WebChannelSendError('capture failed'))):
            out = await _tools()._handle_post_file(msg, {'host': 'h', 'path': '/f'})
            generated = await _tools()._handle_generate_file(msg, {'content': 'x'})
        assert isinstance(out, ToolFailure) and 'capture failed' in out
        assert isinstance(generated, ToolFailure) and 'capture failed' in generated

    async def test_detach_during_screenshot(self):
        turn, posts = _WebChannel('chat'), []

        async def shot(*args):
            turn.detach(posts.append)
            return 'shot', PNG

        with patch('src.tools.browser.handle_browser_screenshot', shot):
            out = await _tools(browser_manager=MagicMock())._handle_browser_screenshot(
                SimpleNamespace(channel=turn), {'url': 'https://example.invalid'})
        assert isinstance(out, ToolFailure) and 'can no longer receive files' in out
        assert not posts

    @pytest.mark.parametrize('detach', [True, False])
    async def test_generated_but_not_delivered(self, detach):
        turn, posts = _WebChannel('chat'), []

        async def generate(**kwargs):
            if detach:
                turn.detach(posts.append)
            else:
                turn.send = AsyncMock(side_effect=WebChannelSendError('capture failed'))
            return TestGenerateImage._result()

        selector = TestGenerateImage._selector(error=generate)
        out = await _tools(image_selector=selector)._handle_generate_image(
            SimpleNamespace(channel=turn), {'prompt': 'x'})
        assert not out.ok and out.error == 'image_delivery_failed'
        assert 'do not regenerate' in out.output
        assert out.audit_metadata['delivery_status'] == 'upload_failed'
        assert out.audit_metadata['do_not_regenerate'] is True
        assert out.audit_metadata['backend'] == 'openai'
        selector.generate.assert_awaited_once()
        assert not posts and not turn.captured_files


def test_unwrap_native_result():
    # generate_image returns a ToolResult (audit_metadata); other native tools
    # return a plain string/dict. The tool_loop unwrapper handles both.
    from src.discord.tool_loop import _unwrap_native_result
    from src.tools.result_validator import ToolResult

    tr = ToolResult(output="hi", audit_metadata={"backend": "openai"})
    tool_result, out = _unwrap_native_result(tr)
    assert tool_result is tr and out == "hi"
    assert _unwrap_native_result("plain") == (None, "plain")
    block = {"__image_block__": 1}
    assert _unwrap_native_result(block) == (None, block)
