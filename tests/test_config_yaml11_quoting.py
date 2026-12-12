"""#799: a string saved through the config writer loads back as the same
string at startup. The writer is ruamel (YAML 1.2); startup reads with PyYAML
(YAML 1.1), where ``off``/``no``/``on``/``yes`` are booleans and ``1:30`` is
a number. Values already in the file are never rewritten."""

from __future__ import annotations

import yaml

from src.config.persistence import _patch_config_paths, _yaml11_misreads
from src.config.schema import Config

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
