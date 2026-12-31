"""Saving another row must not change what a list binding means at startup."""

import pytest

from src.config.collection_text import CollectionText
from src.config.persistence import _lookup, _startup_view, patch_config_paths


@pytest.mark.parametrize("keys", [
    ("tools", "disabled_tools"), ("mcp", "servers", "stub", "args"),
    ("email", "allowed_attachment_dirs"),
])
@pytest.mark.parametrize("flow", [True, False])
@pytest.mark.parametrize("fallback", [True, False])
@pytest.mark.parametrize("submitted", ["${BOUND}", "private-item"])
def test_keep_list_binding(tmp_path, monkeypatch, keys, flow, fallback, submitted):
    path = tmp_path / "config.yml"
    monkeypatch.setenv("BOUND", '  "private-item"  ')
    prefix = "\n".join("  " * i + key + ":" for i, key in enumerate(keys))
    indent = "  " * len(keys)
    entries = (" [gone, ${BOUND}, old] # keep" if flow else
               f"\n{indent}- gone\n{indent}- ${{BOUND}} # keep\n{indent}- old")
    path.write_text(prefix + entries + "\n")
    if fallback:
        # A source rendering that changed the meaning must never be published.
        monkeypatch.setattr(CollectionText, "result", lambda self: prefix +
                            " ['${BOUND}', old, next]\n")
    patch_config_paths([(keys, [submitted, "old", "next"])], path=path)
    saved = path.read_text()
    assert "private-item" not in saved and saved.count("${BOUND}") == saved.count("# keep") == 1
    assert _lookup(_startup_view(saved), keys) == ["private-item", "old", "next"]
    monkeypatch.setenv("BOUND", "  later  ")
    assert _lookup(_startup_view(saved), keys) == ["later", "old", "next"]


def test_argument_reorder_keeps_quoted_and_bare_bindings_distinct(tmp_path):
    keys = ("mcp", "servers", "stub", "args")
    env = {"A": '"private"', "B": "one, two"}
    path = tmp_path / "config.yml"
    path.write_text('mcp: {servers: {stub: {args: [${A}, "${A}", ${B}, old]}}}\n')
    wanted = ['"private"', "one", "two", "private", "new"]
    patch_config_paths([(keys, wanted)], path=path, staged_env=env)
    saved = path.read_text()
    assert '["${A}", ${B}, ${A}, new]' in saved
    assert _lookup(_startup_view(saved, env), keys) == wanted


@pytest.mark.parametrize("first", ["here", "${FROM}"])
@pytest.mark.parametrize("flow", [True, False])
def test_equal_argument_values_do_not_move_a_binding_to_another_flag(tmp_path, first, flow):
    keys = ("mcp", "servers", "stub", "args")
    path = tmp_path / "config.yml"
    args = ["--from", first, "--to", "${DEST}"]
    entries = " [" + ", ".join(args) + "]" if flow else "".join(f"\n        - {a}" for a in args)
    path.write_text("mcp:\n  servers:\n    stub:\n      args:" + entries + "\n")
    source = "here" if first == "here" else "changed"
    wanted = ["--from", source, "--to", "here", "--verbose"]
    patch_config_paths([(keys, wanted)], path=path, staged_env={"FROM": "here", "DEST": "here"})
    saved = path.read_text()
    assert "${DEST}" in saved and "${FROM}" not in saved
    assert _lookup(_startup_view(saved, {"DEST": "there"}), keys) == [
        "--from", source, "--to", "there", "--verbose",
    ]


def test_restate_then_remove_bound_rows(tmp_path, monkeypatch):
    path = tmp_path / "config.yml"
    keys = ("email", "allowed_attachment_dirs")
    monkeypatch.setenv("ROOT_A", '"first"')
    monkeypatch.setenv("ROOT_B", " second ")
    original = "email:\n  allowed_attachment_dirs:\n    - ${ROOT_A}\n    - ${ROOT_B}\n"
    path.write_text(original)
    patch_config_paths([(keys, ["${ROOT_A}", "${ROOT_B}"])], path=path)
    assert path.read_text() == original
    monkeypatch.delenv("ROOT_B")
    patch_config_paths([(keys, ["new"])], path=path)
    assert _lookup(_startup_view(path.read_text()), keys) == ["new"]


def test_empty_block_tool_binding_stays_live(tmp_path, monkeypatch):
    path = tmp_path / "config.yml"
    monkeypatch.setenv("PENDING", "")
    path.write_text("tools:\n  disabled_tools:\n    - ${PENDING}\n")
    patch_config_paths([(("tools", "disabled_tools"), ["read_file"])], path=path)
    monkeypatch.setenv("PENDING", "parse_time")
    assert _startup_view(path.read_text())["tools"]["disabled_tools"] == ["parse_time", "read_file"]


@pytest.mark.parametrize("keys", [
    ("tools", "disabled_tools"), ("email", "allowed_attachment_dirs"),
])
@pytest.mark.parametrize("submitted", [["read_file"], ["${EXTRA}", "read_file"]])
def test_append_after_empty_flow_binding(tmp_path, monkeypatch, keys, submitted):
    path = tmp_path / "config.yml"
    monkeypatch.setenv("EXTRA", "")
    path.write_text(": {".join(keys) + ": [${EXTRA}]}\n")
    patch_config_paths([(keys, submitted)], path=path)
    saved = path.read_text()
    assert _lookup(_startup_view(saved), keys) == ["read_file"]
    assert saved.count("${EXTRA}") == 1
    monkeypatch.setenv("EXTRA", '"parse_time"')
    assert sorted(_lookup(_startup_view(saved), keys)) == ["parse_time", "read_file"]
