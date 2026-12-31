"""Off-path parity for Discord live updates (``discord.live_updates``).

With the setting missing or false, a Discord turn must behave exactly as it did
before the feature existed. Callers that never pass the capability (web and API
chat use ``tool_loop.run`` directly) must behave the same even with it on.

The goldens were captured by running this module's ``capture_goldens()`` on
master ``1c99cfa3`` and are static for shallow clones. Repeated request and
persistence data is represented by named SHA-256 digests. Requests are captured
at provider entry with no volatile-field filtering; persistence comparisons
omit clocks, leases and redundant digests, not the persisted work.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib.util
import itertools
import json
import logging
import os
import sqlite3
import tempfile
from collections import Counter
from contextlib import contextmanager
from contextvars import Context
from dataclasses import replace
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

import pytest

import discord
from src.discord import completion, intake_pipeline, tool_loop
from src.discord.native_tools.registry import NativeToolEffects
from src.llm import cache_session
from src.llm.errors import LLMCapacityError
from src.tools.result_validator import ToolResult
from tests.fakes import (
    FakeLLM,
    FakeMessage,
    discord_objects,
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
        "occurred_at",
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
    "skill_refresh": {
        "skill_refresh": True,
        "responses": [
            tool_call_response(
                ("edit_skill", {"name": "fixture"}), text="Update: Revising the sample."
            ),
            text_response("The sample was revised."),
        ],
    },
    "skill_handoff": {
        "handoff": True,
        "responses": [_uptime("Update: Collecting the sample.")],
        "chat_responses": ["The skill found a healthy server."],
    },
    "reply_trace_reflection": {
        "reply": True,
        "trace": True,
        "responses": [_uptime("Update: Rechecking the quoted result."), text_response("It is up.")],
    },
    "files_and_chunked_final": {
        "file": True,
        "responses": [
            _uptime("Update: Preparing the report."), text_response("Sample row.\n" * 210),
        ],
    },
    "files_only_final": {
        "file": True,
        "responses": [_uptime("Update: Preparing the attachment."), text_response("")],
    },
    "silent_without_durability": {
        "durability": False,
        "responses": [_uptime("Update: Running a quiet check."), text_response("")],
    },
    "duplicate_admission": {
        "duplicate": True,
        "responses": [_uptime("Update: Checking once."), text_response("It is up.")],
    },
    "stop_during_batch": {
        "stop": True,
        "responses": [_uptime("Update: Starting the check.")],
    },
    "cancel_during_generation": {
        "cancel": True,
        "responses": [_uptime("Update: Running the sample."), asyncio.CancelledError()],
    },
    "suspend_after_batch": {
        "suspend": True,
        "responses": [
            _uptime("Update: Preserving the result."), LLMCapacityError("fixture capacity"),
        ],
    },
}
_PROVIDERS = ("codex", "compat", "ollama")
_DIRECT_CASES = (
    "marked_note_with_tool", "unmarked_text_two_calls", "text_only", "parse_error_batch",
    "two_batches_with_history", "steer_during_batch", "skill_handoff",
)


def _cases() -> list[tuple[str, str, str]]:
    cases = [(name, "codex", "intake") for name in _SCENARIOS]
    cases += [(name, "codex", "direct") for name in _DIRECT_CASES]
    cases += [("marked_note_with_tool", provider, "intake") for provider in _PROVIDERS[1:]]
    cases += [("marked_note_with_tool", "codex", "web")]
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


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _digest(value) -> str:
    return hashlib.sha256(_json_bytes(value)).hexdigest()


def _plain_request_digest(request: bytes) -> str:
    # Master predates #959. Check the exact addition, then hash the original
    # bytes without it. Other plain requests (e.g. summaries) stay untouched.
    if json.loads(request)["system"] == completion.CLASSIFIER_SYSTEM_PROMPT:
        prefix = (
            b"Current date: 2026-01-01. Tools can return facts newer than your training, so a "
            b"newer date, version or event alone is not evidence of fabrication.\\n\\n"
        )
        assert request.count(prefix) == 1
        assert b'"content":"' + prefix in request
        request = request.replace(prefix, b"", 1)
    return hashlib.sha256(request).hexdigest()


class _RecordingLLM(FakeLLM):
    """Capture the entire assembled request, including the bound cache ID."""

    def __init__(self, responses, chat_responses):
        super().__init__(responses, chat_responses)
        self.requests: list[bytes] = []
        self.plain_requests: list[bytes] = []

    def eligible_account_keys_snapshot(self):
        return ()

    async def chat_with_tools(self, messages, system="", tools=None, **kwargs):
        self.requests.append(_json_bytes({
            "cache_session": cache_session.current_session_id(),
            "messages": messages, "system": system, "tools": tools, "kwargs": kwargs,
        }))
        return await super().chat_with_tools(messages, system, tools, **kwargs)

    async def chat(self, messages, system="", **kwargs):
        self.plain_requests.append(_json_bytes({
            "cache_session": cache_session.current_session_id(),
            "messages": messages, "system": system, "kwargs": kwargs,
        }))
        return await super().chat(messages, system, **kwargs)


def _make_codex_parity_bot(fake: _RecordingLLM, overrides: dict):
    # Install the fake before enabling Codex so no real client is constructed.
    fake.auth = SimpleNamespace(is_configured=lambda: True)
    bot = make_bot(fake_llm=fake, config_overrides=overrides)
    bot.config.openai_codex.enabled = True
    bot.config.image.openai.enabled = False
    # A login also exposes Sound and agent spawning, absent from the Codex recordings.
    bot.config.tools.disabled_tools.extend(["generate_audio", "audio_library", "spawn_agent"])
    return bot


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _db_rows(path, *tables) -> dict:
    path = Path(path)
    if not path.exists():
        return {}
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        out: dict[str, list] = {}
        for table in tables:
            rows = []
            for row in con.execute(f"select * from {table} order by rowid"):  # noqa: S608 - fixed names
                item = dict(row)
                for key in ("payload", "result"):
                    if item.get(key):
                        try:
                            item[key] = json.loads(item[key])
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


def _golden(path: Path, key: str) -> dict:
    expected = json.loads(path.read_text())[key]
    # Older recordings counted one append task per audit row.
    expected["tasks"].pop("AuditLogger._append_durable", None)
    return expected


@contextmanager
def _observe(bot):
    """Count existing effects too, so even a short-lived extra task is visible."""
    effects = {key: [] for key in ("status", "scrubs", "guards", "reflection", "writes")}
    tasks = []
    timers = Counter()
    logs = Counter()
    sleeps = []
    loop = asyncio.get_running_loop()

    def watch(patch, owner, name, sink, *, freeze=_norm, asynchronous=False):
        original = getattr(owner, name)

        def record(args, kwargs):
            sink.append(freeze({"args": args, "kwargs": kwargs}))

        @wraps(original)
        def call(*args, **kwargs):
            record(args, kwargs)
            return original(*args, **kwargs)

        @wraps(original)
        async def acall(*args, **kwargs):
            record(args, kwargs)
            return await original(*args, **kwargs)

        patch.setattr(owner, name, acall if asynchronous else call)

    create_task, call_at = loop.create_task, loop.call_at

    def task(coro, *args, **kwargs):
        made = create_task(coro, *args, **kwargs)
        tasks.append((coro.__qualname__, made))
        return made

    def timer(when, callback, *args, **kwargs):
        timers[getattr(callback, "__qualname__", type(callback).__name__)] += 1
        return call_at(when, callback, *args, **kwargs)

    class Handler(logging.Handler):
        def emit(self, record):
            # Keep the format string, not changing timings or sent-message ids.
            logs[f"{record.name}:{record.levelname}:{record.msg}"] += 1

    logger = logging.getLogger("odin")
    handler = Handler()
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(loop, "create_task", task)
            patch.setattr(loop, "call_at", timer)
            watch(patch, asyncio, "sleep", sleeps, asynchronous=True)
            watch(patch, bot.delivery, "set_status", effects["status"], asynchronous=True)
            watch(patch, intake_pipeline, "scrub_response_secrets", effects["scrubs"])
            watch(patch, tool_loop, "scrub_output_secrets", effects["scrubs"])
            for name in (
                "detect_fabrication", "detect_promise_without_action", "detect_tool_unavailable",
                "detect_hedging", "detect_code_hedging", "detect_premature_failure",
            ):
                watch(patch, tool_loop, name, effects["guards"],
                      freeze=lambda call, name=name: [name, _norm(call)])
            watch(patch, bot.turn_recorder, "_operational_reflection", effects["reflection"],
                  asynchronous=True)
            store = bot.tool_loop._turn_store
            if store is not None:
                # Store methods see the actual WI-1..5 data immediately before
                # SQLite, not the terminal row that overwrites it later.
                for name in ("checkpoint_sync", "record_intents_sync", "mark_running_sync",
                             "settle_op_sync", "settle_interrupted_sync"):
                    def write(call, name=name):
                        args = call["args"][1:]  # first arg is the lease
                        return [name, _digest(_norm([args, call["kwargs"]]))]

                    watch(patch, store, name, effects["writes"], freeze=write)

            hub = getattr(bot.channel_state, "live_updates", None)
            if hub is not None:
                # Make admission possible: an unbound hub would hide bugs.
                hub.bind_transport(SimpleNamespace(
                    callback_generation=lambda: 1, owns=lambda g: g == 1,
                    connection_availability=lambda: SimpleNamespace(available=True),
                ))
                watch(patch, hub, "open_segment", effects.setdefault("live_segments", []),
                      freeze=lambda _: "opened")
                from src.discord import live_updates

                watch(patch, live_updates, "scrub_response_secrets", effects["scrubs"])
            yield effects, tasks
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
    effects.update(tasks=dict(Counter(t.get_name() if not t.get_name().startswith("Task-") else name
                                      for name, t in tasks)), timers=dict(timers),
                   sleeps=sleeps, logs=dict(logs))
    # Both suites compare the ordered audit rows, not how the disk batched them.
    effects["tasks"].pop("AuditLogger._append_durable", None)
    if not effects.get("live_segments"):
        effects.pop("live_segments", None)


async def _run_case(name: str, provider: str, entry: str, setting: str, patch) -> dict:
    spec = _SCENARIOS[name]
    responses = copy.deepcopy(spec["responses"])
    for index, response in enumerate(responses):
        if not isinstance(response, BaseException):
            response.server_input_tokens = response.input_tokens = 47 + index
            response.server_output_tokens = response.output_tokens = 11 + index
            response.cached_tokens = 3
    fake = _RecordingLLM(responses, spec.get("chat_responses", []))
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
    overrides["observability"] = {"context_trace": {"enabled": spec.get("trace", False)}}
    if spec.get("durability") is False:
        overrides["turn_state"] = {"enabled": False}
    if provider == "codex":
        bot = _make_codex_parity_bot(fake, overrides)
    else:
        bot = make_bot(config_overrides=overrides)
        if provider == "compat":
            bot.llm_gateway.compatible_client = fake
        elif provider == "ollama":
            bot.llm_gateway.ollama_client = fake

    msg = FakeMessage("check the server please", id=424242)
    if entry == "web":
        msg._odin_source = "web"
    if spec.get("reply"):
        msg.type = discord.MessageType.reply
        msg.reference = SimpleNamespace(
            type=discord.MessageReferenceType.default, message_id=123, channel_id=msg.channel.id,
            resolved=SimpleNamespace(
                id=123, channel=msg.channel, author=discord_objects.FakeAuthor(id=777),
                content="Earlier report: the test host was down.", embeds=[], attachments=[],
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
            cached_message=None,
        )
    channel_id = str(msg.channel.id)
    steer = spec.get("steer")

    steered = []
    stop_waiter = None
    deliveries = []
    result = []

    def delivery(kind, send):
        async def record(content=None, *, files=None, **kwargs):
            attachments = [*files] if files else []
            if kwargs.get("file") is not None:
                attachments.append(kwargs["file"])
            payload = [[f.filename, f.fp.getvalue().hex()] for f in attachments]
            extra = {k: v.to_dict() if isinstance(v, discord.AllowedMentions) else v
                     for k, v in kwargs.items() if k != "file"}
            deliveries.append([kind, content, payload, extra])
            return await send(content, files=files, **kwargs)
        return record

    patch.setattr(msg, "reply", delivery("reply", msg.reply))
    patch.setattr(msg.channel, "send", delivery("channel", msg.channel.send))
    original_run = bot.tool_loop.run

    async def run(*args, **kwargs):
        value = await original_run(*args, **kwargs)
        result.append(value)
        return value

    patch.setattr(bot.tool_loop, "run", run)

    async def execute(tool_name, tool_input, **_kwargs):
        nonlocal stop_waiter
        if steer is not None and not steered:
            steered.append(steer)
            bot.channel_state.request_steer(
                channel_id, steer, user_id=str(msg.author.id), is_admin=True
            )
        if spec.get("file"):
            bot.channel_state.pending_files[channel_id] = [(b"uptime=3d\n", "sample.txt")]
        if spec.get("stop"):
            request_id, stop_waiter = bot.channel_state.request_stop(channel_id)
            assert request_id == str(msg.id)
        return ToolResult(output=f"{tool_input.get('host')}: ok", tool_name=tool_name)

    bot.tool_executor.execute = execute
    if name == "unmarked_text_two_calls":
        # Release both fake tools in request order once both RUNNING writes
        # finish. Otherwise a fast flush can let the first tool finish its
        # entire audit trail before the second even starts executing.
        before_tool = tool_loop.TurnDurability.before_tool
        second_ready = asyncio.Event()
        first_released = asyncio.Event()

        async def start_together(durability, block):
            await before_tool(durability, block)
            if block.id == "call-1":
                await second_ready.wait()
                first_released.set()
            else:
                second_ready.set()
                await first_released.wait()

        patch.setattr(tool_loop.TurnDurability, "before_tool", start_together)
    if spec.get("handoff"):
        patch.setattr(bot.skill_manager, "should_handoff_to_codex", lambda n: n == "run_command")
    if spec.get("skill_refresh"):
        builder = bot.tool_loop._prompt_builder
        original_build = builder.build_full_prompt
        refreshed = False

        def build(*args, **kwargs):
            prompt = original_build(*args, **kwargs)
            return prompt + "\nFixture skill refreshed." if refreshed else prompt

        async def dispatch(name, *_args, **_kwargs):
            nonlocal refreshed
            assert name == "edit_skill"
            refreshed = True
            return "Updated fixture skill", NativeToolEffects(rebuild_system_prompt=True)

        patch.setattr(builder, "build_full_prompt", build)
        patch.setattr(bot.tool_loop._native_tools, "dispatch", dispatch)
    if spec.get("suspend"):
        # Drive the real exhausted-capacity handling without clock/backoff waits.
        policy = replace(bot.llm_gateway.recovery_policy(), deadline_seconds=0)
        patch.setattr(bot.llm_gateway, "recovery_policy", lambda: policy)
    for role, content in spec.get("history", ()):
        bot.sessions.add_message(channel_id, role, content)

    async def turn():
        if entry == "intake":
            await bot.on_message(msg)
        else:
            history = [
                {"role": role, "content": content} for role, content in spec.get("history", ())
            ]
            history.append({"role": "user", "content": msg.content})
            await bot.tool_loop.run(msg, history, system_prompt_override="SYSTEM")

    cancelled = False
    with _observe(bot) as (effects, tasks):
        try:
            await turn()
            if spec.get("duplicate"):
                await turn()
        except asyncio.CancelledError:
            if not spec.get("cancel"):
                raise
            cancelled = True
        detached = [
            t for n, t in tasks
            if n == "in_new_session" or t.get_name().startswith("usage_observe_")
        ]
        if detached:
            await asyncio.gather(*detached)
        # Suspension is covered here, but its automatic resume is not.
        waiters = [t for _, t in tasks if t.get_name().startswith("turn-resume:")]
        for waiter in waiters:
            waiter.cancel()
        if waiters:
            await asyncio.gather(*waiters, return_exceptions=True)

    assert not fake.responses
    if spec.get("trace"):
        assert any("Earlier report" in request.decode() for request in fake.requests)
    outcome = {
        "result": result, "delivery": deliveries, "cancelled": cancelled,
        "typing": [msg.channel.typing_entered, msg.channel.typing_exited],
        "stop": stop_waiter.result() if stop_waiter is not None else None,
    }
    trajectories = []
    for path in sorted(Path("data/trajectories").glob("*.jsonl")):
        trajectories.extend(_read_jsonl(path))
    if spec.get("trace"):
        assert trajectories[0]["context_trace"]["sections"]
        assert effects["reflection"][0]["kwargs"]["tool_details"][0]["tool"] == "run_command"
    turn_rows = _db_rows("data/turn_state/turns.sqlite3", "turns", "operations")
    if entry == "web" or spec.get("durability") is False:
        assert not turn_rows.get("turns")
    for key in ("guards", "scrubs", "reflection", "logs"):
        effects[key] = _digest(_norm(effects[key]))
    return {
        "requests": [hashlib.sha256(request).hexdigest() for request in fake.requests],
        "plain_requests": [_plain_request_digest(request) for request in fake.plain_requests],
        "outcome": _digest(_norm(outcome)),
        "sessions": _digest(_session_records()),
        "trajectories": _digest(_norm(trajectories)),
        "audit": _digest(_norm(_read_jsonl(Path("data/audit.jsonl")))),
        "terminal_rows": _digest(turn_rows),
        "usage": _db_rows(bot.usage_rollup.db_path, "turn_facts", "generation_facts"),
        **effects,
    }


def _freeze_clocks(setattr_) -> None:
    import src.discord.tool_loop_helpers as helpers
    import src.llm.system_prompt as system_prompt
    import src.turn_state.durability as durability

    setattr_(helpers, "current_request_time", lambda: _FROZEN_REQUEST_TIME)
    setattr_(completion, "datetime", SimpleNamespace(
        now=lambda tz: datetime(2026, 1, 1, tzinfo=tz),
    ))
    setattr_(system_prompt, "_format_datetime", lambda _tz: _FROZEN_PROMPT_CLOCK)
    # The prompt names the checkout path; goldens must not depend on it.
    setattr_(system_prompt, "runtime_install_root", lambda: Path("/srv/odin"))
    # Pin the code version stamped by admission, and optional catalog features.
    setattr_(durability, "_code_version", lambda: "4.34.0")
    find_spec = importlib.util.find_spec
    setattr_(importlib.util, "find_spec", lambda name, *a, **kw: (
        None if name in ("pymupdf", "fitz") else find_spec(name, *a, **kw)
    ))


async def _run_isolated(name: str, provider: str, entry: str, setting: str) -> dict:
    """One case in its own empty working directory (OdinBot writes ./data)."""
    previous = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="live-updates-parity-") as work:
        os.chdir(work)
        try:
            with pytest.MonkeyPatch.context() as patch:
                ids = itertools.count(1)
                patch.setattr(cache_session, "_channel_ids", {})
                patch.setattr(cache_session, "_turn_ids", {})
                patch.setattr(cache_session, "new_session_id", lambda: f"parity-cache-{next(ids)}")
                patch.setattr(discord_objects, "_id_counter", itertools.count(500_000))
                # The runner binds turn context for its enclosing task's life.
                # Do not let it leak into the next case or the next setting.
                return await asyncio.create_task(
                    _run_case(name, provider, entry, setting, patch), context=Context(),
                )
        finally:
            os.chdir(previous)


async def capture_goldens() -> dict:
    """Run every case with the setting missing and write the golden file.

    Only for the tree the goldens describe (master before the feature).
    """
    with pytest.MonkeyPatch.context() as patch:
        _freeze_clocks(patch.setattr)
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


@pytest.mark.parametrize(("name", "provider", "entry"), _cases())
async def test_off_path_matches_master(name, provider, entry):
    expected = _golden(_GOLDEN, _key(name, provider, entry))
    for setting in ("missing", "false"):
        actual = await _run_isolated(name, provider, entry, setting)
        assert actual == expected, f"{setting}: {_key(name, provider, entry)} differs from master"


@pytest.mark.parametrize(("name", "entry"), [(n, "direct") for n in _DIRECT_CASES] + [
    ("marked_note_with_tool", "web"),
])
async def test_callers_without_the_capability_ignore_the_setting(name, entry):
    """Web and API chat call ``tool_loop.run`` directly: on changes nothing there."""
    expected = _golden(_GOLDEN, _key(name, "codex", entry))
    actual = await _run_isolated(name, "codex", entry, "on")
    assert actual == expected
