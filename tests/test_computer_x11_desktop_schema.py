"""Desktop actions are single, overview-bound choices, never command lines."""

import pytest
from jsonschema import Draft202012Validator

from src.computer.gui_actions import action_arguments
from src.computer.models import ComputerError
from src.computer.sequences import sequence_arguments
from src.tools.defs.computer import computer_definitions
from tests.test_computer_slice4_contract import BASE, OPERATIONS, catalog, settings, wire_schema


@pytest.fixture(params=["activate_window", "open_app"])
def choice(request):
    return dict(
        operation=request.param, expect={"type": "visual_change"}, **OPERATIONS[request.param]
    )


def test_desktop_actions_require_exact_choice_and_cannot_be_batched(choice):
    adapter = catalog(settings())
    canonical = Draft202012Validator(computer_definitions(settings())[2]["input_schema"])
    action = {**BASE, **choice}
    canonical.validate(action)
    assert adapter.accept("computer_act", {"payload": action}) == action
    action_arguments(action)
    for extra in (
        {"expected_modal": "dialog"},
        {"x": 2, "y": 3},
        {"expect": {"type": "window_gone"}},
        {"args": ["file.txt"]},
        {"window_choice": "c" * 32, "desktop_id": "Editor.desktop"},
    ):
        bad = {**action, **extra}
        assert not canonical.is_valid(bad)
        with pytest.raises(ValueError):
            adapter.accept("computer_act", {"payload": bad})
        with pytest.raises(ComputerError):
            action_arguments(bad)

    plan = dict(BASE, operation="sequence", steps=[dict(choice, action_id="step")])
    assert not canonical.is_valid(plan)
    with pytest.raises(ValueError):
        adapter.accept("computer_act", {"payload": {**plan, "expected_modal": None}})
    with pytest.raises(ComputerError):
        sequence_arguments(plan)


@pytest.mark.parametrize(
    "cfg",
    [
        settings(environment="isolated"),
        settings("wayland"),
        settings("wayland", wayland_backend="hyprland"),
    ],
)
def test_no_desktop_authority_in_other_catalogs(cfg, choice):
    schema = computer_definitions(cfg)[2]["input_schema"]
    assert {"window_choice", "desktop_id"}.isdisjoint(schema["properties"])
    assert not Draft202012Validator(schema).is_valid({**BASE, **choice})
    adapter = catalog(cfg)
    branches = wire_schema(adapter, "computer_act")["properties"]["payload"]["anyOf"]
    assert choice["operation"] not in {b["properties"]["operation"]["const"] for b in branches}
    with pytest.raises(ValueError):
        adapter.accept("computer_act", {"payload": {**BASE, **choice}})


@pytest.mark.parametrize(
    "target",
    [
        {"window_choice": "A" * 32},
        {"window_choice": "0" * 31},
        {"window_choice": 42},
        {"desktop_id": "../image.desktop"},
        {"desktop_id": "image.desktop file"},
        {"desktop_id": "-flag.desktop"},
        {"desktop_id": "x" * 112 + ".desktop"},
        {"desktop_id": "image.desktop\n"},
    ],
)
def test_runtime_refuses_malformed_choices(target):
    op = "activate_window" if "window_choice" in target else "open_app"
    with pytest.raises(ComputerError, match="invalid_target"):
        action_arguments(dict(BASE, operation=op, expect={"type": "visual_change"}, **target))
