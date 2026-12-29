"""What a successful save publishes must match startup's interpretation (#828)."""

from pathlib import Path

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from src.config import persistence, schema
from src.notifications.outbound_webhooks import OutboundWebhookDispatcher
from src.web.api.agents_loops import register_agents
from src.web.api.config_admin import register_discord_config, register_personality
from src.web.api.integrations import register_mcp_servers, register_outbound_webhooks
from src.web.api.llm_admin import (
    register_ollama_admin,
    register_openai_compatible_admin,
    register_provider_config,
)
from tests.test_web_api_config_admin import _app
from tests.test_web_api_llm_admin import _gw

TEMPLATE = Path(__file__).resolve().parents[1] / "config.yml"
MINIMAL = "discord: {token: 'fixture'}\n"


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    from src.llm import system_prompt

    monkeypatch.setattr(system_prompt, "_USER_PRESETS", {})
    path = tmp_path / "config.yml"
    path.write_text(MINIMAL)
    monkeypatch.setattr(schema, "_ACTIVE_CONFIG_PATH", path)
    monkeypatch.setattr(schema, "_LAUNCH_CONFIG_PATH", path)
    monkeypatch.delenv("ODIN_828_ABSENT", raising=False)
    return path


def _preview(path):
    raw = schema._substitute_config_env_vars(path.read_text())
    return schema.Config.model_validate(yaml.safe_load(raw), context={"startup": True})


@pytest.mark.asyncio
@pytest.mark.parametrize("register, method, route, payload, error", [
    (register_discord_config, "PUT", "/api/config",
     {"timezone": "${ODIN_828_ABSENT}"}, "Unset environment variable"),
    (register_discord_config, "PUT", "/api/config",
     {"logging": {"level": "${ODIN_828_LEVEL}"}}, "Invalid substituted config"),
    # Even a resolvable placeholder must not rename a mapping key.
    (register_discord_config, "PUT", "/api/config",
     {"tools": {"tool_timeouts": {"${ODIN_828_ABSENT:-example}": 60}}},
     "Unset environment variable"),
    (register_personality, "PUT", "/api/personality",
     {"custom_name": "${ODIN_828_ABSENT}"}, "Unset environment variable"),
    (register_personality, "POST", "/api/personality/presets",
     {"name": "local", "identity": "${ODIN_828_ABSENT}"}, "Invalid preset"),
    (register_agents, "PUT", "/api/agents/model",
     {"model": "${ODIN_828_ABSENT}"}, "Invalid substituted policy"),
    (register_mcp_servers, "POST", "/api/mcp/servers",
     {"name": "local", "command": "example", "env_set": {"KEY": "${ODIN_828_ABSENT}"}},
     "Invalid substituted server config"),
    (register_ollama_admin, "POST", "/api/ollama/model",
     {"model": "${ODIN_828_ABSENT}"}, "Unset environment variable"),
    (register_openai_compatible_admin, "POST", "/api/openai-compatible/model",
     {"model": "${ODIN_828_ABSENT}"}, "Unset environment variable"),
])
async def test_invalid_substitution_rejects_save(
    config_path, monkeypatch, register, method, route, payload, error
):
    monkeypatch.setenv("ODIN_828_LEVEL", "private-invalid-level")
    app, bot = _app(register)
    bot.config = _preview(config_path)
    async with TestClient(TestServer(app)) as client:
        response = await client.request(method, route, json=payload)
        assert response.status == 400, await response.text()
        assert await response.json() == {"error": error}
    assert config_path.read_text() == MINIMAL
    assert bot.config == _preview(config_path)


@pytest.mark.asyncio
async def test_deduplicated_allowlist_cannot_drop_nested_placeholder(config_path):
    app, bot = _app(register_agents)
    bot.config = _preview(config_path)
    async with TestClient(TestServer(app)) as client:
        response = await client.put("/api/agents/model", json={
            "auto_model_allowlist": ["gpt-5.6-sol", {"model": "${ODIN_828_ABSENT:-gpt-5.6-sol}"}],
        })
        assert response.status == 400, await response.text()
        assert await response.json() == {"error": "Invalid substituted policy"}
    assert config_path.read_text() == MINIMAL
    assert bot.config == _preview(config_path)


@pytest.mark.asyncio
async def test_deduplicated_literal_allowlist_saves_only_validated_entries(config_path):
    app, bot = _app(register_agents)
    bot.config = _preview(config_path)
    async with TestClient(TestServer(app)) as client:
        response = await client.put("/api/agents/model", json={
            "auto_model_allowlist": ["gpt-5.6-sol", {"model": "gpt-5.6-sol"}],
        })
        assert response.status == 200, await response.text()
        assert (await response.json())["auto_model_allowlist"] == ["gpt-5.6-sol"]
    stored = yaml.safe_load(config_path.read_text())["agents"]
    assert stored["auto_model_allowlist"] == ["gpt-5.6-sol"]
    assert bot.config == _preview(config_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("template", [False, True])
async def test_known_substitutions_in_generic_save(config_path, monkeypatch, template):
    monkeypatch.setenv("ODIN_828_LABEL", "Harbor")
    monkeypatch.setenv("ODIN_828_TOKEN", "fixture-secret")
    if template:
        config_path.write_text(TEMPLATE.read_text())
    else:
        config_path.write_text('discord: {token: "${ODIN_828_TOKEN}"}\n')
    app, bot = _app(register_discord_config)
    bot.config = _preview(config_path)
    async with TestClient(TestServer(app)) as client:
        response = await client.put("/api/config", json={
            "personality": {"custom_name": "${ODIN_828_LABEL} office"},
            "timezone": "${ODIN_828_ABSENT:-Europe/Oslo}",
            "discord": {"channels": ["${ODIN_828_ABSENT:-off}"]},
        })
        assert response.status == 200, await response.text()
        assert (await response.json())["timezone"] == "Europe/Oslo"
    assert bot.config.personality.custom_name == "Harbor office"
    assert bot.config.discord.channels == ["off"]
    assert bot.config == _preview(config_path)
    text = config_path.read_text()
    assert "${ODIN_828_LABEL}" in text and "${ODIN_828_ABSENT:-off}" in text
    assert "fixture-secret" not in text
    assert not list(config_path.parent.glob("*migration*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("updates", [
    {"deepseek-v4-flash": {"max_output_tokens": 2000}},
    {"deepseek-v4-flash": {"$delete": True}},
    {"local": {"total_window_tokens": 8000, "max_output_tokens": 2000}},
])
async def test_partial_implicit_profile_map_keeps_the_rest(config_path, updates):
    app, bot = _app(register_discord_config)
    bot.config = _preview(config_path)
    async with TestClient(TestServer(app)) as client:
        response = await client.put("/api/config", json={"openai_compatible": {
            "model_profiles": updates,
        }})
        assert response.status == 200, await response.text()
    expected = bot.config.openai_compatible.model_profiles
    assert "deepseek-v4-pro" in expected
    assert _preview(config_path).openai_compatible.model_profiles == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [600_000, {"$delete": True}])
async def test_canonical_budget_edit_finds_existing_alias(config_path, value):
    config_path.write_text(MINIMAL + "openai_codex:\n  context_budget_overrides:\n"
                           "    codex-auto-review: 500000 # prior override\n")
    app, bot = _app(register_discord_config)
    bot.config = _preview(config_path)
    async with TestClient(TestServer(app)) as client:
        response = await client.put("/api/config", json={"openai_codex": {
            "context_budget_overrides": {"gpt-5.6-luna": value},
        }})
        assert response.status == 200, await response.text()
    expected = {} if isinstance(value, dict) else {"gpt-5.6-luna": value}
    assert bot.config.openai_codex.context_budget_overrides == expected
    assert _preview(config_path).openai_codex.context_budget_overrides == expected


@pytest.mark.parametrize("value", ["off", "", "no", "1:30"])
def test_new_string_placeholder_round_trips_in_block_mapping(config_path, value):
    placeholder = "${ODIN_828_ABSENT:-" + value + "}"
    persistence.patch_config_paths([(("personality", "custom_name"), placeholder)])
    assert placeholder in config_path.read_text()
    assert _preview(config_path).personality.custom_name == value


def test_required_unset_substitution_cannot_commit(config_path):
    original = MINIMAL + 'personality:\n  custom_name: "before"\n'
    config_path.write_text(original)
    with pytest.raises(persistence.ConfigPersistError):
        persistence.patch_config_paths([(("personality", "custom_name"), "${ODIN_828_ABSENT}")])
    assert config_path.read_text() == original


@pytest.mark.parametrize("value", [r"prefix\nword", "two\n  lines"])
def test_quoted_substitution_commits_exact_text(config_path, monkeypatch, value):
    monkeypatch.setenv("ODIN_828_ABSENT", value)
    config_path.write_text(MINIMAL + 'personality:\n  custom_name: "before"\n')
    persistence.patch_config_paths([(("personality", "custom_name"), "${ODIN_828_ABSENT}")])
    assert _preview(config_path).personality.custom_name == value


def test_real_candidate_is_validated_before_rename_without_loader_side_effects(
    config_path, monkeypatch, tmp_path
):
    monkeypatch.setenv("ODIN_828_TOKEN", "private-fixture-value")
    other = tmp_path / "other.yml"
    original = 'discord: {token: "${ODIN_828_TOKEN}"}\n# ${ODIN_828_ABSENT}\n'
    other.write_text(original)
    with pytest.raises(persistence.ConfigPersistError) as error:
        persistence.patch_config_paths([
            (("openai_compatible", "model_profiles", "broken", "max_output_tokens"), 100),
        ], path=other)
    assert "private-fixture-value" not in str(error.value)
    assert other.read_text() == original
    assert schema.active_config_path() == schema.active_config_launch_path() == config_path
    assert set(tmp_path.iterdir()) == {config_path, other}


@pytest.mark.asyncio
async def test_personality_and_provider_use_resolved_settings(config_path, monkeypatch):
    monkeypatch.setenv("ODIN_828_VALUE", "fixture-value")
    app, bot = _app(register_personality, register_provider_config)
    bot.config = _preview(config_path)
    _gw(bot)
    async with TestClient(TestServer(app)) as client:
        for route, key in (("/api/personality", "custom_name"),
                           ("/api/openai-compatible/config", "api_key"),
                           ("/api/llm/ollama/config", "api_key")):
            response = await client.put(route, json={key: "${ODIN_828_VALUE}"})
            assert response.status == 200, await response.text()
    assert bot.config == _preview(config_path)
    assert config_path.read_text().count("${ODIN_828_VALUE}") == 3
    assert "fixture-value" not in config_path.read_text()


@pytest.mark.asyncio
async def test_webhook_dispatcher_and_config_adopt_known_values(config_path, monkeypatch):
    monkeypatch.setenv("ODIN_828_SIGNING", "fixture-signing-value")
    app, bot = _app(register_outbound_webhooks)
    bot.config = _preview(config_path)
    bot.outbound_webhook_dispatcher = dispatcher = OutboundWebhookDispatcher()
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/api/outbound-webhooks", json={
            "url": "https://example.invalid/hook", "secret": "${ODIN_828_SIGNING}",
            "name": "${ODIN_828_ABSENT:-office}",
        })
        assert response.status == 201, await response.text()
        assert "fixture-signing-value" not in await response.text()
        ident = (await response.json())["id"]
        assert dispatcher.get(ident).secret == "fixture-signing-value"
        response = await client.put(f"/api/outbound-webhooks/{ident}", json={
            "name": "${ODIN_828_ABSENT:-off}",
        })
        assert response.status == 200, await response.text()
    assert dispatcher.get(ident).name == "off"
    assert bot.config == _preview(config_path)
    assert "${ODIN_828_SIGNING}" in config_path.read_text()
    assert "fixture-signing-value" not in config_path.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/api/agents/model", "/api/config"])
async def test_renamed_hint_key_preserves_placeholder(config_path, monkeypatch, route):
    monkeypatch.setenv("PR_NAME", "private-fixture-hint")
    app, bot = _app(register_agents, register_discord_config)
    bot.config = _preview(config_path)
    policy = {"model_selection_hints": {"compat: deepseek-v4-flash": "${PR_NAME}"}}
    async with TestClient(TestServer(app)) as client:
        payload = {"agents": policy} if route == "/api/config" else policy
        response = await client.put(route, json=payload)
        assert response.status == 200, await response.text()
    text = config_path.read_text()
    assert "private-fixture-hint" not in text
    assert yaml.safe_load(text)["agents"]["model_selection_hints"] == {
        "compat:deepseek-v4-flash": "${PR_NAME}",
    }
    assert bot.config.agents.model_selection_hints == {
        "compat:deepseek-v4-flash": "private-fixture-hint",
    }
    assert bot.config == _preview(config_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/api/config", "/api/openai-compatible/config"])
async def test_repeated_openrouter_saves_allow_unrelated_setting(config_path, route):
    # General settings patches leaves; the WebUI's advanced panel saves the whole block.
    config_path.write_text(
        MINIMAL + "openai_compatible:\n  base_url: https://openrouter.ai/api/v1\n"
    )
    app, bot = _app(register_provider_config, register_discord_config)
    bot.config = _preview(config_path)
    _gw(bot)
    async with TestClient(TestServer(app)) as client:
        for effort in ("high", "low"):
            options = bot.config.openai_compatible.openrouter.model_dump()
            options["reasoning_effort"] = effort
            endpoint = {"openrouter": options}
            payload = {"openai_compatible": endpoint} if route == "/api/config" else endpoint
            response = await client.put(route, json=payload)
            assert response.status == 200, await response.text()
            if effort == "high":
                assert "sort:\n    data_collection:\n" in config_path.read_text()
        response = await client.put("/api/config", json={"timezone": "Europe/Paris"})
        assert response.status == 200, await response.text()

    saved, _ = persistence._load_document(config_path)
    assert saved["openai_compatible"]["openrouter"]["reasoning_effort"] == "low"
    assert saved["timezone"] == "Europe/Paris"
    assert bot.config == _preview(config_path)


@pytest.mark.asyncio
async def test_edit_model_profile_with_blank_selection_hint(config_path):
    config_path.write_text(MINIMAL + "openai_compatible:\n  base_url: http://localhost:8000/v1\n")
    app, bot = _app(register_provider_config)
    bot.config = _preview(config_path)
    _gw(bot)
    async with TestClient(TestServer(app)) as client:
        for limit in (2000, 3000):
            profile = {"total_window_tokens": 8000, "max_output_tokens": limit}
            response = await client.put(
                "/api/openai-compatible/config", json={"model_profiles": {"local": profile}}
            )
            assert response.status == 200, await response.text()
            assert "selection_hint:\n" in config_path.read_text()

    saved, _ = persistence._load_document(config_path)
    model = saved["openai_compatible"]["model_profiles"]["local"]
    assert model["max_output_tokens"] == 3000
    assert model["selection_hint"] is None
    assert bot.config == _preview(config_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/api/openai-compatible/config", "/api/config"])
async def test_renamed_pin_key_preserves_placeholder(config_path, monkeypatch, route):
    monkeypatch.setenv("PR_PIN", "private-fixture-pin")
    app, bot = _app(register_provider_config, register_discord_config)
    bot.config = _preview(config_path)
    _gw(bot)
    endpoint = {"openrouter": {"model_pins": {" vendor/model ": "${PR_PIN}"}}}
    async with TestClient(TestServer(app)) as client:
        payload = {"openai_compatible": endpoint} if route == "/api/config" else endpoint
        response = await client.put(route, json=payload)
        assert response.status == 200, await response.text()
    text = config_path.read_text()
    assert "private-fixture-pin" not in text
    assert yaml.safe_load(text)["openai_compatible"]["openrouter"]["model_pins"] == {
        "vendor/model": "${PR_PIN}",
    }
    assert bot.config.openai_compatible.openrouter.model_pins == {
        "vendor/model": "private-fixture-pin",
    }
    assert bot.config == _preview(config_path)


@pytest.mark.asyncio
async def test_agent_and_codex_models_use_known_substitution(config_path, monkeypatch):
    monkeypatch.setenv("ODIN_828_MODEL", "gpt-5.6-sol")
    app, bot = _app(register_provider_config, register_agents)
    bot.config = _preview(config_path)
    _gw(bot)
    async with TestClient(TestServer(app)) as client:
        for route in ("/api/llm/codex/config", "/api/agents/model"):
            response = await client.put(route, json={"model": "${ODIN_828_MODEL}"})
            assert response.status == 200, await response.text()
            assert (await response.json())["model"] == "gpt-5.6-sol"
    assert config_path.read_text().count("${ODIN_828_MODEL}") == 2
    restarted = _preview(config_path)
    assert restarted.openai_codex == bot.config.openai_codex
    assert restarted.agents == bot.config.agents


@pytest.mark.asyncio
async def test_effective_webhook_name_cannot_change_in_yaml(config_path, monkeypatch):
    monkeypatch.setenv("ODIN_828_NAME", "two\n        words")
    app, bot = _app(register_outbound_webhooks)
    bot.config = _preview(config_path)
    bot.outbound_webhook_dispatcher = dispatcher = OutboundWebhookDispatcher()
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/api/outbound-webhooks", json={
            "url": "https://example.invalid/hook", "name": "${ODIN_828_NAME}",
        })
        assert response.status == 201
    assert _preview(config_path).outbound_webhooks.targets[0].name == "two\n        words"
    assert bot.config == _preview(config_path) and dispatcher.list_webhooks()


@pytest.mark.asyncio
async def test_preflight_validates_disk_policy_instead_of_only_live(config_path):
    app, bot = _app(register_discord_config)
    bot.config = _preview(config_path)
    original = MINIMAL + (
        "agents:\n  auto_model_allowlist:\n"
        "    - {model: 'compat:deepseek-v4-flash', thinking_mode: enabled}\n"
    )
    config_path.write_text(original)
    before = bot.config
    async with TestClient(TestServer(app)) as client:
        response = await client.put("/api/config", json={
            "openai_compatible": {"base_url": "https://openrouter.ai/api/v1"},
        })
        assert response.status >= 400
        assert "fixture" not in await response.text()
    assert bot.config is before and config_path.read_text() == original


def test_setup_uses_staged_binding_without_changing_process_env(config_path, monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "O'Brien")
    config_path.write_text("discord:\n  token: 'prior'\n")
    persistence.patch_config_paths(
        [(("discord", "token"), "${DISCORD_TOKEN}")], staged_env={"DISCORD_TOKEN": "pending"}
    )
    assert "${DISCORD_TOKEN}" in config_path.read_text()
    assert "pending" not in config_path.read_text()
    assert schema._substitute_env_vars("${DISCORD_TOKEN}") == "O'Brien"
    monkeypatch.setenv("DISCORD_TOKEN", "pending")
    assert _preview(config_path).discord.token == "pending"


def test_active_config_must_still_resolve_existing_references(config_path):
    original = MINIMAL + 'timezone: "${ODIN_828_ABSENT}"\n'
    config_path.write_text(original)
    with pytest.raises(persistence.ConfigPersistError):
        persistence.patch_config_paths([(("logging", "level"), "DEBUG")])
    assert config_path.read_text() == original


def test_offline_save_cannot_reaffirm_unset_placeholder(config_path):
    # Offline edits tolerate an unresolved sibling, but not a submitted value.
    original = MINIMAL + 'timezone: "${ODIN_828_ABSENT}"\n'
    config_path.write_text(original)
    with pytest.raises(persistence.ConfigPersistError, match="unset environment variable"):
        persistence.patch_config_paths([
            (("logging", "level"), "DEBUG"),
            (("timezone",), "${ODIN_828_ABSENT}"),
        ], path=config_path)
    assert config_path.read_text() == original


def test_deleted_hint_must_not_return_from_retired_model(config_path):
    # Startup migrates the old hint only when the explicit successor is absent.
    successor = schema.RETIRED_MODEL_SUCCESSOR
    original = MINIMAL + (
        "agents:\n  model_selection_hints:\n"
        f"    gpt-5.5: legacy hint\n    {successor}: current hint\n"
    )
    config_path.write_text(original)
    path = ("agents", "model_selection_hints", successor)
    with pytest.raises(persistence.ConfigPersistError) as error:
        persistence.patch_config_paths([(path, persistence.DELETE_CONFIG_PATH)])
    assert str(error.value) == (
        f"refusing to save: agents.model_selection_hints.{successor} would return at the next start"
    )
    assert config_path.read_text() == original


def test_unchanged_webhook_name_must_still_read_back_as_a_string(config_path):
    # The writer sees the submitted string, but startup reads unquoted off as False.
    original = MINIMAL + (
        "outbound_webhooks:\n  targets:\n    - id: office\n"
        "      url: https://example.invalid/hook\n      name: off\n"
    )
    config_path.write_text(original)
    with pytest.raises(persistence.ConfigPersistError) as error:
        persistence.patch_webhook_targets(
            [{"id": "office", "name": "off"}], changed_fields={"office": {"name"}},
        )
    assert str(error.value) == (
        "refusing to save: a new value would not load back as saved "
        "(outbound_webhooks.targets.0.name)"
    )
    assert config_path.read_text() == original


def test_budget_edit_skips_retired_spelling_and_updates_existing_alias(config_path):
    original = MINIMAL + (
        "openai_codex:\n  context_budget_overrides:\n"
        "    gpt-5.5: 270001 # legacy\n    codex-auto-review: 500000\n"
    )
    config_path.write_text(original)
    persistence.patch_config_paths([
        (("openai_codex", "context_budget_overrides", "gpt-5.6-luna"), 600_000),
    ])
    assert config_path.read_text() == original.replace("500000", "600000")


def test_repair_unreadable_config_does_not_skip_ambiguous_number(config_path):
    # The unset variable prevents checking whether startup reads 010 as 10.
    # When repairing the same file, the writer must not leave YAML 1.1 octal behind.
    config_path.write_text(MINIMAL + 'timezone: "${ODIN_828_ABSENT}"\n'
                           "outbound_webhooks:\n  rate_limit_seconds: 010\n")
    persistence.patch_config_paths([
        (("timezone",), "Europe/Oslo"),
        (("outbound_webhooks", "rate_limit_seconds"), 10.0),
    ])
    restarted = _preview(config_path)
    assert restarted.timezone == "Europe/Oslo"
    assert restarted.outbound_webhooks.rate_limit_seconds == 10.0
    assert restarted.discord.token == "fixture"


@pytest.mark.asyncio
async def test_followup_personality_save_preserves_nested_placeholder(config_path, monkeypatch):
    monkeypatch.setenv("ODIN_828_IDENTITY", "fixture-identity")
    app, bot = _app(register_personality)
    bot.config = _preview(config_path)
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/api/personality/presets", json={
            "name": "local", "identity": "${ODIN_828_IDENTITY}",
        })
        assert response.status == 200
        response = await client.put("/api/personality", json={"preset": "local"})
        assert response.status == 200
    assert bot.config.personality.user_presets["local"].identity == "fixture-identity"
    assert "${ODIN_828_IDENTITY}" in config_path.read_text()
    assert "fixture-identity" not in config_path.read_text()
