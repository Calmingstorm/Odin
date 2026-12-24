"""Text bindings are data. Typed and structural bindings are still YAML."""

import pytest

from src.config.persistence import _startup_view, patch_config_paths
from src.config.schema import load_config


@pytest.mark.parametrize("quote", ["", "'", '"'])
@pytest.mark.parametrize("value", [
    "plain-Pass1", "a#b", "it's", "@home2024", "%abc", "123456", "a: b", "one #two",
    'a"b', r"a\b", "#alerts", "0123", "yes", "off", "", "[a, b]", "  abc  ",
    "one\nweb: {port: 1234}", "\t\r\n\x85\u2028\u2029🌍", '${OTHER}', "*missing", "!!str hi",
])
def test_text_in_every_position(tmp_path, monkeypatch, quote, value):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LABEL", value)
    path = tmp_path / "config.yml"
    scalar = quote + "${LABEL}" + quote
    path.write_text(
        "discord: {token: abc}\n"
        f"email:\n  smtp:\n    password: {scalar} # after\n"
        f"mcp:\n  servers:\n    local:\n      env: {{NAME: {scalar}}}\n"
        f"      headers:\n        Authorization: {quote}Bearer ${{LABEL}}{quote}\n"
        f"      args:\n      - {scalar}\n"
        "personality:\n  custom_identity: |- # ${UNSET_HEADER}\n    name: ${LABEL}\n"
    )
    cfg = load_config(path)
    expected = value if quote else value.strip(" \t")
    assert cfg.email.smtp.password == expected
    server = cfg.mcp.servers["local"]
    assert server.env == {"NAME": expected}
    header = f"Bearer {value}"
    assert server.headers == {"Authorization": header if quote else header.strip(" \t")}
    assert server.args == [expected]
    assert cfg.personality.custom_identity == f"name: {value}"


@pytest.mark.parametrize("binding", ["run_command,", " run_command , ", '"run_command",'])
def test_trailing_flow_separator_keeps_tool_disabled(tmp_path, monkeypatch, binding):
    from src.tools.builtin_policy import BuiltinToolPolicy

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISABLED", binding)
    path = tmp_path / "config.yml"
    # Finish the first-start migrations before loading an existing install's flow splice.
    path.write_text('discord: {token: ""}\n')
    load_config(path)
    path.write_text('discord: {token: ""}\ntools:\n  disabled_tools: [${DISABLED}]\n')
    cfg = load_config(path)
    assert cfg.tools.disabled_tools == ["run_command"]
    assert BuiltinToolPolicy(lambda: cfg).is_disabled("run_command")


def test_trailing_flow_separator_is_not_part_of_the_text():
    data = _startup_view('discord: {channels: [first, ${V}], ignore_bot_ids: ["${V}"]}\n'
                         'tools:\n  disabled_tools:\n    - ${V}\n', {"V": "run_command,"})
    assert data["discord"]["channels"] == ["first", "run_command"]
    assert data["discord"]["ignore_bot_ids"] == data["tools"]["disabled_tools"] == ["run_command,"]
    for raw, expected in [('"a,b",', "a,b"), ('"a,b,"', "a,b,"), ("123,", "123")]:
        data = _startup_view("discord: {channels: [${V}, last]}", {"V": raw})
        assert data["discord"]["channels"] == [expected, "last"]


def test_structural_values_and_text_in_one_document():
    data = _startup_view("""
discord: {token: abc, allowed_users: [${IDS}], channels: ${LIST}, respond_to_bots: ${YES}}
tools:
  hosts:
    ${KEY}: {address: ${IP}, ssh_user: root}
  tool_timeouts: ${MAP}
web: {port: 80${SUFFIX}, enabled: ${OFF}}
email:
  imap: &mail
    password: ${QUOTED}
    port: ${PORT:-8080}
  smtp: *mail
personality: {custom_name: ${NAME:-"Odin Bot"}, custom_identity: "${X:-}"}
""", {"IDS": '"01", "02"', "LIST": "[general, chat]", "YES": "yes", "KEY": "local",
      "IP": "127.0.0.1", "MAP": "{run_command: 40}", "SUFFIX": "80", "OFF": "off",
      "QUOTED": '"123456"'})
    assert data["discord"] == {"token": "abc", "allowed_users": ["01", "02"],
                               "channels": ["general", "chat"], "respond_to_bots": True}
    assert data["tools"]["hosts"]["local"]["address"] == "127.0.0.1"
    assert data["tools"]["tool_timeouts"] == {"run_command": 40}
    assert data["web"] == {"port": 8080, "enabled": False}
    assert data["email"]["smtp"] == {"password": "123456", "port": 8080}
    assert data["personality"] == {"custom_name": "Odin Bot", "custom_identity": ""}


def test_aliases_merges_keys_and_changed_binding():
    text = """
defaults: &mail {password: ${LABEL}}
email:
  smtp: {<<: *mail}
  imap: {${KEY}: ${LABEL}}
discord: {token: abc, channels: [${LABEL}]}
search: {chromadb_path: ${LABEL}}
# ${LABEL}
"""
    for value in ["first", "#alerts", "Ops: East", "a\nnot: syntax", "0123"]:
        data = _startup_view(text, {"KEY": "password", "LABEL": value})
        assert data["email"]["smtp"]["password"] == data["email"]["imap"]["password"] == value
        assert data["discord"]["channels"] == [value]
        assert data["search"]["chromadb_path"] == value


def test_staged_flow_save_and_later_change(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yml"
    path.write_text("discord: {token: abc, allowed_users: [${IDS}]}\n"
                    "tools: {hosts: {local: {address: ${IP}, ssh_user: root}}}\n")
    env = {"IDS": "alice, bob", "IP": "127.0.0.1", "LABEL": "a: b"}
    patch_config_paths([(("personality", "custom_name"), "${LABEL}")], path=path, staged_env=env)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LABEL", "one #two")
    cfg = load_config(path)
    assert cfg.personality.custom_name == "one #two"
    assert cfg.discord.allowed_users == ["alice", "bob"]
    assert cfg.tools.hosts["local"].address == env["IP"]


def test_legacy_edge_cases_and_comments():
    for raw, expected in [("", []), ("bad,[", ["bad,["]), ('"a\\z"', ['"a\\z"']),
                          (' "1234" ', ["1234"]), ("'one,two'", ["one,two"])]:
        data = _startup_view("discord: {channels: [${V}]}", {"V": raw})
        assert data["discord"]["channels"] == expected
    data = _startup_view("""
# ${COMMENT}
agents: {model: ${NULL}, auto_model_allowlist: [${ROW}]}
computer: {open_app_allowlist: [${APP}]}
email: {smtp: {password: &pw ${APP}}, imap: {password: *pw}}
""", {"COMMENT": "\nweb: {port: 65535}", "NULL": "null", "APP": "one #two",
      "ROW": "{model: compat:foo}"})
    assert "web" not in data
    assert data["agents"] == {"model": None, "auto_model_allowlist": [{"model": "compat:foo"}]}
    assert data["computer"]["open_app_allowlist"] == ["one #two"]
    assert data["email"]["imap"]["password"] == "one #two"
    assert _startup_view("${DOCUMENT}\nmore: 1", {"DOCUMENT": "logging: {}"})["more"] == 1


def test_quoted_env_file_secret_is_not_written_back(tmp_path, monkeypatch):
    path = tmp_path / "config.yml"
    source = "email: {imap: {password: ${P}}}\n"
    path.write_text(source)
    monkeypatch.setenv("P", ' "123456" ')
    patch_config_paths([(("email", "imap", "password"), "123456")], path=path)
    assert path.read_text() == source


@pytest.mark.parametrize("ending", ["\n", "\r", "\r\n"])
@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_file_line_endings_do_not_reach_headers(tmp_path, monkeypatch, quote, ending):
    from src.config.persistence import _placeholder_still_accurate, resolve_submitted

    path = tmp_path / "config.yml"
    monkeypatch.setenv("LABEL", "abc" + ending)
    path.write_text(f"email:\n  smtp:\n    password: {quote}${{LABEL}}{quote}\n"
                    f"mcp:\n  servers:\n    api:\n      headers:\n"
                    f"        Authorization: {quote}Bearer ${{LABEL}}{quote}\n"
                    f"        Extra: {quote}${{LABEL}}:next{quote}\n")
    data = _startup_view(path.read_text())
    assert data["email"]["smtp"]["password"] == "abc"
    assert data["mcp"]["servers"]["api"]["headers"] == {
        "Authorization": "Bearer abc", "Extra": "abc:next"}
    assert resolve_submitted("Bearer ${LABEL}") == "Bearer abc"
    patch_config_paths([(("email", "imap", "password"), "${LABEL}")], path=path)
    assert _startup_view(path.read_text())["email"]["imap"]["password"] == "abc"
    monkeypatch.setenv("LABEL", "abc " + ending)
    assert _placeholder_still_accurate("Bearer ${LABEL}", "Bearer abc")
    monkeypatch.setenv("LABEL", "abc" + ending + "def" + ending)
    assert _startup_view(path.read_text())["email"]["smtp"]["password"] == "abc" + ending + "def"
