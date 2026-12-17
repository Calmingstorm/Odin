from types import SimpleNamespace

import pytest

from src.config.schema import (
    AgentsConfig,
    Config,
    OpenAICompatibleConfig,
    OpenAICompatibleModelProfile,
)
from src.discord.tool_catalog import ToolCatalog
from src.tools import get_tool_definitions
from src.tools.agent_tool_policy import apply_agent_axis_policy
from src.tools.model_hints import MODEL_HINT_CATALOGUE, seed_entry


def _spawn(config, rollup=None):
    defs = apply_agent_axis_policy(get_tool_definitions(), config, usage_rollup=rollup)
    return next(tool for tool in defs if tool["name"] == "spawn_agent")


def test_operator_hints_override_seed_and_allowlist_order_is_preserved():
    config = SimpleNamespace(
        agents=AgentsConfig(
            model="auto",
            auto_model_allowlist=["compat:deepseek-v4-flash", "gpt-6-astra", "ollama:qwen3:32b"],
            model_selection_hints={"gpt-6-astra": "operator says reserve for thorny work"},
        ),
        ollama=SimpleNamespace(enabled=True),
        openai_codex=SimpleNamespace(agent_reasoning_effort=None, model="gpt-5.6-sol"),
        openai_compatible=OpenAICompatibleConfig(enabled=True),
    )
    tool = _spawn(config)
    props = tool["input_schema"]["properties"]
    assert props["model"]["enum"] == ["compat:deepseek-v4-flash", "gpt-6-astra", "ollama:qwen3:32b"]
    desc = props["model"]["description"]
    assert (
        desc.index("compat:deepseek-v4-flash")
        < desc.index("gpt-6-astra")
        < desc.index("ollama:qwen3:32b")
    )
    assert "operator hint: operator says reserve for thorny work" in desc
    assert "catalogue seed as of 2026-09-19" in desc
    assert "ollama:qwen3:32b: facts only; add an operator hint" in desc


def test_profile_facts_and_fresh_usage_p50_are_rendered():
    class Rollup:
        def model_latency_p50(self, choices):
            assert choices == ["compat:deepseek-v4-flash"]
            return {choices[0]: 321}

    config = SimpleNamespace(
        agents=AgentsConfig(model="auto", auto_model_allowlist=["compat:deepseek-v4-flash"]),
        openai_codex=SimpleNamespace(agent_reasoning_effort=None, model="gpt-5.6-sol"),
        openai_compatible=OpenAICompatibleConfig(
            enabled=True,
            reasoning_dialect="thinking_type",
            model_profiles={
                "deepseek-v4-flash": OpenAICompatibleModelProfile(
                    total_window_tokens=120_000, max_output_tokens=20_000
                )
            },
        ),
    )
    description = _spawn(config, Rollup())["description"]
    assert (
        "context 120,000; max output 20,000; reasoning control thinking_type "
        "(configured default); measured p50 321 ms"
        in description
    )


@pytest.mark.parametrize(
    "dialect, saved, expected",
    [
        ("openrouter_reasoning", "enabled", "configured default"),
        ("openai_reasoning_effort", "disabled", "configured default"),
        ("qwen_reasoning_effort", "adaptive", "configured default"),
        ("thinking_type", "enabled", "enabled"),
        ("glm_thinking", "disabled", "disabled"),
        ("qwen_legacy", "adaptive", "adaptive"),
    ],
)
def test_served_reasoning_facts_scope_saved_thinking_to_the_model(dialect, saved, expected):
    # The OpenRouter URL alone sets the effort dialect during normal config validation.
    endpoint = (
        {"base_url": "https://openrouter.ai/api/v1"}
        if dialect == "openrouter_reasoning"
        else {"preset": "custom", "reasoning_dialect": dialect}
    )
    config = Config.model_validate({
        "discord": {"token": "test"},
        "agents": {
            "model": "auto", "thinking_mode": saved,
            "auto_model_allowlist": ["compat:vendor/model"],
        },
        "openai_compatible": {
            **endpoint, "enabled": True, "model": "vendor/model",
            "model_profiles": {"vendor/model": {
                "total_window_tokens": 200_000, "max_output_tokens": 16_000,
                # A native thinking flag cannot override an effort-only wire dialect.
                "supports_thinking_mode": dialect != "openrouter_reasoning",
                "supports_reasoning": True,
            }},
        },
    })
    catalog = ToolCatalog(
        get_config=lambda: config, skill_manager=SimpleNamespace(get_tool_definitions=list)
    )
    tool = next(t for t in catalog.merged_definitions() if t["name"] == "spawn_agent")
    props = tool["input_schema"]["properties"]
    assert props["model"]["enum"] == ["compat:vendor/model"]
    assert ("reasoning_effort" in props) == (expected == "configured default")
    for text in (tool["description"], props["model"]["description"]):
        assert f"reasoning control {dialect} ({expected})" in text
    assert config.agents.thinking_mode == saved


@pytest.mark.parametrize("model", ["compat:deepseek-flash", "compat:deepseek-v4-flash"])
def test_catalogue_and_alias_spellings_share_hints_and_profile_facts(model):
    config = SimpleNamespace(
        agents=AgentsConfig(model="auto", auto_model_allowlist=[model]),
        openai_codex=SimpleNamespace(agent_reasoning_effort=None, model="gpt-5.6-sol"),
        openai_compatible=OpenAICompatibleConfig(enabled=True),
    )
    description = _spawn(config)["description"]
    assert "context 1,048,576; max output 393,216" in description
    assert "cheapest near-frontier model" in description


def test_hints_are_canonicalized_and_nonempty():
    hints = AgentsConfig(model_selection_hints={" compat:foo ": " use it "}).model_selection_hints
    assert hints == {"compat:foo": "use it"}


def test_catalogue_integrity_preserves_authored_and_derived_hint_inventory():
    """The checked-in catalogue is deliberately a finite, auditable snapshot."""
    assert len(MODEL_HINT_CATALOGUE) == 145
    assert sum("hint" in entry for entry in MODEL_HINT_CATALOGUE.values()) == 134
    assert sum("hint_derived" in entry for entry in MODEL_HINT_CATALOGUE.values()) == 118
    # 16 authored provider hints plus the eleven shipped Codex tier entries.
    assert sum("hint_derived" not in entry for entry in MODEL_HINT_CATALOGUE.values()) == 27


def test_gpt_6_1_sol_seed_matches_spawn_copy_and_preference_order():
    from src.tools.defs.agents import SPAWN_MODEL_DESCRIPTIONS

    models = [name for name, _description in SPAWN_MODEL_DESCRIPTIONS]
    assert models.index("gpt-6-astra") < models.index("gpt-6.1-sol") < models.index("gpt-6-sol")
    description = dict(SPAWN_MODEL_DESCRIPTIONS)["gpt-6.1-sol"]
    assert "stronger and cheaper than gpt-6-sol" in description
    assert "complex coding" in description and "verified changes" in description
    assert seed_entry("gpt-6.1-sol")["clause_hint"] == description
    assert seed_entry("gpt-6.1-sol")["property_hint"] == description


def test_seed_generator_dates_new_codex_entries_without_a_previous_seed():
    import ast
    from pathlib import Path

    source = Path("scripts/generate_model_hints_seed.py").read_text()
    node = next(n for n in ast.parse(source).body
                if isinstance(n, ast.FunctionDef) and n.name == "entry_as_of")
    namespace = {"AS_OF": "2026-09-22", "_previous_models": {}}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "entry_as_of", "exec"), namespace)
    entry_as_of = namespace["entry_as_of"]
    assert entry_as_of("codex/gpt-6.3-astra") == "2026-12-11"
    assert entry_as_of("codex/gpt-6.2-astra") == "2026-11-17"
    assert entry_as_of("codex/gpt-6.2-sol") == "2026-11-17"
    assert entry_as_of("codex/gpt-6.1-terra") == "2026-10-26"
    assert entry_as_of("codex/gpt-6.1-sol") == "2026-09-29"
    assert entry_as_of("codex/gpt-6-sol") == "2026-09-22"
    namespace["_previous_models"] = {"codex/gpt-6.1-terra": {"as_of": "2026-11-01"}}
    assert entry_as_of("codex/gpt-6.1-terra") == "2026-11-01"


def test_gpt_6_1_terra_seed_matches_spawn_copy_between_the_two_sols():
    from src.tools.defs.agents import SPAWN_MODEL_DESCRIPTIONS

    models = [name for name, _description in SPAWN_MODEL_DESCRIPTIONS]
    assert models.index("gpt-6.1-terra") == models.index("gpt-6.1-sol") + 1
    assert models.index("gpt-6-sol") == models.index("gpt-6.1-terra") + 1
    description = dict(SPAWN_MODEL_DESCRIPTIONS)["gpt-6.1-terra"]
    assert "slightly less capable than gpt-6.1-sol but cheaper" in description
    assert "escalating to gpt-6.1-sol for harder problems" in description
    # It serves effort "none", so it must not inherit 6.1 Sol's warning.
    assert "rejects effort" not in description
    entry = seed_entry("gpt-6.1-terra")
    assert entry["clause_hint"] == description
    assert entry["property_hint"] == description
    assert (entry["as_of"], entry["structural_source"]) == ("2026-10-26", "shipped")


def test_gpt_6_3_astra_seed_matches_spawn_copy_and_leads_the_catalogue():
    from src.tools.defs.agents import SPAWN_MODEL_DESCRIPTIONS

    models = [name for name, _description in SPAWN_MODEL_DESCRIPTIONS]
    assert models[0] == "gpt-6.3-astra"
    description = dict(SPAWN_MODEL_DESCRIPTIONS)["gpt-6.3-astra"]
    assert description.startswith("newest flagship (GPT-6.3)")
    assert "ahead of gpt-6.2-astra" in description
    # Probed 2026-12-11: it rejects effort "none", so it carries the warning.
    assert description.endswith("rejects effort 'none'")
    entry = seed_entry("gpt-6.3-astra")
    assert entry["clause_hint"] == entry["property_hint"] == description
    assert (entry["as_of"], entry["structural_source"]) == ("2026-12-11", "shipped")


def test_gpt_6_2_seed_matches_spawn_copy_astra_first_then_sol():
    from src.tools.defs.agents import SPAWN_MODEL_DESCRIPTIONS

    models = [name for name, _description in SPAWN_MODEL_DESCRIPTIONS]
    assert models[:4] == ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra"]
    descriptions = dict(SPAWN_MODEL_DESCRIPTIONS)
    assert "ahead of gpt-6-astra" in descriptions["gpt-6.2-astra"]
    assert not descriptions["gpt-6.2-astra"].startswith("newest")
    assert "ahead of gpt-6.1-sol" in descriptions["gpt-6.2-sol"]
    # An explicit allowlist may offer either Astra or neither: the Sol text names no
    # sibling to use, and neither 6.2 text points at gpt-6.3-astra.
    assert "reserve an available Astra for the hardest problems" in descriptions["gpt-6.2-sol"]
    for model in ("gpt-6.2-astra", "gpt-6.2-sol"):
        assert "gpt-6.3-astra" not in descriptions[model]
    # Ranking is the operator's preference, not a measured capability claim.
    assert "deepest reasoning" not in descriptions["gpt-6.2-astra"]
    for model in ("gpt-6.2-astra", "gpt-6.2-sol"):
        description = descriptions[model]
        # Probed 2026-11-17: both reject effort "none", so both carry the warning.
        assert description.endswith("rejects effort 'none'")
        entry = seed_entry(model)
        assert entry["clause_hint"] == description
        assert entry["property_hint"] == description
        assert (entry["as_of"], entry["structural_source"]) == ("2026-11-17", "shipped")


@pytest.mark.parametrize(
    ("preset", "model", "catalogue_key"),
    [
        ("deepseek", "deepseek-v4-flash", "deepseek/deepseek-flash"),
        ("zai", "glm-5.3", "zai/glm-5.3"),
        ("moonshot", "kimi-k3", "moonshot/kimi-k3"),
        ("kimi", "kimi-k2.6", "moonshot/kimi-k2.6"),
        ("dashscope", "qwen3.8-max", "qwen/qwen3.8-max"),
        ("qwen", "qwen3.8-max", "qwen/qwen3.8-max"),
        ("xai", "grok-4.6", "xai/grok-4.6"),
        ("mistral", "mistral-medium-3-5", "mistral/mistral-medium-3-5"),
    ],
)
def test_compat_catalogue_lookup_uses_configured_preset_namespace(preset, model, catalogue_key):
    config = SimpleNamespace(openai_compatible=OpenAICompatibleConfig(preset=preset))
    assert seed_entry(f"compat:{model}", config) is MODEL_HINT_CATALOGUE[catalogue_key]


def test_unverified_compat_capabilities_are_labelled_and_unknown_models_request_hint():
    config = SimpleNamespace(
        agents=AgentsConfig(
            model="auto", auto_model_allowlist=["compat:glm-5.3", "compat:unlisted"]
        ),
        openai_codex=SimpleNamespace(agent_reasoning_effort=None, model="gpt-5.6-sol"),
        openai_compatible=OpenAICompatibleConfig(
            enabled=True,
            preset="zai",
            model_profiles={
                "glm-5.3": OpenAICompatibleModelProfile(
                    total_window_tokens=120_000,
                    max_output_tokens=20_000,
                )
            },
        ),
    )
    tool = _spawn(config)
    assert "unconfirmed endpoint capability (catalogue-declared): thinking" in tool["description"]
    prop_description = tool["input_schema"]["properties"]["model"]["description"]
    assert "compat:unlisted" not in prop_description


def test_custom_endpoint_uses_labelled_unique_model_name_fallback():
    from src.tools.model_hints import catalogue_hint_metadata

    config = SimpleNamespace(openai_compatible=OpenAICompatibleConfig(preset="custom"))
    metadata = catalogue_hint_metadata("compat:deepseek-flash", config)
    assert metadata["catalogue_scope"] == "model_name_fallback"
    assert "endpoint scope is unconfirmed" in metadata["scope_note"]
    assert metadata["hint"]


@pytest.mark.parametrize("preset", ["custom", "openai"])
@pytest.mark.parametrize("source", ["profile", "operator", "neither"])
def test_unscoped_codex_names_never_import_native_copy(preset, source):
    from src.tools.defs.agents import SPAWN_MODEL_DESCRIPTIONS

    models = [name for name, _ in SPAWN_MODEL_DESCRIPTIONS]
    refs = [f"compat:{name}" for name in models]
    config = SimpleNamespace(
        agents=AgentsConfig(
            model="auto", auto_model_allowlist=refs,
            model_selection_hints=(
                {ref: "use for extraction" for ref in refs} if source == "operator" else {}
            ),
        ),
        openai_codex=SimpleNamespace(enabled=False, agent_reasoning_effort="auto"),
        openai_compatible=OpenAICompatibleConfig(
            enabled=True, preset=preset, model=models[0],
            model_profiles={
                name: OpenAICompatibleModelProfile(
                    total_window_tokens=120_000, max_output_tokens=20_000,
                    selection_hint="short summaries only" if source != "neither" else None,
                ) for name in models
            },
        ),
    )
    tool = _spawn(config)
    model = tool["input_schema"]["properties"]["model"]
    assert model["enum"] == refs
    for text in (tool["description"], model["description"]):
        for name in models:
            assert seed_entry(name)["clause_hint"] not in text
            assert seed_entry(name)["property_hint"] not in text
        assert text.count("context 120,000; max output 20,000") == len(models)
        if source == "profile":
            assert text.count("profile operator hint: short summaries only") == len(models)
        elif source == "operator":
            assert text.count("operator hint: use for extraction") == len(models)
            assert "short summaries only" not in text
        else:
            assert text.count("add an operator hint") == len(models)


def test_unscoped_generic_hint_stays_labelled_below_profile_hint():
    cfg = SimpleNamespace(
        agents=AgentsConfig(model="auto", auto_model_allowlist=["compat:deepseek-flash"]),
        openai_compatible=OpenAICompatibleConfig(enabled=True, preset="custom"),
    )
    tool = _spawn(cfg)
    for text in (tool["description"], tool["input_schema"]["properties"]["model"]["description"]):
        assert "catalogue model-name fallback (provider unconfirmed)" in text
    cfg.openai_compatible.model_profiles["deepseek-v4-flash"].selection_hint = "short reports"
    tool = _spawn(cfg)
    for text in (tool["description"], tool["input_schema"]["properties"]["model"]["description"]):
        assert "profile operator hint: short reports" in text
        assert "catalogue model-name fallback" not in text
