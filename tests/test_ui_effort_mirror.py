"""The WebUI's per-model effort exclusions are a MIRROR of the schema table.

``ui/js/pages/llm-config.js`` keeps a static ``UNSUPPORTED_EFFORTS`` map so the
Model / Agent Model / effort dropdowns never offer a pair one of the four
server-side boundaries would reject. There is no JS test harness, so this pin
parses the constant out of the source and compares it with
``config.schema.CODEX_MODEL_UNSUPPORTED_EFFORTS`` — the single authority.
"""
from __future__ import annotations

import re
from pathlib import Path

from src.config.schema import CODEX_MODEL_INPUT_BUDGETS, CODEX_MODEL_UNSUPPORTED_EFFORTS

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = (REPO_ROOT / "ui" / "js" / "pages" / "llm-config.js").read_text()


def _js_effort_map() -> dict[str, set[str]]:
    block = re.search(r"const UNSUPPORTED_EFFORTS = \{(.*?)\};", SRC, re.S)
    assert block, "UNSUPPORTED_EFFORTS map missing from llm-config.js"
    out: dict[str, set[str]] = {}
    for model, efforts in re.findall(r"'([^']+)':\s*\[([^\]]*)\]", block.group(1)):
        out[model] = set(re.findall(r"'([^']+)'", efforts))
    return out


def _js_models() -> list[str]:
    match = re.search(r"const CODEX_MODELS = \[([^\]]*)\];", SRC)
    assert match, "CODEX_MODELS list missing from llm-config.js"
    return re.findall(r"'([^']+)'", match.group(1))


def test_ui_effort_exclusions_mirror_the_schema_exactly():
    assert _js_effort_map() == {m: set(v) for m, v in CODEX_MODEL_UNSUPPORTED_EFFORTS.items()}


def test_astra_is_offered_first_and_every_dropdown_model_has_a_budget_floor():
    models = _js_models()
    assert models == [
        "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol",
        "gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-sol", "gpt-6-luna",
        "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    ]
    assert "gpt-5.5" not in models
    missing = [m for m in models if m not in CODEX_MODEL_INPUT_BUDGETS]
    assert not missing, f"dropdown models without a probed input budget: {missing}"


def test_no_hand_kept_max_exclusion_list_remains():
    # The old MAX_EXCLUDED_MODELS list was a second source of truth; the
    # generalized map replaces it for every effort, not just "max".
    assert "MAX_EXCLUDED_MODELS" not in SRC
    assert "modelRejects" in SRC
    assert "selectedMainModel.efforts || reasoningEfforts" in SRC
    assert "selectedAgentModel.value?.efforts || reasoningEfforts" in SRC


def test_gpt6_sol_luna_budgets_efforts_and_api_order():
    from types import SimpleNamespace

    from src.config.schema import (
        CODEX_REASONING_EFFORTS,
        Config,
        allowed_efforts_for_model,
        input_budget_floor_for_model,
    )
    from src.web.api.llm_admin import _model_catalogue

    for model in ("gpt-6-sol", "gpt-6-luna"):
        assert input_budget_floor_for_model(model) == 921_799
        assert allowed_efforts_for_model(model) == frozenset(CODEX_REASONING_EFFORTS)
    assert input_budget_floor_for_model("gpt-6.1-sol") == 921_849
    assert allowed_efforts_for_model("gpt-6.1-sol") == CODEX_REASONING_EFFORTS - {"none"}
    # gpt-6.1-terra (probed 2026-10-26): accepted 921,847, rejected 921,877; none..max serve.
    assert input_budget_floor_for_model("gpt-6.1-terra") == 921_847
    assert allowed_efforts_for_model("gpt-6.1-terra") == frozenset(CODEX_REASONING_EFFORTS)
    # GPT-6.3 Astra (probed 2026-12-11 on Pro): 921,197 accepted; low..max serve, none does not.
    assert input_budget_floor_for_model("gpt-6.3-astra") == 921_197
    assert allowed_efforts_for_model("gpt-6.3-astra") == CODEX_REASONING_EFFORTS - {"none"}
    # GPT-6.2 (probed 2026-11-17 on Pro): 921,597 accepted; low..max serve, none does not.
    for model in ("gpt-6.2-astra", "gpt-6.2-sol"):
        assert input_budget_floor_for_model(model) == 921_597
        assert allowed_efforts_for_model(model) == CODEX_REASONING_EFFORTS - {"none"}
    catalogue = _model_catalogue(
        SimpleNamespace(config=Config(discord={"token": "test-token"})),
        codex_configured=True, ollama_configured=False,
    )
    assert [entry["ref"] for entry in catalogue["codex"]] == _js_models()


def test_every_codex_model_list_shares_one_order_gpt_6_3_first_terra_between_the_sols():
    from types import SimpleNamespace

    from src.config.schema import Config
    from src.tools.agent_tool_policy import agent_allowlist_entries
    from src.tools.defs.agents import SPAWN_MODEL_DESCRIPTIONS
    from src.web.api.llm_admin import _model_catalogue

    expected = [
        "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol",
        "gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-sol", "gpt-6-luna",
        "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    ]
    catalogue = _model_catalogue(
        SimpleNamespace(config=Config(discord={"token": "test-token"})),
        codex_configured=True, ollama_configured=False,
    )
    assert _js_models() == expected
    assert [model for model, _description in SPAWN_MODEL_DESCRIPTIONS] == expected
    assert [entry["ref"] for entry in catalogue["codex"]] == expected
    empty = SimpleNamespace(agents=SimpleNamespace(auto_model_allowlist=[]))
    assert agent_allowlist_entries(empty) == expected
