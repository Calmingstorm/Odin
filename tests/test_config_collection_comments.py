"""Settings edits must not take the next section's documentation with them."""

import pytest
import yaml

from src.config.persistence import patch_config_paths


@pytest.mark.parametrize("indent", ["  ", "    ", "      "])
@pytest.mark.parametrize("new", [["a", "b", "c"], ["b", "a"], ["a"], [], ["x", "b"]])
def test_only_the_list_changes(tmp_path, indent, new):
    path = tmp_path / "config.yml"
    before = "tools:\n  command_timeout_seconds: 300  # five minutes\n  disabled_tools: # keep\n"
    after = "  # parked: other\n\n  # next window\npersonality:\n  custom_name: Office  # name\n"
    body = f"{indent}- a  # first\n{indent}# inside\n{indent}- b # second\n"
    path.write_text(before + body + after)
    patch_config_paths([(("tools", "disabled_tools"), new)], path=path)
    text = path.read_text()
    assert yaml.safe_load(text)["tools"]["disabled_tools"] == new
    assert text.endswith(after) and text.count("# inside") == text.count("# keep") == 1
    for item, comment in [("a", "  # first"), ("b", " # second"), ("c", ""), ("x", "")]:
        if item in new:
            assert f"\n{indent}- {item}{comment}\n" in text


def test_flow_and_nested_map_and_reorder_in_one_save(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("""tools:
  disabled_tools: [a, b]  # inline
  # another
  tool_timeouts:
    a: 10 # a
    # inside map
    b: 20 # b
  # after map
agents:
  auto_model_allowlist:
    - model: first # inner
      reasoning_effort: low
    # between
    - model: second # second
  # trailer
""")
    rows = [{"model": "second"}, {"model": "first", "reasoning_effort": "low"}]
    patch_config_paths([(("tools", "disabled_tools"), ["b", "c"]),
                        (("tools", "tool_timeouts"), {"b": 30, "c": 60}),
                        (("agents", "auto_model_allowlist"), rows)], path=path)
    text = path.read_text()
    assert "disabled_tools: [b, c]  # inline\n  # another\n" in text
    assert "b: 30 # b" in text and "# inside map" in text and "# after map\nagents:" in text
    assert "- model: first # inner" in text and "- model: second # second" in text
    assert text.count("# between") == 1 and text.endswith("  # trailer\n")
    assert yaml.safe_load(text)["agents"]["auto_model_allowlist"] == rows


def test_duplicates_nested_list_comments_and_scalar_save(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("""local:
  args:
    - a # one
    - a # two
    # parked
    - b # three
  # trailer
  value: left   # keep
other: [x, y] # untouched
""")
    new = {"args": ["a", "b", "a"], "value": "right"}
    patch_config_paths([(("local",), new)], path=path)
    text = path.read_text()
    assert yaml.safe_load(text)["local"] == new
    assert text.index("a # one") < text.index("b # three") < text.index("a # two")
    assert "# parked" in text and "# trailer" in text and "right   # keep" in text
    assert text.endswith("other: [x, y] # untouched\n")


def test_flow_comments_and_blank_lines(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("key: [a, # a\n      # parked\n      b]  # note\n\n# tail\n")
    patch_config_paths([(("key",), ["a", "c", "d"])], path=path)
    text = path.read_text()
    assert "a, # a" in text and "# parked" in text and text.endswith("]  # note\n\n# tail\n")
    assert yaml.safe_load(text)["key"] == ["a", "c", "d"]


def test_block_text_header_and_list_edit_with_another_new_setting(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("note: |- # header\n  # content\n  old\nlist:\n - a # item\n# end\n")
    patch_config_paths([(("list",), ["a", "b"]), (("note",), "new"), (("added",), 4)], path=path)
    text = path.read_text()
    assert yaml.safe_load(text) == {"note": "new", "list": ["a", "b"], "added": 4}
    assert "# header" in text and "# content" not in text
    assert " - a # item\n - b\n# end\n" in text


def test_mixed_additions_null_and_flow(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("a: {x: [a, b]} # one\nb: # two\nlocal: {c: 1, # keep\n  d: 2}\n")
    patch_config_paths([(("a", "x"), ["c"]), (("a", "y"), 2), (("b",), "value"),
                        (("local",), {"c": 3, "e": 5}), (("section", "sub"), 4)], path=path)
    text = path.read_text()
    assert yaml.safe_load(text) == {"a": {"x": ["c"], "y": 2}, "b": "value",
                                    "local": {"c": 3, "e": 5}, "section": {"sub": 4}}
    assert "# one" in text and "# two" in text and "# keep" in text


def test_mixed_deletion_and_nested_flow(tmp_path):
    from src.config.persistence import DELETE_CONFIG_PATH

    path = tmp_path / "config.yml"
    path.write_text("local: {args: [a, # keep\n  b]}\nold: x\n")
    patch_config_paths([(("local", "args"), ["a", "b", "c"]),
                        (("old",), DELETE_CONFIG_PATH)], path=path)
    assert yaml.safe_load(path.read_text()) == {"local": {"args": ["a", "b", "c"]}}
    assert "# keep" in path.read_text()


@pytest.mark.parametrize("remove", ["a", "b"])
def test_mixed_delete_flow_sibling(tmp_path, remove):
    from src.config.persistence import DELETE_CONFIG_PATH

    path = tmp_path / "config.yml"
    path.write_text("values: {a: 1, b: 2}\nitems: [a, b] # trailer\n")
    patch_config_paths([(("values", remove), DELETE_CONFIG_PATH),
                        (("items",), ["b", "c"])], path=path)
    assert remove not in yaml.safe_load(path.read_text())["values"]
    assert "items: [b, c] # trailer" in path.read_text()


def test_nested_indentless_empty_and_delete_only(tmp_path):
    from src.config.persistence import DELETE_CONFIG_PATH

    path = tmp_path / "config.yml"
    path.write_text("mcp:\n  servers:\n    files:\n      command: run-it\n      args:\n"
                    "      - -a\n# keep here\ntools:\n  disabled_tools:\n    - foo\n")
    patch_config_paths([(("mcp", "servers", "files"), {"command": "other", "args": []})], path=path)
    assert yaml.safe_load(path.read_text())["mcp"]["servers"]["files"]["args"] == []
    patch_config_paths([(("mcp", "servers", "files"), DELETE_CONFIG_PATH)], path=path)
    assert yaml.safe_load(path.read_text())["mcp"]["servers"] == {}
    assert path.read_text().endswith("# keep here\ntools:\n  disabled_tools:\n    - foo\n")


def test_leading_notes_travel_with_survivors_in_lists_and_maps(tmp_path):
    path = tmp_path / "config.yml"
    path.write_bytes(b"items:\r\n  # first\r\n  - a\r\n  # removed\r\n  - b\r\n"
                     b"  # third\r\n  - c\r\n  # trailer\r\nmap:\r\n  # key x\r\n  x: 1\r\n"
                     b"  # key y\r\n  y: 2\r\n")
    patch_config_paths([(("items",), ["new", "c", "a"]), (("map",), {"y": 3, "x": 4})], path=path)
    assert path.read_bytes() == (
        b"items:\r\n  - new\r\n  # removed\r\n  # third\r\n  - c\r\n  # first\r\n  - a\r\n"
        b"  # trailer\r\nmap:\r\n  # key y\r\n  y: 3\r\n  # key x\r\n  x: 4\r\n"
    )


@pytest.mark.parametrize("source", ["row: {a: foo, b: bar}\n", "row:\n  a: foo\n  b: bar\n"])
def test_delete_every_entry(tmp_path, source):
    from src.config.persistence import DELETE_CONFIG_PATH

    path = tmp_path / "config.yml"
    path.write_text(source + "# trailer\n")
    patch_config_paths([(("row", name), DELETE_CONFIG_PATH) for name in "ab"], path=path)
    assert yaml.safe_load(path.read_text()) == {"row": {}}
    assert path.read_text().endswith("# trailer\n")


def test_flow_delete_does_not_mistake_a_comma_inside_a_comment(tmp_path):
    from src.config.persistence import DELETE_CONFIG_PATH

    path = tmp_path / "config.yml"
    path.write_text("row: {a: 1 # note, not syntax\n  , b: 2,}\n")
    patch_config_paths([(("row", "a"), DELETE_CONFIG_PATH), (("row", "c"), 3)], path=path)
    assert "# note, not syntax" in path.read_text()
    assert yaml.safe_load(path.read_text()) == {"row": {"b": 2, "c": 3}}


@pytest.mark.parametrize("source", ['&ids ["1", "2"]', '&ids\n    - "1"\n    - "2"'])
@pytest.mark.parametrize("key", ["allowed_users", "ignore_bot_ids"])
@pytest.mark.parametrize("new", [[], ["3"]])
def test_replacing_a_shared_list_detaches_only_the_edited_key(tmp_path, source, key, new):
    path = tmp_path / "config.yml"
    path.write_text(f"discord:\n  allowed_users: {source}\n"
                    "  ignore_bot_ids: *ids\n  channels: *ids")
    expected = dict.fromkeys(("allowed_users", "ignore_bot_ids", "channels"), ["1", "2"])
    for target, value in [(key, new), ("channels", ["9"])]:
        patch_config_paths([(("discord", target), value)], path=path)
        expected[target] = value
        assert yaml.safe_load(path.read_text()) == {"discord": expected}


def test_replacing_a_map_alias_keeps_merged_values(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("mcp:\n  servers:\n    main: &srv {command: a, args: [x]}\n"
                    "    backup: *srv\n    third: {<<: *srv, command: c}\n")
    patch_config_paths([(("mcp", "servers", "backup"), {"command": "b"})], path=path)
    assert yaml.safe_load(path.read_text())["mcp"]["servers"] == {
        "main": {"command": "a", "args": ["x"]}, "backup": {"command": "b"},
        "third": {"command": "c", "args": ["x"]}}


def test_tagged_block_list_and_sibling_in_one_save(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text('discord:\n  channels: !!seq\n    - "10"\n    - "20"\n'
                    '  require_mention: true\n')
    patch_config_paths([(("discord", "channels"), ["20"]),
                        (("discord", "require_mention"), False)], path=path)
    assert yaml.safe_load(path.read_text())["discord"] == {
        "channels": ["20"], "require_mention": False}


def test_fallback_preserves_literal_password_and_staged_splice(tmp_path):
    from src.config.persistence import LiteralPassword, _startup_view

    path = tmp_path / "config.yml"
    path.write_text("discord:\n  channels: !!seq\n    - old\n")
    patch_config_paths([(("email", "imap", "password"), LiteralPassword("${LITERAL}")),
                        (("discord", "channels"), ["new"])], path=path)
    with path.open("a") as config:
        config.write("tools: {disabled_tools: [${DISABLED}]}\nshared: &ids [first]\nother: *ids\n")
    env = {"DISABLED": "run_command,", "LITERAL": "not-the-password"}
    patch_config_paths([(("other",), ["second"])], path=path, staged_env=env)
    text = path.read_text()
    assert "${DISABLED}" in text
    assert _startup_view(text, env) == {
        "email": {"imap": {"password": "${LITERAL}"}}, "discord": {"channels": ["new"]},
        "tools": {"disabled_tools": ["run_command"]}, "shared": ["first"], "other": ["second"]}


def test_fallback_refuses_a_lossy_rewrite_without_touching_file(tmp_path):
    from src.config.persistence import ConfigPersistError

    path = tmp_path / "config.yml"
    original = "untouched: -08\nitems: !!seq\n  - old\n"
    path.write_text(original)
    with pytest.raises(ConfigPersistError, match="untouched"):
        patch_config_paths([(("items",), ["new"])], path=path)
    assert path.read_text() == original


def test_fallback_rechecks_submitted_placeholders_with_staged_env(tmp_path, monkeypatch):
    from src.config.persistence import ConfigPersistError

    path = tmp_path / "config.yml"
    original = "discord:\n  channels: !!seq\n    - old\n"
    path.write_text(original)
    monkeypatch.delenv("NEW_CHANNEL", raising=False)
    with pytest.raises(ConfigPersistError, match="lossy placeholder"):
        patch_config_paths([(("discord", "channels"), ["${NEW_CHANNEL}"])], path=path,
                           staged_env={"NEW_CHANNEL": "  padded  "})
    assert path.read_text() == original
