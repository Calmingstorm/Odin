"""Default-off catalogue and privacy contracts use no GUI or running service."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from src.config.schema import ComputerUseConfig, Config
from src.discord.tool_catalog import ToolCatalog
from src.discord.tool_loop_helpers import _scrub_tool_input_for_storage
from src.tools.defs.computer import COMPUTER_TOOL_NAMES, computer_definitions


def test_dynamic_computer_definition_parity():
    # Static tool parity deliberately excludes these dynamically registered tools.
    # Pin their complete schemas/descriptions separately, including release limits.
    expected = {
        "computer_session": "ab9debdf4a7ca905",
        "computer_observe": "c4fd88cb94e155d8",
        "computer_act": "6fb391eade66ba06",
    }
    assert {
        tool["name"]: hashlib.sha256(
            json.dumps(tool, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:16]
        for tool in computer_definitions()
    } == expected


def test_attached_x11_catalog_exposes_desktop_choices_only_at_single_action_boundary():
    config = Config(discord={"token": "fixture"})
    config.computer.enabled = True
    config.computer.environment = "existing_session"
    config.computer.platform = "x11"
    tools = {tool["name"]: tool for tool in catalog(config).merged_definitions()}
    assert "detail" in tools["computer_observe"]["input_schema"]["properties"]
    observe = tools["computer_observe"]["input_schema"]
    preference = observe["properties"]["image_detail"]
    assert preference["enum"] == ["auto", "high"]
    assert "image_detail" not in observe["required"]
    assert "more tokens" in preference["description"]
    action = tools["computer_act"]
    assert "never retry a launch" in action["description"]
    assert "intermediate points and duration" in action["description"]
    assert "toolkit's drag threshold" in action["description"]
    props = action["input_schema"]["properties"]
    assert "window_choice" in props
    choices = {"activate_window", "open_app"}
    assert choices <= set(props["operation"]["enum"])
    assert choices.isdisjoint(props["steps"]["items"]["properties"]["operation"]["enum"])


def test_hyprland_release_limitation_is_visible_at_both_lifecycle_and_action_boundary():
    for tool in computer_definitions():
        if tool["name"] in {"computer_session", "computer_act"}:
            assert "without a compositor ACK" in tool["description"]
            assert "not compositor or receiver proof" in tool["description"]


def catalog(config, skills=(), mcp=()):
    return ToolCatalog(
        get_config=lambda: config,
        skill_manager=SimpleNamespace(get_tool_definitions=lambda: list(skills)),
        get_mcp_definitions=lambda: list(mcp),
    )


def test_default_off_and_explicit_enable_preserve_existing_definitions():
    config = Config(discord={"token": "fixture"})
    before = catalog(config).merged_definitions()
    assert not COMPUTER_TOOL_NAMES & {item["name"] for item in before}
    config.computer.enabled = True
    after = catalog(config).merged_definitions()
    assert [item for item in after if item["name"] not in COMPUTER_TOOL_NAMES] == before
    assert [item["name"] for item in after[-3:]] == [
        "computer_session",
        "computer_observe",
        "computer_act",
    ]
    assert [item["description"].rsplit("\n\n", 1)[-1] for item in after[-3:]] == [
        "[affordances: cost=medium risk=high latency=seconds]",
        "[affordances: cost=medium risk=low latency=seconds]",
        "[affordances: cost=medium risk=high latency=seconds]",
    ]


@pytest.mark.parametrize("platform,environment,backend,inventory", [
    ("x11", "isolated", "portal", False),
    ("x11", "existing_session", "portal", False),
    ("wayland", "existing_session", "portal", False),
    ("wayland", "existing_session", "hyprland", True),
])
def test_inventory_is_advertised_only_for_hyprland(platform, environment, backend, inventory):
    config = Config(discord={"token": "test-placeholder"})
    config.computer.enabled = True
    config.computer.platform = platform
    config.computer.environment = environment
    config.computer.wayland_backend = backend
    session = next(t for t in catalog(config).merged_definitions()
                   if t["name"] == "computer_session")
    operations = session["input_schema"]["properties"]["operation"]["enum"]
    assert ("inventory_targets" in operations) is inventory
    assert "start" in operations


@pytest.mark.parametrize("kind", ["skills", "mcp"])
def test_enabling_cannot_silently_shadow_existing_tool(kind):
    config = Config(discord={"token": "fixture"}, computer={"enabled": True})
    with pytest.raises(ValueError, match="collision"):
        catalog(config, **{kind: [{"name": "computer_act"}]}).merged_definitions()


def test_definitions_are_independent_and_absent_from_static_catalogue():
    from src.tools.registry import get_tool_definitions

    assert not COMPUTER_TOOL_NAMES & {item["name"] for item in get_tool_definitions()}
    first = computer_definitions()
    first[0]["name"] = "changed"
    assert computer_definitions()[0]["name"] == "computer_session"


def test_disabled_same_name_skill_is_not_changed():
    config = Config(discord={"token": "fixture"})
    skill = {"name": "computer_act", "description": "Existing custom tool"}
    assert skill in catalog(config, skills=[skill]).merged_definitions()


def test_no_model_configurable_environment_or_resources():
    with pytest.raises(ValueError):
        ComputerUseConfig(display=":fake")
    with pytest.raises(ValueError):
        ComputerUseConfig(storage_dir=" \n ")
    for tool in computer_definitions():
        assert not {"host", "display", "executable", "command", "sudo"} & set(
            tool["input_schema"]["properties"]
        )


def test_desktop_input_storage_never_keeps_typed_or_expected_text():
    source = {
        "text": "private sentence",
        "expect": {"text_equals": "private sentence"},
        "action_id": "one",
        "points": [[10, 20]],
    }
    cleaned = _scrub_tool_input_for_storage("computer_act", source)
    assert "private sentence" not in str(cleaned)
    assert cleaned["action_id"] == "one"
    assert source["text"] == "private sentence"
    assert _scrub_tool_input_for_storage("ordinary", source) is source
