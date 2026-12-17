"""Endpoint saves must agree with the next startup, even while disabled (#811)."""

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from src.config import schema
from src.llm.compatible_presets import HOSTED_PROVIDER_PRESETS
from src.reasoning import compatible_reasoning_dialect
from src.web.api.llm_admin import register_provider_config
from tests.test_web_api_llm_admin import _app, _gw


def _endpoint(preset):
    return {"preset": preset, "base_url": HOSTED_PROVIDER_PRESETS[preset]["base_url"]}


def _setup(tmp_path, monkeypatch, endpoint, **sections):
    app, bot = _app(register_provider_config)
    path = tmp_path / "config.yml"
    data = {"discord": {"token": "fixture"}, "openai_compatible": endpoint, **sections}
    path.write_text(yaml.safe_dump(data))
    monkeypatch.setattr(schema, "_ACTIVE_CONFIG_PATH", path)
    bot.config = schema.Config.model_validate(data)
    return path, bot, _gw(bot), TestClient(TestServer(app))


@pytest.mark.asyncio
@pytest.mark.parametrize("old,new,dialect", [
    ("deepseek", "dashscope", "qwen_legacy"),
    ("deepseek", "openrouter", "openrouter_reasoning"),
    ("openrouter", "deepseek", "thinking_type"),
])
@pytest.mark.parametrize("url_only", [False, True])
async def test_switch_applies_normalized_preset_and_endpoint(
    tmp_path, monkeypatch, old, new, dialect, url_only
):
    path, bot, gateway, client = _setup(tmp_path, monkeypatch, _endpoint(old))
    request = _endpoint(new)
    if url_only:
        request.pop("preset")
    request["base_url"] += "/"
    async with client:
        response = await client.put("/api/openai-compatible/config", json=request)
        assert response.status == 200, await response.text()
    live = bot.config.openai_compatible
    assert live.preset == new
    assert compatible_reasoning_dialect(live) == dialect
    assert live.base_url == _endpoint(new)["base_url"]
    assert live == schema.Config.model_validate(yaml.safe_load(path.read_text())).openai_compatible
    gateway.reload_openai_compatible_inner.assert_awaited_once()


@pytest.mark.asyncio
async def test_incompatible_allowlist_refused_before_persist_or_reload(tmp_path, monkeypatch):
    entry = {"model": "compat:deepseek-v4-flash", "thinking_mode": "enabled"}
    path, bot, gateway, client = _setup(
        tmp_path, monkeypatch, _endpoint("deepseek"), agents={"auto_model_allowlist": [entry]}
    )
    before = path.read_bytes()
    async with client:
        response = await client.put("/api/openai-compatible/config", json={
            "base_url": _endpoint("openrouter")["base_url"], "enabled": False,
        })
        assert response.status == 400
        message = (await response.json())["error"]
        assert entry["model"] in message
        assert "thinking_mode" in message and "reasoning_effort" in message
        assert "fixture" not in message
    assert path.read_bytes() == before
    assert bot.config.openai_compatible.preset == "deepseek"
    gateway.reload_openai_compatible_inner.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_probe_restores_old_dialect(tmp_path, monkeypatch):
    endpoint = dict(_endpoint("deepseek"), enabled=True, reasoning_dialect="none")
    path, bot, gateway, client = _setup(tmp_path, monkeypatch, endpoint)
    seen = []

    async def failed_probe():
        seen.append(compatible_reasoning_dialect(bot.config.openai_compatible))
        return {"reason": "probe failed"}

    gateway.reload_openai_compatible_inner.side_effect = failed_probe
    async with client:
        response = await client.put("/api/openai-compatible/config", json=_endpoint("openrouter"))
        assert response.status == 500
    assert seen == ["openrouter_reasoning"]
    assert bot.config.openai_compatible.reasoning_dialect == "none"
    assert schema.Config.model_validate(yaml.safe_load(path.read_text())) == bot.config
