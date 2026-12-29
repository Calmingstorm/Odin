"""Both WebUI Ollama routes must keep serving the loop during DNS (#939)."""

import asyncio
import json
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from src.web.api import llm_admin
from tests.test_web_api_llm_admin import _bot, _FakeResp, _FakeSession, _gw


@pytest.mark.parametrize("path", ["/api/llm/ollama/config", "/api/ollama/probe-models"])
@pytest.mark.parametrize(
    ("addresses", "error"),
    [
        (["10.0.0.1"], None),
        (
            ["10.0.0.1", "8.8.8.8"],
            "All resolved addresses must be private/local, got public: 8.8.8.8",
        ),
        (["169.254.1.1"], "Link-local address not allowed: 169.254.1.1"),
        ([], "Could not resolve hostname: ollama.test"),
        (None, "Ollama base_url must point to a local/private network address, got: ollama.test"),
    ],
)
async def test_ollama_lookup_keeps_loop_responsive(monkeypatch, path, addresses, error):
    bot = _bot()
    gateway = _gw(bot)
    routes = web.RouteTableDef()
    llm_admin.register_provider_config(routes, bot)
    llm_admin.register_ollama_admin(routes, bot)
    handler = next(route.handler for route in routes if route.path == path)
    url = "http://ollama.test:11434"
    request = SimpleNamespace(json=AsyncMock(return_value={"base_url": url}))
    persist = AsyncMock(return_value=(None, False))
    session = Mock(return_value=_FakeSession(_FakeResp(data={"models": [{"name": "local"}]})))
    monkeypatch.setattr(llm_admin, "persist_config_paths_locked", persist)
    monkeypatch.setattr("aiohttp.ClientSession", session)
    resolving = threading.Event()

    def getaddrinfo(host, *args):
        assert host == "ollama.test"
        resolving.set()
        time.sleep(0.2)
        resolving.clear()
        if addresses is None:
            raise socket.gaierror()
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in addresses]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    task = asyncio.create_task(handler(request))
    beats = 0
    while not task.done():
        await asyncio.sleep(0.02)
        if resolving.is_set():
            assert not gateway.provider_lock.locked()
            beats += 1
    response = await task
    body = json.loads(response.body)
    if error:
        assert (response.status, body) == (400, {"error": error})
        persist.assert_not_awaited()
        session.assert_not_called()
    elif path.endswith("/config"):
        assert (response.status, body["status"], body["base_url"]) == (200, "updated", url)
        gateway.reload_ollama_inner.assert_awaited_once()
    else:
        assert (response.status, body) == (200, {"models": [{"name": "local"}]})
    assert beats >= 3, "event loop stalled during Ollama DNS lookup"
