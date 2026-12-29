"""The next request after a ChatGPT login change, without rebuilding the bot (#938)."""

from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src import audio
from src.audio import _capability
from src.config import persistence
from src.llm.client_lifecycle import shutdown_provider_clients
from src.llm.codex_auth import CodexAuth
from src.tools.registry import TOOL_MAP
from src.tools.safe_fetch import SafeFetchResponse
from src.web.api.codex_admin import register_codex_oauth
from src.web.api.llm_admin import register_provider_config
from src.web.api.observability import register_tools_meta
from tests.fakes import FakeChannel, FakeLLM, FakeMessage, make_bot, text_response
from tests.test_native_agents_tasks import _fake_gateway, _message, _tools

IMAGE = "generate_image"
AUDIO = "analyze_audio"
OFF = "Codex is switched off."
NO_LOGIN = "No ChatGPT account is logged in."
IMAGE_OFF = "Native image generation is switched off."
OTHER_CHAT = "Audio input requires a Codex chat."
NO_WORKER = "The FFmpeg audio worker is unavailable."


@pytest.fixture
async def bot(tmp_path, monkeypatch, audio_worker_available):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.yml"
    config.write_text("discord:\n  token: test\nopenai_codex:\n  enabled: true\n")
    monkeypatch.setattr(persistence, "active_config_path", lambda: config)

    async def authorize(device_auth_id, user_code, *, interval):
        return {"account_id": user_code, "access_token": f"fake-{user_code}"}

    async def fetch(url, **kwargs):
        return SafeFetchResponse(200, {}, b"ID3\x04\x00" + bytes(range(256)), "audio/mpeg", url)

    monkeypatch.setattr(CodexAuth, "poll_device_auth", staticmethod(authorize))
    monkeypatch.setattr("src.tools.safe_fetch.safe_fetch", fetch)
    instance = make_bot(config_overrides={
        # Do not start an auxiliary model probe on the first login or re-enable.
        "openai_codex": {"enabled": True, "auxiliary": {"enabled": False}},
        "ollama": {"enabled": True},
    })
    try:
        yield instance
    finally:
        await shutdown_provider_clients(instance.llm_gateway)


@pytest.fixture
async def api(bot):
    routes = web.RouteTableDef()
    register_tools_meta(routes, bot)
    register_provider_config(routes, bot)
    register_codex_oauth(routes, bot)
    app = web.Application()
    app.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        yield client


async def _login(api, account="first"):
    response = await api.post(
        "/api/codex/device-poll", json={"device_auth_id": "offline", "user_code": account}
    )
    assert response.status == 200, await response.text()
    assert (await response.json())["account_id"] == account


async def _switch(api, enabled):
    response = await api.put("/api/llm/codex/config", json={"enabled": enabled})
    assert response.status == 200, await response.text()
    assert (await response.json())["enabled"] is enabled


async def _inventory(api):
    response = await api.get("/api/tools/builtins")
    assert response.status == 200
    return {row["name"]: row for row in (await response.json())["tools"]}


async def _check_audio(bot, expected):
    assert await audio.enabled_async(bot.llm_gateway.active_client) is expected
    result = await bot.tool_executor.execute(
        "fetch_url", {"url": "https://media.example/clip.mp3"}, user_id="1"
    )
    assert result.ok and "an audio file" in result.output
    assert (AUDIO in result.output) is expected


async def _check(bot, api, *, image=None, listening=None):
    """Read the model catalog first, before a page refresh could mask a stale cache."""
    names = [tool["name"] for tool in bot.tool_catalog.merged_definitions()]
    assert (IMAGE in names) is (image is None)
    assert (AUDIO in names) is (listening is None)
    assert names == [name for name in TOOL_MAP if name in names]
    assert bot.media_tools.image_selector.tool_available() is (image is None)
    await _check_audio(bot, listening is None)

    exposed = await api.get("/api/tools")
    assert exposed.status == 200
    assert [tool["name"] for tool in await exposed.json()] == names
    rows = await _inventory(api)
    assert all(
        "unavailable_reason" not in row for name, row in rows.items() if name not in {IMAGE, AUDIO}
    )
    for name, reason in ((IMAGE, image), (AUDIO, listening)):
        assert rows[name]["enabled"] is True
        if reason is None:
            assert rows[name]["state"] == "available"
            assert "unavailable_reason" not in rows[name]
        else:
            assert rows[name]["state"] == "unavailable"
            assert rows[name]["unavailable_reason"] == reason
    return names


async def test_fresh_install_login_and_rest_keep_registry_order(bot, api):
    gateway = bot.llm_gateway
    assert gateway.codex_client is None
    empty = await _check(bot, api, image=NO_LOGIN, listening=NO_LOGIN)
    warm = bot.tool_catalog.cached
    assert warm is not None

    await _login(api)
    client = gateway.codex_client
    assert client is gateway.active_client and client.auth.is_configured()
    logged_in = await _check(bot, api)
    login_tools = {IMAGE, AUDIO, "generate_audio", "audio_library"}
    assert [name for name in logged_in if name not in login_tools] == empty

    await client.auth.mark_current_limited()
    assert client.auth.describe_accounts()[0]["rate_limited"]
    assert await _check(bot, api) == logged_in
    assert bot.tool_catalog.cached is warm


async def test_last_login_removed_and_replaced_on_the_same_client(bot, api):
    await _login(api)
    gateway = bot.llm_gateway
    client = gateway.active_client
    logged_in = await _check(bot, api)
    warm = bot.tool_catalog.cached

    response = await api.delete("/api/codex/account/0")
    assert response.status == 200
    assert gateway.active_client is client and not client.auth.is_configured()
    await _check(bot, api, image=NO_LOGIN, listening=NO_LOGIN)

    await _login(api, "replacement")
    assert gateway.active_client is client and client.auth.get_account_id() == "replacement"
    assert await _check(bot, api) == logged_in
    assert bot.tool_catalog.cached is warm


async def test_llm_page_switch_replaces_the_client_under_a_warm_catalog(bot, api):
    await _login(api)
    original = bot.llm_gateway.active_client
    before = await _check(bot, api)
    warm = bot.tool_catalog.cached
    await _switch(api, False)
    assert bot.llm_gateway.codex_client is None
    await _check(bot, api, image=OFF, listening=OFF)
    await _switch(api, True)
    assert bot.llm_gateway.active_client is not original
    assert await _check(bot, api) == before
    assert bot.tool_catalog.cached is warm


async def test_chat_route_image_switch_and_worker_are_independent(bot, api, monkeypatch):
    gateway = bot.llm_gateway
    main = bot.config.llm_provider.model
    await gateway.switch_provider("ollama", model_ref=f"ollama:{bot.config.ollama.model}")
    assert gateway.active_client is gateway.ollama_client
    await _check(bot, api, image=NO_LOGIN, listening=NO_LOGIN)
    await _login(api)
    await _check(bot, api, listening=OTHER_CHAT)
    bot.config.image.openai.enabled = False
    await _check(bot, api, image=IMAGE_OFF, listening=OTHER_CHAT)

    await gateway.switch_provider("codex", model_ref=main)
    await _check(bot, api, image=IMAGE_OFF)
    bot.config.image.openai.enabled = True
    await _check(bot, api)
    with monkeypatch.context() as patch:
        patch.setattr(_capability, "available", lambda: False)
        patch.setattr(_capability, "available_async", AsyncMock(return_value=False))
        await _check(bot, api, listening=NO_WORKER)
    await _check(bot, api)


async def test_inventory_shows_only_the_first_applicable_reason(bot, api, monkeypatch):
    monkeypatch.setattr(_capability, "available", lambda: False)
    monkeypatch.setattr(_capability, "available_async", AsyncMock(return_value=False))
    bot.config.image.openai.enabled = False
    await bot.llm_gateway.switch_provider("ollama", model_ref="ollama:local")
    await _switch(api, False)
    await _check(bot, api, image=OFF, listening=OFF)
    await _switch(api, True)
    await _check(bot, api, image=NO_LOGIN, listening=NO_LOGIN)
    await _login(api)
    await _check(bot, api, image=IMAGE_OFF, listening=OTHER_CHAT)

    bot.config.tools.disabled_tools = [IMAGE]
    bot.config.tools.enabled = False
    rows = await _inventory(api)
    assert rows[IMAGE]["state"] == "disabled"
    assert rows[AUDIO]["state"] == "global_disabled"
    assert all("unavailable_reason" not in row for row in rows.values())


async def test_hidden_names_stay_reserved_against_skills_and_mcp(bot, api, monkeypatch):
    shadows = [{"name": name, "description": "shadow", "input_schema": {}}
               for name in (IMAGE, AUDIO)]
    monkeypatch.setattr(bot.skill_manager, "get_tool_definitions", lambda: shadows)
    monkeypatch.setattr(bot.tool_catalog, "get_mcp_definitions", lambda: shadows)
    bot.tool_catalog.invalidate()
    await _check(bot, api, image=NO_LOGIN, listening=NO_LOGIN)
    await _login(api)
    await _check(bot, api)
    for tool in bot.tool_catalog.merged_definitions():
        if tool["name"] in {IMAGE, AUDIO}:
            assert tool["input_schema"] == TOOL_MAP[tool["name"]]["input_schema"]


async def test_non_codex_consumer_does_not_change_the_shared_catalog(bot, api):
    await _login(api)
    before = await _check(bot, api)
    token = audio.consumer_provider.set("compat")
    try:
        names = [tool["name"] for tool in bot.tool_catalog.merged_definitions()]
        assert names == [name for name in before if name != AUDIO]
        await _check_audio(bot, False)
    finally:
        audio.consumer_provider.reset(token)
    assert await _check(bot, api) == before


@pytest.mark.parametrize("surface", ["chat", "loop", "agent"])
async def test_next_request_tracks_the_same_login_on_each_surface(bot, api, surface):
    await _login(api)
    client = bot.llm_gateway.active_client
    fake = FakeLLM([text_response("done") for _ in range(3)])
    client.chat_with_tools = fake.chat_with_tools
    bot.turn_recorder._maybe_loop_reflect = lambda **kwargs: None
    if surface == "agent":
        agent = _tools(llm_gateway=_fake_gateway(client), tool_catalog=bot.tool_catalog)
        agent._agent_manager.spawn.return_value = "agent-1"
        await agent._handle_spawn_agent(_message(), {"label": "x", "goal": "g"})
        iteration = agent._agent_manager.spawn.call_args.kwargs["iteration_callback"]

    async def request():
        if surface == "agent":
            await iteration([], "SYS", [], generation_state={})
        elif surface == "loop":
            await bot.tool_loop.run_autonomous("inspect", FakeChannel(id=777), None, "1")
        else:
            await bot.tool_loop.run(FakeMessage("hello"), [{"role": "user", "content": "hello"}])
        return [t["name"] for t in fake.calls[-1]["tools"]]

    before = await request()
    assert IMAGE in before and AUDIO in before
    assert (await api.delete("/api/codex/account/0")).status == 200
    without = await request()
    await _login(api, "replacement")
    assert await request() == before
    assert without == [name for name in before if name not in {
        IMAGE, AUDIO, "generate_audio", "audio_library"}]
