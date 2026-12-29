"""Regression tests for slow DNS on the tool loop (#939)."""

import asyncio
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import resolver

from src.discord.native_tools import media
from src.knowledge.importer import BulkImporter
from src.tools import browser, web
from src.tools.handlers.browser_web import BrowserWebTools
from src.tools.handlers.files_docs import FilesDocsTools
from src.tools.safe_fetch import BlockedAddressError, safe_fetch
from src.tools.skill_context import SkillContext
from tests.test_safe_fetch import server  # noqa: F401

URL = "https://docs.example.invalid/page"
BLOCKED = "URL targets a blocked address (localhost, private IP, or metadata endpoint)"


def _answer(ip, port=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]


@pytest.fixture
async def slow_dns(monkeypatch):
    resolving = threading.Event()
    beats = 0

    async def heartbeat():
        nonlocal beats
        while True:
            await asyncio.sleep(0.02)
            if resolving.is_set():
                beats += 1

    def lookup(*args, **kwargs):
        resolving.set()
        time.sleep(0.2)
        resolving.clear()
        return _answer("169.254.169.254")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    task = asyncio.create_task(heartbeat())
    yield lookup
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert beats >= 3, "loop stalled during name lookup"


async def test_fetch_url(slow_dns):
    assert await web.fetch_url(URL) == f"Error: {BLOCKED}"


@pytest.mark.parametrize("method", ["http_get", "http_post"])
async def test_skill_http(slow_dns, method):
    ctx = SkillContext(Mock(), "test")
    assert await getattr(ctx, method)(URL) == (
        "Access denied: internal/private URLs are not allowed from skills."
    )


@pytest.mark.parametrize(
    "tool", ["screenshot", "read_page", "read_table", "click", "fill", "evaluate"]
)
async def test_browser_tools(slow_dns, tool):
    manager = browser.BrowserManager(allow_private_targets=[URL])
    inp = {"url": URL, "selector": "#a", "expression": "1", "value": "x"}
    with pytest.raises(ValueError) as exc:
        await getattr(browser, f"handle_browser_{tool}")(manager, inp)
    assert str(exc.value) == BLOCKED


async def test_screenshot_without_file_delivery(slow_dns, monkeypatch):
    monkeypatch.setattr(media, "_can_deliver_files", lambda _: False)
    tools = media.MediaTools(
        get_config=Mock(), browser_manager=browser.BrowserManager(), tool_executor=Mock()
    )
    result = await tools._handle_browser_screenshot(SimpleNamespace(channel=None), {"url": URL})
    assert result == f"Browser screenshot failed: {BLOCKED}"


async def test_probe_before_transport(slow_dns):
    assert await BrowserWebTools(Mock())._handle_http_probe({"url": URL}) == (
        "http_probe error: URL blocked: targets a cloud-metadata endpoint (SSRF protection).", 1
    )


async def test_pdf_before_library_import(slow_dns):
    assert await FilesDocsTools(Mock())._handle_analyze_pdf({"url": URL}) == (
        "Error: blocked URL (localhost / private IP / cloud-metadata address).", 1
    )


@pytest.mark.parametrize("method", ["import_web_url", "import_pdf_url"])
async def test_knowledge(slow_dns, monkeypatch, method):
    monkeypatch.setattr("src.tools.pdf_library.load_pdf_library", Mock())
    result = await getattr(BulkImporter(Mock()), method)(URL)
    assert result.error == (
        "URL targets a blocked address (private IP, localhost, or metadata endpoint)"
    )


async def test_redirect_rechecks_before_request(server, slow_dns, monkeypatch):  # noqa: F811
    base, port, state = server

    def lookup(host, *args, **kwargs):
        if host == "127.0.0.1":
            return _answer(host)
        assert host == "localhost"
        return slow_dns()

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    with pytest.raises(BlockedAddressError, match="URL targets a blocked address"):
        await safe_fetch(base + "/redir-cross", allowed_urls=[base, f"http://localhost:{port}"])
    assert not state["echo_headers"]


@pytest.mark.parametrize("preflight", [True, False])
async def test_dns_burst_leaves_default_executor_free(monkeypatch, preflight):
    if resolver.DefaultResolver is not resolver.ThreadedResolver:
        pytest.skip("aiohttp not using system DNS")
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    started = asyncio.Event()
    release = threading.Event()

    def lookup(host, port, *args, **kwargs):
        # Fail fast on a synchronous regression instead of sleeping 40 times.
        assert threading.current_thread() is not threading.main_thread()
        loop.call_soon_threadsafe(started.set)
        release.wait(3)
        if port is None:  # successful preflight, then a different address at connect
            return _answer("1.1.1.1")
        return _answer("169.254.169.254", port)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    requests = [
        asyncio.create_task(safe_fetch(URL, resolve_dns_preflight=preflight)) for _ in range(40)
    ]
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert await asyncio.wait_for(asyncio.to_thread(lambda: 42), 1) == 42
    finally:
        release.set()
        results = await asyncio.gather(*requests, return_exceptions=True)
    assert all(
        isinstance(r, BlockedAddressError) and "resolves to a metadata" in str(r) for r in results
    )


@pytest.mark.skipif(resolver.DefaultResolver is not resolver.ThreadedResolver, reason="async DNS")
async def test_scoped_ipv6_uses_isolated_nameinfo(monkeypatch):
    from src.dns import _ResolverLoop
    from src.tools.safe_fetch import _ValidatingResolver

    assert _ResolverLoop().is_running()
    loop = asyncio.get_running_loop()
    scoped = ("fe80::5", 443, 0, 2)
    rows = [(socket.AF_INET6, 1, 6, "", scoped)]
    monkeypatch.setattr(socket, "getaddrinfo", Mock(return_value=rows))
    monkeypatch.setattr(socket, "getnameinfo", Mock(return_value=("fe80::5%2", "443")))
    monkeypatch.setattr(loop, "getnameinfo", AsyncMock(side_effect=AssertionError("shared pool")))
    resolver = _ValidatingResolver(frozenset({("internal.test", 443)}))
    rows = await resolver.resolve("internal.test", 443, socket.AF_INET6)
    assert rows[0]["host"] == "fe80::5%2"


def test_async_resolver_not_replaced(monkeypatch):
    from src import dns

    monkeypatch.setattr(dns, "DefaultResolver", resolver.AsyncResolver)
    assert dns.threaded_resolver() is None
