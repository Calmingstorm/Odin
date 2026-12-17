"""Saved agent choices through the served catalogue, spawn boundary and request plan."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.config.schema import Config
from src.llm.openai_compatible import OpenAICompatibleClient
from src.tools import get_tool_definitions
from src.tools.agent_tool_policy import apply_agent_axis_policy, apply_agent_limits
from tests.test_llm_gateway import _gw
from tests.test_native_agents_tasks import _message, _tools

MAIN = "gpt-6.3-astra"
MODELS = [MAIN, "gpt-6.2-sol", "gpt-6-luna"]


def _config(model, *, effort="auto", entries=(), thinking=None, compatible=None):
    return Config.model_validate({
        "discord": {"token": "test"},
        "llm_provider": {"model": MAIN},
        "openai_codex": {
            "enabled": True, "model": MAIN, "reasoning_effort": "xhigh",
            "agent_reasoning_effort": effort,
        },
        "agents": {
            "model": model, "max_concurrent_agents": 8,
            "auto_model_allowlist": list(entries), "thinking_mode": thinking,
        },
        "openai_compatible": compatible or {"enabled": True},
    })


def _served_spawn(cfg):
    defs = apply_agent_axis_policy(get_tool_definitions(), cfg)
    return next(t for t in apply_agent_limits(defs, cfg) if t["name"] == "spawn_agent")


def _handler(cfg, compatible=None):
    codex = SimpleNamespace(model=MAIN, reasoning_effort="xhigh")
    gateway = _gw(cfg, codex=codex, kimi=compatible)
    tools = _tools(get_config=lambda: cfg, llm_gateway=gateway)
    tools._agent_manager.spawn.return_value = "admitted"
    tools._agent_manager._agents = {}
    return tools


async def _spawn(tools, **overrides):
    result = await tools._handle_spawn_agent(
        _message(), {"label": "task", "goal": "test", **overrides}
    )
    assert "spawned" in result, result
    return tools._agent_manager.spawn.call_args.kwargs


async def test_codex_auto_entries_keep_served_catalogue_and_request_policy():
    entries = [{"model": m, "reasoning_effort": "auto"} for m in MODELS]
    cfg = _config("auto", entries=entries)
    tool = _served_spawn(cfg)
    assert tool["input_schema"]["properties"]["model"]["enum"] == MODELS
    encoded = json.dumps(tool, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(encoded).hexdigest() == (
        "0d78cb5f8787e976b7acc606ec5c70f1ec0b9f86c176b512b6be647b0ed3ecdf"
    )
    tools = _handler(cfg)
    for model in MODELS:
        for overrides, expected in [({}, "xhigh"), ({"reasoning_effort": "low"}, "low")]:
            spawn = await _spawn(tools, model=model, **overrides)
            plan = spawn["generation_plan_provider"]()
            assert (plan["model"], plan["effort"], plan["thinking_mode"]) == (model, expected, None)


@pytest.mark.parametrize("axis", [MAIN, None, "auto"])
async def test_saved_thinking_is_dormant_on_codex_and_survives_switch_back(axis):
    cfg = _config(axis, thinking="enabled", entries=[MAIN])
    tools = _handler(cfg, SimpleNamespace(provider_name="compat", model="deepseek-v4-flash"))
    overrides = {"model": MAIN} if axis == "auto" else {}
    spawn = await _spawn(tools, **overrides)
    assert spawn["thinking_mode_override"] is None
    assert spawn["generation_plan_provider"]()["thinking_mode"] is None
    assert cfg.agents.thinking_mode == "enabled"
    cfg.agents.model = "compat:deepseek-v4-flash"
    spawn = await _spawn(tools)
    assert spawn["generation_plan_provider"]()["thinking_mode"] == "enabled"


@pytest.mark.parametrize("axis", [MAIN, None])
async def test_dormant_allowlist_effort_only_applies_again_in_auto(axis):
    entries = [{"model": MAIN, "reasoning_effort": "low"}]
    cfg = _config(axis, entries=entries, effort="max")
    tools = _handler(cfg)
    assert "reasoning_effort" not in _served_spawn(cfg)["input_schema"]["properties"]
    spawn = await _spawn(tools)
    assert spawn["generation_plan_provider"]()["effort"] == "max"
    cfg.agents.model = "auto"
    spawn = await _spawn(tools, model=MAIN)
    assert spawn["generation_plan_provider"]()["effort"] == "low"


async def test_saved_thinking_is_not_applied_to_a_capabilityless_endpoint():
    cfg = _config("compat:plain", thinking="adaptive", compatible={
        "enabled": True, "preset": "custom", "reasoning_dialect": "none",
        "model_profiles": {"plain": {
            "total_window_tokens": 200_000, "max_output_tokens": 16_000,
        }},
    })
    tools = _handler(cfg, SimpleNamespace(provider_name="compat", model="plain"))
    spawn = await _spawn(tools)
    plan = spawn["generation_plan_provider"]()
    assert plan["thinking_mode"] is None and not plan["reasoning_capable"]
    assert cfg.agents.thinking_mode == "adaptive"


def _openrouter_config(**kwargs):
    return _config("compat:vendor/model", effort="high", compatible={
        "enabled": True, "model": "vendor/model", "preset": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "openrouter": {"reasoning_effort": "medium"},
        "model_profiles": {"vendor/model": {
            "total_window_tokens": 200_000, "max_output_tokens": 16_000,
            "supports_reasoning": True, "supported_efforts": ["low", "medium", "high"],
        }},
    }, **kwargs)


@pytest.mark.parametrize("thinking", [None, "enabled"])
async def test_fixed_compatible_effort_reaches_generation_and_wire(thinking):
    cfg = _openrouter_config(thinking=thinking)
    endpoint = cfg.openai_compatible
    client = OpenAICompatibleClient(
        "test", model=endpoint.model, provider_name="compat", base_url=endpoint.base_url,
        reasoning_dialect=endpoint.reasoning_dialect, openrouter_routing=endpoint.openrouter,
    )
    client._request_with_retry = AsyncMock(return_value={
        "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
    })
    spawn = await _spawn(_handler(cfg, client))
    plan = spawn["generation_plan_provider"]()
    await spawn["iteration_callback"]([], "system", [], generation_state={"plan": plan})
    body = client._request_with_retry.call_args.args[0]
    assert body["reasoning"] == {"enabled": True, "effort": "high"}
    assert plan["effort"] == "high" and plan["thinking_mode"] is None
    assert "thinking_mode" not in body and "thinking" not in body


async def test_fixed_compatible_effort_is_not_delegated_to_spawner():
    cfg = _openrouter_config()
    tools = _handler(cfg, SimpleNamespace(provider_name="compat", model="vendor/model"))
    result = await tools._handle_spawn_agent(
        _message(), {"label": "task", "goal": "test", "reasoning_effort": "low"}
    )
    assert "reasoning_effort is not accepted" in result
    tools._agent_manager.spawn.assert_not_called()
    tool = _served_spawn(cfg)
    assert "reasoning_effort" not in tool["input_schema"]["properties"]
    assert "reasoning_effort" not in tool["description"]
    cfg.openai_codex.agent_reasoning_effort = "auto"
    props = _served_spawn(cfg)["input_schema"]["properties"]
    assert props["reasoning_effort"]["enum"] == ["low", "medium", "high"]
    spawn = await _spawn(tools, reasoning_effort="low")
    assert spawn["generation_plan_provider"]()["effort"] == "low"
