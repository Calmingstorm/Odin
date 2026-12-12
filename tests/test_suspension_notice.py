"""#786: a preserved turn's notice and history marker follow the resume settings.

With the default settings (auto-resume on, 24h) the history marker stays exactly
as it was. With automatic resume off nothing promises an automatic pickup, and a
non-default window is stated as enforced: from the turn's last progress. The
notice a user reads names no model or provider (2026-12-11): it says Odin is
temporarily unavailable.
"""

from __future__ import annotations

import asyncio

import pytest

from src.discord.intake_pipeline import preserved_turn_marker
from src.discord.tool_loop import _suspension_notice
from src.discord.turn_resume import TurnResumeManager
from src.llm.errors import LLMCapacityError
from src.llm.recovery import RecoveryPolicy
from src.turn_state import TurnStateStore, TurnStatus
from tests.fakes import FakeLLM, FakeMessage, make_bot, tool_call_response

FAST_POLICY = RecoveryPolicy(
    deadline_seconds=0.15, backoff_base=0.01, backoff_cap=0.02, retry_after_cap=0.05
)

# The model-agnostic notice for the default settings, and the marker as it read
# before #786 (the defaults must keep it).
DEFAULT_NOTICE = (
    "I'm temporarily unavailable — I retried for ~3 minute(s) without success. "
    "I've preserved everything done so far (2 tool call(s)) and will pick this up "
    "automatically when I'm available again, as long as nothing else happens in this channel. "
    "You can also reply `resume` within 24h to continue manually."
)
DEFAULT_MARKER = (
    "[Previous request was interrupted by a model-capacity outage after using tools "
    "(parse_time, read_file). Its work is PRESERVED and resumable — it auto-resumes when "
    "capacity returns, or the user can say 'resume'.]"
)


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_default_settings_keep_the_notice_exactly():
    assert _suspension_notice(3, 2, True, 24.0, 24.0) == DEFAULT_NOTICE


_HEAD = (
    "I'm temporarily unavailable — I retried for ~3 minute(s) without success. "
    "I've preserved everything done so far (2 tool call(s))"
)
def _auto(hours):
    return (
        ". I'll try to pick this up automatically when I'm available again, for up to "
        f"{hours}h and as long as nothing else happens in this channel. You can also reply "
        "`resume` to try to continue manually. "
    )


_OFF = (
    ". Automatic resume is off here, so it will not continue on its own. "
    "Reply `resume` to try to continue. "
)


@pytest.mark.parametrize(("auto_resume", "retention", "waiter", "expected_tail"), [
    (True, 2.0, 2.0, _auto("2") + "The configured retention is 2h from the last progress."),
    # A saved edit the running manager has not picked up, in both directions: the
    # attempt lasts the shorter window, and the sweep's window is the stated retention.
    (True, 2.0, 12.0, _auto("2") + "The configured retention is 2h from the last progress."),
    (True, 24.0, 12.0, _auto("12") + "The configured retention is 24h from the last progress."),
    (False, 24.0, 24.0, _OFF + "The configured retention is 24h from the last progress."),
    (False, 1.5, 24.0, _OFF + "The configured retention is 1.5h from the last progress."),
])
def test_other_settings_describe_what_will_happen(auto_resume, retention, waiter, expected_tail):
    notice = _suspension_notice(3, 2, auto_resume, retention, waiter)
    assert notice == _HEAD + expected_tail
    assert "model" not in notice and "capacity" not in notice
    assert "will pick this up automatically" not in notice
    assert ("try to pick this up automatically" in notice) is auto_resume
    assert "within 24h" not in notice


class _Settings:
    def __init__(self, settings):
        self._settings = settings

    def resume_settings(self):
        return self._settings


def test_marker_keeps_its_text_when_auto_resume_is_on():
    tools = ["parse_time", "read_file"]
    assert preserved_turn_marker(tools, _Settings((True, 24.0))) == DEFAULT_MARKER
    assert preserved_turn_marker(tools, _Settings((True, 2.0))) == DEFAULT_MARKER


def test_marker_does_not_promise_automatic_resume_when_it_is_off():
    assert preserved_turn_marker([], _Settings((False, 24.0))) == (
        "[Previous request was interrupted by a model-capacity outage. Its work is PRESERVED "
        "and resumable — automatic resume is off, so the user can say 'resume' to continue it.]"
    )


@pytest.mark.parametrize("manager", [object(), None])
def test_marker_falls_back_to_the_default_text(manager):
    assert preserved_turn_marker(["parse_time", "read_file"], manager) == DEFAULT_MARKER


def _capacity_forever(fake):
    def _raise():
        fake.responses.append(_raise)
        raise LLMCapacityError(
            "Codex capacity: server_is_overloaded", provider="codex", model="fake-model"
        )

    return _raise


async def _suspend_with(tmp_path, *, live_ttl_hours=None, **settings):
    fake = FakeLLM([tool_call_response(("parse_time", {"text": "tomorrow"}))])
    bot = make_bot(fake_llm=fake)
    store = TurnStateStore(tmp_path / "ts" / "turns.sqlite3")
    bot.tool_loop._turn_store = store
    bot.llm_gateway._recovery_policy_source = lambda: FAST_POLICY

    async def fetch(_channel_id, _message_id):
        return None

    manager = TurnResumeManager(
        store=store, tool_loop=bot.tool_loop, llm_gateway=bot.llm_gateway,
        channel_state=bot.channel_state, sessions=bot.sessions, delivery=bot.delivery,
        permissions=bot.permissions, tool_catalog=bot.tool_catalog,
        get_config=lambda: bot.config, fetch_message=fetch, **settings,
    )
    bot.tool_loop.attach_turn_resume(manager)
    if live_ttl_hours is not None:
        # The saved setting the expiry sweep reads; the manager keeps its own.
        bot.config.turn_state.resume_ttl_hours = live_ttl_hours
    fake.responses.append(_capacity_forever(fake))
    message = FakeMessage("do the long thing")
    text, _sent, is_error, *_ = await bot.tool_loop.run(
        message, [{"role": "user", "content": message.content}]
    )
    assert is_error is True
    assert store._conn.execute("SELECT status FROM turns").fetchone()[0] == TurnStatus.SUSPENDED
    waiters = len(manager._waiters)
    for task in list(manager._waiters.values()):
        task.cancel()
    await asyncio.sleep(0)
    return text, waiters


async def test_runtime_notice_with_default_settings_is_unchanged(tmp_path):
    text, waiters = await _suspend_with(tmp_path)

    assert text == _suspension_notice(1, 1, True, 24.0, 24.0)
    assert text.endswith("You can also reply `resume` within 24h to continue manually.")
    assert waiters == 1


async def test_runtime_notice_follows_the_managers_auto_resume_setting(tmp_path):
    text, waiters = await _suspend_with(
        tmp_path, auto_resume_enabled=False, resume_ttl_hours=2.0, live_ttl_hours=2.0
    )

    assert text == _suspension_notice(1, 1, False, 2.0, 2.0)
    assert "Automatic resume is off here" in text
    assert "The configured retention is 2h from the last progress." in text
    assert waiters == 0


async def test_runtime_notice_states_the_retention_the_sweep_enforces(tmp_path):
    # A running manager built with 12h while the saved setting (read by the
    # expiry sweep) is already 2h: the notice must not promise 12h.
    text, waiters = await _suspend_with(
        tmp_path, resume_ttl_hours=12.0, live_ttl_hours=2.0
    )

    assert "try to pick this up automatically when I'm available again, for up to 2h" in text
    assert "The configured retention is 2h from the last progress." in text
    assert "12h" not in text
    assert waiters == 1


async def test_runtime_notice_bounds_the_attempt_by_the_running_waiter(tmp_path):
    # The inverse: a 12h waiter with a saved 24h retention. The row stays
    # resumable for 24h, but nothing picks it up automatically after 12h.
    text, waiters = await _suspend_with(
        tmp_path, resume_ttl_hours=12.0, live_ttl_hours=24.0
    )

    assert "will pick this up automatically" not in text
    assert "try to pick this up automatically when I'm available again, for up to 12h" in text
    assert "The configured retention is 24h from the last progress." in text
    assert waiters == 1
