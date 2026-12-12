"""#799: a string saved through the config writer loads back as the same
string at startup. The writer is ruamel (YAML 1.2); startup reads with PyYAML
(YAML 1.1), where ``off``/``no``/``on``/``yes`` are booleans and ``1:30`` is
a number. Values already in the file are never rewritten."""

from __future__ import annotations

import pytest
import yaml

from src.config import schema
from src.config.persistence import ConfigPersistError, _patch_config_paths, _yaml11_misreads
from src.config.schema import Config


@pytest.fixture(autouse=True)
def _restore_config_paths(monkeypatch):
    """load_config() records the active and launch config paths globally;
    keep both from leaking into later tests (restored even on failure)."""
    monkeypatch.setattr(schema, "_ACTIVE_CONFIG_PATH", schema._ACTIVE_CONFIG_PATH)
    monkeypatch.setattr(schema, "_LAUNCH_CONFIG_PATH", schema._LAUNCH_CONFIG_PATH)

MISREAD = ["off", "no", "on", "yes", "Off", "NO", "true", "null", "~", "1:30", "0x1F", "1.5e+3",
           "017", "0b101", "12_000", ".inf", "2026-12-11"]


def test_mcp_env_strings_survive_a_save_and_a_startup_load(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text("discord:\n  token: ''\nmcp:\n  servers: {}\n")
    env = {"DEBUG": "off", "GIT_TERMINAL_PROMPT": "no", "HEADLESS": "yes", "TZ_OFFSET": "1:30",
           "PLAIN": "hello"}
    _patch_config_paths(
        [(("mcp", "servers", "local"), {"command": "uvx", "args": ["srv"], "env": env})],
        path=config,
    )
    loaded = yaml.safe_load(config.read_text())
    assert loaded["mcp"]["servers"]["local"]["env"] == env
    Config.model_validate(loaded, context={"startup": True})  # the start that used to fail


def test_hand_written_values_keep_their_yaml_1_1_meaning(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text("learning:\n  enabled: off   # written by hand\nweb:\n  port: 3002\n")
    _patch_config_paths([(("web", "port"), 3003)], path=config)
    text = config.read_text()
    assert "enabled: off   # written by hand" in text
    assert yaml.safe_load(text)["learning"]["enabled"] is False


def test_every_misread_spelling_is_quoted_and_round_trips(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text("values: {}\n")
    changes = [(("values", f"k{i}"), s) for i, s in enumerate(MISREAD)]
    _patch_config_paths(changes, path=config)
    loaded = yaml.safe_load(config.read_text())["values"]
    assert [loaded[f"k{i}"] for i in range(len(MISREAD))] == MISREAD


def test_ordinary_strings_are_not_quoted(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text("values: {}\n")
    _patch_config_paths([(("values", "name"), "hello world")], path=config)
    assert "name: hello world" in config.read_text()


def test_misread_check_matches_the_startup_reader():
    for s in MISREAD:
        assert _yaml11_misreads(s) is True
        assert yaml.safe_load(s) != s
    for s in ("hello", "gpt-6.3-astra", "2x", "offline", "no-cache", "y", "1.5e3"):
        assert _yaml11_misreads(s) is False
        assert yaml.safe_load(s) == s


def test_webhook_names_survive_create_and_update_in_the_committed_bytes(tmp_path):
    from src.config.persistence import patch_webhook_targets
    from src.config.schema import load_config

    config = tmp_path / "config.yml"
    config.write_text("discord:\n  token: ''\noutbound_webhooks:\n  targets: []\n")
    target = {"id": "one", "url": "https://example.invalid/test", "name": "off"}
    patch_webhook_targets([target], changed_fields={"one": {"name", "url"}}, path=config)
    assert yaml.safe_load(config.read_text())["outbound_webhooks"]["targets"][0]["name"] == "off"
    patch_webhook_targets([dict(target, name="no")], changed_fields={"one": {"name"}},
                          path=config)
    assert yaml.safe_load(config.read_text())["outbound_webhooks"]["targets"][0]["name"] == "no"
    load_config(config)  # startup validation of the committed bytes


def test_new_keys_from_path_segments_round_trip_as_strings(tmp_path):
    from src.config.schema import load_config

    config = tmp_path / "config.yml"
    config.write_text(
        "discord:\n  token: ''\nmcp:\n  servers:\n    local:\n      command: uvx\n      env: {}\n"
    )
    _patch_config_paths([(("mcp", "servers", "off"), {"command": "uvx"})], path=config)
    _patch_config_paths([(("mcp", "servers", "local", "env", "ON"), "value")], path=config)
    loaded = yaml.safe_load(config.read_text())
    assert "off" in loaded["mcp"]["servers"]
    assert loaded["mcp"]["servers"]["local"]["env"] == {"ON": "value"}
    load_config(config)


def test_existing_keys_are_not_reformatted(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text("values:\n  plain: 1\n")
    _patch_config_paths([(("values", "plain"), 2)], path=config)
    assert config.read_text() == "values:\n  plain: 2\n"


def test_a_new_value_in_an_existing_flow_mapping_loads_at_startup(tmp_path):
    from src.config.schema import load_config

    config = tmp_path / "config.yml"
    config.write_text(
        "discord: {token: ''}\nmcp:\n  servers:\n    local:\n      command: uvx\n"
        "      env: {LANG: C}\n"
    )
    # The value matters, not the key (":0" is what a display variable holds).
    _patch_config_paths([(("mcp", "servers", "local", "env", "SCREEN"), ":0")], path=config)
    assert yaml.safe_load(config.read_text())["mcp"]["servers"]["local"]["env"] == {
        "LANG": "C", "SCREEN": ":0"}
    load_config(config)


def test_a_webhook_url_in_a_flow_list_loads_at_startup(tmp_path):
    from src.config.persistence import patch_webhook_targets
    from src.config.schema import load_config

    config = tmp_path / "config.yml"
    config.write_text("discord: {token: ''}\noutbound_webhooks: {targets: []}\n")
    target = {"id": "one", "url": "https://example.invalid/hook?project=test", "name": "off"}
    patch_webhook_targets([target], changed_fields={"one": {"name", "url"}}, path=config)
    row = yaml.safe_load(config.read_text())["outbound_webhooks"]["targets"][0]
    assert (row["url"], row["name"]) == (target["url"], "off")
    patch_webhook_targets([dict(target, name=":0")], changed_fields={"one": {"name"}}, path=config)
    assert yaml.safe_load(config.read_text())["outbound_webhooks"]["targets"][0]["name"] == ":0"
    load_config(config)


def test_a_save_the_startup_reader_cannot_load_is_refused_and_the_file_kept(tmp_path):
    from src.config.persistence import _dump_atomic

    config = tmp_path / "config.yml"
    config.write_text("kept: true\n")
    with pytest.raises(ConfigPersistError):
        _dump_atomic(None, config, 0o600, raw_text="env: {LANG: C, SCREEN: :0}\n")
    assert config.read_text() == "kept: true\n"


def test_a_placeholder_stays_unquoted_and_loads_with_any_value(tmp_path, monkeypatch):
    from src.config.schema import load_config

    monkeypatch.setenv("ODIN_TEST_PERSON_NAME", "O'Brien")
    config = tmp_path / "config.yml"
    config.write_text("discord: {token: ''}\nmcp:\n  servers:\n    local:\n      command: uvx\n"
                      "      env:\n        LANG: C\n")
    _patch_config_paths([(("mcp", "servers", "local", "env", "LABEL"),
                          "${ODIN_TEST_PERSON_NAME}")], path=config)
    assert "LABEL: ${ODIN_TEST_PERSON_NAME}" in config.read_text()
    assert load_config(config).mcp.servers["local"].env["LABEL"] == "O'Brien"


def test_an_existing_placeholder_in_a_flow_mapping_never_blocks_a_save(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text('headers: {Authorization: "Bearer ${SOME_TOKEN}"}\nweb:\n  port: 3002\n')
    _patch_config_paths([(("web", "port"), 3003)], path=config)
    assert 'headers: {Authorization: "Bearer ${SOME_TOKEN}"}' in config.read_text()


def test_a_save_that_would_change_an_untouched_value_is_refused(tmp_path):
    config = tmp_path / "config.yml"
    original = "env:\n  OFFSET: -08\nlogging:\n  level: INFO\n"
    config.write_text(original)
    assert yaml.safe_load(original)["env"]["OFFSET"] == "-08"  # a string to the startup reader
    with pytest.raises(ConfigPersistError, match="env.OFFSET"):
        _patch_config_paths([(("logging", "level"), "DEBUG")], path=config)
    assert config.read_text() == original


@pytest.mark.parametrize("value", ["a" * 80 + "  b", "a\x85b", "line one\nline two"])
def test_a_new_string_loads_back_exactly(tmp_path, value):
    config = tmp_path / "config.yml"
    config.write_text("env:\n  LANG: C\n")
    _patch_config_paths([(("env", "TEST"), value)], path=config)
    assert yaml.safe_load(config.read_text())["env"]["TEST"] == value


def test_an_existing_unset_placeholder_never_blocks_an_unrelated_save(tmp_path, monkeypatch):
    monkeypatch.delenv("ODIN_TEST_UNSET_TOKEN", raising=False)
    config = tmp_path / "config.yml"
    config.write_text("env:\n  TOKEN: ${ODIN_TEST_UNSET_TOKEN}\nlogging:\n  level: INFO\n")
    _patch_config_paths([(("logging", "level"), "DEBUG")], path=config)
    assert "TOKEN: ${ODIN_TEST_UNSET_TOKEN}" in config.read_text()


def test_the_guard_checks_submitted_strings_and_skips_an_unreadable_old_file():
    from src.config.persistence import _assert_lossless

    with pytest.raises(ConfigPersistError, match="env.TEST"):
        _assert_lossless("env: {}\n", "env:\n  TEST: 'other'\n", [("env", "TEST")],
                         {("env", "TEST"): "value"})
    # An old file the startup reader cannot parse has nothing to compare.
    _assert_lossless("env: [unclosed\n", "env:\n  TEST: value\n", [("env", "TEST")], {})
