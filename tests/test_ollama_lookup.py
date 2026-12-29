"""Both WebUI Ollama routes must keep serving the loop during DNS (#939)."""

import asyncio
import json
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from aiohttp import web

from src.web.api import config_admin, llm_admin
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


@pytest.mark.parametrize("later", ["/api/llm/ollama/config", "/api/ollama/model", "/api/config"])
async def test_ollama_saves_follow_submission_order_during_dns(monkeypatch, later):
    bot = _bot()
    gateway = _gw(bot)
    gateway.ollama_client.health_check = AsyncMock(return_value={})
    routes = web.RouteTableDef()
    llm_admin.register_provider_config(routes, bot)
    llm_admin.register_ollama_admin(routes, bot)
    config_admin.register_discord_config(routes, bot)
    handlers = {r.path: r.handler for r in routes if r.method in ("PUT", "POST")}
    persist = AsyncMock(return_value=(None, False))
    for module in (config_admin, llm_admin):
        monkeypatch.setattr(module, "persist_config_paths_locked", persist)

    def save(path, body):
        request = MagicMock(json=AsyncMock(return_value=body))
        return asyncio.create_task(handlers[path](request))

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def lookup(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    url = "http://slow.test:11434"
    first = save("/api/llm/ollama/config", {"model": "old", "base_url": url})
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert not gateway.provider_lock.locked()
        update = {"model": "new"}
        if later == "/api/config":
            update = {
                "ollama": update,
                "timezone": "Europe/London",
                "openai_codex": {"agent_model": "gpt-5.6-terra"},
            }
        pending = [first, save(later, update)]
        if later == "/api/config":
            # A mixed patch must not be overtaken on its other fields either.
            pending.append(save("/api/llm/codex/config", {"agent_model": "gpt-5.6-luna"}))
            pending.append(save(later, {"timezone": "UTC"}))
        await asyncio.sleep(0)
    finally:
        release.set()
    responses = await asyncio.wait_for(asyncio.gather(*pending), 3)
    assert all(r.status == 200 for r in responses)
    writes = [dict(c.args[0]) for c in persist.await_args_list]
    assert [w.get(("ollama", "model")) for w in writes[:2]] == ["old", "new"]
    if later == "/api/config":
        assert bot.config.openai_codex.agent_model == "gpt-5.6-luna"
        assert bot.config.timezone == "UTC"
    assert (bot.config.ollama.model, bot.config.ollama.base_url) == ("new", url)
