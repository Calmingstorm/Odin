"""An implicit YAML null must not take the following entry along on save."""

from copy import deepcopy
from random import Random

import pytest
import yaml

from src.config.persistence import _load_document, _patch_config_paths


def _save(tmp_path, text, keys, value):
    path = tmp_path / "config.yml"
    path.write_bytes(text.encode())
    expected = yaml.safe_load(text)
    parent = expected
    for key in keys[:-1]:
        parent = parent[key]
    parent[keys[-1]] = deepcopy(value)
    _patch_config_paths([(keys, value)], path=path)
    # PyYAML alone would silently collapse duplicate keys in the saved file.
    actual, _ = _load_document(path)
    assert actual == expected
    return path.read_bytes()


ROUTER = """openai_compatible:
  openrouter:
    order: []
    allow_fallbacks: true
    quantizations: []
    sort:
    data_collection:
    reasoning_effort: medium
    model_pins:
      vendor/model: route
    catalogue_profiles:
      vendor/model:
        total_window_tokens: 100000
        max_output_tokens: 20000
        selection_hint:
        supports_thinking_mode: false
        supports_reasoning: true
        supported_efforts: []
  reasoning_dialect: openrouter_reasoning
"""


@pytest.mark.parametrize(
    "case,pins",
    [
        ("unpin", {}),
        ("unchanged", {"vendor/model": "route"}),
        ("pins-only", {}),
        ("second", {"vendor/model": "route", "other/model": "b"}),
        ("reroute", {"vendor/model": "elsewhere"}),
        ("no-nulls", {}),
    ],
)
def test_model_pins(tmp_path, case, pins):
    text = ROUTER
    if case == "no-nulls":
        text = text.replace("    sort:\n    data_collection:\n", "")
        text = text.replace("        selection_hint:\n", "")
    keys = ("openai_compatible", "openrouter")
    if case == "pins-only":
        _save(tmp_path, text, (*keys, "model_pins"), pins)
    else:
        router = yaml.safe_load(text)["openai_compatible"]["openrouter"]
        _save(tmp_path, text, keys, {**router, "model_pins": pins})


@pytest.mark.parametrize("anchored", ["", " latency"], ids=["blank", "filled"])
@pytest.mark.parametrize("replace_block", [False, True], ids=["change-effort", "sort-only"])
def test_anchored_router_value(tmp_path, anchored, replace_block):
    text = f"""openai_compatible:
  openrouter:
    sort: &unset{anchored}
    reasoning_effort: high
    data_collection: *unset
"""
    router = yaml.safe_load(text)["openai_compatible"]["openrouter"]
    updated = {"sort": None} if replace_block else {**router, "reasoning_effort": "low"}
    _save(tmp_path, text, ("openai_compatible", "openrouter"), updated)


HOST = "tools:\n  hosts:\n    a:\n      address: 192.0.2.1\n      description:\n      ssh_user: x\n"
ROW = {"address": "192.0.2.1", "description": None, "ssh_user": "x"}


@pytest.mark.parametrize(
    "text,keys,value",
    [
        (HOST + "    b:\n      address: 192.0.2.2\n", ("tools", "hosts"), {"a": ROW}),
        (HOST, ("tools", "hosts"), {"a": {**ROW, "ssh_user": "y"}}),
        (
            "tools:\n  tool_timeouts:\n    run_command:\n    generate_video: 600\n",
            ("tools", "tool_timeouts"),
            {"run_command": None, "generate_video": 700},
        ),
        (
            "mcp:\n  servers:\n    a:\n      transport: stdio\n      env:\n      command: npx\n",
            ("mcp", "servers"),
            {"a": {"transport": "stdio", "env": None, "command": "uvx"}},
        ),
        (
            "tools:\n  disabled_tools:\n  - a\n  -\n  - b\n",
            ("tools", "disabled_tools"),
            ["a", "b", "c"],
        ),
    ],
    ids=["remove-host", "change-user", "timeout", "server-command", "disabled-tools"],
)
def test_collection_save(tmp_path, text, keys, value):
    _save(tmp_path, text, keys, value)


@pytest.mark.parametrize("seed", range(16))
@pytest.mark.parametrize("kind", ["map", "list"])
def test_seeded_edits(tmp_path, seed, kind):
    rng = Random(seed)
    newline = "\r\n" if seed % 2 else "\n"
    rows = rng.sample(range(10, 100), rng.randint(3, 7))
    empty = rng.randrange(len(rows))
    rows.insert(empty, None)
    suffix = "  # unset" if seed % 4 < 2 else ""
    lines = ["section:", "  nested:"]
    for i, item in enumerate(rows):
        prefix = f"key{i}:" if kind == "map" else "-"
        if item is None:
            lines.extend(["    # optional", f"    {prefix}{suffix}"])
        else:
            lines.append(f"    {prefix} {item}  # row{i}")
    lines.append("  sibling: untouched  # tail")
    text = newline.join(lines) + newline

    updated = yaml.safe_load(text)["section"]
    nested = updated["nested"]
    index = empty if seed % 8 < 4 else rng.choice([i for i in range(len(rows)) if i != empty])
    if kind == "map":
        nested[f"key{index}"] = rng.randint(100, 200)
        if rng.choice([True, False]):
            nested["extra"] = seed
    else:
        nested.pop(index)
        nested.insert(rng.randrange(len(nested) + 1), seed + 100)
        rng.shuffle(nested)
    saved = _save(tmp_path, text, ("section",), updated)
    assert saved.count(b"# optional") == saved.count(b"# tail") == 1
    if suffix and (kind == "map" or index != empty):
        assert saved.count(b"# unset") == 1
    for i in range(len(rows)):
        if i != empty and (kind == "map" or i != index):
            assert saved.count(f"# row{i}".encode()) == 1
    assert saved == newline.encode().join(saved.splitlines()) + newline.encode()
