"""Off-path parity for Discord live updates (``discord.live_updates``).

With the setting missing or false, a Discord turn must behave exactly as it did
before the feature existed. Callers that never pass the capability (web and API
chat use ``tool_loop.run`` directly) must behave the same even with it on.

The goldens in ``tests/fixtures/live_updates_off_parity.json`` were captured on
master ``1c99cfa3`` (v4.34.0), before the feature, by calling ``capture_goldens()``
against that tree (each case in its own empty working directory). They are
static so the gate runs in shallow CI clones. Each scenario drives fixed provider
responses through the real intake, pipeline and tool loop, with the prompt clock
and request time frozen, and compares:

- every provider request: system prompt, tool catalog, messages and kwargs;
- completion-judge requests;
- the returned tuple or the delivered replies and channel sends;
- the stored session, the trajectory, the audit records and the turn checkpoint
  rows (timestamps, durations and lease tokens removed).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.tools.result_validator import ToolResult
from tests.fakes import (
    FakeLLM,
    FakeMessage,
    make_bot,
    parse_error_call,
    text_response,
    tool_call_response,
)

_GOLDEN = Path(__file__).parent / "fixtures" / "live_updates_off_parity.json"
_FROZEN_REQUEST_TIME = "2026-01-01 00:00:00 UTC"
_FROZEN_PROMPT_CLOCK = "Thursday, January 01, 2026 at 12:00 AM UTC (UTC: 2026-01-01 00:00)"
_VOLATILE_KEYS = frozenset(
    {
        "timestamp",
        "duration_ms",
        "tool_duration_ms",
        "end_to_end_duration_ms",
        "total_duration_ms",
        "created_at",
        "updated_at",
        "last_progress_at",
        "lease_token",
        "lease_expires_at",
        "recovery_deadline_utc",
        "suspended_at",
        "payload_digest",
        "at",
        "last_active",
        "elapsed_ms",
        "started_at",
        "finished_at",
        "turn_generation",
        "phase_ms",
    }
)


def _uptime(text: str = "") -> object:
    return tool_call_response(("run_command", {"host": "h", "command": "uptime"}), text=text)


def _two_hosts(text: str) -> object:
    return tool_call_response(
        ("run_command", {"host": "h", "command": "uptime"}),
        ("run_command", {"host": "h2", "command": "uptime"}),
        text=text,
    )


# Each scenario: provider responses, optional prior history, and whether the
# executor queues a human steer while the first batch runs.
_SCENARIOS: dict[str, dict] = {
    "marked_note_with_tool": {
        "responses": [
            _uptime("Update: Checking the uptime now."),
            text_response("All good: up 3 days."),
        ],
    },
    "unmarked_text_two_calls": {
        "responses": [_two_hosts("Looking at both hosts."), text_response("Both hosts are up.")],
    },
    "text_only": {"responses": [text_response("Paris is the capital of France.")]},
    "parse_error_batch": {
        "responses": [parse_error_call("run_command"), text_response("Fixed the call; all done.")],
    },
    "two_batches_with_history": {
        "history": [("user", "earlier question"), ("assistant", "earlier answer")],
        "responses": [
            _uptime("Update: Step one, checking uptime."),
            tool_call_response(
                ("run_command", {"host": "h", "command": "df -h"}),
                text="Update: Step two, checking disk space.",
                id_prefix="b",
            ),
            text_response("Uptime and disk space are both fine."),
        ],
    },
    "steer_during_batch": {
        "steer": "use the sample only",
        "responses": [
            _uptime("Update: Starting the full comparison."),
            text_response("Used the sample."),
        ],
    },
}
_PROVIDERS = ("codex", "compat", "ollama")
_ENTRIES = ("intake", "direct")


def _cases() -> list[tuple[str, str, str]]:
    cases = [(name, "codex", entry) for name in _SCENARIOS for entry in _ENTRIES]
    cases += [
        ("marked_note_with_tool", provider, entry)
        for provider in _PROVIDERS[1:]
        for entry in _ENTRIES
    ]
    return cases


def _key(name: str, provider: str, entry: str) -> str:
    return f"{entry}:{provider}:{name}"


def _norm(value):
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in sorted(value.items()) if k not in _VOLATILE_KEYS}
    if isinstance(value, list):
        return [_norm(v) for v in value]
    if isinstance(value, tuple):
        return [_norm(v) for v in value]
    return value


def _tool_names(tools) -> list[str]:
    return [t.get("name", "") for t in (tools or []) if isinstance(t, dict)]


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _turn_rows() -> dict:
    path = Path("data/turn_state/turns.sqlite3")
    if not path.exists():
        return {}
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        out: dict[str, list] = {}
        for table in ("turns", "operations"):
            rows = []
            for row in con.execute(f"select * from {table} order by rowid"):  # noqa: S608 - fixed names
                item = dict(row)
                payload = item.get("payload")
                if isinstance(payload, str | bytes) and payload:
                    try:
                        item["payload"] = json.loads(payload)
                    except ValueError:
                        pass
                result = item.get("result")
                if isinstance(result, str) and result.startswith("{"):
                    try:
                        item["result"] = json.loads(result)
                    except ValueError:
                        pass
                rows.append(item)
            out[table] = rows
        return _norm(out)
    finally:
        con.close()


def _session_records() -> list:
    records = []
    for path in sorted(Path("data/sessions").glob("*.json")):
        records.append({"file": path.name, "data": _norm(json.loads(path.read_text()))})
    return records


async def _run_case(name: str, provider: str, entry: str, setting: str) -> dict:
    spec = _SCENARIOS[name]
    # Fresh objects per case: the fake provider stamps provenance onto them.
    fake = FakeLLM(copy.deepcopy(spec["responses"]))
    overrides: dict = {}
    if provider == "compat":
        overrides = {
            "llm_provider": {"active_provider": "compat"},
            "openai_compatible": {
                "enabled": True,
                "base_url": "http://127.0.0.1:9/v1",
                "model": "m",
            },
        }
    elif provider == "ollama":
        overrides = {
            "llm_provider": {"active_provider": "ollama"},
            "ollama": {"enabled": True, "model": "m"},
        }
    if setting != "missing":
        overrides.setdefault("discord", {})["live_updates"] = setting == "on"
    bot = make_bot(fake_llm=fake, config_overrides=overrides or None)
    if provider == "compat":
        bot.llm_gateway.compatible_client = fake
    elif provider == "ollama":
        bot.llm_gateway.ollama_client = fake

    msg = FakeMessage("check the server please", id=424242)
    channel_id = str(msg.channel.id)
    steer = spec.get("steer")

    steered: list[str] = []

    async def execute(tool_name, tool_input, **_kwargs):
        if steer is not None and not steered:
            steered.append(steer)
            bot.channel_state.request_steer(
                channel_id, steer, user_id=str(msg.author.id), is_admin=True
            )
        return ToolResult(output=f"{tool_input.get('host')}: ok", tool_name=tool_name)

    bot.tool_executor.execute = AsyncMock(side_effect=execute)
    for role, content in spec.get("history", ()):
        bot.sessions.add_message(channel_id, role, content)

    if entry == "intake":
        await bot.on_message(msg)
        outcome = {"replies": msg.replies, "sent": msg.channel.sent}
    else:
        history = [{"role": role, "content": content} for role, content in spec.get("history", ())]
        history.append({"role": "user", "content": msg.content})
        result = await bot.tool_loop.run(msg, history, system_prompt_override="SYSTEM")
        outcome = {"result": list(result), "replies": msg.replies, "sent": msg.channel.sent}

    for _ in range(20):  # let fire-and-forget bookkeeping (reflection) run
        await asyncio.sleep(0)
    requests = [
        {
            "system": call["system"],
            "tools": _tool_names(call["tools"]),
            "messages": call["messages"],
            "kwargs": call["kwargs"],
        }
        for call in fake.calls
    ]
    judge = [
        {"system": c["system"], "messages": c["messages"], "kwargs": c["kwargs"]}
        for c in fake.chat_calls
    ]
    trajectories = []
    for path in sorted(Path("data/trajectories").glob("*.jsonl")):
        trajectories.extend(_read_jsonl(path))
    return _norm(
        {
            "requests": requests,
            "judge": judge,
            "outcome": outcome,
            "sessions": _session_records(),
            "trajectories": trajectories,
            "audit": _read_jsonl(Path("data/audit.jsonl")),
            "checkpoints": _turn_rows(),
        }
    )


def _freeze_clocks(setattr_) -> None:
    import src.discord.tool_loop_helpers as helpers
    import src.llm.system_prompt as system_prompt

    setattr_(helpers, "current_request_time", lambda: _FROZEN_REQUEST_TIME)
    setattr_(system_prompt, "_format_datetime", lambda _tz: _FROZEN_PROMPT_CLOCK)
    # The prompt names the checkout path; goldens must not depend on it.
    setattr_(system_prompt, "runtime_install_root", lambda: Path("/srv/odin"))


async def _run_isolated(name: str, provider: str, entry: str, setting: str) -> dict:
    """One case in its own empty working directory (OdinBot writes ./data)."""
    previous = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="live-updates-parity-") as work:
        os.chdir(work)
        try:
            return await _run_case(name, provider, entry, setting)
        finally:
            os.chdir(previous)


async def capture_goldens() -> dict:
    """Run every case with the setting missing and write the golden file.

    Only for the tree the goldens describe (master before the feature).
    """
    _freeze_clocks(setattr)
    captured = {}
    for name, provider, entry in _cases():
        key = _key(name, provider, entry)
        captured[key] = await _run_isolated(name, provider, entry, "missing")
    _GOLDEN.write_text(json.dumps(captured, indent=1, sort_keys=True) + "\n")
    return captured


@pytest.fixture(autouse=True)
def _frozen(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _freeze_clocks(monkeypatch.setattr)
    logging.disable(logging.WARNING)
    yield
    logging.disable(logging.NOTSET)


@pytest.mark.parametrize(("name", "provider", "entry"), _cases())
async def test_off_path_matches_master(name, provider, entry):
    goldens = json.loads(_GOLDEN.read_text())
    expected = goldens[_key(name, provider, entry)]
    for setting in ("missing", "false"):
        actual = await _run_isolated(name, provider, entry, setting)
        assert actual == expected, f"{setting}: {_key(name, provider, entry)} differs from master"


@pytest.mark.parametrize("name", list(_SCENARIOS))
async def test_callers_without_the_capability_ignore_the_setting(name):
    """Web and API chat call ``tool_loop.run`` directly: on changes nothing there."""
    goldens = json.loads(_GOLDEN.read_text())
    expected = goldens[_key(name, "codex", "direct")]
    actual = await _run_isolated(name, "codex", "direct", "on")
    assert actual == expected
