"""Off-path parity for Discord auto-steer (``discord.auto_steer``).

With the setting missing or false, a message that arrives while a Discord turn
is running must be handled exactly as before the feature existed: it waits for
the running turn and then runs as its own turn, or the intake gates drop it.
With the setting on and no turn running, nothing changes either.

The goldens were captured by running this module's ``capture_goldens()`` on
master ``89fcec66`` (v4.35.3) and are static for shallow clones. Each case
drives the real ``on_message`` twice: the second message arrives while the
first turn's tool batch runs. The comparison covers every model request,
every Discord send, the session files, trajectories, audit, turn-state rows,
usage rows, status, scrub and guard calls, tasks, timers, sleeps and log
format strings (helpers shared with the live-updates parity harness).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import itertools
import json
import os
import re
import tempfile
from contextvars import Context
from pathlib import Path
from types import SimpleNamespace

import pytest

import discord
from src.llm import cache_session
from src.tools.result_validator import ToolResult
from tests.fakes import (
    FakeAuthor,
    FakeChannel,
    FakeMessage,
    discord_objects,
    text_response,
    tool_call_response,
)
from tests.fakes.discord_objects import FakeAttachment
from tests.test_live_updates_off_parity import (
    _db_rows,
    _digest,
    _freeze_clocks,
    _golden,
    _make_codex_parity_bot,
    _norm,
    _observe,
    _plain_request_digest,
    _read_jsonl,
    _RecordingLLM,
    _session_records,
)

_GOLDEN = Path(__file__).parent / "fixtures" / "auto_steer_off_parity.json"


def _untimed(value):
    """Drop every ``*_ms`` timing field. A tool step here includes the second
    message's arrival, so its measured time varies with machine load (the
    shared volatile-key list predates two-message cases)."""
    if isinstance(value, dict):
        return {k: _untimed(v) for k, v in value.items() if not str(k).endswith("_ms")}
    if isinstance(value, (list, tuple)):
        return [_untimed(v) for v in value]
    return value


def _flat(value):
    return _norm(_untimed(value))
# Scheduling yields that no observer records (``_observe`` records
# ``asyncio.sleep``; this reference is taken before any patch).
_YIELD = asyncio.sleep
BOT_ID = 999_000
GUILD_ID = 424_242
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class _ClientUser:
    """Stands in for bot.user (a discord.ClientUser)."""

    def __init__(self) -> None:
        self.id = BOT_ID
        self.bot = True

    def mentioned_in(self, message) -> bool:
        return f"<@{self.id}>" in (message.content or "")

    def __str__(self) -> str:
        return "OdinParity"


def _uptime(text: str = "") -> object:
    return tool_call_response(("run_command", {"host": "h", "command": "uptime"}), text=text)


AARON = {"id": 12345, "name": "aaron"}
JESS = {"id": 23456, "name": "jess"}
HELPER_BOT = {"id": 34567, "name": "helper", "bot": True}

# Each scenario: the second message (author, text, optional attachment), what
# else happens during the first batch, discord settings, and the provider
# responses for both turns in order.
_SCENARIOS: dict[str, dict] = {
    "idle_single_message": {
        "second": None,
        "responses": [_uptime(), text_response("The server is up.")],
    },
    "same_user_during_batch": {
        "second": {"author": AARON, "content": "also check the disk"},
        "responses": [
            _uptime(),
            text_response("The server is up."),
            text_response("The disk is fine."),
        ],
    },
    "other_user_during_batch": {
        "second": {"author": JESS, "content": "what are you working on?"},
        "responses": [
            _uptime(),
            text_response("The server is up."),
            text_response("Checking the server for Aaron."),
        ],
    },
    "mention_required_ignored_during_batch": {
        "discord": {"require_mention": True},
        "first": f"<@{BOT_ID}> check the server please",
        "second": {"author": JESS, "content": "lunch at noon?"},
        "responses": [_uptime(), text_response("The server is up.")],
    },
    "mention_required_mentioned_during_batch": {
        "discord": {"require_mention": True},
        "first": f"<@{BOT_ID}> check the server please",
        "second": {"author": AARON, "content": f"<@{BOT_ID}> also check the disk"},
        "responses": [
            _uptime(),
            text_response("The server is up."),
            text_response("The disk is fine."),
        ],
    },
    "bot_message_during_batch": {
        "discord": {"respond_to_bots": True},
        "second": {"author": HELPER_BOT, "content": "helper report: disk at 40%"},
        "responses": [
            _uptime(),
            text_response("The server is up."),
            text_response("Noted the helper's disk report."),
        ],
    },
    "steer_and_message_during_batch": {
        "steer": "use the sample only",
        "second": {"author": AARON, "content": "and then check the disk"},
        "responses": [
            _uptime(),
            text_response("Used the sample."),
            text_response("The disk is fine."),
        ],
    },
    "resume_word_during_batch": {
        "second": {"author": AARON, "content": "resume"},
        "responses": [_uptime(), text_response("The server is up.")],
        "spare_responses": [text_response("Nothing to resume.")],
    },
    "image_during_batch": {
        "second": {
            "author": AARON,
            "content": "what about this chart?",
            "attachment": ("chart.png", PNG, "image/png"),
        },
        "responses": [
            _uptime(),
            text_response("The server is up."),
            text_response("The chart is empty."),
        ],
    },
    "dm_same_user_during_batch": {
        "dm": True,
        "second": {"author": AARON, "content": "also check the disk"},
        "responses": [
            _uptime(),
            text_response("The server is up."),
            text_response("The disk is fine."),
        ],
    },
}


def _cases() -> list[str]:
    return list(_SCENARIOS)


def _author(spec: dict) -> FakeAuthor:
    return FakeAuthor(id=spec["id"], name=spec["name"], bot=spec.get("bot", False))


async def _run_case(name: str, setting: str, patch) -> dict:
    spec = _SCENARIOS[name]
    responses = copy.deepcopy(spec["responses"]) + copy.deepcopy(spec.get("spare_responses", []))
    for index, response in enumerate(responses):
        response.server_input_tokens = response.input_tokens = 47 + index
        response.server_output_tokens = response.output_tokens = 11 + index
        response.cached_tokens = 3
    fake = _RecordingLLM(responses, [])
    overrides: dict = {
        "observability": {"context_trace": {"enabled": False}},
        # Relative, so saved attachments stay inside the case's own directory.
        "attachments": {"temp_directory": "data/attachments"},
    }
    discord_settings = dict(spec.get("discord", {}))
    if setting != "missing":
        discord_settings["auto_steer"] = setting == "on"
    if discord_settings:
        overrides["discord"] = discord_settings
    bot = _make_codex_parity_bot(fake, overrides)
    bot._connection.user = _ClientUser()
    bot.channel_state.bot_msg_buffer_delay = 0
    # The next turn's prompt lists the first turn's tool call with its wall
    # clock minute and elapsed milliseconds; pin both (the format stays real).
    track = bot.channel_state.track_recent_action

    def track_pinned(channel_id: str, entry: str) -> None:
        entry = re.sub(r"^- \[\d\d:\d\d UTC\]", "- [00:00 UTC]", entry)
        track(channel_id, re.sub(r"\(\d+ms\)$", "(0ms)", entry))

    patch.setattr(bot.channel_state, "track_recent_action", track_pinned)

    guild = None if spec.get("dm") else SimpleNamespace(id=GUILD_ID)
    channel = FakeChannel(id=77, name="parity", guild=guild)
    first = FakeMessage(
        spec.get("first", "check the server please"),
        author=_author(AARON),
        channel=channel,
        id=424_201,
        guild=guild,
    )
    second = None
    if spec["second"] is not None:
        attachments = []
        if "attachment" in spec["second"]:
            filename, data, content_type = spec["second"]["attachment"]
            attachments.append(FakeAttachment(filename, data, content_type))
        second = FakeMessage(
            spec["second"]["content"],
            author=_author(spec["second"]["author"]),
            channel=channel,
            id=424_202,
            guild=guild,
            attachments=attachments,
        )
    channel_id = str(channel.id)

    deliveries = []
    results = []

    def delivery(kind, send):
        async def record(content=None, *, files=None, **kwargs):
            attachments = [*files] if files else []
            if kwargs.get("file") is not None:
                attachments.append(kwargs["file"])
            payload = [[f.filename, f.fp.getvalue().hex()] for f in attachments]
            extra = {
                k: v.to_dict() if isinstance(v, discord.AllowedMentions) else v
                for k, v in kwargs.items()
                if k != "file"
            }
            deliveries.append([kind, content, payload, extra])
            return await send(content, files=files, **kwargs)

        return record

    for msg, label in ((first, "first"), (second, "second")):
        if msg is not None:
            patch.setattr(msg, "reply", delivery(f"{label}-reply", msg.reply))
    patch.setattr(channel, "send", delivery("channel", channel.send))
    original_run = bot.tool_loop.run

    async def run(*args, **kwargs):
        value = await original_run(*args, **kwargs)
        results.append(value)
        return value

    patch.setattr(bot.tool_loop, "run", run)
    started: list[asyncio.Task | None] = []
    observed_tasks: list = []

    async def settle_second(task: asyncio.Task) -> None:
        """Let the second message pass the gates: until it waits on the
        channel lock or its handling ended (dropped, or a bot buffer flushed
        into the lock)."""
        lock = bot.channel_state.channel_locks.get(channel_id)
        for _ in range(10_000):
            waiters = getattr(lock, "_waiters", None) if lock is not None else None
            flushes = [t for n, t in observed_tasks if n.endswith("_flush_bot_buffer")]
            if waiters or (task.done() and all(t.done() for t in flushes)):
                return
            await _YIELD(0)
        raise AssertionError("the second message never settled")

    async def execute(tool_name, tool_input, **_kwargs):
        if not started:
            if spec.get("steer") is not None:
                bot.channel_state.request_steer(
                    channel_id,
                    spec["steer"],
                    user_id=str(first.author.id),
                    is_admin=True,
                )
            if second is not None:
                task = asyncio.ensure_future(bot.on_message(second))
                started.append(task)
                await settle_second(task)
            else:
                started.append(None)
        return ToolResult(output=f"{tool_input.get('host')}: ok", tool_name=tool_name)

    bot.tool_executor.execute = execute

    with _observe(bot) as (effects, tasks):
        observed_tasks = tasks
        await bot.on_message(first)
        pending = [t for t in started if t is not None]
        pending += [t for n, t in tasks if n.endswith("_flush_bot_buffer")]
        if pending:
            await asyncio.gather(*pending)
        detached = [
            t
            for n, t in tasks
            if n == "in_new_session" or t.get_name().startswith("usage_observe_")
        ]
        if detached:
            await asyncio.gather(*detached)

    assert not fake.responses or spec.get("spare_responses")
    outcome = {
        "results": results,
        "delivery": deliveries,
        "typing": [channel.typing_entered, channel.typing_exited],
        "unused_responses": len(fake.responses),
    }
    trajectories = []
    for path in sorted(Path("data/trajectories").glob("*.jsonl")):
        trajectories.extend(_read_jsonl(path))
    turn_rows = _db_rows("data/turn_state/turns.sqlite3", "turns", "operations")
    for key in ("guards", "scrubs", "reflection", "logs"):
        effects[key] = _digest(_flat(effects[key]))
    return {
        "requests": [hashlib.sha256(request).hexdigest() for request in fake.requests],
        "plain_requests": [_plain_request_digest(request) for request in fake.plain_requests],
        "outcome": _digest(_flat(outcome)),
        "sessions": _digest(_untimed(_session_records())),
        "trajectories": _digest(_flat(trajectories)),
        "audit": _digest(_flat(_read_jsonl(Path("data/audit.jsonl")))),
        "terminal_rows": _digest(_untimed(turn_rows)),
        "usage": _untimed(
            _db_rows(bot.usage_rollup.db_path, "turn_facts", "generation_facts")
        ),
        **effects,
    }


async def _run_isolated(name: str, setting: str) -> dict:
    """One case in its own empty working directory (OdinBot writes ./data)."""
    previous = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="auto-steer-parity-") as work:
        os.chdir(work)
        try:
            with pytest.MonkeyPatch.context() as patch:
                ids = itertools.count(1)
                patch.setattr(cache_session, "_channel_ids", {})
                patch.setattr(cache_session, "_turn_ids", {})
                patch.setattr(cache_session, "new_session_id", lambda: f"parity-cache-{next(ids)}")
                patch.setattr(discord_objects, "_id_counter", itertools.count(500_000))
                return await asyncio.create_task(
                    _run_case(name, setting, patch),
                    context=Context(),
                )
        finally:
            os.chdir(previous)


async def capture_goldens() -> dict:
    """Run every case with the setting missing and write the golden file.

    Only for the tree the goldens describe (master before the feature).
    """
    with pytest.MonkeyPatch.context() as patch:
        _freeze_clocks(patch.setattr)
        captured = {name: await _run_isolated(name, "missing") for name in _cases()}
    _GOLDEN.write_text(json.dumps(captured, indent=1, sort_keys=True) + "\n")
    return captured


@pytest.fixture(autouse=True)
def _frozen(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _freeze_clocks(monkeypatch.setattr)


@pytest.mark.parametrize("name", _cases())
async def test_off_path_matches_master(name):
    expected = _golden(_GOLDEN, name)
    for setting in ("missing", "false"):
        actual = await _run_isolated(name, setting)
        differs = sorted(
            k for k in expected.keys() | actual.keys() if actual.get(k) != expected.get(k)
        )
        assert not differs, f"{setting}: {name} differs from master in {differs}"


async def test_on_with_no_running_turn_matches_master():
    """On, a message that finds the channel idle takes today's path."""
    expected = _golden(_GOLDEN, "idle_single_message")
    assert await _run_isolated("idle_single_message", "on") == expected
