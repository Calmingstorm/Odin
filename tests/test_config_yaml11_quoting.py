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


def test_a_placeholder_is_kept_and_loads_with_a_quote_in_its_value(tmp_path, monkeypatch):
    from src.config.schema import load_config

    monkeypatch.setenv("ODIN_TEST_PERSON_NAME", "O'Brien")
    config = tmp_path / "config.yml"
    config.write_text("discord: {token: ''}\nmcp:\n  servers:\n    local:\n      command: uvx\n"
                      "      env:\n        LANG: C\n")
    _patch_config_paths([(("mcp", "servers", "local", "env", "LABEL"),
                          "${ODIN_TEST_PERSON_NAME}")], path=config)
    assert "${ODIN_TEST_PERSON_NAME}" in config.read_text()  # the placeholder, not the value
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
                         [((("env", "TEST"),), "value")])
    # An old file the startup reader cannot parse has nothing to compare.
    _assert_lossless("env: [unclosed\n", "env:\n  TEST: value\n", [("env", "TEST")], [])


MCP_FIXTURE = "discord: {token: ''}\nmcp:\n  servers:\n    local:\n      command: uvx\n"


@pytest.mark.parametrize("value, loads", [
    ("${ODIN_823_NAME}", "O'Brien"),
    ("it's ${ODIN_823_NAME}", "it's O'Brien"),
])
@pytest.mark.parametrize("env_style", ["block", "flow"])
def test_a_new_placeholder_either_loads_or_is_refused(tmp_path, monkeypatch, value, loads,
                                                      env_style):
    """A placeholder value is written as before (the writer does not quote it).
    Where the substituted text would not parse in place, the save is refused and
    the file kept; it is never left unloadable."""
    from src.config.schema import load_config

    monkeypatch.setenv("ODIN_823_NAME", "O'Brien")
    config = tmp_path / "config.yml"
    env_text = "      env:\n        LANG: C\n" if env_style == "block" else "      env: {LANG: C}\n"
    original = MCP_FIXTURE + env_text
    config.write_text(original)
    try:
        _patch_config_paths([(("mcp", "servers", "local", "env", "LABEL"), value)], path=config)
    except ConfigPersistError:
        assert config.read_text() == original
        assert env_style == "flow"  # the block form always loads
        return
    assert value in config.read_text()  # the placeholder stays on disk
    assert load_config(config).mcp.servers["local"].env["LABEL"] == loads


@pytest.mark.parametrize("spelling, value", [("1:30", 90), ("0x78", 120), ("0100", 64)])
@pytest.mark.parametrize("set_variable", [False, True])
def test_a_migrated_typed_placeholder_keeps_its_value_across_two_starts(
    tmp_path, monkeypatch, spelling, value, set_variable
):
    from src.config.schema import load_config

    monkeypatch.delenv("R5_TIMEOUT", raising=False)
    if set_variable:
        monkeypatch.setenv("R5_TIMEOUT", spelling)
    config = tmp_path / "config.yml"
    config.write_text(
        f"discord: {{token: ''}}\nopenai_compatible:\n  timeout: ${{R5_TIMEOUT:-{spelling}}}\n"
    )
    first = load_config(config).openai_compatible.stream_stall_timeout_seconds
    assert first == value
    assert load_config(config).openai_compatible.stream_stall_timeout_seconds == first


def test_a_placeholder_that_breaks_the_kept_quotes_is_refused(tmp_path, monkeypatch):
    """The writer keeps an updated value's quotes; a placeholder whose value
    holds that quote would not parse at startup, so the save is refused."""
    monkeypatch.setenv("ODIN_823_NAME", "O'Brien")
    config = tmp_path / "config.yml"
    original = MCP_FIXTURE + "      env:\n        LABEL: 'old'\n"
    config.write_text(original)
    with pytest.raises(ConfigPersistError):
        _patch_config_paths([(("mcp", "servers", "local", "env", "LABEL"), "${ODIN_823_NAME}")],
                            path=config)
    assert config.read_text() == original


def test_a_placeholder_whose_value_breaks_its_quoting_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("ODIN_823_NAME", "O'Brien said \"hi\"")
    config = tmp_path / "config.yml"
    original = MCP_FIXTURE + "      env: {LANG: C}\n"
    config.write_text(original)
    with pytest.raises(ConfigPersistError):
        _patch_config_paths([(("mcp", "servers", "local", "env", "LABEL"), "${ODIN_823_NAME}")],
                            path=config)
    assert config.read_text() == original


def test_literal_dollar_brace_text_is_not_a_placeholder(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text("env: {LANG: C, LABEL: 'price ${x'}\nlogging:\n  level: INFO\n")
    _patch_config_paths([(("logging", "level"), "DEBUG")], path=config)
    assert yaml.safe_load(config.read_text())["env"]["LABEL"] == "price ${x"
    _patch_config_paths([(("env", "NOTE"), "a\x85b${A-B}")], path=config)
    assert yaml.safe_load(config.read_text())["env"]["NOTE"] == "a\x85b${A-B}"


def test_a_re_emitted_key_or_empty_entry_refuses_an_unrelated_save(tmp_path):
    config = tmp_path / "config.yml"
    original = "personality:\n  user_presets:\n    -08: {}\nlogging:\n  level: INFO\n"
    config.write_text(original)
    with pytest.raises(ConfigPersistError, match="user_presets"):
        _patch_config_paths([(("logging", "level"), "DEBUG")], path=config)
    assert config.read_text() == original


def test_a_key_the_two_readers_read_differently_is_never_half_edited(tmp_path):
    from src.config.persistence import DELETE_CONFIG_PATH

    config = tmp_path / "config.yml"
    original = "env: {-08: old}\n"
    config.write_text(original)
    with pytest.raises(ConfigPersistError):
        _patch_config_paths([(("env", "-08"), "new")], path=config)
    with pytest.raises(ConfigPersistError, match="could not be removed"):
        _patch_config_paths([(("env", "-08"), DELETE_CONFIG_PATH)], path=config)
    assert config.read_text() == original


def test_a_section_held_by_a_placeholder_is_never_replaced(tmp_path, monkeypatch):
    from src.config.persistence import DELETE_CONFIG_PATH

    monkeypatch.setenv("ODIN_823_MAPPING", "{LANG: C, TZ: UTC}")
    config = tmp_path / "config.yml"
    original = MCP_FIXTURE + "      env: ${ODIN_823_MAPPING}\n"
    config.write_text(original)
    with pytest.raises(ConfigPersistError, match="not a section"):
        _patch_config_paths([(("mcp", "servers", "local", "env", "TZ"), "EST")], path=config)
    with pytest.raises(ConfigPersistError, match="could not be removed"):
        _patch_config_paths(
            [(("mcp", "servers", "local", "env", "LANG"), DELETE_CONFIG_PATH)], path=config)
    assert config.read_text() == original



@pytest.mark.parametrize("flow", [False, True])
def test_a_webhook_name_placeholder_loads_or_is_refused(tmp_path, monkeypatch, flow):
    from src.config.persistence import patch_webhook_targets
    from src.config.schema import load_config

    monkeypatch.setenv("ODIN_823_NAME", "O'Brien")
    config = tmp_path / "config.yml"
    original = ("discord: {token: ''}\noutbound_webhooks: {targets: []}\n" if flow else
                "discord:\n  token: ''\noutbound_webhooks:\n  targets: []\n")
    config.write_text(original)
    target = {"id": "one", "url": "https://example.invalid/hook?project=test",
              "name": "${ODIN_823_NAME}"}
    if flow:
        with pytest.raises(ConfigPersistError):
            patch_webhook_targets([target], changed_fields={"one": {"name", "url"}},
                                  path=config)
        assert config.read_text() == original
    else:
        patch_webhook_targets([target], changed_fields={"one": {"name", "url"}}, path=config)
        assert load_config(config).outbound_webhooks.targets[0].name == "O'Brien"


def test_a_webhook_update_keeps_the_quoting_chosen_for_its_new_value(tmp_path):
    from src.config.persistence import patch_webhook_targets
    from src.config.schema import load_config

    config = tmp_path / "config.yml"
    config.write_text("discord:\n  token: ''\noutbound_webhooks:\n  targets: []\n")
    target = {"id": "one", "url": "https://example.invalid/hook", "name": "off"}
    patch_webhook_targets([target], changed_fields={"one": {"name", "url"}}, path=config)
    for name in ("line one\nline two", "line one\x85line two"):
        patch_webhook_targets([dict(target, name=name)], changed_fields={"one": {"name"}},
                              path=config)
        assert load_config(config).outbound_webhooks.targets[0].name == name


@pytest.mark.parametrize("hand_written, submitted", [("010", 10), ("01000", 1000)])
def test_a_value_reported_unchanged_must_be_what_startup_reads(tmp_path, hand_written,
                                                               submitted):
    config = tmp_path / "config.yml"
    original = f"web:\n  port: {hand_written}\n"
    config.write_text(original)
    assert yaml.safe_load(original)["web"]["port"] != submitted  # YAML 1.1 octal at startup
    with pytest.raises(ConfigPersistError, match="web.port"):
        _patch_config_paths([(("web", "port"), submitted)], path=config)
    assert config.read_text() == original


def test_a_preserved_numeric_placeholder_never_blocks_a_save(tmp_path, monkeypatch):
    monkeypatch.delenv("R5_OPT", raising=False)
    config = tmp_path / "config.yml"
    config.write_text("openai_compatible:\n  model_profiles:\n    lab:\n"
                      "      total_window_tokens: \"${R5_OPT:-20000}\"\n"
                      "      max_output_tokens: 2000\n")
    base = ("openai_compatible", "model_profiles", "lab")
    _patch_config_paths([((*base, "total_window_tokens"), 20000, ("context_window",)),
                         ((*base, "max_output_tokens"), 3500)], path=config)
    text = config.read_text()
    assert '"${R5_OPT:-20000}"' in text and "max_output_tokens: 3500" in text


def test_guard_helpers_cover_lists_floats_and_kept_quoting(tmp_path):
    from ruamel.yaml.scalarstring import SingleQuotedScalarString

    from src.config.persistence import (
        _first_change_outside,
        _holds_nothing,
        _loads_as,
        _yaml11_safe,
    )

    assert _first_change_outside({"a": [1, 2]}, {"a": [1, 3]}, []) == ("a", 1)
    assert _first_change_outside({"a": [1, 2]}, {"a": [1, 3]}, [("a",)]) is None
    assert _loads_as("1.5", 1.5)  # a float's meaning comes from the setting's type
    assert _holds_nothing([]) and not _holds_nothing(["x"]) and not _holds_nothing(5)
    kept = SingleQuotedScalarString("x")
    assert _yaml11_safe(kept) is kept
    config = tmp_path / "config.yml"
    original = "env:\n  - LANG=C\n"
    config.write_text(original)
    with pytest.raises(ConfigPersistError, match="not a section"):
        _patch_config_paths([(("env", "TZ"), "UTC")], path=config)
    assert config.read_text() == original


@pytest.mark.parametrize("hand_written, submitted, loads", [
    ("respond_to_bots: 0", ("discord", "respond_to_bots", False), False),
    ("respond_to_bots: 1", ("discord", "respond_to_bots", True), True),
])
def test_a_numeric_boolean_restated_as_a_boolean_is_written(tmp_path, hand_written, submitted,
                                                            loads):
    config = tmp_path / "config.yml"
    config.write_text(f"discord:\n  token: ''\n  {hand_written}\n  require_mention: false\n")
    *path, value = submitted
    _patch_config_paths([(tuple(path), value), (("discord", "require_mention"), True)],
                        path=config)
    data = yaml.safe_load(config.read_text())["discord"]
    assert data["respond_to_bots"] is loads and data["require_mention"] is True


def test_an_integral_float_restated_as_an_integer_is_written(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text("web:\n  port: 3000.0\nlogging:\n  level: INFO\n")
    _patch_config_paths([(("web", "port"), 3000), (("logging", "level"), "DEBUG")], path=config)
    data = yaml.safe_load(config.read_text())
    assert type(data["web"]["port"]) is int and data["web"]["port"] == 3000
    assert data["logging"]["level"] == "DEBUG"


@pytest.mark.parametrize("hand_written, submitted", [("0100", 100.0), ("010", 10.0)])
def test_a_float_setting_written_over_an_integer_reads_as_the_number(tmp_path, hand_written,
                                                                     submitted):
    config = tmp_path / "config.yml"
    config.write_text(f"llm_recovery:\n  generation_deadline_seconds: {hand_written}\n")
    _patch_config_paths([(("llm_recovery", "generation_deadline_seconds"), submitted)],
                        path=config)
    assert yaml.safe_load(config.read_text())["llm_recovery"]["generation_deadline_seconds"] == \
        submitted


def test_float_comparison_is_by_number():
    from src.config.persistence import _loads_as, _same_literal

    assert _loads_as(100.0, 100.0) and _loads_as("1e-07", 1e-07)
    assert not _loads_as(64, 100.0) and not _loads_as(None, 1.5) and not _loads_as(True, 1.0)
    assert not _loads_as("x", 1.5)
    assert _same_literal({"a": [1, "x"]}, {"a": [1, "x"]})
    assert not _same_literal(0, False) and not _same_literal(3000.0, 3000)
    assert not _same_literal({"a": 1}, {"a": 1, "b": 2}) and not _same_literal([1], [1, 2])
    assert not _same_literal("1", 1)


def test_an_integer_restated_as_its_float_needs_no_write(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text("discord: {token: ''}\ndefaults: &d {generation_deadline_seconds: 100}\n"
                      "llm_recovery: {<<: *d}\nlogging:\n  level: INFO\n")
    _patch_config_paths([(("llm_recovery", "generation_deadline_seconds"), 100.0),
                         (("logging", "level"), "DEBUG")], path=config)
    text = config.read_text()
    data = yaml.safe_load(text)
    assert data["logging"]["level"] == "DEBUG"
    assert data["llm_recovery"]["generation_deadline_seconds"] == 100
    assert "&d" in text and "<<: *d" in text  # the shared mapping is untouched


@pytest.mark.parametrize("header, value", [("%YAML 1.1\n---\n", "0144"), ("", "!!int 0o144")])
def test_a_float_restatement_a_rewrite_would_break_is_refused(tmp_path, header, value):
    from src.config.schema import load_config

    config = tmp_path / "config.yml"
    original = (f"{header}discord: {{token: ''}}\nllm_recovery:\n"
                f"  generation_deadline_seconds: {value}\nlogging:\n  level: INFO\n")
    config.write_text(original)
    assert load_config(config).llm_recovery.generation_deadline_seconds == 100.0
    with pytest.raises(ConfigPersistError, match="generation_deadline_seconds"):
        _patch_config_paths([(("llm_recovery", "generation_deadline_seconds"), 100.0),
                             (("logging", "level"), "DEBUG")], path=config)
    assert config.read_text() == original
