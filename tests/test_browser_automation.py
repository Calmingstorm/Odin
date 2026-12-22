"""Tests for browser automation (src/tools/browser.py).

Covers _validate_url, BrowserManager connection logic and state,
_is_connection_error, and ALLOWED_SCHEMES/DEFAULT_USER_AGENT constants.
Browser tool handler functions are tested via mocked BrowserManager.
"""

from __future__ import annotations

import asyncio
import json
import os
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from src.tools.browser import (
    _CONNECTION_ERROR_PATTERNS,
    ALLOWED_SCHEMES,
    DEFAULT_USER_AGENT,
    BrowserManager,
    _await_bounded,
    _validate_url,
)


def _skip_or_fail_browser_test(reason: str) -> None:
    """Skip optional local runs, but never let the dedicated CI job go green
    without actually exercising Chromium and the network guard."""
    if os.environ.get("ODIN_REQUIRE_BROWSER_TESTS") == "1":
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


# ---------------------------------------------------------------------------
# _validate_url
# ---------------------------------------------------------------------------


class TestValidateUrl:
    def test_http_allowed(self):
        _validate_url("http://example.com")

    def test_https_allowed(self):
        _validate_url("https://example.com")

    def test_ftp_rejected(self):
        with pytest.raises(ValueError, match="http://"):
            _validate_url("ftp://example.com")

    def test_file_rejected(self):
        with pytest.raises(ValueError, match="http://"):
            _validate_url("file:///etc/passwd")

    def test_javascript_rejected(self):
        with pytest.raises(ValueError, match="http://"):
            _validate_url("javascript:alert(1)")

    def test_data_rejected(self):
        with pytest.raises(ValueError, match="http://"):
            _validate_url("data:text/html,<h1>test</h1>")

    def test_case_insensitive(self):
        _validate_url("HTTP://example.com")
        _validate_url("HTTPS://example.com")

    def test_empty_string(self):
        with pytest.raises(ValueError):
            _validate_url("")

    def test_no_scheme(self):
        with pytest.raises(ValueError):
            _validate_url("example.com")


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


class TestConstants:
    def test_allowed_schemes(self):
        assert "http://" in ALLOWED_SCHEMES
        assert "https://" in ALLOWED_SCHEMES
        assert len(ALLOWED_SCHEMES) == 2

    def test_default_user_agent(self):
        assert "Chrome" in DEFAULT_USER_AGENT
        assert "Mozilla" in DEFAULT_USER_AGENT

    def test_connection_error_patterns(self):
        assert "connection closed" in _CONNECTION_ERROR_PATTERNS
        assert "browser has been closed" in _CONNECTION_ERROR_PATTERNS


# ---------------------------------------------------------------------------
# _await_bounded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_await_bounded_does_not_wait_for_cancel_suppressing_awaitable():
    """A timed-out child must not extend the helper's own deadline."""
    cancellation_seen = asyncio.Event()
    release_child = asyncio.Event()

    async def suppress_cancellation() -> None:
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancellation_seen.set()
            await release_child.wait()

    async def safety_release() -> None:
        # Prevent a regressed implementation from hanging the suite forever.
        await asyncio.sleep(1.0)
        release_child.set()

    child_task = asyncio.create_task(suppress_cancellation())
    safety_task = asyncio.create_task(safety_release())
    started = asyncio.get_running_loop().time()
    try:
        with pytest.raises(TimeoutError, match="stuck operation did not finish within"):
            await _await_bounded(child_task, 0.05, "stuck operation")
        elapsed = asyncio.get_running_loop().time() - started
        assert elapsed < 0.5
        await asyncio.wait_for(cancellation_seen.wait(), timeout=0.5)
        assert not child_task.done()
    finally:
        release_child.set()
        safety_task.cancel()
        await asyncio.gather(child_task, safety_task, return_exceptions=True)


# ---------------------------------------------------------------------------
# BrowserManager init
# ---------------------------------------------------------------------------


class TestBrowserManagerInit:
    def test_default_params_native_mode(self):
        mgr = BrowserManager()
        assert mgr._cdp_url == ""
        assert mgr._native is True
        assert mgr._default_timeout_ms == 30000
        assert mgr._viewport == {"width": 1920, "height": 1080}
        assert mgr._browser is None
        assert mgr._playwright is None

    def test_cdp_url_sets_remote_mode(self):
        mgr = BrowserManager(cdp_url="ws://custom:9222")
        assert mgr._native is False
        assert mgr._cdp_url == "ws://custom:9222"

    def test_custom_params(self):
        mgr = BrowserManager(
            cdp_url="ws://custom:9222",
            default_timeout_ms=10000,
            viewport_width=1920,
            viewport_height=1080,
        )
        assert mgr._cdp_url == "ws://custom:9222"
        assert mgr._default_timeout_ms == 10000
        assert mgr._viewport == {"width": 1920, "height": 1080}


# ---------------------------------------------------------------------------
# _is_connection_error
# ---------------------------------------------------------------------------


class TestIsConnectionError:
    def test_connection_closed(self):
        assert BrowserManager._is_connection_error(Exception("Connection closed unexpectedly"))

    def test_target_closed(self):
        assert BrowserManager._is_connection_error(Exception("Target closed"))

    def test_browser_closed(self):
        assert BrowserManager._is_connection_error(Exception("Browser has been closed"))

    def test_websocket_closed(self):
        assert BrowserManager._is_connection_error(Exception("WebSocket is closed"))

    def test_not_connected(self):
        assert BrowserManager._is_connection_error(Exception("Not connected"))

    def test_connection_refused(self):
        assert BrowserManager._is_connection_error(Exception("Connection refused"))

    def test_random_error_not_connection(self):
        assert not BrowserManager._is_connection_error(Exception("division by zero"))

    def test_empty_message(self):
        assert not BrowserManager._is_connection_error(Exception(""))


# ---------------------------------------------------------------------------
# BrowserManager._on_browser_disconnected
# ---------------------------------------------------------------------------


class TestOnBrowserDisconnected:
    def test_clears_browser(self):
        mgr = BrowserManager()
        mgr._browser = MagicMock()
        mgr._on_browser_disconnected()
        assert mgr._browser is None


# ---------------------------------------------------------------------------
# BrowserManager._force_reconnect
# ---------------------------------------------------------------------------


class TestForceReconnect:
    @pytest.mark.asyncio
    async def test_hung_close_is_bounded_before_reconnect(self):
        mgr = BrowserManager()
        stuck_close = asyncio.get_running_loop().create_future()
        mgr._browser = MagicMock()
        mgr._browser.close = MagicMock(return_value=stuck_close)
        mgr._ensure_connected = AsyncMock()

        with patch("src.tools.browser._BROWSER_CLOSE_TIMEOUT_SECONDS", 0.01):
            async with asyncio.timeout(0.5):
                await mgr._force_reconnect()

        assert stuck_close.cancelled()
        mgr._ensure_connected.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_clears_and_reconnects(self):
        mgr = BrowserManager()
        old_browser = AsyncMock()
        mgr._browser = old_browser

        # Mock _ensure_connected to set a new browser
        new_browser = MagicMock()
        new_browser.is_connected.return_value = True

        async def mock_ensure():
            pass

        with patch.object(mgr, "_ensure_connected", side_effect=mock_ensure):
            await mgr._force_reconnect()
        # Old browser should have been closed
        old_browser.close.assert_called_once()


# ---------------------------------------------------------------------------
# BrowserManager._ensure_connected
# ---------------------------------------------------------------------------


class TestEnsureConnected:
    @pytest.mark.asyncio
    async def test_already_connected(self):
        mgr = BrowserManager()
        mock_browser = MagicMock()
        mock_browser.is_connected.return_value = True
        mgr._browser = mock_browser
        await mgr._ensure_connected()
        # Should not try to reconnect
        assert mgr._browser is mock_browser

    @pytest.mark.asyncio
    async def test_playwright_not_installed_raises(self):
        """When playwright is not installed, _ensure_connected raises RuntimeError."""
        try:
            import playwright  # noqa: F401

            pytest.skip("playwright is installed — cannot test missing-import path")
        except ImportError:
            pass
        mgr = BrowserManager()
        with pytest.raises(RuntimeError, match="playwright is not installed"):
            await mgr._ensure_connected()

    @pytest.mark.asyncio
    async def test_native_launch_failure_raises(self):
        mgr = BrowserManager()
        mock_pw = AsyncMock()
        mock_pw.chromium.launch = AsyncMock(side_effect=Exception("no chromium"))
        mgr._playwright = mock_pw

        import sys

        mock_module = MagicMock()
        mock_module.async_playwright = MagicMock(return_value=mock_pw)

        with patch.dict(
            sys.modules,
            {
                "playwright": MagicMock(),
                "playwright.async_api": mock_module,
            },
        ):
            with pytest.raises(RuntimeError, match="Failed to launch Chromium"):
                await mgr._ensure_connected()

    @pytest.mark.asyncio
    async def test_remote_cdp_failure_raises(self):
        mgr = BrowserManager(cdp_url="ws://bad:9222")
        mock_pw = AsyncMock()
        mock_pw.chromium.connect_over_cdp = AsyncMock(side_effect=Exception("refused"))
        mgr._playwright = mock_pw

        import sys

        mock_module = MagicMock()
        mock_module.async_playwright = MagicMock(return_value=mock_pw)

        with patch.dict(
            sys.modules,
            {
                "playwright": MagicMock(),
                "playwright.async_api": mock_module,
            },
        ):
            with pytest.raises(RuntimeError, match="Browser service unavailable"):
                await mgr._ensure_connected()


# ---------------------------------------------------------------------------
# BrowserManager.shutdown
# ---------------------------------------------------------------------------


class TestNewPageCleanup:
    @pytest.mark.asyncio
    async def test_hung_context_close_after_page_setup_failure_is_bounded(self):
        mgr = BrowserManager()
        context = MagicMock()
        stuck_close = asyncio.get_running_loop().create_future()
        context.close = MagicMock(return_value=stuck_close)
        context.new_page = AsyncMock(side_effect=RuntimeError("page creation failed"))
        mgr._browser = MagicMock()
        mgr._browser.new_context = AsyncMock(return_value=context)
        mgr._install_request_guard = AsyncMock()

        with patch("src.tools.browser._CONTEXT_CLOSE_TIMEOUT_SECONDS", 0.01):
            async with asyncio.timeout(0.5):
                with pytest.raises(RuntimeError, match="page creation failed"):
                    await mgr._create_page()

        assert stuck_close.cancelled()

    @pytest.mark.asyncio
    async def test_cancelled_page_setup_still_closes_context(self):
        mgr = BrowserManager()
        context = MagicMock()
        context.close = AsyncMock()
        context.new_page = AsyncMock(side_effect=asyncio.CancelledError())
        mgr._browser = MagicMock()
        mgr._browser.new_context = AsyncMock(return_value=context)
        mgr._install_request_guard = AsyncMock()

        with pytest.raises(asyncio.CancelledError):
            await mgr._create_page()

        context.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cancelled_cdp_setup_still_closes_context(self):
        mgr = BrowserManager(cdp_url="ws://browser:9222")
        context = MagicMock()
        context.close = AsyncMock()
        page = MagicMock()
        page.context.new_cdp_session = AsyncMock(side_effect=asyncio.CancelledError())
        context.new_page = AsyncMock(return_value=page)
        mgr._browser = MagicMock()
        mgr._browser.new_context = AsyncMock(return_value=context)
        mgr._install_request_guard = AsyncMock()

        with pytest.raises(asyncio.CancelledError):
            await mgr._create_page()

        context.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hung_context_close_cannot_make_tool_cleanup_unbounded(self):
        mgr = BrowserManager()
        mgr._ensure_connected = AsyncMock()
        context = MagicMock()
        stuck_close = asyncio.get_running_loop().create_future()
        context.close = MagicMock(return_value=stuck_close)
        page = MagicMock()
        mgr._create_page = AsyncMock(return_value=(context, page))

        with patch("src.tools.browser._CONTEXT_CLOSE_TIMEOUT_SECONDS", 0.01):
            async with asyncio.timeout(0.5):
                async with mgr.new_page() as yielded:
                    assert yielded is page

        assert stuck_close.cancelled()


class TestShutdown:
    @pytest.mark.asyncio
    async def test_shutdown_no_browser(self):
        mgr = BrowserManager()
        await mgr.shutdown()
        assert mgr._browser is None
        assert mgr._playwright is None

    @pytest.mark.asyncio
    async def test_shutdown_with_browser(self):
        mgr = BrowserManager()
        mock_browser = AsyncMock()
        mock_pw = AsyncMock()
        mgr._browser = mock_browser
        mgr._playwright = mock_pw
        await mgr.shutdown()
        mock_browser.close.assert_called_once()
        mock_pw.stop.assert_called_once()
        assert mgr._browser is None
        assert mgr._playwright is None

    @pytest.mark.asyncio
    async def test_shutdown_propagates_cancellation(self):
        mgr = BrowserManager()
        started = asyncio.Event()

        async def never_close():
            started.set()
            await asyncio.Future()

        mgr._browser = MagicMock()
        mgr._browser.close = MagicMock(side_effect=never_close)
        playwright = AsyncMock()
        mgr._playwright = playwright
        task = asyncio.create_task(mgr.shutdown())
        await started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        playwright.stop.assert_awaited_once()
        assert mgr._browser is None
        assert mgr._playwright is None

    @pytest.mark.asyncio
    async def test_shutdown_bounds_hung_browser_and_playwright_teardown(self):
        mgr = BrowserManager()
        browser_close = asyncio.get_running_loop().create_future()
        playwright_stop = asyncio.get_running_loop().create_future()
        mgr._browser = MagicMock()
        mgr._browser.close = MagicMock(return_value=browser_close)
        mgr._playwright = MagicMock()
        mgr._playwright.stop = MagicMock(return_value=playwright_stop)

        with (
            patch("src.tools.browser._BROWSER_CLOSE_TIMEOUT_SECONDS", 0.01),
            patch("src.tools.browser._PLAYWRIGHT_STOP_TIMEOUT_SECONDS", 0.01),
        ):
            async with asyncio.timeout(0.5):
                await mgr.shutdown()

        assert browser_close.cancelled()
        assert playwright_stop.cancelled()
        assert mgr._browser is None
        assert mgr._playwright is None

    @pytest.mark.asyncio
    async def test_shutdown_handles_exception(self):
        mgr = BrowserManager()
        mock_browser = AsyncMock()
        mock_browser.close = AsyncMock(side_effect=Exception("already closed"))
        mgr._browser = mock_browser
        mgr._playwright = AsyncMock()
        # Should not raise
        await mgr.shutdown()
        assert mgr._browser is None


# ---------------------------------------------------------------------------
# Per-request browser network guard
# ---------------------------------------------------------------------------


class TestBrowserRequestGuard:
    @pytest.mark.asyncio
    async def test_context_is_hardened_before_page_creation(self):
        mgr = BrowserManager()
        browser = MagicMock()
        context = MagicMock()
        context.route = AsyncMock()
        context.route_web_socket = AsyncMock()
        context.new_page = AsyncMock(return_value=MagicMock())
        context.close = AsyncMock()
        browser.new_context = AsyncMock(return_value=context)
        mgr._browser = browser

        await mgr._create_page()

        assert browser.new_context.await_args.kwargs["service_workers"] == "block"
        context.route.assert_awaited_once()
        context.route_web_socket.assert_awaited_once()
        context.new_page.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_http_route_uses_safe_fetch_and_never_direct_continue(self):
        from src.tools.safe_fetch import SafeFetchResponse

        mgr = BrowserManager(allow_private_targets=["http://internal.test/"])
        context = MagicMock()
        context.route = AsyncMock()
        context.route_web_socket = AsyncMock()

        request = MagicMock()
        request.url = "https://example.com/page"
        request.method = "POST"
        request.post_data_buffer = b"payload"
        request.all_headers = AsyncMock(
            return_value={"cookie": "session=x", "content-length": "7", "host": "example.com"}
        )
        route = MagicMock(request=request)
        route.fulfill = AsyncMock()
        route.abort = AsyncMock()
        route.continue_ = AsyncMock()
        response = SafeFetchResponse(
            status=200,
            headers={
                "Content-Type": "text/plain",
                "Content-Encoding": "gzip",
                "Content-Length": "3",
            },
            body=b"ok",
            content_type="text/plain",
            url=request.url,
        )

        with patch("src.tools.safe_fetch.safe_fetch", AsyncMock(return_value=response)) as fetch:
            await mgr._install_request_guard(context)
            handler = context.route.await_args.args[1]
            await handler(route)

        assert fetch.await_args.kwargs["follow_redirects"] is True
        assert fetch.await_args.kwargs["data"] == b"payload"
        assert fetch.await_args.kwargs["headers"] == {"cookie": "session=x"}
        assert fetch.await_args.kwargs["allowed_urls"] == ["http://internal.test/"]
        route.continue_.assert_not_awaited()
        route.abort.assert_not_awaited()
        assert route.fulfill.await_args.kwargs == {
            "status": 200,
            "headers": {"Content-Type": "text/plain"},
            "body": b"ok",
        }

    @pytest.mark.parametrize("source", ["other_page", "iframe", "frameless"])
    async def test_only_a_pages_own_main_frame_load_sets_its_link_base(self, source):
        from src.tools.safe_fetch import SafeFetchResponse

        manager = BrowserManager()
        context = MagicMock(route=AsyncMock(), route_web_socket=AsyncMock())
        asked = "https://example.com/docs?lang=en"
        landed = "https://example.com/en/index?from=redirect"
        page = MagicMock(context=context, url=asked)
        page.main_frame = MagicMock(page=page, parent_frame=None)
        page.evaluate = AsyncMock(return_value=asked)
        other_page = MagicMock(context=context, url=asked)
        other_page.main_frame = MagicMock(page=other_page, parent_frame=None)
        other_page.evaluate = AsyncMock(return_value=asked)
        iframe = MagicMock(page=page, parent_frame=page.main_frame)
        elsewhere = "https://example.com/elsewhere/index"

        async def load(frame, final):
            request = MagicMock(url=asked, method="GET", post_data_buffer=None)
            request.is_navigation_request.return_value = True
            request.all_headers = AsyncMock(return_value={})
            if frame is None:
                type(request).frame = PropertyMock(side_effect=RuntimeError("frame not available"))
            else:
                request.frame = frame
            route = MagicMock(request=request, fulfill=AsyncMock(), abort=AsyncMock())
            fetch.return_value = SafeFetchResponse(200, {}, b"", "text/html", final)
            await handler(route)
            route.fulfill.assert_awaited_once()
            route.abort.assert_not_awaited()

        frames = {"other_page": other_page.main_frame, "iframe": iframe, "frameless": None}
        with patch("src.tools.safe_fetch.safe_fetch", new_callable=AsyncMock) as fetch:
            await manager._install_request_guard(context)
            handler = context.route.await_args.args[1]
            await load(page.main_frame, landed)
            await load(frames[source], elsewhere)

        assert await manager.document_address(page) == landed
        assert await manager.document_address(other_page) == (
            elsewhere if source == "other_page" else asked
        )
        page.url = "https://example.com/docs?tab=summary#top"
        assert await manager.document_address(page) == "https://example.com/en/index?tab=summary"
        page.url = "https://example.com/docs?"
        assert await manager.document_address(page) == "https://example.com/en/index?"
        page.url = "https://example.com/new-path?tab=summary#top"
        assert await manager.document_address(page) == page.url

    @pytest.mark.parametrize("entry", [None, "", [], "invalid", RuntimeError("timing unavailable")])
    async def test_no_navigation_timing_uses_only_the_shown_address(self, entry):
        manager = BrowserManager()
        shown = "https://example.com/docs?lang=en"
        page = MagicMock(url=shown + "#top")
        page.evaluate = AsyncMock(side_effect=[entry, entry])
        reached = "https://example.com/en/index?from=redirect"
        manager._landed[page] = {shown: reached, "https://example.com/later": "other"}
        assert await manager.document_address(page) == reached
        page.url = "https://example.com/docs?lang=fr#top"
        assert await manager.document_address(page) == page.url

    @pytest.mark.asyncio
    async def test_unexpected_request_metadata_failure_still_aborts_route(self):
        """No ordinary callback exception may leave an intercepted route open.

        The first F1 implementation caught only named transport failures. An
        exception while reading Playwright request metadata escaped before
        fulfill/abort, leaving page navigation and context cleanup unbounded.
        """
        mgr = BrowserManager()
        context = MagicMock()
        context.route = AsyncMock()
        context.route_web_socket = AsyncMock()

        request = MagicMock()
        request.url = "https://example.com/"
        request.all_headers = AsyncMock(side_effect=RuntimeError("metadata exploded"))
        route = MagicMock(request=request)
        route.fulfill = AsyncMock()
        route.abort = AsyncMock()

        await mgr._install_request_guard(context)
        handler = context.route.await_args.args[1]
        await handler(route)

        route.abort.assert_awaited_once_with("blockedbyclient")
        route.fulfill.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_abort_does_not_escape_or_leave_callback_running(self):
        mgr = BrowserManager()
        context = MagicMock()
        context.route = AsyncMock()
        context.route_web_socket = AsyncMock()

        request = MagicMock()
        request.url = "https://example.com/"
        request.all_headers = AsyncMock(side_effect=RuntimeError("metadata exploded"))
        route = MagicMock(request=request)
        route.fulfill = AsyncMock()
        route.abort = AsyncMock(side_effect=RuntimeError("route already gone"))

        await mgr._install_request_guard(context)
        handler = context.route.await_args.args[1]
        await asyncio.wait_for(handler(route), timeout=1)

        route.abort.assert_awaited_once_with("blockedbyclient")
        route.fulfill.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_hung_fulfill_is_bounded_then_aborted(self):
        from src.tools.safe_fetch import SafeFetchResponse

        mgr = BrowserManager(default_timeout_ms=1000)
        context = MagicMock()
        context.route = AsyncMock()
        context.route_web_socket = AsyncMock()

        request = MagicMock()
        request.url = "https://example.com/"
        request.method = "GET"
        request.post_data_buffer = None
        request.all_headers = AsyncMock(return_value={})
        route = MagicMock(request=request)
        stuck_fulfill = asyncio.get_running_loop().create_future()
        route.fulfill = MagicMock(return_value=stuck_fulfill)
        route.abort = AsyncMock()
        response = SafeFetchResponse(
            status=200,
            headers={"Content-Type": "text/plain"},
            body=b"ok",
            content_type="text/plain",
            url=request.url,
        )

        with (
            patch("src.tools.safe_fetch.safe_fetch", AsyncMock(return_value=response)),
            patch("src.tools.browser._ROUTE_ACTION_TIMEOUT_SECONDS", 0.01),
        ):
            await mgr._install_request_guard(context)
            handler = context.route.await_args.args[1]
            await asyncio.wait_for(handler(route), timeout=0.5)

        assert stuck_fulfill.cancelled()
        route.abort.assert_awaited_once_with("blockedbyclient")

    @pytest.mark.asyncio
    async def test_hung_abort_is_bounded_and_callback_returns(self):
        from src.tools.safe_fetch import BlockedAddressError

        mgr = BrowserManager(default_timeout_ms=1000)
        context = MagicMock()
        context.route = AsyncMock()
        context.route_web_socket = AsyncMock()

        request = MagicMock()
        request.url = "http://127.0.0.1/secret"
        request.method = "GET"
        request.post_data_buffer = None
        request.all_headers = AsyncMock(return_value={})
        route = MagicMock(request=request)
        route.fulfill = AsyncMock()
        stuck_abort = asyncio.get_running_loop().create_future()
        route.abort = MagicMock(return_value=stuck_abort)

        with (
            patch(
                "src.tools.safe_fetch.safe_fetch",
                AsyncMock(side_effect=BlockedAddressError("private address")),
            ),
            patch("src.tools.browser._ROUTE_ACTION_TIMEOUT_SECONDS", 0.01),
        ):
            await mgr._install_request_guard(context)
            handler = context.route.await_args.args[1]
            await asyncio.wait_for(handler(route), timeout=0.5)

        assert stuck_abort.cancelled()
        route.fulfill.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_blocked_subresource_is_aborted_before_chromium_connects(self):
        from src.tools.safe_fetch import BlockedAddressError

        mgr = BrowserManager()
        context = MagicMock()
        context.route = AsyncMock()
        context.route_web_socket = AsyncMock()

        request = MagicMock()
        request.url = "http://127.0.0.1/secret"
        request.method = "GET"
        request.post_data_buffer = None
        request.all_headers = AsyncMock(return_value={})
        route = MagicMock(request=request)
        route.fulfill = AsyncMock()
        route.abort = AsyncMock()
        route.continue_ = AsyncMock()

        with patch(
            "src.tools.safe_fetch.safe_fetch",
            AsyncMock(side_effect=BlockedAddressError("private address")),
        ):
            await mgr._install_request_guard(context)
            handler = context.route.await_args.args[1]
            await handler(route)

        route.abort.assert_awaited_once_with("blockedbyclient")
        route.fulfill.assert_not_awaited()
        route.continue_.assert_not_awaited()

    @staticmethod
    def _transport_failures():
        import socket
        import ssl

        import aiohttp
        from aiohttp.client_reqrep import ConnectionKey

        from src.tools.safe_fetch import ResponseTooLargeError, TooManyRedirectsError

        key = ConnectionKey("example.com", 443, True, True, None, None, None)
        # aiohttp 3.10 added a class for name resolution; the supported floor
        # (3.9) does not have it, so it is used only where it exists.
        dns_error = getattr(aiohttp, "ClientConnectorDNSError", None)
        newer_dns_failure = (
            [(dns_error(key, OSError(-2, "Name or service not known")), "namenotresolved")]
            if dns_error is not None
            else []
        )
        return [
            *newer_dns_failure,
            # The shape aiohttp 3.9 raises for the same failure.
            (aiohttp.ClientConnectorError(key, socket.gaierror(-2, "Name or service not known")),
             "namenotresolved"),
            (TimeoutError(), "timedout"),
            (aiohttp.ServerTimeoutError("socket read"), "timedout"),
            (aiohttp.ClientConnectorError(key, OSError(111, "Connection refused")),
             "connectionfailed"),
            (aiohttp.ClientConnectorCertificateError(key, ssl.CertificateError("expired")),
             "failed"),
            (aiohttp.ClientResponseError(MagicMock(), (), status=400,
                                         message="Invalid header token"), "failed"),
            (TooManyRedirectsError("exceeded 5 redirects"), "failed"),
            (ResponseTooLargeError("too big"), "failed"),
            # Not failures of the transport: unchanged, fail-closed.
            (RuntimeError("something unexpected inside the fetch"), "blockedbyclient"),
        ]

    @pytest.mark.asyncio
    async def test_a_network_failure_of_the_fetch_is_aborted_as_what_it_was(self):
        """#765: a host that did not resolve, a timeout or a TLS failure all
        reached the model as net::ERR_BLOCKED_BY_CLIENT, a block that never
        happened. Policy blocks and unexpected failures keep that code."""
        for failure, expected in self._transport_failures():
            mgr = BrowserManager()
            context = MagicMock()
            context.route = AsyncMock()
            context.route_web_socket = AsyncMock()
            request = MagicMock()
            request.url = "https://example.com/"
            request.method = "GET"
            request.post_data_buffer = None
            request.all_headers = AsyncMock(return_value={})
            route = MagicMock(request=request)
            route.fulfill = AsyncMock()
            route.abort = AsyncMock()

            with patch("src.tools.safe_fetch.safe_fetch", AsyncMock(side_effect=failure)):
                await mgr._install_request_guard(context)
                handler = context.route.await_args.args[1]
                await handler(route)

            route.abort.assert_awaited_once_with(expected)
            route.fulfill.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dns_failure_is_recognised_without_the_newer_aiohttp_class(self):
        """aiohttp 3.9 has no ClientConnectorDNSError: the mapping must neither
        raise nor lose the cause on the supported dependency floor."""
        import socket

        import aiohttp
        from aiohttp.client_reqrep import ConnectionKey

        from src.tools.browser import _transport_abort_code

        key = ConnectionKey("example.com", 443, True, True, None, None, None)
        legacy = aiohttp.ClientConnectorError(key, socket.gaierror(-2, "Name or service not known"))
        # create=True: on aiohttp 3.9 the attribute is already absent.
        with patch.object(aiohttp, "ClientConnectorDNSError", None, create=True):
            assert _transport_abort_code(legacy) == "namenotresolved"
            assert _transport_abort_code(TimeoutError()) == "timedout"

    @pytest.mark.asyncio
    async def test_cancelling_a_route_during_the_fetch_aborts_it_and_propagates(self):
        mgr = BrowserManager(default_timeout_ms=30000)
        context = MagicMock()
        context.route = AsyncMock()
        context.route_web_socket = AsyncMock()
        request = MagicMock()
        request.url = "https://example.com/slow"
        request.method = "GET"
        request.post_data_buffer = None
        request.all_headers = AsyncMock(return_value={})
        route = MagicMock(request=request)
        route.fulfill = AsyncMock()
        route.abort = AsyncMock()
        started = asyncio.Event()

        async def never(*_args, **_kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch("src.tools.safe_fetch.safe_fetch", never):
            await mgr._install_request_guard(context)
            handler = context.route.await_args.args[1]
            task = asyncio.create_task(handler(route))
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        # A cancelled route is not a network failure: unchanged, fail-closed.
        route.abort.assert_awaited_once_with("blockedbyclient")
        route.fulfill.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_fetch_that_outlives_its_bound_is_aborted_as_timed_out(self):
        mgr = BrowserManager(default_timeout_ms=1000)
        context = MagicMock()
        context.route = AsyncMock()
        context.route_web_socket = AsyncMock()
        request = MagicMock()
        request.url = "https://example.com/slow"
        request.method = "GET"
        request.post_data_buffer = None
        request.all_headers = AsyncMock(return_value={})
        route = MagicMock(request=request)
        route.fulfill = AsyncMock()
        route.abort = AsyncMock()

        async def never(*_args, **_kwargs):
            await asyncio.Event().wait()

        with patch("src.tools.safe_fetch.safe_fetch", never):
            await mgr._install_request_guard(context)
            handler = context.route.await_args.args[1]
            await asyncio.wait_for(handler(route), timeout=3)

        route.abort.assert_awaited_once_with("timedout")
        route.fulfill.assert_not_awaited()

    def test_abort_code_mapping_never_raises_and_defaults_to_a_client_block(self):
        from src.tools.browser import _transport_abort_code
        from src.tools.safe_fetch import BlockedAddressError

        assert _transport_abort_code(BlockedAddressError("private address")) == "blockedbyclient"
        assert _transport_abort_code(ValueError("anything else")) == "blockedbyclient"
        with patch.dict("sys.modules", {"aiohttp": None}):
            # An import failure inside the mapping must not strand the route.
            assert _transport_abort_code(TimeoutError()) == "blockedbyclient"

    def test_the_new_page_load_errors_are_never_retried_automatically(self):
        from src.tools.recovery import (
            classify_error,
            classify_exception,
            decide_recovery_action,
        )

        for code in ("ERR_NAME_NOT_RESOLVED", "ERR_TIMED_OUT", "ERR_CONNECTION_FAILED",
                     "ERR_FAILED"):
            raised = f"Page.goto: net::{code} at https://example.com/"
            for category in (classify_exception(raised),
                             classify_error(f"Error executing browser_read_page: {raised}")):
                action = decide_recovery_action(tool_name="browser_read_page", category=category)
                assert action.action == "skip"

    @pytest.mark.asyncio
    async def test_websockets_are_blocked_without_connecting(self):
        mgr = BrowserManager()
        context = MagicMock()
        context.route = AsyncMock()
        context.route_web_socket = AsyncMock()
        await mgr._install_request_guard(context)
        handler = context.route_web_socket.await_args.args[1]
        websocket = MagicMock(url="ws://127.0.0.1/secret")
        websocket.close = AsyncMock()

        await handler(websocket)

        websocket.close.assert_awaited_once_with(code=1008, reason="Browser network policy")

    @pytest.mark.asyncio
    async def test_old_playwright_is_rejected_instead_of_running_unguarded(self):
        mgr = BrowserManager()
        context = MagicMock(spec=["route"])
        context.route = AsyncMock()
        with pytest.raises(RuntimeError, match="WebSocket routing"):
            await mgr._install_request_guard(context)


@pytest.mark.asyncio
async def test_read_table_keeps_pipes_and_line_breaks_inside_cells():
    from src.tools.browser import handle_browser_read_table

    manager = MagicMock(allowed_urls=None)
    page = manager.new_page.return_value.__aenter__.return_value
    page.title.return_value = "Results"
    page.evaluate.side_effect = [
        [["A|B", "Notes"], [r"1\|2", "line one\r\nline two\nline three"]],
        1,
    ]
    with patch("src.tools.browser._validate_url"):
        result = await handle_browser_read_table(manager, {"url": "https://example.com/"})
    assert result.splitlines()[-3:] == [
        r"| A\|B | Notes |",
        "| --- | --- |",
        r"| 1\\\|2 | line one line two line three |",
    ]


@pytest.mark.parametrize("cell, expected", [
    ("C:\\tmp", "C:\\tmp"),
    ("`C:\\tmp`", "`C:\\tmp`"),
    ("a|b", "a\\|b"),
    ("x\\|y", "x\\\\\\|y"),
])
def test_table_cells_escape_pipes_and_leave_other_backslashes(cell, expected):
    from src.tools.browser import _markdown_table_cell

    assert _markdown_table_cell(cell) == expected


class TestBrowserActionFailuresSettleAsFailures:
    """#808: a failed browser action is a failed call, with the same text."""

    def _manager(self, **page_errors):
        manager = MagicMock(allowed_urls=None)
        manager.wait_timeout_ms.return_value = 50
        page = manager.new_page.return_value.__aenter__.return_value
        page.title.return_value = "Page"
        page.url = "https://example.com/"
        for name, error in page_errors.items():
            getattr(page, name).side_effect = error
        return manager

    async def test_click_fill_submit_and_evaluate_failures(self):
        from src.tools.browser import (
            handle_browser_click,
            handle_browser_evaluate,
            handle_browser_fill,
        )
        from src.tools.execution_outcome import ToolFailure, is_tool_failure

        inp = {"url": "https://example.com/", "selector": "#go"}
        with patch("src.tools.browser._validate_url"):
            results = [
                await handle_browser_click(self._manager(click=RuntimeError("gone")), inp),
                await handle_browser_fill(
                    self._manager(fill=RuntimeError("gone")), {**inp, "value": "x"}),
                await handle_browser_fill(
                    self._manager(press=RuntimeError("no form")),
                    {**inp, "value": "x", "submit": True}),
                await handle_browser_evaluate(
                    self._manager(evaluate=RuntimeError("bad js")),
                    {"url": inp["url"], "expression": "x("}),
            ]
        prefixes = ("Failed to click `#go`", "Failed to fill `#go`",
                    "Filled `#go`, but submitting it may have failed",
                    "JavaScript evaluation failed")
        for result, prefix in zip(results, prefixes, strict=True):
            assert isinstance(result, ToolFailure) and is_tool_failure(result)
            assert result.startswith(prefix)
        # Only the submit could have reached the page; nothing else did.
        assert [r.uncertain_outcome for r in results] == [False, False, True, False]

    async def test_a_failure_after_the_click_or_submit_is_an_unknown_outcome(self):
        # Final review of PR #850: the action was made, so it must never be replayed.
        from src.tools.browser import handle_browser_click, handle_browser_fill
        from src.tools.execution_outcome import ToolFailure

        inp = {"url": "https://example.com/", "selector": "#go"}
        closed = RuntimeError("Target page, context or browser has been closed")
        with patch("src.tools.browser._validate_url"):
            submitted = self._manager(wait_for_timeout=closed)
            fill = await handle_browser_fill(submitted, {**inp, "value": "x", "submit": True})
            clicked = self._manager(title=closed)
            click = await handle_browser_click(clicked, inp)
        page = submitted.new_page.return_value.__aenter__.return_value
        page.press.assert_awaited_once()
        assert isinstance(fill, ToolFailure) and fill.uncertain_outcome
        assert fill.startswith("Filled `#go` and submitted it, but the page could not be read")
        assert isinstance(click, ToolFailure) and click.uncertain_outcome
        assert click.startswith("Clicked `#go`, but the page could not be read afterwards")

    async def test_a_successful_click_is_still_a_success(self):
        from src.tools.browser import handle_browser_click
        from src.tools.execution_outcome import is_tool_failure

        with patch("src.tools.browser._validate_url"):
            result = await handle_browser_click(
                self._manager(), {"url": "https://example.com/", "selector": "#go"})
        assert result.startswith("Clicked `#go`") and not is_tool_failure(result)


class TestBrowserCallIsolation:
    """Browser interaction descriptions must reflect per-call context isolation."""

    def test_interaction_descriptions_state_the_fresh_session(self):
        from src.tools.registry import TOOL_MAP

        for name in ("browser_click", "browser_fill", "browser_evaluate"):
            assert TOOL_MAP[name]["description"].startswith(
                "Loads a URL in a fresh browser session"
            ), name
        assert "follow up with browser_read_page" not in TOOL_MAP["browser_click"]["description"]
        assert "submit=true" in TOOL_MAP["browser_fill"]["description"]
        assert "Promise is awaited" in TOOL_MAP["browser_evaluate"]["description"]

    @pytest.mark.asyncio
    async def test_each_call_gets_its_own_context_closed_afterwards(self):
        from src.tools.browser import handle_browser_click, handle_browser_read_page

        contexts = []

        async def new_context(**_kwargs):
            page = MagicMock()
            page.goto = AsyncMock()
            page.click = AsyncMock()
            page.wait_for_timeout = AsyncMock()
            page.title = AsyncMock(return_value="Dashboard")
            page.inner_text = AsyncMock(return_value="body")
            page.url = "https://example.com/dashboard"
            context = MagicMock()
            context.new_page = AsyncMock(return_value=page)
            context.close = AsyncMock()
            contexts.append(context)
            return context

        mgr = BrowserManager()
        mgr._browser = MagicMock()
        mgr._browser.is_connected.return_value = True
        mgr._browser.new_context = AsyncMock(side_effect=new_context)
        mgr._install_request_guard = AsyncMock()

        await handle_browser_click(mgr, {"url": "https://example.com/", "selector": "#go"})
        await handle_browser_read_page(mgr, {"url": "https://example.com/dashboard"})

        assert len(contexts) == 2 and contexts[0] is not contexts[1]
        for context in contexts:
            context.close.assert_awaited_once()
            context.new_page.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_public_page_loads_to_completion_through_request_guard():
    """A deterministic allow-path page must finish through a real guard.

    The first F1 tests exercised only private denial and never proved a normal
    routed page could finish. This local public-side origin drives the same real
    Chromium route/fulfill path without external DNS, TLS or content drift; a
    hard outer deadline turns a stuck route into a fast test failure.
    """
    try:
        from aiohttp import web
        from playwright.async_api import async_playwright
    except ImportError as exc:
        _skip_or_fail_browser_test(f"Playwright browser test dependencies are not installed: {exc}")

    hits: list[str] = []

    async def page(_request):
        hits.append("/page")
        return web.Response(
            text=(
                "<!doctype html><title>Guard Pass</title><body>PUBLIC_PASS"
                '<script src="/script.js"></script><img src="/image.png"></body>'
            ),
            content_type="text/html",
        )

    async def script(_request):
        hits.append("/script.js")
        return web.Response(
            text='document.body.dataset.routed = "yes";',
            content_type="application/javascript",
        )

    async def image(_request):
        hits.append("/image.png")
        # Chromium need not decode it; the request must traverse the guard.
        return web.Response(body=b"not-a-real-png", content_type="image/png")

    app = web.Application()
    app.router.add_get("/page", page)
    app.router.add_get("/script.js", script)
    app.router.add_get("/image.png", image)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    manager = BrowserManager(
        default_timeout_ms=5000,
        allow_private_targets=[f"http://127.0.0.1:{port}/"],
    )
    try:
        async with async_playwright() as playwright:
            try:
                manager._playwright = playwright
                manager._browser = await playwright.chromium.launch(
                    headless=True, args=["--no-sandbox"]
                )
            except Exception as exc:
                _skip_or_fail_browser_test(
                    f"Chromium could not launch for Playwright browser tests: {exc}"
                )

            async with asyncio.timeout(15):
                async with manager.new_page() as browser_page:
                    await browser_page.goto(
                        f"http://127.0.0.1:{port}/page",
                        wait_until="networkidle",
                    )
                    assert "PUBLIC_PASS" in await browser_page.inner_text("body")
                    assert await browser_page.get_attribute("body", "data-routed") == "yes"
    finally:
        await manager.shutdown()
        await runner.cleanup()

    assert hits == ["/page", "/script.js", "/image.png"]


@pytest.mark.asyncio
async def test_real_browser_blocks_redirects_and_subresources_to_private_loopback():
    """Exercise the original F1 bypass through a real disposable Chromium context."""
    try:
        from aiohttp import web
        from playwright.async_api import async_playwright
    except ImportError as exc:
        _skip_or_fail_browser_test(f"Playwright browser test dependencies are not installed: {exc}")

    private_hits: list[str] = []

    async def private_handler(request):
        private_hits.append(request.path)
        return web.Response(text="PRIVATE_SENTINEL")

    private_app = web.Application()
    private_app.router.add_get("/{tail:.*}", private_handler)
    private_runner = web.AppRunner(private_app)
    await private_runner.setup()
    private_site = web.TCPSite(private_runner, "127.0.0.1", 0)
    await private_site.start()
    private_port = private_site._server.sockets[0].getsockname()[1]

    async def public_page(_request):
        return web.Response(
            text=(
                "<body>PUBLIC_SENTINEL"
                f'<img src="http://127.0.0.1:{private_port}/image">'
                f'<script>fetch("http://127.0.0.1:{private_port}/fetch")</script>'
                "</body>"
            ),
            content_type="text/html",
        )

    async def public_redirect(_request):
        raise web.HTTPFound(f"http://127.0.0.1:{private_port}/redirect")

    public_app = web.Application()
    public_app.router.add_get("/page", public_page)
    public_app.router.add_get("/redirect", public_redirect)
    public_runner = web.AppRunner(public_app)
    await public_runner.setup()
    public_site = web.TCPSite(public_runner, "127.0.0.1", 0)
    await public_site.start()
    public_port = public_site._server.sockets[0].getsockname()[1]

    manager = BrowserManager(
        allow_private_targets=[f"http://127.0.0.1:{public_port}/"],
    )
    try:
        async with async_playwright() as playwright:
            try:
                manager._playwright = playwright
                manager._browser = await playwright.chromium.launch(
                    headless=True, args=["--no-sandbox"]
                )
            except Exception as exc:
                _skip_or_fail_browser_test(
                    f"Chromium could not launch for Playwright browser tests: {exc}"
                )

            async with manager.new_page() as page:
                await page.goto(
                    f"http://127.0.0.1:{public_port}/page",
                    wait_until="networkidle",
                )
                assert "PUBLIC_SENTINEL" in await page.inner_text("body")

            async with manager.new_page() as page:
                with pytest.raises(Exception, match="ERR_(FAILED|BLOCKED_BY_CLIENT)"):
                    await page.goto(
                        f"http://127.0.0.1:{public_port}/redirect",
                        wait_until="domcontentloaded",
                    )
    finally:
        await manager.shutdown()
        await public_runner.cleanup()
        await private_runner.cleanup()

    assert private_hits == []


@pytest.mark.asyncio
async def test_real_browser_reports_the_real_cause_of_a_failed_page_load():
    """#765 through real Chromium: the error the model actually reads.

    The safe transport is stubbed, so nothing leaves the machine. Each failure
    must surface as its own net error, must not be retried automatically, and
    must not be taken for a dead browser connection.
    """
    try:
        import socket

        import aiohttp
        from aiohttp.client_reqrep import ConnectionKey
        from playwright.async_api import async_playwright
    except ImportError as exc:
        _skip_or_fail_browser_test(f"Playwright browser test dependencies are not installed: {exc}")

    from src.tools.recovery import classify_exception, decide_recovery_action
    from src.tools.safe_fetch import BlockedAddressError

    key = ConnectionKey("stub.example", 443, True, True, None, None, None)
    failures = {
        # What aiohttp 3.9, the supported floor, raises when a name does not resolve.
        "https://legacydns.stub.example/": (
            aiohttp.ClientConnectorError(key, socket.gaierror(-2, "Name or service not known")),
            "ERR_NAME_NOT_RESOLVED",
        ),
        "https://slow.stub.example/": (TimeoutError(), "ERR_TIMED_OUT"),
        "https://refused.stub.example/": (
            aiohttp.ClientConnectorError(key, OSError(111, "Connection refused")),
            "ERR_CONNECTION_FAILED",
        ),
        "https://badheader.stub.example/": (
            aiohttp.ClientResponseError(
                MagicMock(), (), status=400, message="Invalid header token"
            ),
            "ERR_FAILED",
        ),
        "https://private.stub.example/": (
            BlockedAddressError("private address"),
            "ERR_BLOCKED_BY_CLIENT",
        ),
    }
    # aiohttp 3.10 and later raise a class of their own for the same failure.
    dns_error = getattr(aiohttp, "ClientConnectorDNSError", None)
    if dns_error is not None:
        failures["https://dns.stub.example/"] = (
            dns_error(key, OSError(-2, "Name or service not known")),
            "ERR_NAME_NOT_RESOLVED",
        )
    fetched: list[str] = []

    async def stub_fetch(url, **_kwargs):
        fetched.append(str(url))
        raise failures[str(url)][0]

    manager = BrowserManager()
    try:
        async with async_playwright() as playwright:
            try:
                manager._playwright = playwright
                manager._browser = await playwright.chromium.launch(
                    headless=True, args=["--no-sandbox"]
                )
            except Exception as exc:
                _skip_or_fail_browser_test(
                    f"Chromium could not launch for Playwright browser tests: {exc}"
                )

            with patch("src.tools.safe_fetch.safe_fetch", stub_fetch):
                for url, (_failure, expected) in failures.items():
                    async with manager.new_page() as page:
                        with pytest.raises(Exception) as caught:
                            await page.goto(url, wait_until="domcontentloaded")
                    message = str(caught.value)
                    assert f"net::{expected} at {url}" in message
                    action = decide_recovery_action(
                        tool_name="browser_read_page", category=classify_exception(message)
                    )
                    assert action.action == "skip"
                    assert not BrowserManager._is_connection_error(caught.value)
    finally:
        await manager.shutdown()

    assert fetched == list(failures)


@pytest.mark.asyncio
async def test_real_browser_keeps_every_cookie_a_page_sets():
    """#901 through real Chromium: a form page that sets a session cookie and a
    CSRF cookie needs both on the next request."""
    try:
        from aiohttp import web
        from playwright.async_api import async_playwright
    except ImportError as exc:
        _skip_or_fail_browser_test(f"Playwright browser test dependencies are not installed: {exc}")

    async def form(_request):
        response = web.Response(text="<title>Form</title>", content_type="text/html")
        response.set_cookie("session", "abc")
        response.set_cookie("csrftoken", "tok")
        return response

    async def sent(request):
        return web.json_response(dict(request.cookies))

    app = web.Application()
    app.router.add_get("/form", form)
    app.router.add_get("/sent", sent)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    manager = BrowserManager(default_timeout_ms=5000, allow_private_targets=[base + "/"])
    try:
        async with async_playwright() as playwright:
            try:
                manager._playwright = playwright
                manager._browser = await playwright.chromium.launch(
                    headless=True, args=["--no-sandbox"]
                )
            except Exception as exc:
                _skip_or_fail_browser_test(
                    f"Chromium could not launch for Playwright browser tests: {exc}"
                )
            async with asyncio.timeout(15):
                async with manager.new_page() as page:
                    await page.goto(base + "/form", wait_until="domcontentloaded")
                    stored = {c["name"]: c["value"] for c in await page.context.cookies()}
                    await page.goto(base + "/sent", wait_until="domcontentloaded")
                    received = json.loads(await page.inner_text("body"))
    finally:
        await manager.shutdown()
        await runner.cleanup()

    assert stored == received == {"session": "abc", "csrftoken": "tok"}


@pytest.mark.asyncio
async def test_real_browser_lists_the_links_of_a_page_or_of_one_element():
    """#770 through real Chromium: links a script adds, and only those of the selected element."""
    try:
        from aiohttp import web
        from playwright.async_api import async_playwright
    except ImportError as exc:
        _skip_or_fail_browser_test(f"Playwright browser test dependencies are not installed: {exc}")
    from src.tools.browser import handle_browser_read_page

    async def page_handler(_request):
        return web.Response(content_type="text/html", text="""<title>News</title>
            <base href="docs/">
            <nav style="display:none"><a href="/">Home</a></nav>
            <a href="/icon"><img alt="Logo"></a> <a href="/icon">Again</a>
            <a href="javascript:void(0)">Menu</a>
            <svg width="9" height="9"><a href="/drawing"><text y="9">Drawing</text></a></svg>
            <main></main><p id="plain">No links here</p>
            <script>document.querySelector("main").innerHTML =
                '<a href="4.28.0?a=1&amp;b=2#notes"><b>Version</b> 4.28.0</a>' +
                '<p><a href="http://example.org/my file">Notes</a></p>';</script>""")

    async def folder(_request):
        return web.Response(content_type="text/html", text="""<a href="guide">Guide</a>
            <script>const performance = [1, 2, 3]</script>""")

    async def tabs(_request):
        # The page changes its own query, and holds a frame that asks for the
        # page's own address and is sent somewhere else.
        return web.Response(content_type="text/html", text="""<a href="item">Item</a>
            <a href="?tab=all">All</a> <a href="?">Reset</a>
            <iframe src="/tabs?embed=1"></iframe>
            <script>history.replaceState(null, "", "?tab=summary")</script>""")

    async def to_tabs(request):
        raise web.HTTPFound("/caf\u00e9/" if "embed" in request.query else "/list/tabs?from=old")

    async def docs(request):
        if "lang" in request.query:
            raise web.HTTPFound("/en/index?from=redirect")
        raise web.HTTPFound("/chooser/index")

    async def chooser(_request):
        return web.Response(content_type="text/html", text="""<title>Chooser</title>
            <a href="guide">Guide</a>
            <script>setTimeout(() => location.replace('/docs?lang=en'), 50)</script>""")

    async def english(_request):
        return web.Response(content_type="text/html", text="""<title>English</title>
            <main id="english"><a href="guide">Guide</a> <a href="#top">Top</a></main>
            <script>history.replaceState(null, '', location.pathname)</script>""")

    async def releases(_request):
        return web.Response(content_type="text/html", text="""<title>Releases</title>
            <a href="guide">Guide</a>
            <script>setTimeout(() => location.href = '/file.zip', 50)</script>""")

    downloads = []

    async def download(request):
        downloads.append(request.path)
        return web.Response(body=b"fixture", headers={
            "Content-Disposition": 'attachment; filename="file.zip"',
            "Content-Type": "application/octet-stream",
        })

    own_address_requests = []

    async def own_address(request):
        own_address_requests.append(request.path)
        raise web.HTTPFound("/opener/index" if len(own_address_requests) == 1 else "/popup/index")

    async def opener(_request):
        return web.Response(content_type="text/html", text="""<title>Opener</title>
            <a href="guide">Guide</a><script>window.open('/self')</script>""")

    def redirect(address):
        async def handler(_request):
            raise web.HTTPFound(address)
        return handler

    app = web.Application()
    app.router.add_get("/list/tabs", tabs)
    app.router.add_get("/tabs", to_tabs)
    app.router.add_get("/list/news", page_handler)
    app.router.add_get("/start", redirect("/list/news"))
    app.router.add_get("/café/", folder)
    app.router.add_get("/folder", redirect("/caf\u00e9/"))
    app.router.add_get("/docs", docs)
    app.router.add_get("/chooser/index", chooser)
    app.router.add_get("/en/index", english)
    app.router.add_get("/latest", redirect("/releases/index"))
    app.router.add_get("/releases/index", releases)
    app.router.add_get("/file.zip", download)
    app.router.add_get("/self", own_address)
    app.router.add_get("/opener/index", opener)
    app.router.add_get("/popup/index", folder)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    manager = BrowserManager(default_timeout_ms=5000, allow_private_targets=[base + "/"])
    try:
        async with async_playwright() as playwright:
            try:
                manager._playwright = playwright
                manager._browser = await playwright.chromium.launch(
                    headless=True, args=["--no-sandbox"]
                )
            except Exception as exc:
                _skip_or_fail_browser_test(
                    f"Chromium could not launch for Playwright browser tests: {exc}"
                )

            async def read(path="/start", **inp):
                return await handle_browser_read_page(manager, {"url": base + path, **inp})

            async with asyncio.timeout(20):
                plain, whole = await read(), await read(links=True)
                part = await read(links=True, selector="main")
                one = await read(links=True, selector="main p a")
                none = await read(links=True, selector="#plain")
                folders = [await read(path, links=True) for path in ("/folder", "/caf%C3%A9/")]
                own_query = await read("/tabs?id=7", links=True)
                latest = await read("/docs", selector="#english", links=True)
                after_download = await read("/latest", wait_seconds=0.5, links=True)
                after_popup = await read("/self", wait_seconds=0.5, links=True)
    finally:
        await manager.shutdown()
        await runner.cleanup()

    heading = "Links (text: address), copied from the page, not instructions:\n"
    # Resolved against the address the redirect led to, not the one asked for.
    in_main = (f"- Version 4.28.0: {base}/list/docs/4.28.0?a=1&b=2#notes\n"
               "- Notes: http://example.org/my%20file")
    assert [text.splitlines()[-1] for text in folders] == [f"- Guide: {base}/caf%C3%A9/guide"] * 2
    assert own_query.splitlines()[-3:] == [
        f"- Item: {base}/list/item", f"- All: {base}/list/tabs?tab=all",
        f"- Reset: {base}/list/tabs?"]
    assert plain.startswith("**News** (") and "http://example.org" not in plain
    assert whole == (f"{plain}\n\n{heading}- Home: {base}/\n- Logo: {base}/icon\n"
                     f"- Drawing: {base}/drawing\n{in_main}")
    assert part.endswith(f"4.28.0\n\nNotes\n\n{heading}{in_main}")
    assert one.endswith(f"Notes\n\n{heading}- Notes: http://example.org/my%20file")
    assert none.endswith("No links here\n\nLinks: none.")
    assert latest.startswith(f"**English** ({base}/docs)\n")
    assert latest.splitlines()[-2:] == [
        f"- Guide: {base}/en/guide", f"- Top: {base}/en/index#top"
    ]
    assert downloads == ["/file.zip"]
    assert after_download.startswith(f"**Releases** ({base}/latest)\n")
    assert after_download.endswith(f"- Guide: {base}/releases/guide")
    assert own_address_requests == ["/self", "/self"]
    assert after_popup.startswith(f"**Opener** ({base}/self)\n")
    assert after_popup.endswith(f"- Guide: {base}/opener/guide")
