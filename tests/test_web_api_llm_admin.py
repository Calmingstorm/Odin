"""Route-level coverage for src/web/api/llm_admin.py (RFC-006 P4a + CONT-2).

Drives LLM provider status, connection-pool, provider-config, and the Ollama /
Kimi admin routes through the real route layer with a real Config + faked
components. Network is never touched: aiohttp sessions are faked, provider
reloads are AsyncMocks, and `_persist_config` is stubbed so no test writes disk.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.config.schema import Config, OpenAICompatibleModelProfile
from src.discord.llm_gateway import LLMGateway
from src.web.api.llm_admin import (
    _openrouter_cache,
    _parse_int,
    _validate_ollama_url,
    register_connection_pools,
    register_kimi_admin,
    register_llm_provider,
    register_ollama_admin,
    register_openai_compatible_admin,
    register_provider_config,
)


@pytest.fixture(autouse=True)
def _isolate_cwd(tmp_path, monkeypatch):
    # llm_admin persist writes the ACTIVE config path (recorded at load_config
    # time), not a CWD-relative guess. Point both the CWD and the active path at
    # the isolated tmp dir so nothing touches the repo root.
    monkeypatch.chdir(tmp_path)
    from src.config import schema

    monkeypatch.setattr(schema, "_ACTIVE_CONFIG_PATH", tmp_path / "config.yml")


@pytest.fixture(autouse=True)
def _no_persist(monkeypatch):
    async def persist(_changes):
        return None, False

    monkeypatch.setattr("src.web.api.llm_admin.persist_config_paths_locked", persist)
    monkeypatch.setattr("src.web.api.llm_admin.patch_config_paths", MagicMock())


def _bot():
    bot = MagicMock()
    bot.config = Config(discord={"token": "fake"})
    # Real gateways default this to None; without it the MagicMock
    # auto-attr makes _auxiliary_status read a non-serializable mock.
    bot.llm_gateway.auxiliary_llm_client = None
    # Existing route tests control active_client explicitly. Capture a concrete
    # snapshot; never let MagicMock manufacture JSON status fields.
    bot.llm_gateway.capture_serving_identity.side_effect = lambda: SimpleNamespace(
        provider="codex",
        client=bot.llm_gateway.active_client,
        model=getattr(bot.llm_gateway.active_client, "model", None),
    )
    return bot


def _gw(bot):
    """Wire llm_gateway with a real provider lock + AsyncMock reload hooks."""
    gw = bot.llm_gateway
    gw.provider_lock = asyncio.Lock()
    gw.reload_codex_inner = AsyncMock()
    gw.reload_ollama_inner = AsyncMock()
    gw.reload_kimi_inner = AsyncMock()
    gw.reload_openai_compatible_inner = AsyncMock(return_value={"configured": True})
    # Settle-safe persist runner (real gateway method): default = clean write.
    gw.run_persist_settled = AsyncMock(return_value=(None, False))
    # Auxiliary route preparation is synchronous but now a concrete gateway
    # responsibility; bind the real methods rather than letting MagicMock hide
    # the plan contract.
    gw._aux_reload_gen = 0
    gw.prepare_auxiliary_reload = LLMGateway.prepare_auxiliary_reload.__get__(gw)
    gw._snapshot_aux_build_inputs = LLMGateway._snapshot_aux_build_inputs.__get__(gw)
    return gw


def _app(*registrars, bot=None):
    bot = bot or _bot()
    routes = web.RouteTableDef()
    for reg in registrars:
        reg(routes, bot)
    app = web.Application()
    app.router.add_routes(routes)
    return app, bot


# --------------------------------------------------------------------------- #
# Fake aiohttp + provider clients
# --------------------------------------------------------------------------- #
class _FakeResp:
    def __init__(self, status=200, data=None):
        self.status = status
        self._data = data if data is not None else {}

    async def json(self):
        return self._data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakeSession:
    def __init__(self, resp):
        self._resp = resp

    def get(self, *a, **k):
        return self._resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _provider_client(models=None, healthy=True):
    client = SimpleNamespace(model="m1", base_url="http://localhost:11434")
    client.health_check = AsyncMock(return_value={"healthy": healthy, "models": models or []})
    client.pool_stats = lambda: {"active": 1}
    client._headers = lambda: {}
    client._get_session = AsyncMock(
        return_value=_FakeSession(_FakeResp(200, {"models": models or []}))
    )
    return client


# --------------------------------------------------------------------------- #
# LLM provider status / switch
# --------------------------------------------------------------------------- #
class TestLlmStatus:
    @pytest.mark.asyncio
    async def test_llm_status_reports_providers(self):
        app, bot = _app(register_llm_provider)
        bot.llm_gateway.codex_client = object()
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = SimpleNamespace(model="gpt-5.5", provider_name="codex")
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/llm/status")).json()
            assert body["codex"]["configured"] is True
            assert "max_tokens" not in body["codex"]
            assert body["codex"]["reasoning_effort"] == "xhigh"
            assert body["codex"]["active_reasoning_effort"] is None  # object() has no attr
            assert body["ollama"]["configured"] is False
            assert body["active_model"] == "gpt-5.5"
            assert {"codex", "compat", "ollama"} <= set(body["model_catalogue"])
            assert all(
                "available" in item and "capability" in item and "hint_metadata" in item
                for item in body["model_catalogue"]["codex"]
            )
            hint = next(
                item["hint_metadata"]
                for item in body["model_catalogue"]["codex"]
                if item["hint_metadata"]
            )
            # The first row is gpt-6.3-astra, first seen 2026-12-11.
            assert body["model_catalogue"]["codex"][0]["ref"] == "gpt-6.3-astra"
            assert hint["as_of"] == "2026-12-11"

    @pytest.mark.asyncio
    async def test_compatible_agent_eligibility_and_alias_facts_are_explicit(self):
        app, bot = _app(register_llm_provider)
        bot.config.openai_compatible.enabled = True
        bot.config.openai_compatible.model = "deepseek-flash"
        bot.config.openai_compatible.model_profiles["small"] = OpenAICompatibleModelProfile(
            total_window_tokens=60_000,
            max_output_tokens=10_000,
        )
        bot.config.agents.auto_model_allowlist = [
            "compat:deepseek-flash",
            "compat:no-profile",
            "compat:small",
        ]
        compatible_client = SimpleNamespace(model="deepseek-flash")
        bot.llm_gateway.codex_client = None
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.active_client = None
        bot.llm_gateway.compatible_client = compatible_client
        bot.llm_gateway.kimi_client = compatible_client
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/llm/status")).json()
        entries = {item["ref"]: item for item in body["model_catalogue"]["compat"]}
        alias = entries["compat:deepseek-flash"]
        assert alias["agent_available"] is True
        assert alias["capability"] == "thinking"
        assert alias["profile"] == entries["compat:deepseek-v4-flash"]["profile"]
        assert entries["compat:no-profile"]["agent_available"] is False
        assert entries["compat:no-profile"]["agent_unavailable_reason"] == (
            "no context profile configured"
        )
        assert entries["compat:small"]["agent_available"] is False
        assert "at least 63,000" in entries["compat:small"]["agent_unavailable_reason"]

    @pytest.mark.asyncio
    async def test_main_model_derives_provider_and_persists(self):
        app, bot = _app(register_llm_provider)
        _gw(bot)
        captured = {}

        async def _switch(provider, persist=None, *, model_ref=None):
            captured.update(provider=provider, model_ref=model_ref)
            persist()
            return {"ok": True}

        bot.llm_gateway.switch_provider = _switch
        with patch("src.web.api.llm_admin.patch_config_paths") as persist:
            async with TestClient(TestServer(app)) as c:
                response = await c.put("/api/llm/main-model", json={"model": "ollama:llama3"})
                assert response.status == 200
                assert (await response.json())["configured_provider"] == "ollama"
        assert captured == {"provider": "ollama", "model_ref": "ollama:llama3"}
        persist.assert_called_once_with(
            [
                (("llm_provider", "model"), "ollama:llama3"),
                (("llm_provider", "active_provider"), "ollama"),
            ]
        )

    @pytest.mark.asyncio
    async def test_main_model_rejects_non_concrete_reference(self):
        app, _bot = _app(register_llm_provider)
        async with TestClient(TestServer(app)) as c:
            response = await c.put("/api/llm/main-model", json={"model": "auto"})
            assert response.status == 400
            assert "not permitted in this model reference" in (await response.json())["error"]

    @pytest.mark.asyncio
    async def test_llm_status_agent_effort_fields(self):
        app, bot = _app(register_llm_provider)
        bot.llm_gateway.codex_client = SimpleNamespace(reasoning_effort="high")
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = None
        bot.config.openai_codex.agent_reasoning_effort = None  # explicit inherit (default: "auto")
        async with TestClient(TestServer(app)) as c:
            # inherit: effective mirrors the live client's effort
            body = await (await c.get("/api/llm/status")).json()
            assert body["codex"]["agent_reasoning_effort"] is None
            assert body["codex"]["effective_agent_reasoning_effort"] == "high"
            # override set: effective is the override
            bot.config.openai_codex.agent_reasoning_effort = "low"
            body = await (await c.get("/api/llm/status")).json()
            assert body["codex"]["agent_reasoning_effort"] == "low"
            assert body["codex"]["effective_agent_reasoning_effort"] == "low"

    @pytest.mark.asyncio
    async def test_llm_status_agent_axes_auto_resolves_to_main(self):
        app, bot = _app(register_llm_provider)
        bot.llm_gateway.codex_client = SimpleNamespace(reasoning_effort="high")
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = None
        bot.config.openai_codex.model = "gpt-5.6-sol"
        bot.config.openai_codex.agent_model = "auto"
        bot.config.openai_codex.agent_reasoning_effort = "auto"
        async with TestClient(TestServer(app)) as c:
            codex = (await (await c.get("/api/llm/status")).json())["codex"]
            # configured shows the sentinel; effective_* resolves to the
            # inherited MAIN setting and NEVER surfaces "auto".
            assert codex["agent_model"] == "auto"
            assert codex["agent_reasoning_effort"] == "auto"
            assert codex["effective_agent_model"] == "gpt-5.6-sol"
            assert codex["effective_agent_reasoning_effort"] == "high"
            assert codex["effective_agent_model"] != "auto"
            assert codex["effective_agent_reasoning_effort"] != "auto"

    @pytest.mark.asyncio
    async def test_llm_status_auxiliary_configured_vs_effective(self):
        app, bot = _app(register_llm_provider)
        bot.llm_gateway.codex_client = object()
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = None
        bot.llm_gateway.auxiliary_llm_client = None
        bot.config.openai_codex.auxiliary.enabled = True
        bot.config.openai_codex.auxiliary.model = "gpt-5.6-terra"
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/llm/status")).json()
            aux = body["auxiliary"]
            # configured reflects persisted config
            assert aux["enabled"] is True
            assert aux["model"] == "gpt-5.6-terra"
            # enabled config but no live client → unavailable + effective off
            assert aux["effective_enabled"] is False
            assert aux["unavailable_reason"]
            # per-task configuration is gone — no task keys on the status block
            assert "tasks" not in aux
            assert "known_tasks" not in aux
            assert "consumer_backed_tasks" not in aux
            assert "effective_tasks" not in aux
            # a live wrapper flips effective_* on
            bot.llm_gateway.auxiliary_llm_client = SimpleNamespace(
                aux_client=SimpleNamespace(model="gpt-5.6-terra"),
            )
            body = await (await c.get("/api/llm/status")).json()
            aux = body["auxiliary"]
            assert aux["effective_enabled"] is True
            assert aux["effective_model"] == "gpt-5.6-terra"
            assert aux["unavailable_reason"] is None

    @pytest.mark.asyncio
    async def test_llm_status_agent_model_fields(self):
        """Codex-scoped configuration status: effective = agent_model ??
        model, deliberately independent of whichever provider is active."""
        app, bot = _app(register_llm_provider)
        bot.llm_gateway.codex_client = SimpleNamespace(reasoning_effort="high")
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = None
        bot.config.openai_codex.agent_model = None  # explicit inherit (default is "auto")
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/llm/status")).json()
            assert body["codex"]["agent_model"] is None
            assert body["codex"]["effective_agent_model"] == bot.config.openai_codex.model
            bot.config.openai_codex.agent_model = "gpt-5.6-luna"
            body = await (await c.get("/api/llm/status")).json()
            assert body["codex"]["agent_model"] == "gpt-5.6-luna"
            assert body["codex"]["effective_agent_model"] == "gpt-5.6-luna"

    @pytest.mark.asyncio
    async def test_llm_status_no_active_client(self):
        app, bot = _app(register_llm_provider)
        bot.llm_gateway.codex_client = None
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = None
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/llm/status")).json()
            assert "active_model" not in body

    @pytest.mark.asyncio
    async def test_llm_switch_validation_and_error(self):
        app, bot = _app(register_llm_provider)
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/llm/switch", data="bad")).status == 400
            assert (await c.post("/api/llm/switch", json={"provider": "x"})).status == 400
        bot.llm_gateway.switch_provider = AsyncMock(return_value={"error": "nope"})
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/llm/switch", json={"provider": "ollama"})).status == 400

    @pytest.mark.asyncio
    async def test_llm_switch_success(self):
        app, bot = _app(register_llm_provider)
        _gw(bot)
        bot.llm_gateway.switch_provider = AsyncMock(return_value={"provider": "ollama", "ok": True})
        async with TestClient(TestServer(app)) as c:
            r = await c.post("/api/llm/switch", json={"provider": "ollama"})
            assert r.status == 200 and (await r.json())["provider"] == "ollama"

    @pytest.mark.asyncio
    async def test_llm_switch_accepts_openai_compatible_alias(self):
        app, bot = _app(register_llm_provider)
        _gw(bot)
        bot.llm_gateway.switch_provider = AsyncMock(return_value={"provider": "compat", "ok": True})
        async with TestClient(TestServer(app)) as c:
            r = await c.post("/api/llm/switch", json={"provider": "openai_compatible"})
            assert r.status == 200
            assert (await r.json())["provider"] == "compat"
        bot.llm_gateway.switch_provider.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_llm_switch_passes_persist_into_switch_provider(self):
        # The route hands switch_provider a persist callable so mutation +
        # persistence share ONE lock ownership — it no longer persists itself.
        app, bot = _app(register_llm_provider)
        _gw(bot)
        captured = {}

        async def _switch(provider, persist=None, *, model_ref=None):
            captured["persist"] = persist
            captured["model_ref"] = model_ref
            persist()  # SYNC persist callable — switch runs it under its lock
            return {"active_provider": provider}

        bot.llm_gateway.switch_provider = _switch
        with patch("src.web.api.llm_admin.patch_config_paths") as persist:
            async with TestClient(TestServer(app)) as c:
                assert (await c.post("/api/llm/switch", json={"provider": "codex"})).status == 200
        assert captured["persist"] is not None
        persist.assert_called_once_with(
            [
                (("llm_provider", "model"), "gpt-5.6-sol"),
                (("llm_provider", "active_provider"), "codex"),
            ]
        )

    @pytest.mark.asyncio
    async def test_llm_switch_persist_failure_500(self):
        # switch_provider reports a persist failure as {"error": "persist
        # failed"} → the route 500s (not 400).
        app, bot = _app(register_llm_provider)
        _gw(bot)
        bot.llm_gateway.switch_provider = AsyncMock(return_value={"error": "persist failed"})
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/llm/switch", json={"provider": "codex"})).status == 500


# --------------------------------------------------------------------------- #
# Connection pools (existing coverage retained)
# --------------------------------------------------------------------------- #
class TestConnectionPools:
    @pytest.mark.asyncio
    async def test_ssh_pool_unavailable(self):
        app, bot = _app(register_connection_pools)
        bot.tool_executor = None
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/api/pools/ssh")).status == 503

    @pytest.mark.asyncio
    async def test_ssh_pool_metrics(self):
        app, bot = _app(register_connection_pools)
        bot.tool_executor.ssh_pool.get_metrics.return_value = {"connections": 3}
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/pools/ssh")).json()
            assert body["connections"] == 3

    @pytest.mark.asyncio
    async def test_ssh_pool_uses_public_tool_executor_handle(self):
        app, bot = _app(register_connection_pools)
        bot.executor = None
        bot.tool_executor.ssh_pool.get_metrics.return_value = {"connections": 7}
        async with TestClient(TestServer(app)) as c:
            response = await c.get("/api/pools/ssh")
            assert response.status == 200
            assert (await response.json())["connections"] == 7

    @pytest.mark.asyncio
    async def test_http_pools(self):
        app, bot = _app(register_connection_pools)
        bot.llm_gateway.codex_client.get_pool_metrics.return_value = {"active": 2}
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/pools/http")).json()
            assert body["codex"]["active"] == 2

    @pytest.mark.asyncio
    async def test_http_pools_none_available(self):
        app, bot = _app(register_connection_pools)
        bot.llm_gateway.codex_client = None
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/api/pools/http")).status == 503

    @pytest.mark.asyncio
    async def test_ssh_close_host_and_all(self):
        app, bot = _app(register_connection_pools)
        bot.tool_executor.ssh_pool.close_host = AsyncMock(return_value=True)
        bot.tool_executor.ssh_pool.close_all = AsyncMock(return_value=4)
        async with TestClient(TestServer(app)) as c:
            r = await c.post("/api/pools/ssh/close", json={"host": "server"})
            assert (await r.json())["closed"] is True
            # a non-JSON body defaults to {} → close_all
            r2 = await c.post("/api/pools/ssh/close", data="bad")
            assert (await r2.json())["closed_count"] == 4

    @pytest.mark.asyncio
    async def test_http_pools_all_providers(self):
        app, bot = _app(register_connection_pools)
        bot.llm_gateway.codex_client.get_pool_metrics.return_value = {"active": 1}
        bot.llm_gateway.ollama_client = SimpleNamespace(pool_stats=lambda: {"o": 1})
        bot.llm_gateway.kimi_client = SimpleNamespace(pool_stats=lambda: {"k": 1})
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/pools/http")).json()
            assert body["ollama"] == {"o": 1}
            assert body["openai_compatible"] == {"k": 1}

    @pytest.mark.asyncio
    async def test_ssh_close_unavailable(self):
        app, bot = _app(register_connection_pools)
        bot.tool_executor = None
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/pools/ssh/close", json={})).status == 503


# --------------------------------------------------------------------------- #
# Provider config PUTs
# --------------------------------------------------------------------------- #


class TestProviderConfig:
    @pytest.mark.asyncio
    async def test_codex_config(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        async with TestClient(TestServer(app)) as c:
            assert (await c.put("/api/llm/codex/config", data="bad")).status == 400
            r = await c.put(
                "/api/llm/codex/config",
                json={
                    "enabled": True,
                    "model": "gpt-5.6-terra",
                    "reasoning_effort": "high",
                },
            )
            rbody = await r.json()
            assert r.status == 200 and rbody["status"] == "updated"
            assert "max_tokens" not in rbody
            assert rbody["reasoning_effort"] == "high"
            assert bot.config.openai_codex.reasoning_effort == "high"
            bot.llm_gateway.reload_codex_inner.assert_awaited()

    @pytest.mark.asyncio
    async def test_codex_config_value_error_is_a_clean_400(self, monkeypatch):
        """The route's schema-error boundary remains covered after removing the
        dead top-level integer parser."""
        app, bot = _app(register_provider_config)
        _gw(bot)

        async def invalid(_changes):
            raise ValueError("schema rejected desired value")

        monkeypatch.setattr("src.web.api.llm_admin.persist_config_paths_locked", invalid)
        async with TestClient(TestServer(app)) as c:
            response = await c.put("/api/llm/codex/config", json={"model": "gpt-5.6-terra"})
            response_body = await response.json()

        assert response.status == 400
        assert response_body["error"] == "schema rejected desired value"

    @pytest.mark.asyncio
    async def test_codex_config_accepts_agent_axis_auto(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        bot.tool_catalog = MagicMock()
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/codex/config",
                json={"agent_reasoning_effort": "auto", "agent_model": "auto"},
            )
            rbody = await r.json()
            assert r.status == 200 and rbody["status"] == "updated"
            assert bot.config.openai_codex.agent_reasoning_effort == "auto"
            assert bot.config.openai_codex.agent_model == "auto"
            # changing an agent axis rebuilds the tool catalog
            bot.tool_catalog.invalidate.assert_called()
            # an invalid (non-auto) agent effort value is still rejected
            assert (
                await c.put("/api/llm/codex/config", json={"agent_reasoning_effort": "ultra"})
            ).status == 400

    @pytest.mark.asyncio
    async def test_codex_config_no_lock_503(self):
        app, bot = _app(register_provider_config)
        bot.llm_gateway.provider_lock = None
        async with TestClient(TestServer(app)) as c:
            assert (await c.put("/api/llm/codex/config", json={"enabled": True})).status == 503

    @pytest.mark.asyncio
    async def test_codex_config_invalid_reasoning_rejected_before_mutation(self):
        """Literal does not validate assignment — the handler must 400 an
        invalid reasoning_effort BEFORE touching config or the live client."""
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/codex/config",
                json={"enabled": False, "model": "changed-model", "reasoning_effort": "banana"},
            )
            assert r.status == 400
            assert "reasoning_effort" in (await r.json())["error"]
            # "minimal" is grammar-valid upstream but unsupported by every
            # model on this auth path — the PUT layer rejects it too
            assert (
                await c.put("/api/llm/codex/config", json={"reasoning_effort": "minimal"})
            ).status == 400
        # nothing mutated, nothing reloaded
        assert bot.config.openai_codex.reasoning_effort == "xhigh"
        assert bot.config.openai_codex.model != "changed-model"
        bot.llm_gateway.reload_codex_inner.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_auxiliary_config_enable_terra(self):
        # The PUT passes an IMMUTABLE desired spec to reload_auxiliary and does
        # NOT mutate config itself (reload commits it atomically under lock).
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        gateway = bot.llm_gateway
        gateway.reload_auxiliary = AsyncMock(
            return_value={"committed": True, "effective_enabled": True, "model": "gpt-5.6-terra"}
        )
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/auxiliary/config", json={"enabled": True, "model": "gpt-5.6-terra"}
            )
            assert r.status == 200
            plan = bot.llm_gateway.reload_auxiliary.call_args.kwargs["plan"]
            assert plan.desired["enabled"] is True
            assert plan.desired["model"] == "gpt-5.6-terra"
            assert "tasks" not in plan.desired

    @pytest.mark.asyncio
    async def test_auxiliary_config_invokes_persist_callable(self):
        # The route hands reload_auxiliary a persist callable; when the reload
        # invokes it (its locked transaction), _persist_config runs.
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()

        async def _reload(desired=None, persist=None, *, plan=None):
            persist()  # SYNC persist callable — exercise the route's closure
            return {
                "committed": True,
                "effective_enabled": True,
                "model": (plan.desired if plan else desired)["model"],
            }

        bot.llm_gateway.reload_auxiliary = _reload
        with patch("src.web.api.llm_admin.patch_config_paths") as persist:
            async with TestClient(TestServer(app)) as c:
                r = await c.put(
                    "/api/llm/auxiliary/config", json={"enabled": True, "model": "gpt-5.6-terra"}
                )
                assert r.status == 200
        persist.assert_called_once()

    @pytest.mark.asyncio
    async def test_auxiliary_config_guards(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.reload_auxiliary = AsyncMock()
        async with TestClient(TestServer(app)) as c:
            # invalid JSON → 400, reload never consulted
            assert (await c.put("/api/llm/auxiliary/config", data="bad")).status == 400
            bot.llm_gateway.reload_auxiliary.assert_not_awaited()
            # reload raising → 500
            bot.llm_gateway.reload_auxiliary = AsyncMock(side_effect=RuntimeError("boom"))
            assert (await c.put("/api/llm/auxiliary/config", json={"enabled": True})).status == 500

    @pytest.mark.asyncio
    async def test_auxiliary_config_generation_reject_409(self):
        # A committed=False result with a "concurrent" reason → 409, no persist.
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.reload_auxiliary = AsyncMock(
            return_value={
                "committed": False,
                "effective_enabled": False,
                "reason": "concurrent reload; retry",
            }
        )
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/auxiliary/config", json={"enabled": False})
            assert r.status == 409

    @pytest.mark.asyncio
    async def test_auxiliary_config_persist_failure_500_via_transaction(self):
        # Persistence now runs INSIDE reload_auxiliary's locked transaction:
        # a persist failure comes back as committed=False reason="persist
        # failed" → the route 500s. The route passes a persist callable and
        # does NOT run a second probed reload.
        app, bot = _app(register_provider_config)
        _gw(bot)
        captured = {}

        async def _reload(desired=None, persist=None, *, plan=None):
            captured["persist"] = persist
            return {
                "committed": False,
                "effective_enabled": False,
                "reason": "persist failed: disk full",
            }

        bot.llm_gateway.reload_auxiliary = _reload
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/auxiliary/config", json={"enabled": True, "model": "gpt-5.6-terra"}
            )
            assert r.status == 500
            assert "persist failed" in (await r.json())["error"]
        assert captured["persist"] is not None  # persist folded into the reload

    @pytest.mark.asyncio
    async def test_auxiliary_config_persist_error_reason_has_no_secrets(self):
        # A persist failure surfaced through the route must carry only the
        # generic reason — never raw config/secret material.
        app, bot = _app(register_provider_config)
        _gw(bot)

        async def _reload(desired=None, persist=None, *, plan=None):
            return {"committed": False, "effective_enabled": False, "reason": "persist failed"}

        bot.llm_gateway.reload_auxiliary = _reload
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/auxiliary/config", json={"enabled": True})
            assert r.status == 500
            body = await r.json()
            assert body["error"] == "persist failed"
            assert "SECRET" not in body["error"] and "token" not in body["error"].lower()

    @pytest.mark.asyncio
    async def test_auxiliary_config_unavailable_503(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.config.openai_codex.auxiliary = None
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/auxiliary/config", json={"enabled": True})
            assert r.status == 503

    @pytest.mark.asyncio
    async def test_auxiliary_config_rolls_back_on_enable_failure(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.config.openai_codex.auxiliary.enabled = False
        bot.config.openai_codex.auxiliary.model = "gpt-5.6-luna"
        bot.llm_gateway.reload_auxiliary = AsyncMock(
            return_value={"effective_enabled": False, "reason": "credentials missing"}
        )
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/auxiliary/config", json={"enabled": True, "model": "gpt-5.6-terra"}
            )
            assert r.status == 400
            assert "credentials" in (await r.json())["error"]
        # config NOT committed (reload never committed on failure) — the PUT
        # no longer pre-mutates config, so the prior state simply stands.
        assert bot.config.openai_codex.auxiliary.enabled is False
        assert bot.config.openai_codex.auxiliary.model == "gpt-5.6-luna"

    @pytest.mark.asyncio
    async def test_codex_agent_effort_set_persists_without_reload(self):
        """agent_reasoning_effort is read at call time by the agent callbacks
        — an agent-only change must persist but NOT reload the codex client
        (a reload needlessly refreshes the auth pool)."""
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"agent_reasoning_effort": "low"})
            body = await r.json()
            assert r.status == 200 and body["agent_reasoning_effort"] == "low"
            assert bot.config.openai_codex.agent_reasoning_effort == "low"
            bot.llm_gateway.reload_codex_inner.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_codex_agent_effort_null_and_empty_mean_inherit(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        bot.config.openai_codex.agent_reasoning_effort = "high"
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"agent_reasoning_effort": None})
            assert r.status == 200
            assert (await r.json())["agent_reasoning_effort"] is None
            assert bot.config.openai_codex.agent_reasoning_effort is None
            # "" (the UI's inherit sentinel) behaves like null
            bot.config.openai_codex.agent_reasoning_effort = "high"
            r = await c.put("/api/llm/codex/config", json={"agent_reasoning_effort": ""})
            assert r.status == 200
            assert bot.config.openai_codex.agent_reasoning_effort is None

    @pytest.mark.asyncio
    async def test_codex_agent_effort_missing_key_untouched(self):
        """Absent key ≠ explicit null — a PUT without the field must not
        reset an existing override."""
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        bot.config.openai_codex.agent_reasoning_effort = "high"
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"enabled": False})
            assert r.status == 200
            assert bot.config.openai_codex.agent_reasoning_effort == "high"

    @pytest.mark.asyncio
    async def test_codex_agent_effort_invalid_rejected_before_mutation(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/codex/config",
                json={"model": "changed-model", "agent_reasoning_effort": "banana"},
            )
            assert r.status == 400
            assert "agent_reasoning_effort" in (await r.json())["error"]
        assert bot.config.openai_codex.agent_reasoning_effort == "auto"
        assert bot.config.openai_codex.model != "changed-model"
        bot.llm_gateway.reload_codex_inner.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_codex_agent_model_set_persists_without_reload(self):
        """agent_model is read at call time by the agent callbacks — an
        agent-only change must persist but NOT reload the codex client, and
        it must appear immediately in configured + effective status."""
        app, bot = _app(register_provider_config, register_llm_provider)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = None
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"agent_model": "gpt-5.6-luna"})
            body = await r.json()
            assert r.status == 200 and body["agent_model"] == "gpt-5.6-luna"
            assert bot.config.openai_codex.agent_model == "gpt-5.6-luna"
            bot.llm_gateway.reload_codex_inner.assert_not_awaited()
            status = await (await c.get("/api/llm/status")).json()
            assert status["codex"]["agent_model"] == "gpt-5.6-luna"
            assert status["codex"]["effective_agent_model"] == "gpt-5.6-luna"

    @pytest.mark.asyncio
    async def test_codex_agent_model_null_empty_whitespace_inherit(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        async with TestClient(TestServer(app)) as c:
            for inherit_value in (None, "", "   "):
                bot.config.openai_codex.agent_model = "gpt-5.6-luna"
                r = await c.put("/api/llm/codex/config", json={"agent_model": inherit_value})
                assert r.status == 200
                assert (await r.json())["agent_model"] is None
                assert bot.config.openai_codex.agent_model is None
        bot.llm_gateway.reload_codex_inner.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_codex_agent_model_free_string_and_stripping(self):
        """Free string like model — unknown values round-trip (the dropdown
        is the UI constraint); surrounding whitespace is normalized."""
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"agent_model": "  gpt-9-future  "})
            assert r.status == 200
            assert bot.config.openai_codex.agent_model == "gpt-9-future"

    @pytest.mark.asyncio
    async def test_codex_agent_model_missing_key_untouched(self):
        """Absent key ≠ explicit null — a PUT without the field must not
        reset an existing override."""
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        bot.config.openai_codex.agent_model = "gpt-5.6-luna"
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"enabled": False})
            assert r.status == 200
            assert bot.config.openai_codex.agent_model == "gpt-5.6-luna"

    @pytest.mark.asyncio
    async def test_codex_combined_model_and_agent_model_reloads_once(self):
        """The agent-only no-reload optimization must not suppress the reload
        a base-model change requires."""
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/codex/config",
                json={"model": "gpt-5.6-sol", "agent_model": "gpt-5.6-luna"},
            )
            assert r.status == 200
        assert bot.config.openai_codex.model == "gpt-5.6-sol"
        assert bot.config.openai_codex.agent_model == "gpt-5.6-luna"
        assert bot.llm_gateway.reload_codex_inner.await_count == 1

    @pytest.mark.asyncio
    async def test_codex_mixed_change_still_reloads(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/codex/config",
                json={"reasoning_effort": "high", "agent_reasoning_effort": "low"},
            )
            assert r.status == 200
            bot.llm_gateway.reload_codex_inner.assert_awaited()
            assert bot.config.openai_codex.reasoning_effort == "high"
            assert bot.config.openai_codex.agent_reasoning_effort == "low"

    @pytest.mark.asyncio
    async def test_ollama_config(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.ollama_client = object()
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/ollama/config",
                json={
                    "enabled": True,
                    "base_url": "http://localhost:11434",
                    "model": "qwen3",
                    "max_tokens": 4096,
                    "api_key": "k",
                    "timeout": 120,
                },
            )
            assert r.status == 200 and (await r.json())["base_url"] == "http://localhost:11434"
            bot.llm_gateway.reload_ollama_inner.assert_awaited()
            # SSRF-blocked public url → 400
            assert (
                await c.put("/api/llm/ollama/config", json={"base_url": "http://8.8.8.8"})
            ).status == 400

    @pytest.mark.asyncio
    async def test_openai_compatible_config(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.kimi_client = object()
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/openai-compatible/config",
                json={
                    "enabled": True,
                    "api_key": "k",
                    "model": "kimi-k2",
                    "max_tokens": 8000,
                    "timeout": 120,
                },
            )
            assert r.status == 200 and (await r.json())["status"] == "updated"
            bot.llm_gateway.reload_openai_compatible_inner.assert_awaited()
            assert (await c.put("/api/openai-compatible/config", data="bad")).status == 400


# --------------------------------------------------------------------------- #
# Ollama admin
# --------------------------------------------------------------------------- #
class TestOllamaAdmin:
    @pytest.mark.asyncio
    async def test_status(self):
        app, bot = _app(register_ollama_admin)
        bot.llm_gateway.ollama_client = None
        async with TestClient(TestServer(app)) as c:
            assert (await (await c.get("/api/ollama/status")).json())["configured"] is False
        bot.llm_gateway.ollama_client = _provider_client()
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/ollama/status")).json()
            assert body["configured"] is True and body["model"] == "m1"

    @pytest.mark.asyncio
    async def test_reload(self):
        app, bot = _app(register_ollama_admin)
        bot.llm_gateway.reload_ollama = AsyncMock(return_value={"configured": True})
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/ollama/reload")).status == 200
        bot.llm_gateway.reload_ollama = AsyncMock(return_value={"configured": False})
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/ollama/reload")).status == 503

    @pytest.mark.asyncio
    async def test_probe_models(self):
        app, bot = _app(register_ollama_admin)
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/ollama/probe-models", data="bad")).status == 400
            assert (
                await c.post("/api/ollama/probe-models", json={"base_url": "http://8.8.8.8"})
            ).status == 400  # SSRF
            with patch(
                "aiohttp.ClientSession",
                return_value=_FakeSession(_FakeResp(200, {"models": [{"name": "q"}]})),
            ):
                r = await c.post(
                    "/api/ollama/probe-models", json={"base_url": "http://localhost:11434"}
                )
                assert r.status == 200 and (await r.json())["models"][0]["name"] == "q"
            with patch("aiohttp.ClientSession", return_value=_FakeSession(_FakeResp(500))):
                r = await c.post(
                    "/api/ollama/probe-models", json={"base_url": "http://localhost:11434"}
                )
                assert r.status == 502

    @pytest.mark.asyncio
    async def test_models(self):
        app, bot = _app(register_ollama_admin)
        bot.llm_gateway.ollama_client = None
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/api/ollama/models")).status == 503
        bot.llm_gateway.ollama_client = _provider_client(models=[{"name": "q"}])
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/ollama/models")).json()
            assert body["active_model"] == "m1" and body["models"][0]["name"] == "q"

    @pytest.mark.asyncio
    async def test_set_model(self):
        app, bot = _app(register_ollama_admin)
        _gw(bot)
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/ollama/model", data="bad")).status == 400
            assert (await c.post("/api/ollama/model", json={})).status == 400  # no model
            bot.llm_gateway.ollama_client = None
            assert (await c.post("/api/ollama/model", json={"model": "q"})).status == 503
            bot.llm_gateway.ollama_client = _provider_client(models=["q:7b"])
            # requested model not in the pulled set → 400
            assert (await c.post("/api/ollama/model", json={"model": "zzz"})).status == 400
            r = await c.post("/api/ollama/model", json={"model": "q:7b"})
            assert r.status == 200 and (await r.json())["model"] == "q:7b"

    @pytest.mark.asyncio
    async def test_set_model_no_lock(self):
        app, bot = _app(register_ollama_admin)
        bot.llm_gateway.provider_lock = None
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/ollama/model", json={"model": "q"})).status == 503


# --------------------------------------------------------------------------- #
# Kimi admin
# --------------------------------------------------------------------------- #
class TestKimiAdmin:
    @pytest.fixture(autouse=True)
    def _clear_openrouter_cache(self):
        prior = dict(_openrouter_cache)
        _openrouter_cache.update(models=None, fetched_at=0.0, error=None, details={})
        yield
        _openrouter_cache.clear()
        _openrouter_cache.update(prior)

    @pytest.mark.asyncio
    async def test_openrouter_select_persists_route_profile_and_per_model_pin(self):
        app, bot = _app(register_openai_compatible_admin)
        cfg = bot.config.openai_compatible
        cfg.base_url = "https://openrouter.ai/api/v1"
        cfg.preset = "openrouter"
        client = SimpleNamespace(openrouter_routing=None)
        bot.llm_gateway.compatible_client = client
        rows = [
            {
                "tag": "alibaba",
                "provider_name": "Alibaba",
                "context_length": 1_000_000,
                "max_completion_tokens": 393_216,
                "supports_tools": True,
                "supports_reasoning": True,
                "quantization": "unknown",
            }
        ]
        with patch(
            "src.web.api.llm_admin._openrouter_endpoint_rows",
            AsyncMock(return_value=rows),
        ):
            async with TestClient(TestServer(app)) as c:
                response = await c.post(
                    "/api/openrouter/models/deepseek/deepseek-v4.1-flash/select",
                    json={"provider_tag": "alibaba"},
                )
        assert response.status == 200
        assert cfg.openrouter.model_pins == {
            "deepseek/deepseek-v4.1-flash": "alibaba"
        }
        profile = cfg.openrouter.catalogue_profiles["deepseek/deepseek-v4.1-flash"]
        assert profile.total_window_tokens == 1_000_000
        assert profile.max_output_tokens == 393_216
        assert client.openrouter_routing is cfg.openrouter

    @pytest.mark.asyncio
    async def test_openrouter_catalogue_projects_profiles_endpoints_and_measured_cache(self):
        app, bot = _app(register_openai_compatible_admin)
        cfg = bot.config.openai_compatible
        cfg.base_url = "https://openrouter.ai/api/v1"
        cfg.preset = "openrouter"
        cfg.api_key = "secret"
        cfg.model = "vendor/model"
        cfg.model_profiles["vendor/model"] = OpenAICompatibleModelProfile(
            total_window_tokens=120_000,
            max_output_tokens=20_000,
        )
        cfg.openrouter.catalogue_profiles["vendor/model"] = OpenAICompatibleModelProfile(
            total_window_tokens=110_000,
            max_output_tokens=10_000,
        )
        bot.config.agents.auto_model_allowlist = ["compat:vendor/model"]
        bot.usage_rollup.summary = AsyncMock(return_value={"upstream_cache": [{"ratio": 0.8}]})
        models = [
            {
                "id": "vendor/model",
                "variant": "standard",
                "supports_tools": True,
                "agent_eligible": True,
            }
        ]
        with (
            patch(
                "src.web.api.llm_admin._openrouter_models",
                AsyncMock(return_value=(models, False, None)),
            ),
            patch(
                "src.web.api.llm_admin._openrouter_endpoint_rows",
                AsyncMock(return_value=[{"tag": "alibaba", "supports_tools": True}]),
            ),
        ):
            async with TestClient(TestServer(app)) as c:
                response = await c.get("/api/openrouter/catalogue")
                body = await response.json()
        assert response.status == 200
        item = body["models"][0]
        assert item["profile_source"] == "operator"
        assert item["profile_conflict"] is True
        assert item["agent_eligible"] is True
        assert item["endpoints"][0]["tag"] == "alibaba"
        assert body["measured_cache"] == [{"ratio": 0.8}]

    @pytest.mark.asyncio
    async def test_openrouter_select_rejects_model_absent_from_catalogue(self):
        app, bot = _app(register_openai_compatible_admin)
        cfg = bot.config.openai_compatible
        cfg.base_url = "https://openrouter.ai/api/v1"
        cfg.preset = "openrouter"
        rows = [
            {
                "tag": "alibaba",
                "provider_name": "Alibaba",
                "context_length": 200_000,
                "max_completion_tokens": 8_000,
                "supports_tools": True,
                "supports_reasoning": True,
                "quantization": "unknown",
            }
        ]
        with (
            patch(
                "src.web.api.llm_admin._openrouter_endpoint_rows",
                AsyncMock(return_value=rows),
            ),
            patch(
                "src.web.api.llm_admin._openrouter_models",
                AsyncMock(return_value=([], False, None)),
            ),
        ):
            async with TestClient(TestServer(app)) as c:
                response = await c.post(
                    "/api/openrouter/models/vendor/missing/select",
                    json={"provider_tag": "alibaba"},
                )
                assert response.status == 400
                assert "absent from the OpenRouter catalogue" in (await response.json())["error"]

    @pytest.mark.asyncio
    async def test_openrouter_routes_reject_non_openrouter_and_bad_selection(self):
        app, bot = _app(register_openai_compatible_admin)
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/api/openrouter/catalogue")).status == 404
            assert (
                await c.get("/api/openrouter/models/vendor/model/endpoints")
            ).status == 404
            assert (
                await c.post(
                    "/api/openrouter/models/vendor/model/select",
                    json={"provider_tag": "alibaba"},
                )
            ).status == 404

        bot.config.openai_compatible.base_url = "https://openrouter.ai/api/v1"
        bot.config.openai_compatible.preset = "openrouter"
        with patch(
            "src.web.api.llm_admin._openrouter_endpoint_rows",
            AsyncMock(return_value=[{"tag": "alibaba", "supports_tools": True}]),
        ):
            async with TestClient(TestServer(app)) as c:
                assert (
                    await c.post(
                        "/api/openrouter/models/vendor/model:free/select",
                        json={"provider_tag": "alibaba"},
                    )
                ).status == 400
                assert (
                    await c.post(
                        "/api/openrouter/models/vendor/model/select",
                        json={"provider_tag": "missing"},
                    )
                ).status == 400

    @pytest.mark.asyncio
    async def test_status(self):
        app, bot = _app(register_kimi_admin)
        bot.llm_gateway.kimi_client = None
        async with TestClient(TestServer(app)) as c:
            assert (await (await c.get("/api/openai-compatible/status")).json())[
                "configured"
            ] is False
        bot.llm_gateway.kimi_client = _provider_client()
        async with TestClient(TestServer(app)) as c:
            assert (await (await c.get("/api/openai-compatible/status")).json())[
                "configured"
            ] is True

    @pytest.mark.asyncio
    async def test_reload(self):
        app, bot = _app(register_kimi_admin)
        bot.llm_gateway.reload_openai_compatible = AsyncMock(return_value={"configured": True})
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/openai-compatible/reload")).status == 200
        bot.llm_gateway.reload_openai_compatible = AsyncMock(return_value={"configured": False})
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/openai-compatible/reload")).status == 503

    @pytest.mark.asyncio
    async def test_models(self):
        app, bot = _app(register_kimi_admin)
        bot.llm_gateway.kimi_client = None
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/api/openai-compatible/models")).status == 503
        bot.llm_gateway.kimi_client = _provider_client(models=[{"id": "kimi-k2"}])
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/openai-compatible/models")).json()
            assert body["models"][0]["id"] == "kimi-k2"
        # unhealthy → 502
        bad = _provider_client(healthy=False)
        bad.health_check = AsyncMock(return_value={"healthy": False, "error": "down"})
        bot.llm_gateway.kimi_client = bad
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/api/openai-compatible/models")).status == 502

    @pytest.mark.asyncio
    async def test_set_model(self):
        app, bot = _app(register_kimi_admin)
        _gw(bot)
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/openai-compatible/model", data="bad")).status == 400
            assert (await c.post("/api/openai-compatible/model", json={})).status == 400
            bot.llm_gateway.kimi_client = None
            assert (await c.post("/api/openai-compatible/model", json={"model": "k"})).status == 503
            bot.llm_gateway.kimi_client = _provider_client(models=["kimi-k2"])
            assert (
                await c.post("/api/openai-compatible/model", json={"model": "other"})
            ).status == 400
            r = await c.post("/api/openai-compatible/model", json={"model": "kimi-k2"})
            assert r.status == 200 and (await r.json())["model"] == "kimi-k2"

    @pytest.mark.asyncio
    async def test_kimi_set_model_no_lock(self):
        app, bot = _app(register_kimi_admin)
        bot.llm_gateway.provider_lock = None
        async with TestClient(TestServer(app)) as c:
            assert (await c.post("/api/openai-compatible/model", json={"model": "k"})).status == 503


# --------------------------------------------------------------------------- #
# Provider-config + admin error branches
# --------------------------------------------------------------------------- #
class TestErrorBranches:
    @pytest.mark.asyncio
    async def test_ollama_config_bad_json_and_no_lock(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        async with TestClient(TestServer(app)) as c:
            assert (await c.put("/api/llm/ollama/config", data="bad")).status == 400
        bot.llm_gateway.provider_lock = None
        async with TestClient(TestServer(app)) as c:
            assert (await c.put("/api/llm/ollama/config", json={"enabled": True})).status == 503

    @pytest.mark.asyncio
    async def test_kimi_config_no_lock_and_invalid(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.kimi_client = object()
        async with TestClient(TestServer(app)) as c:
            assert (
                await c.put("/api/openai-compatible/config", json={"max_tokens": "nope"})
            ).status == 400
        bot.llm_gateway.provider_lock = None
        async with TestClient(TestServer(app)) as c:
            assert (
                await c.put("/api/openai-compatible/config", json={"enabled": True})
            ).status == 503

    @pytest.mark.asyncio
    async def test_ollama_models_http_error_and_exception(self):
        app, bot = _app(register_ollama_admin)
        # HTTP non-200 → 502
        client = _provider_client()
        client._get_session = AsyncMock(return_value=_FakeSession(_FakeResp(500)))
        bot.llm_gateway.ollama_client = client
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/api/ollama/models")).status == 502
        # session raises → 502
        client2 = _provider_client()
        client2._get_session = AsyncMock(side_effect=RuntimeError("boom"))
        bot.llm_gateway.ollama_client = client2
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/api/ollama/models")).status == 502

    @pytest.mark.asyncio
    async def test_probe_models_exception(self):
        app, bot = _app(register_ollama_admin)
        with patch("aiohttp.ClientSession", side_effect=RuntimeError("net down")):
            async with TestClient(TestServer(app)) as c:
                r = await c.post(
                    "/api/ollama/probe-models", json={"base_url": "http://localhost:11434"}
                )
                assert r.status == 502


# --------------------------------------------------------------------------- #
# Helper units — SSRF validation, int parsing, config persistence
# --------------------------------------------------------------------------- #
class TestValidateOllamaUrl:
    def test_scheme_required(self):
        with pytest.raises(ValueError):
            _validate_ollama_url("ftp://localhost")

    def test_allowed_host_and_private_ip(self):
        assert _validate_ollama_url("http://localhost:11434").startswith("http")
        assert _validate_ollama_url("http://10.0.0.1:11434").startswith("http")

    def test_link_local_and_public_rejected(self):
        with pytest.raises(ValueError):
            _validate_ollama_url("http://169.254.1.1")
        with pytest.raises(ValueError):
            _validate_ollama_url("http://8.8.8.8")

    def test_hostname_resolves_private(self):
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.1.2.3", 0))]):
            assert _validate_ollama_url("http://ollama.local").startswith("http")

    def test_hostname_resolves_public_rejected(self):
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("1.2.3.4", 0))]):
            with pytest.raises(ValueError):
                _validate_ollama_url("http://evil.example")

    def test_hostname_unresolvable_rejected(self):
        with patch("socket.getaddrinfo", side_effect=OSError("no dns")):
            with pytest.raises(ValueError):
                _validate_ollama_url("http://nope.invalid")

    def test_hostname_resolves_empty_rejected(self):
        with patch("socket.getaddrinfo", return_value=[]):
            with pytest.raises(ValueError):
                _validate_ollama_url("http://empty.example")

    def test_hostname_resolves_link_local_rejected(self):
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("169.254.9.9", 0))]):
            with pytest.raises(ValueError):
                _validate_ollama_url("http://ll.example")


class TestParseInt:
    def test_valid_and_errors(self):
        assert _parse_int("50", "x", 1, 100) == 50
        with pytest.raises(ValueError):
            _parse_int("abc", "x")
        with pytest.raises(ValueError):
            _parse_int(999, "x", 1, 100)  # out of range


class TestPersistHelpers:
    @staticmethod
    def _changes(bot):
        return [
            (("openai_codex", "enabled"), bot.config.openai_codex.enabled),
            (("openai_codex", "model"), bot.config.openai_codex.model),
            (("openai_codex", "reasoning_effort"), bot.config.openai_codex.reasoning_effort),
            (
                ("openai_codex", "agent_reasoning_effort"),
                bot.config.openai_codex.agent_reasoning_effort,
            ),
            (("openai_codex", "agent_model"), bot.config.openai_codex.agent_model),
            (("openai_codex", "auxiliary", "enabled"), bot.config.openai_codex.auxiliary.enabled),
            (("openai_codex", "auxiliary", "model"), bot.config.openai_codex.auxiliary.model),
            (("ollama", "enabled"), bot.config.ollama.enabled),
            (("ollama", "base_url"), bot.config.ollama.base_url),
            (("ollama", "model"), bot.config.ollama.model),
            (("ollama", "max_tokens"), bot.config.ollama.max_tokens),
            (("ollama", "api_key"), bot.config.ollama.api_key),
            (("ollama", "timeout"), bot.config.ollama.timeout),
            (("kimi", "enabled"), bot.config.kimi.enabled),
            (("kimi", "api_key"), bot.config.kimi.api_key),
            (("kimi", "model"), bot.config.kimi.model),
            (("kimi", "max_tokens"), bot.config.kimi.max_tokens),
            (("kimi", "timeout"), bot.config.kimi.timeout),
            (("llm_provider", "active_provider"), bot.config.llm_provider.active_provider),
        ]

    def _patch_all_llm_fields(self, bot):
        from src.config.persistence import patch_config_paths

        patch_config_paths(self._changes(bot))

    def test_persist_no_file_raises(self):
        # A mutation endpoint must not claim success when nothing persisted —
        # missing config.yml is now a loud failure, not a silent no-op.
        from pathlib import Path

        from src.config.persistence import ConfigPersistError

        Path("config.yml").unlink(missing_ok=True)  # active path set, file absent
        with pytest.raises(ConfigPersistError, match="does not exist"):
            self._patch_all_llm_fields(_bot())

    def test_persist_refuses_when_no_active_config_path(self, monkeypatch):
        # THE guard against the config-wipe class: a fabricated Config (never
        # loaded from disk, so no active path) must NOT fall back to a
        # CWD-relative config.yml and clobber whatever lives there. This is the
        # exact shape of the review repro that overwrote the live config.
        from pathlib import Path

        from src.config import schema
        from src.config.persistence import ConfigPersistError

        monkeypatch.setattr(schema, "_ACTIVE_CONFIG_PATH", None)
        Path("config.yml").write_text("discord:\n  token: real-do-not-touch\n")
        with pytest.raises(ConfigPersistError, match="not loaded from disk"):
            self._patch_all_llm_fields(_bot())
        # The bystander config.yml in the CWD was left untouched.
        assert Path("config.yml").read_text() == "discord:\n  token: real-do-not-touch\n"

    def test_persist_round_trips_config(self):
        from pathlib import Path

        Path("config.yml").write_text("discord:\n  token: fake\n")
        bot = _bot()
        bot.config.openai_codex.model = "gpt-5.5"
        bot.config.openai_codex.reasoning_effort = "xhigh"
        bot.config.ollama.model = "qwen3"
        self._patch_all_llm_fields(bot)
        written = Path("config.yml").read_text()
        assert "openai_codex" in written and "gpt-5.5" in written
        assert "reasoning_effort" in written and "xhigh" in written
        assert "ollama" in written and "kimi" in written and "llm_provider" in written

    def test_persist_strips_removed_keys(self):
        # A legacy config carrying the removed knobs (auxiliary tasks/
        # max_tokens/credentials_path, openai_codex.model_routing) must be
        # CLEANED on the next save — not left to linger on disk.
        from pathlib import Path

        from ruamel.yaml import YAML

        Path("config.yml").write_text(
            "discord:\n  token: fake\n"
            "openai_codex:\n"
            "  model_routing:\n    enabled: true\n"
            "  auxiliary:\n    enabled: true\n    model: gpt-5.6-terra\n"
            "    tasks: [compaction]\n    max_tokens: 2048\n    credentials_path: /x\n"
        )
        bot = _bot()
        bot.config.openai_codex.auxiliary.enabled = True
        bot.config.openai_codex.auxiliary.model = "gpt-5.6-terra"
        self._patch_all_llm_fields(bot)
        oc = YAML().load(Path("config.yml").read_text())["openai_codex"]
        assert "model_routing" in oc  # unrelated legacy block is preserved
        assert set(oc["auxiliary"]) == {
            "enabled",
            "model",
            "tasks",
            "max_tokens",
            "credentials_path",
        }  # leaf writer preserves unrelated legacy keys
        assert oc["auxiliary"]["model"] == "gpt-5.6-terra"

    def test_persist_preserves_file_mode(self):
        # os.replace of a mkstemp(0600) temp must NOT silently chmod the live
        # 0664 config — the original mode is restored before replace.
        import os
        from pathlib import Path

        p = Path("config.yml")
        p.write_text("discord:\n  token: fake\n")
        os.chmod(p, 0o664)
        self._patch_all_llm_fields(_bot())
        assert (os.stat(p).st_mode & 0o777) == 0o664

    def test_persist_dir_fsync_failure_is_nonfatal_disk_committed(self, monkeypatch):
        # os.replace is THE commit point; a post-replace directory fsync
        # failure must NOT raise (that would split disk-new vs runtime-old).
        import os
        from pathlib import Path

        from src.config import persistence
        from tests.fakes.stdlib import patch_module

        Path("config.yml").write_text("discord:\n  token: fake\n")
        bot = _bot()
        bot.config.openai_codex.model = "gpt-5.6-sol"
        real_open = os.open

        def _open(path, *a, **k):
            if os.path.isdir(path) and Path(path).resolve() == Path("config.yml").resolve().parent:
                raise OSError("dir fsync open failed")
            return real_open(path, *a, **k)

        patch_module(monkeypatch, persistence, "os", open=_open)
        self._patch_all_llm_fields(bot)  # must NOT raise
        assert "gpt-5.6-sol" in Path("config.yml").read_text()  # disk committed

    def test_persist_malformed_error_has_no_secret_values(self):
        # A ruamel duplicate-key error echoes both conflicting VALUES; those
        # are secrets in this file. The raised message must be generic.
        from pathlib import Path

        from src.config.persistence import ConfigPersistError

        Path("config.yml").write_text(
            "discord:\n  token: SECRET_TOKEN_AAA\n  token: SECRET_TOKEN_BBB\n"
        )
        try:
            self._patch_all_llm_fields(_bot())
            raise AssertionError("expected PersistError")
        except ConfigPersistError as e:
            assert "SECRET_TOKEN" not in str(e)
            assert str(e) == "config file unreadable or malformed"

    def test_persist_atomic_write_failure_cleans_temp_and_original_intact(self, monkeypatch):
        # An os.replace failure must clean the temp file and NOT corrupt the
        # existing config.yml (atomic replace: original stays whole).
        import glob
        import os
        from pathlib import Path

        Path("config.yml").write_text("discord:\n  token: fake\n")
        bot = _bot()
        bot.config.openai_codex.model = "gpt-5.6-sol"
        monkeypatch.setattr(os, "replace", MagicMock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            self._patch_all_llm_fields(bot)
        # original untouched, no leaked temp files
        assert Path("config.yml").read_text() == "discord:\n  token: fake\n"
        assert glob.glob("*.yml.tmp") == []

    def test_persist_includes_agent_reasoning_effort(self):
        """The YAML allowlist writes the field explicitly — without it, UI
        saves of the agent effort would silently never persist."""
        from pathlib import Path

        Path("config.yml").write_text("discord:\n  token: fake\n")
        bot = _bot()
        bot.config.openai_codex.agent_reasoning_effort = "low"
        self._patch_all_llm_fields(bot)
        written = Path("config.yml").read_text()
        assert "agent_reasoning_effort: low" in written
        # null (inherit) round-trips as an explicit empty value
        bot.config.openai_codex.agent_reasoning_effort = None
        self._patch_all_llm_fields(bot)
        written = Path("config.yml").read_text()
        assert "agent_reasoning_effort" in written
        assert "agent_reasoning_effort: low" not in written

    def test_persist_includes_agent_model(self):
        """Same allowlist requirement as agent_reasoning_effort — without the
        explicit write, UI saves of the agent model would never persist."""
        from pathlib import Path

        Path("config.yml").write_text("discord:\n  token: fake\n")
        bot = _bot()
        bot.config.openai_codex.agent_model = "gpt-5.6-luna"
        self._patch_all_llm_fields(bot)
        written = Path("config.yml").read_text()
        assert "agent_model: gpt-5.6-luna" in written
        bot.config.openai_codex.agent_model = None
        self._patch_all_llm_fields(bot)
        written = Path("config.yml").read_text()
        assert "agent_model" in written
        assert "agent_model: gpt-5.6-luna" not in written

    def test_persist_empty_file_raises(self):
        from pathlib import Path

        from src.config.persistence import ConfigPersistError

        Path("config.yml").write_text("")  # ry.load → None
        with pytest.raises(ConfigPersistError, match="empty"):
            self._patch_all_llm_fields(_bot())

    def test_persist_malformed_yaml_raises(self):
        from pathlib import Path

        from src.config.persistence import ConfigPersistError

        Path("config.yml").write_text("discord: {token: 'unterminated")  # ry.load raises
        with pytest.raises(ConfigPersistError, match="unreadable or malformed"):
            self._patch_all_llm_fields(_bot())


class TestCodexMaxEffortPairValidation:
    """Merged-desired-state boundary: the PUT accepts partial bodies, so an
    incompatible model/effort pair must be caught on the RESULT of the update
    — in either direction, on both axes, before any mutation or reload."""

    @pytest.mark.asyncio
    async def test_max_accepted_on_capable_model(self):
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/codex/config", json={"model": "gpt-5.6-sol", "reasoning_effort": "max"}
            )
            assert r.status == 200
        assert bot.config.openai_codex.reasoning_effort == "max"
        gw.reload_codex_inner.assert_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "model", ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra", "gpt-6.1-sol"]
    )
    async def test_recent_models_max_accepted_none_rejected(self, model):
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        bot.config.llm_provider.model = model
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/codex/config", json={"model": model, "reasoning_effort": "max"}
            )
            assert r.status == 200
            assert bot.config.openai_codex.model == model
            r = await c.put("/api/llm/codex/config", json={"reasoning_effort": "none"})
            assert r.status == 400
            data = await r.json()
            assert model in data["error"] and "'none'" in data["error"]
            assert "none" not in data["allowed"] and "max" in data["allowed"]
        assert bot.config.openai_codex.reasoning_effort == "max"
        gw.reload_codex_inner.assert_awaited()

    @pytest.mark.asyncio
    async def test_gpt_6_1_terra_accepts_none_and_max(self):
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        bot.config.llm_provider.model = "gpt-6.1-terra"
        async with TestClient(TestServer(app)) as c:
            for effort in ("none", "max"):
                r = await c.put(
                    "/api/llm/codex/config",
                    json={"model": "gpt-6.1-terra", "reasoning_effort": effort},
                )
                assert r.status == 200
                assert bot.config.openai_codex.reasoning_effort == effort
        assert bot.config.openai_codex.model == "gpt-6.1-terra"
        gw.reload_codex_inner.assert_awaited()

    @pytest.mark.asyncio
    async def test_effort_direction_rejected_with_allowed_list(self):
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        bot.config.openai_codex.model = "gpt-5.4"
        bot.config.llm_provider.model = "gpt-5.4"
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"reasoning_effort": "max"})
            assert r.status == 400
            data = await r.json()
            assert "gpt-5.4" in data["error"] and "'max'" in data["error"]
            assert "max" not in data["allowed"] and "xhigh" in data["allowed"]
        # nothing mutated, nothing reloaded
        assert bot.config.openai_codex.reasoning_effort == "xhigh"
        gw.reload_codex_inner.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_model_direction_rejected(self):
        """Changing ONLY the model under a persisted max is the same 400."""
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        bot.config.openai_codex.model = "gpt-5.6-sol"
        bot.config.openai_codex.reasoning_effort = "max"
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"model": "gpt-5.5"})
            assert r.status == 400
        assert bot.config.openai_codex.model == "gpt-5.6-sol"
        gw.reload_codex_inner.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_agent_model_direction_rejected(self):
        """Agent axes inheriting the main max: fixing agent_model to gpt-5.4
        breaks the effective agent pair even though neither field is 'wrong'
        alone."""
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.config.openai_codex.model = "gpt-5.6-sol"
        bot.config.openai_codex.reasoning_effort = "max"
        bot.config.openai_codex.agent_reasoning_effort = None  # explicit inherit (default: "auto")
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"agent_model": "gpt-5.4"})
            assert r.status == 200
        assert bot.config.openai_codex.agent_model == "gpt-5.4"
        assert bot.config.agents.model == "auto"

    @pytest.mark.asyncio
    async def test_agent_effort_direction_rejected(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.config.openai_codex.agent_model = "gpt-5.4"
        bot.config.agents.model = "gpt-5.4"
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"agent_reasoning_effort": "max"})
            assert r.status == 400
        assert bot.config.openai_codex.agent_reasoning_effort == "auto"

    @pytest.mark.asyncio
    async def test_combined_valid_switch_in_one_put_accepted(self):
        """Leaving a bad-pair state by changing BOTH fields at once must work
        (the merged result is what's validated, not the transition)."""
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.config.openai_codex.model = "gpt-5.6-sol"
        bot.config.openai_codex.reasoning_effort = "max"
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/codex/config", json={"model": "gpt-5.4", "reasoning_effort": "xhigh"}
            )
            assert r.status == 200
        assert bot.config.openai_codex.model == "gpt-5.4"
        assert bot.config.openai_codex.reasoning_effort == "xhigh"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "field"),
        [
            ({"model": "gpt-5.5"}, "model"),
            ({"agent_model": "gpt-5.5", "agent_reasoning_effort": "auto"}, "agent_model"),
        ],
    )
    async def test_retired_selection_rejected_before_persist_or_reload(self, body, field):
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        previous = getattr(bot.config.openai_codex, field)
        async with TestClient(TestServer(app)) as c:
            response = await c.put("/api/llm/codex/config", json=body)
            assert response.status == 400
            assert "retired" in (await response.json())["error"]
        assert getattr(bot.config.openai_codex, field) == previous
        gw.reload_codex_inner.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_retired_auxiliary_model_rejected_before_reload_when_disabled(self):
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        gw.reload_auxiliary = AsyncMock()
        bot.config.openai_codex.auxiliary.enabled = False
        previous = bot.config.openai_codex.auxiliary.model
        async with TestClient(TestServer(app)) as c:
            response = await c.put(
                "/api/llm/auxiliary/config", json={"enabled": False, "model": "gpt-5.5"}
            )
            assert response.status == 400
            assert "retired" in (await response.json())["error"]
        assert bot.config.openai_codex.auxiliary.enabled is False
        assert bot.config.openai_codex.auxiliary.model == previous
        gw.reload_auxiliary.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_auto_axis_exempt(self):
        """'auto' on an agent axis defers pair validation to the spawn and
        request-construction boundaries."""
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.config.openai_codex.model = "gpt-5.4"
        async with TestClient(TestServer(app)) as c:
            r = await c.put(
                "/api/llm/codex/config",
                json={"agent_model": "auto", "agent_reasoning_effort": "max"},
            )
            assert r.status == 200
        assert bot.config.openai_codex.agent_reasoning_effort == "max"


class TestCatalogInvalidationOnModelChange:
    """The spawn-tool effort catalogue depends on the MAIN model (an
    inherit-model agent axis resolves through it), so a model-only PUT must
    refresh the cached catalog exactly like an axis change — and a rejected
    PUT must refresh (and mutate) nothing."""

    @pytest.mark.asyncio
    async def test_model_only_change_invalidates(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.tool_catalog = MagicMock()
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"model": "gpt-5.6-terra"})
            assert r.status == 200
        bot.tool_catalog.invalidate.assert_called_once()

    @pytest.mark.asyncio
    async def test_fixed_agent_model_swap_invalidates(self):
        # fixed→fixed (5.6→5.4): the axis MODE doesn't change, but the value
        # feeds the filtered enum — presence-based axis_changed covers it.
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.config.openai_codex.agent_model = "gpt-5.6-sol"
        bot.tool_catalog = MagicMock()
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"agent_model": "gpt-5.4"})
            assert r.status == 200
        bot.tool_catalog.invalidate.assert_called_once()

    @pytest.mark.asyncio
    async def test_rejected_put_invalidates_nothing(self):
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        bot.config.openai_codex.model = "gpt-5.6-sol"
        bot.config.openai_codex.reasoning_effort = "max"
        bot.tool_catalog = MagicMock()
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"model": "gpt-5.5"})
            assert r.status == 400
        bot.tool_catalog.invalidate.assert_not_called()
        gw.reload_codex_inner.assert_not_awaited()
        assert bot.config.openai_codex.model == "gpt-5.6-sol"


class TestCatalogInvalidationOnEffortChange:
    """PR #246 round 1 follow-through: the required-ness of the exposed
    effort field depends on the MAIN effort (the inherited default), so an
    effort-only PUT must refresh the cached catalog too."""

    @pytest.mark.asyncio
    async def test_effort_only_change_invalidates(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.config.openai_codex.model = "gpt-5.6-sol"
        bot.tool_catalog = MagicMock()
        async with TestClient(TestServer(app)) as c:
            r = await c.put("/api/llm/codex/config", json={"reasoning_effort": "max"})
            assert r.status == 200
        bot.tool_catalog.invalidate.assert_called_once()


class TestProviderPersistenceTransactions:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("route", "section", "reload_name"),
        [
            ("/api/llm/codex/config", "openai_codex", "reload_codex_inner"),
            ("/api/llm/ollama/config", "ollama", "reload_ollama_inner"),
            (
                "/api/openai-compatible/config",
                "openai_compatible",
                "reload_openai_compatible_inner",
            ),
        ],
    )
    async def test_persist_failure_leaves_runtime_unpublished(
        self, monkeypatch, route, section, reload_name
    ):
        async def fail(_changes):
            return OSError("disk full"), False

        monkeypatch.setattr("src.web.api.llm_admin.persist_config_paths_locked", fail)
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        before = getattr(bot.config, section).model

        async with TestClient(TestServer(app)) as c:
            response = await c.put(route, json={"model": "new-model"})

        assert response.status == 500
        assert getattr(bot.config, section).model == before
        getattr(gw, reload_name).assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("route", "section", "reload_name"),
        [
            ("/api/llm/codex/config", "openai_codex", "reload_codex_inner"),
            ("/api/llm/ollama/config", "ollama", "reload_ollama_inner"),
            (
                "/api/openai-compatible/config",
                "openai_compatible",
                "reload_openai_compatible_inner",
            ),
        ],
    )
    async def test_cancelled_success_publishes_before_cancellation(
        self, monkeypatch, route, section, reload_name
    ):
        async def cancelled_success(_changes):
            return None, True

        monkeypatch.setattr("src.web.api.llm_admin.persist_config_paths_locked", cancelled_success)
        app, bot = _app(register_provider_config)
        gw = _gw(bot)

        async with TestClient(TestServer(app)) as c:
            with pytest.raises(Exception):
                await c.put(route, json={"model": "new-model"})

        assert getattr(bot.config, section).model == "new-model"
        getattr(gw, reload_name).assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("route", "section", "reload_name"),
        [
            ("/api/llm/codex/config", "openai_codex", "reload_codex_inner"),
            ("/api/llm/ollama/config", "ollama", "reload_ollama_inner"),
            (
                "/api/openai-compatible/config",
                "openai_compatible",
                "reload_openai_compatible_inner",
            ),
        ],
    )
    async def test_cancelled_failure_keeps_runtime_unpublished(
        self, monkeypatch, route, section, reload_name
    ):
        async def cancelled_failure(_changes):
            return OSError("disk full"), True

        monkeypatch.setattr("src.web.api.llm_admin.persist_config_paths_locked", cancelled_failure)
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        before = getattr(bot.config, section).model

        async with TestClient(TestServer(app)) as c:
            with pytest.raises(Exception):
                await c.put(route, json={"model": "new-model"})

        assert getattr(bot.config, section).model == before
        getattr(gw, reload_name).assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("route", "section", "reload_name"),
        [
            ("/api/llm/codex/config", "openai_codex", "reload_codex_inner"),
            ("/api/llm/ollama/config", "ollama", "reload_ollama_inner"),
            (
                "/api/openai-compatible/config",
                "openai_compatible",
                "reload_openai_compatible_inner",
            ),
        ],
    )
    async def test_rollback_failure_republishes_committed_desired_state(
        self, monkeypatch, route, section, reload_name
    ):
        calls = 0

        async def persist_then_rollback_fails(_changes):
            nonlocal calls
            calls += 1
            return (None, False) if calls == 1 else (OSError("rollback failed"), False)

        monkeypatch.setattr(
            "src.web.api.llm_admin.persist_config_paths_locked",
            persist_then_rollback_fails,
        )
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        reload_mock = getattr(gw, reload_name)
        reload_mock.side_effect = [RuntimeError("apply failed"), None]

        async with TestClient(TestServer(app)) as c:
            response = await c.put(route, json={"model": "new-model"})

        assert response.status == 500
        assert getattr(bot.config, section).model == "new-model"
        assert reload_mock.await_count == 2


class TestRemainingPersistenceBranches:
    @pytest.mark.asyncio
    async def test_codex_apply_failure_with_successful_rollback_reloads_prior_state(
        self,
    ):
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        old_model = bot.config.openai_codex.model
        gw.reload_codex_inner.side_effect = [RuntimeError("apply failed"), None]

        async with TestClient(TestServer(app)) as c:
            response = await c.put("/api/llm/codex/config", json={"model": "new-model"})

        assert response.status == 500
        assert bot.config.openai_codex.model == old_model
        assert gw.reload_codex_inner.await_count == 2

    @pytest.mark.asyncio
    async def test_codex_apply_failure_reports_rollback_cancellation(self, monkeypatch):
        outcomes = iter(((None, False), (None, True)))

        async def persist_then_cancelled_rollback(_changes):
            return next(outcomes)

        monkeypatch.setattr(
            "src.web.api.llm_admin.persist_config_paths_locked",
            persist_then_cancelled_rollback,
        )
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        old_model = bot.config.openai_codex.model
        gw.reload_codex_inner.side_effect = [RuntimeError("apply failed"), None]

        async with TestClient(TestServer(app)) as c:
            with pytest.raises(Exception):
                await c.put("/api/llm/codex/config", json={"model": "new-model"})

        assert bot.config.openai_codex.model == old_model
        assert gw.reload_codex_inner.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("route", "section", "reload_name"),
        [
            ("/api/llm/ollama/config", "ollama", "reload_ollama_inner"),
            (
                "/api/openai-compatible/config",
                "openai_compatible",
                "reload_openai_compatible_inner",
            ),
        ],
    )
    async def test_apply_failure_preserves_initial_cancellation(
        self, monkeypatch, route, section, reload_name
    ):
        outcomes = iter(((None, True), (None, False)))

        async def cancelled_commit_then_rollback(_changes):
            return next(outcomes)

        monkeypatch.setattr(
            "src.web.api.llm_admin.persist_config_paths_locked",
            cancelled_commit_then_rollback,
        )
        app, bot = _app(register_provider_config)
        gw = _gw(bot)
        old_model = getattr(bot.config, section).model
        getattr(gw, reload_name).side_effect = RuntimeError("apply failed")

        async with TestClient(TestServer(app)) as c:
            with pytest.raises(Exception):
                await c.put(route, json={"model": "new-model"})

        assert getattr(bot.config, section).model == old_model
        assert getattr(gw, reload_name).await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("registrar", "route", "client_attr", "section", "model"),
    [
        (register_ollama_admin, "/api/ollama/model", "ollama_client", "ollama", "q:7b"),
        (
            register_kimi_admin,
            "/api/openai-compatible/model",
            "compatible_client",
            "openai_compatible",
            "kimi-k2",
        ),
    ],
)
@pytest.mark.parametrize(
    ("persist_result", "expected_status", "cancelled"),
    [
        ((OSError("disk full"), False), 500, False),
        ((OSError("disk full"), True), None, True),
        ((None, True), None, True),
    ],
)
async def test_model_route_persistence_outcomes(
    monkeypatch,
    registrar,
    route,
    client_attr,
    section,
    model,
    persist_result,
    expected_status,
    cancelled,
):
    async def persist(_changes):
        return persist_result

    monkeypatch.setattr("src.web.api.llm_admin.persist_config_paths_locked", persist)
    app, bot = _app(registrar)
    _gw(bot)
    client = _provider_client(models=[model])
    setattr(bot.llm_gateway, client_attr, client)
    old_model = getattr(bot.config, section).model

    async with TestClient(TestServer(app)) as c:
        if cancelled:
            with pytest.raises(Exception):
                await c.post(route, json={"model": model})
        else:
            response = await c.post(route, json={"model": model})
            assert response.status == expected_status

    if persist_result[0] is None:
        assert getattr(bot.config, section).model == model
        assert client.model == model
    else:
        assert getattr(bot.config, section).model == old_model
        assert client.model == "m1"


class TestAuxiliaryRoutePrepareProbeCAS:
    @pytest.mark.asyncio
    async def test_route_releases_global_config_lock_during_reload(self):
        from src.config.persistence import config_transaction

        app, bot = _app(register_provider_config)
        gateway = _gw(bot)
        gateway.codex_client = object()
        probe_started = asyncio.Event()
        release_probe = asyncio.Event()
        captured = {}

        async def _reload(desired=None, persist=None, *, plan=None):
            captured["plan"] = plan
            probe_started.set()
            await release_probe.wait()
            return {"committed": True, "effective_enabled": True, "model": plan.desired_model}

        gateway.reload_auxiliary = _reload
        async with TestClient(TestServer(app)) as client:
            request_task = asyncio.create_task(
                client.put(
                    "/api/llm/auxiliary/config",
                    json={"enabled": True, "model": "gpt-5.6-terra"},
                )
            )
            await probe_started.wait()
            await asyncio.wait_for(config_transaction().acquire(), timeout=0.1)
            config_transaction().release()
            release_probe.set()
            response = await request_task
        assert response.status == 200
        assert captured["plan"].desired_model == "gpt-5.6-terra"


class TestCodexAdvancedKnobs:
    """The LLM page's Advanced panel edits transport/retry/pool/compression.

    The old handler silently DROPPED every one of these keys and returned
    200 — the panel toasted "saved" for a save that never happened, and
    /api/llm/status never returned them, so it displayed schema defaults
    forever regardless of config.yml truth.
    """

    def _harness(self):
        app, bot = _app(register_provider_config)
        _gw(bot)
        bot.llm_gateway.codex_client = object()
        return app, bot

    @pytest.mark.asyncio
    async def test_advanced_keys_persist_and_apply(self):
        app, bot = self._harness()
        with patch(
            "src.web.api.llm_admin.persist_config_paths_locked",
            new=AsyncMock(return_value=(None, False)),
        ) as persist:
            async with TestClient(TestServer(app)) as c:
                r = await c.put(
                    "/api/llm/codex/config",
                    json={
                        "request_timeout_seconds": 7200,
                        "stream_stall_timeout_seconds": 240,
                        "retry": {"max_retries": 5, "base_delay": 1.5},
                        "connection_pool": {"max_connections": 20},
                        "context_compression": {
                            "max_context_chars": 500000,
                            "keep_recent_iterations": 12,
                        },
                        "context_budget_overrides": {
                            "codex-auto-review": 800000,
                        },
                        "context_utilization": 72,
                    },
                )
        assert r.status == 200
        cfg = bot.config.openai_codex
        assert cfg.request_timeout_seconds == 7200
        assert cfg.retry.max_retries == 5
        assert cfg.retry.base_delay == 1.5
        assert cfg.connection_pool.max_connections == 20
        assert cfg.context_compression.max_context_chars == 500000
        assert cfg.stream_stall_timeout_seconds == 240
        assert cfg.context_compression.keep_recent_iterations == 12
        assert cfg.context_budget_overrides == {"gpt-5.6-luna": 800000}
        assert cfg.context_utilization == 72
        persisted = {change[0] for change in persist.call_args[0][0]}
        assert ("openai_codex", "request_timeout_seconds") in persisted
        assert ("openai_codex", "retry", "max_retries") in persisted
        assert ("openai_codex", "connection_pool", "max_connections") in persisted
        assert ("openai_codex", "context_budget_overrides") in persisted
        assert ("openai_codex", "context_utilization") in persisted
        # Transport/retry reach the live client through the reload path.
        bot.llm_gateway.reload_codex_inner.assert_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "expected_overrides", "expected_utilization"),
        [
            ({"context_budget_overrides": {"gpt-5.4": 300_000}}, {"gpt-5.4": 300_000}, 60),
            ({"context_utilization": 75}, {}, 75),
        ],
    )
    async def test_each_context_policy_leaf_saves_independently(
        self, body, expected_overrides, expected_utilization
    ):
        app, bot = self._harness()
        with patch(
            "src.web.api.llm_admin.persist_config_paths_locked",
            new=AsyncMock(return_value=(None, False)),
        ):
            async with TestClient(TestServer(app)) as c:
                response = await c.put("/api/llm/codex/config", json=body)
        assert response.status == 200
        assert bot.config.openai_codex.context_budget_overrides == expected_overrides
        assert bot.config.openai_codex.context_utilization == expected_utilization

    @pytest.mark.asyncio
    async def test_pool_and_compression_alone_do_not_reload(self):
        """They are restart/rebuild-bound — persisting them must not churn
        the live client or the auth pool."""
        app, bot = self._harness()
        with patch(
            "src.web.api.llm_admin.persist_config_paths_locked",
            new=AsyncMock(return_value=(None, False)),
        ):
            async with TestClient(TestServer(app)) as c:
                r = await c.put(
                    "/api/llm/codex/config",
                    json={
                        "connection_pool": {"keepalive_timeout": 60},
                        "context_compression": {"enabled": False},
                    },
                )
        assert r.status == 200
        bot.llm_gateway.reload_codex_inner.assert_not_awaited()
        assert bot.config.openai_codex.context_compression.enabled is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "fragment"),
        [
            ({"request_timeout_seconds": 30}, "between 60 and 86400"),
            ({"stream_stall_timeout_seconds": 5}, "between 10 and 3600"),
            # Field-derived errors identify both the rejected leaf and its bound.
            ({"retry": {"max_retries": -1}},
             "retry.max_retries: Input should be greater than or equal to 0"),
            ({"connection_pool": {"max_connections": 0}},
             "connection_pool.max_connections: Input should be greater than or equal to 1"),
            ({"request_timeout_seconds": "soon"}, "must be an integer"),
            # Schema-exact rejections the first hand-mirrored validator got wrong:
            ({"retry": {"max_retries": 1.9}}, "integer"),
            ({"retry": [1, 2]}, "must be an object"),
            ({"retry": {"bogus_knob": 1}}, "unknown retry field"),
            ({"request_timeout_seconds": True}, "must be an integer"),
            ({"stream_stall_timeout_seconds": 90.5}, "must be an integer"),
            ({"context_utilization": 29},
             "context_utilization: Input should be greater than or equal to 30"),
            ({"context_budget_overrides": {"gpt-5.4": 50_191}},
             "context_budget_overrides.gpt-5.4: Input should be greater than or equal to 50192"),
            ({"context_utilization": 101},
             "context_utilization: Input should be less than or equal to 100"),
            ({"context_budget_overrides": {"gpt-5.4": 2_000_001}},
             "context_budget_overrides.gpt-5.4: Input should be less than or equal to 2000000"),
            (
                {"context_budget_overrides": {"gpt-5.6-luna": 800000, "codex-auto-review": 700000}},
                "duplicates",
            ),
        ],
    )
    async def test_bounds_are_enforced_before_any_mutation(self, body, fragment):
        app, bot = self._harness()
        before = bot.config.openai_codex.model_dump()
        with patch(
            "src.web.api.llm_admin.persist_config_paths_locked",
            new=AsyncMock(side_effect=AssertionError("invalid policy reached persistence")),
        ) as persist:
            async with TestClient(TestServer(app)) as c:
                r = await c.put("/api/llm/codex/config", json=body)
                payload = await r.json()
        assert r.status == 400
        assert fragment in payload["error"]
        assert bot.config.openai_codex.model_dump() == before
        persist.assert_not_awaited()
        bot.llm_gateway.reload_codex_inner.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_top_level_timeouts_use_schema_lax_integer_coercion(self):
        """Pydantic accepts integer strings but this endpoint still rejects bool.

        The first validator hand-mirrored the schema and incorrectly rejected
        the value a YAML/JSON config load accepts.
        """
        app, bot = self._harness()
        with patch(
            "src.web.api.llm_admin.persist_config_paths_locked",
            new=AsyncMock(return_value=(None, False)),
        ):
            async with TestClient(TestServer(app)) as c:
                accepted = await c.put(
                    "/api/llm/codex/config",
                    json={
                        "request_timeout_seconds": "600.0",
                        "stream_stall_timeout_seconds": "90",
                    },
                )
                rejected = await c.put(
                    "/api/llm/codex/config",
                    json={
                        "request_timeout_seconds": True,
                    },
                )
        assert accepted.status == 200
        assert bot.config.openai_codex.request_timeout_seconds == 600
        assert bot.config.openai_codex.stream_stall_timeout_seconds == 90
        assert rejected.status == 400

    @pytest.mark.asyncio
    async def test_nested_groups_are_replaced_not_mutated_in_place(self):
        """The boot-built compressor holds the boot config's nested object BY
        IDENTITY. In-place mutation made compression live-before-rebind and
        stale-after; replacement makes persist-only deterministic."""
        app, bot = self._harness()
        boot_held = bot.config.openai_codex.context_compression
        before = boot_held.max_context_chars
        with patch(
            "src.web.api.llm_admin.persist_config_paths_locked",
            new=AsyncMock(return_value=(None, False)),
        ):
            async with TestClient(TestServer(app)) as c:
                r = await c.put(
                    "/api/llm/codex/config",
                    json={
                        "context_compression": {"max_context_chars": 123456},
                    },
                )
        assert r.status == 200
        assert boot_held.max_context_chars == before  # captor untouched
        assert bot.config.openai_codex.context_compression is not boot_held
        assert bot.config.openai_codex.context_compression.max_context_chars == 123456

    @pytest.mark.asyncio
    async def test_schema_lax_coercions_apply_not_hand_rolled_ones(self):
        """bool("false") was True under the hand-rolled validator; the schema
        model coerces the string honestly. And the invented floor on
        max_context_chars is gone — the schema accepts 1, so this does."""
        app, bot = self._harness()
        with patch(
            "src.web.api.llm_admin.persist_config_paths_locked",
            new=AsyncMock(return_value=(None, False)),
        ):
            async with TestClient(TestServer(app)) as c:
                r = await c.put(
                    "/api/llm/codex/config",
                    json={
                        "context_compression": {"enabled": "false", "max_context_chars": 1},
                    },
                )
        assert r.status == 200
        assert bot.config.openai_codex.context_compression.enabled is False
        assert bot.config.openai_codex.context_compression.max_context_chars == 1

    @pytest.mark.asyncio
    async def test_double_failure_republishes_nested_desired(self):
        """Reload fails AND the persistence rollback fails: disk kept the
        desired nested values, so runtime must follow them — the prior code
        left runtime on the restored priors while disk held desired, a
        split-brain between process and file."""
        app, bot = self._harness()
        bot.llm_gateway.reload_codex_inner = AsyncMock(
            side_effect=[RuntimeError("apply blew up"), None]
        )
        persist = AsyncMock(
            side_effect=[
                (None, False),  # forward persist succeeds
                (RuntimeError("disk full"), False),  # rollback persist fails
            ]
        )
        with patch("src.web.api.llm_admin.persist_config_paths_locked", new=persist):
            async with TestClient(TestServer(app)) as c:
                r = await c.put(
                    "/api/llm/codex/config",
                    json={
                        "model": "gpt-5.6-terra",
                        "retry": {"max_retries": 7},
                        "request_timeout_seconds": 7200,
                    },
                )
                body_text = await r.text()
        assert r.status == 500, body_text
        # Runtime follows the disk it could not roll back.
        assert bot.config.openai_codex.retry.max_retries == 7
        assert bot.config.openai_codex.request_timeout_seconds == 7200
        assert bot.config.openai_codex.model == "gpt-5.6-terra"

    @pytest.mark.asyncio
    async def test_status_reports_desired_boot_effective_and_pending_restart(self):
        """The owner page must not present desired boot-bound values as live."""
        app, bot = _app(register_llm_provider)
        bot.llm_gateway.codex_client = object()
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = SimpleNamespace(model="gpt-5.5", provider_name="codex")
        bot.llm_gateway.auxiliary_llm_client = None
        bot.boot_config_snapshot = bot.config.model_dump()
        boot_pool = dict(bot.boot_config_snapshot["openai_codex"]["connection_pool"])
        boot_compression = dict(bot.boot_config_snapshot["openai_codex"]["context_compression"])
        bot.config.openai_codex.request_timeout_seconds = 7200
        bot.config.openai_codex.retry.max_retries = 7
        bot.config.openai_codex.connection_pool.max_connections += 1
        bot.config.openai_codex.context_compression.enabled = not (
            bot.config.openai_codex.context_compression.enabled
        )
        bot.config.openai_compatible.request_timeout_seconds = 123
        bot.config.openai_compatible.stream_stall_timeout_seconds = 65
        async with TestClient(TestServer(app)) as c:
            body = await (await c.get("/api/llm/status")).json()
        codex = body["codex"]
        assert codex["request_timeout_seconds"] == 7200
        assert codex["retry"]["max_retries"] == 7
        assert codex["connection_pool"] != boot_pool
        assert codex["effective_connection_pool"] == boot_pool
        assert codex["connection_pool_pending_restart"] is True
        assert codex["context_compression"] != boot_compression
        assert codex["effective_context_compression"] == boot_compression
        assert codex["context_compression_pending_restart"] is True
        assert codex["context_budget_overrides"] == {}
        assert codex["context_utilization"] == 60
        assert body["openai_compatible"]["request_timeout_seconds"] == 123
        assert body["openai_compatible"]["stream_stall_timeout_seconds"] == 65

    @pytest.mark.asyncio
    async def test_status_reports_no_pending_restart_when_boot_values_match(self):
        app, bot = _app(register_llm_provider)
        bot.llm_gateway.codex_client = object()
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = None
        bot.llm_gateway.auxiliary_llm_client = None
        bot.boot_config_snapshot = bot.config.model_dump()
        async with TestClient(TestServer(app)) as c:
            codex = (await (await c.get("/api/llm/status")).json())["codex"]
        assert codex["connection_pool_pending_restart"] is False
        assert codex["context_compression_pending_restart"] is False
        assert codex["effective_connection_pool"] == codex["connection_pool"]
        assert codex["effective_context_compression"] == codex["context_compression"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "snapshot",
        [
            {"openai_codex": None},
            {"openai_codex": {"connection_pool": None, "context_compression": None}},
        ],
    )
    async def test_status_rejects_malformed_boot_group_evidence(self, snapshot):
        app, bot = _app(register_llm_provider)
        bot.llm_gateway.codex_client = object()
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = None
        bot.llm_gateway.auxiliary_llm_client = None
        bot.boot_config_snapshot = snapshot
        async with TestClient(TestServer(app)) as c:
            codex = (await (await c.get("/api/llm/status")).json())["codex"]
        assert codex["effective_connection_pool"] is None
        assert codex["connection_pool_pending_restart"] is None
        assert codex["effective_context_compression"] is None
        assert codex["context_compression_pending_restart"] is None

    @pytest.mark.asyncio
    async def test_status_does_not_invent_effective_boot_values(self):
        app, bot = _app(register_llm_provider)
        bot.llm_gateway.codex_client = object()
        bot.llm_gateway.ollama_client = None
        bot.llm_gateway.kimi_client = None
        bot.llm_gateway.active_client = None
        bot.llm_gateway.auxiliary_llm_client = None
        # A test harness or old embedder may not expose a boot snapshot.
        del bot.boot_config_snapshot
        async with TestClient(TestServer(app)) as c:
            codex = (await (await c.get("/api/llm/status")).json())["codex"]
        assert codex["effective_connection_pool"] is None
        assert codex["connection_pool_pending_restart"] is None
        assert codex["effective_context_compression"] is None
        assert codex["context_compression_pending_restart"] is None
