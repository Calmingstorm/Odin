"""The remaining places a user can see a model failure use the neutral,
model-agnostic sentences (PR #823 round 2): guest chat, an intake timeout,
web chat's own checks, auto-resume delivery, background summaries and agent
retry reasons."""

from __future__ import annotations

from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.error_presentation import LLM_CONFIG_TEXT, LLM_REFUSED_TEXT, LLM_UNAVAILABLE_TEXT
from src.llm.errors import LLMRequestError
from tests.fakes import FakeLLM, FakeMessage, make_bot

SECRET_LINE = "my password is example_placeholder"


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _bot(script=None, chat=None, **overrides):
    fake = FakeLLM(script or [], chat_responses=chat)
    return make_bot(fake_llm=fake, config_overrides=overrides or None), fake


@pytest.mark.asyncio
async def test_guest_chat_refusal_reads_as_a_refusal():
    bot, _ = _bot(chat=[LLMRequestError("no", code="cyber_policy")])
    bot.permissions.is_guest = lambda uid: True
    msg = FakeMessage("hi")
    await bot.pipeline.run(msg, "hi")
    assert LLM_REFUSED_TEXT in msg.reply_texts


@pytest.mark.asyncio
async def test_an_intake_timeout_never_shows_exception_text():
    bot, _ = _bot()
    bot.sessions.get_task_history = AsyncMock(side_effect=TimeoutError("sample timeout"))
    msg = FakeMessage("hi")
    await bot.pipeline.run(msg, "hi")
    sent = list(msg.reply_texts) + [getattr(m, "content", "") for m in msg.channel.sent]
    assert LLM_UNAVAILABLE_TEXT in sent
    assert not any("sample timeout" in (t or "") or "TimeoutError" in (t or "") for t in sent)


@pytest.mark.asyncio
async def test_web_chat_preflight_rejection_reads_as_configuration():
    from src.web.chat import _do_process_web_chat

    bot, fake = _bot()
    bot.config.llm_provider.model = "gpt-5.4"
    fake.reasoning_effort = "max"
    result = await _do_process_web_chat(bot, "hi", "w", "u", "tester", None)
    assert result["is_error"] is True
    assert result["response"] == LLM_CONFIG_TEXT
    assert fake.calls == [] or len(fake.calls) == 0


@pytest.mark.asyncio
async def test_auto_resume_scrubs_the_reply_before_delivery_and_history():
    from src.discord.turn_resume import TurnResumeManager

    m = object.__new__(TurnResumeManager)
    stored, delivered = [], []
    m._sessions = N(add_message=lambda cid, role, text, **kw: stored.append(text),
                    prune=lambda: None)
    m._delivery = N(send_chunked=AsyncMock(side_effect=lambda msg, text: delivered.append(text)),
                    set_status=AsyncMock())
    m._channel_state = N(active_requests={})
    m._unresolved_ops = lambda row: []
    m._session_revision = lambda cid: 1
    text = "x" * 4_050 + "\n" + SECRET_LINE
    m._tool_loop = N(run_resumed=AsyncMock(return_value=(text, False, False, ["read_file"], False)))

    async def rebuild(key, row):
        return object(), object(), ""

    m._validate_and_rebuild = rebuild
    import asyncio

    locks: dict = {}
    m._channel_lock = lambda cid: locks.setdefault(cid, asyncio.Lock())
    await m._run_auto_resume(N(channel_id="c1"), {}, {1})
    assert delivered and stored
    for out in (delivered[0], stored[0]):
        assert "example_placeholder" not in out
        assert out.startswith("x" * 4_050)  # the long answer survives whole


@pytest.mark.asyncio
async def test_background_summaries_keep_the_first_output_column():
    from src.discord.background_task import BackgroundTask, StepResult, _send_summary

    channel = N(send=AsyncMock())
    task = BackgroundTask(task_id="t", description="files", steps=[{"tool_name": "run_command"}],
                          channel=channel, requester="u")
    task.status = "completed"
    task.results = [StepResult(index=0, tool_name="run_command", description="files",
                               status="ok", output=" M demo.py\n M later.py")]
    await _send_summary(task)
    posted = "\n".join(c.args[0] for c in channel.send.await_args_list)
    assert "**files**:  M demo.py" in posted  # the status column survives the separator


@pytest.mark.asyncio
async def test_agent_retry_reasons_name_no_provider():
    from src.agents.manager import AgentState, _call_llm_with_recovery
    from tests.test_agent_lifecycle import _exec_agent

    agent = _exec_agent(iteration_timeout=0.05, max_lifetime=100000.0)

    async def always_timeout(coro, *, timeout=None):
        try:
            coro.close()
        except Exception:
            pass
        raise TimeoutError()

    from unittest.mock import patch

    iter_cb = AsyncMock(return_value={"text": "x", "tool_calls": []})
    with patch("src.agents.manager.asyncio.wait_for", side_effect=always_timeout):
        await _call_llm_with_recovery(agent, iter_cb, "sys", [],
                                      generation_state={"plan": {"is_codex": True}})
    assert agent.state == AgentState.FAILED
    reasons = " ".join(t.reason or "" for t in agent.state_history)
    assert "model generation hit the iteration wall" in reasons  # the retry branch ran
    assert "Codex" not in reasons


@pytest.mark.asyncio
async def test_chat_shows_the_neutral_sentence_while_the_log_keeps_the_detail(caplog):
    detail = "Codex stream failed: error: flagged; invalid_request; cyber_policy"
    bot, _ = _bot([LLMRequestError(detail, code="cyber_policy")])
    msg = FakeMessage("hi")
    with caplog.at_level("WARNING"):
        await bot.pipeline.run(msg, "hi")
    assert LLM_REFUSED_TEXT in msg.reply_texts
    assert not any("cyber_policy" in t for t in msg.reply_texts)
    # The failure's own record keeps the detail and the traceback.
    failed = [r for r in caplog.records if r.getMessage().startswith("LLM API call failed")]
    assert failed and "cyber_policy" in failed[-1].getMessage()
    assert failed[-1].exc_info and failed[-1].exc_info[0] is LLMRequestError
    assert failed[-1].exc_info[2] is not None  # a real traceback, not just the class


@pytest.mark.asyncio
async def test_guest_chat_failure_record_keeps_the_traceback(caplog):
    bot, _ = _bot(chat=[LLMRequestError("refused", code="cyber_policy")])
    bot.permissions.is_guest = lambda uid: True
    with caplog.at_level("WARNING"):
        await bot.pipeline.run(FakeMessage("hi"), "hi")
    failed = [r for r in caplog.records if r.getMessage().startswith("LLM chat failed")]
    assert failed and failed[-1].exc_info and failed[-1].exc_info[0] is LLMRequestError
    assert failed[-1].exc_info[2] is not None


@pytest.mark.asyncio
async def test_a_subsystem_marked_unavailable_reads_as_unavailable():
    from src.health.subsystem_guard import SubsystemGuard, SubsystemState

    bot, fake = _bot()
    guard = SubsystemGuard()
    guard.register("llm_codex", initial_state=SubsystemState.UNAVAILABLE)
    bot.llm_gateway.subsystem_guard = guard
    msg = FakeMessage("hi")
    await bot.pipeline.run(msg, "hi")
    assert LLM_UNAVAILABLE_TEXT in msg.reply_texts
    assert len(fake.calls) == 0


@pytest.mark.asyncio
async def test_a_refused_generation_ends_a_real_loop_after_one_attempt():
    from tests.characterization.test_autonomous_loop import build as build_loop_bot

    bot, fake = build_loop_bot([LLMRequestError("sample", code="cyber_policy")] * 5)
    loops = bot.loop_manager
    loops._interruptible_wait = AsyncMock(return_value=False)
    started = bot.agent_task_tools._handle_start_loop(
        FakeMessage("hi"), {"goal": "demo", "max_iterations": 5})
    assert "Error" not in started
    info = next(iter(loops._loops.values()))
    await info._task
    assert len(fake.calls) == 1
    assert loops._interruptible_wait.await_count == 0
    assert info.status == "error"


@pytest.mark.asyncio
async def test_a_client_removed_between_loop_generations_reads_as_setup():
    from src.error_presentation import INTERNAL_ERROR_TEXT, LLM_SETUP_TEXT
    from tests.fakes import FakeChannel, tool_call_response

    bot, fake = _bot([tool_call_response(("parse_time", {"expression": "now"}))])
    original = bot.tool_loop._execute_loop_tools

    async def run_then_remove(st, response):
        results = await original(st, response)
        bot.llm_gateway.codex_client = None  # removed between generations
        return results

    bot.tool_loop._execute_loop_tools = run_then_remove
    text = await bot.tool_loop.run_autonomous("loop work", FakeChannel(id=777), None, "4242")
    shown = text if isinstance(text, str) else str(text)
    assert LLM_SETUP_TEXT in shown and INTERNAL_ERROR_TEXT not in shown
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_handoff_and_loop_timeout_records_keep_their_tracebacks(caplog):
    bot, _ = _bot(chat=[LLMRequestError("refused", code="cyber_policy")])
    bot.tool_loop.run = AsyncMock(return_value=("raw skill output", False, False, ["s"], True))
    with caplog.at_level("WARNING"):
        await bot.pipeline.run(FakeMessage("use the skill"), "use the skill")
    handoff = [r for r in caplog.records if r.getMessage().startswith("Codex handoff failed")]
    assert handoff and handoff[-1].exc_info and handoff[-1].exc_info[2] is not None

    bot2, _ = _bot()
    bot2.tool_loop.run = AsyncMock(side_effect=TimeoutError("sample"))
    caplog.clear()
    with caplog.at_level("WARNING"):
        await bot2.pipeline.run(FakeMessage("hi"), "hi")
    timed = [r for r in caplog.records if r.getMessage().startswith("Codex tool loop timed out")]
    assert timed and timed[-1].exc_info and timed[-1].exc_info[2] is not None


@pytest.mark.asyncio
async def test_an_agent_whose_client_disappeared_fails_as_setup_without_a_request():
    from src.error_presentation import agent_llm_failure_label
    from src.llm.errors import LLMNotConfiguredError
    from tests.test_native_agents_tasks import _tools

    tools = _tools()
    with pytest.raises(LLMNotConfiguredError) as ei:
        await tools._agent_generate(
            None, messages=[{"role": "user", "content": "hi"}], sys_prompt="s",
            tool_defs=[], agent_effort="medium", resolved_model="gpt-5.6-terra",
        )
    assert agent_llm_failure_label(ei.value) == "model setup needs attention from the operator"


@pytest.mark.asyncio
async def test_a_missing_agent_client_is_decided_before_an_open_breaker():
    from src.error_presentation import agent_llm_failure_label
    from src.llm.errors import LLMNotConfiguredError
    from src.llm.recovery import RecoveryPolicy
    from tests.test_native_agents_tasks import _tools

    tools = _tools()
    gw = tools._llm_gateway
    breaker = gw.capacity_breaker_for("gpt-5.6-terra", provider="codex")
    for _ in range(breaker.generation_threshold):
        breaker.record_generation_failure()
    before = breaker.snapshot()["failed_generations"]
    gw.recovery_policy = lambda: RecoveryPolicy(deadline_seconds=0)
    with pytest.raises(LLMNotConfiguredError) as ei:
        await tools._agent_generate(
            None, messages=[{"role": "user", "content": "hi"}], sys_prompt="s",
            tool_defs=[], agent_effort="medium", resolved_model="gpt-5.6-terra",
        )
    assert agent_llm_failure_label(ei.value) == "model setup needs attention from the operator"
    assert breaker.snapshot()["failed_generations"] == before


@pytest.mark.asyncio
async def test_a_client_removed_mid_chat_is_setup_even_with_an_open_breaker():
    from src.error_presentation import LLM_SETUP_TEXT
    from src.llm.recovery import RecoveryPolicy
    from src.web.chat import _do_process_web_chat

    bot, fake = _bot()
    breaker = bot.llm_gateway.capacity_breaker_for(bot.config.llm_provider.model,
                                                   provider="codex")
    bot.llm_gateway.recovery_policy = lambda: RecoveryPolicy(deadline_seconds=0)
    original = bot.sessions.get_task_history

    async def history_then_remove(*args, **kwargs):
        result = await original(*args, **kwargs)
        for _ in range(breaker.generation_threshold):
            breaker.record_generation_failure()
        bot.llm_gateway.codex_client = None
        return result

    bot.sessions.get_task_history = history_then_remove
    result = await _do_process_web_chat(bot, "hi", "w", "u", "tester", None)
    assert result["response"] == LLM_SETUP_TEXT
    assert len(fake.calls) == 0
    # Only the failures that opened it: nothing more was charged.
    assert breaker.snapshot()["failed_generations"] == breaker.generation_threshold


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [True, False])
async def test_the_agent_wall_never_resends_an_attempt_that_already_refused(refused):
    import asyncio

    from src.agents.manager import AgentInfo, AgentState, _call_llm_with_recovery
    from src.llm.openai_codex import _note_attempt_refusal

    agent = AgentInfo(id="wall", label="t", goal="t", channel_id="c1", requester_id="u1",
                      requester_name="user", iteration_timeout=0.2)
    agent.transition(AgentState.READY)
    agent.transition(AgentState.EXECUTING)
    calls = 0

    async def callback(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            if refused:
                _note_attempt_refusal()  # what the reader does when refusal text arrives
            await asyncio.sleep(30)  # the stream then stalls past the wall
        return {"text": "second", "tool_calls": []}

    result = await _call_llm_with_recovery(agent, callback, "sys", [],
                                           generation_state={"plan": {"is_codex": True}})
    if refused:
        assert result is None and calls == 1 and agent.recovery_attempts == 0
        assert agent.error == "refused by the model"
    else:
        assert result["text"] == "second" and calls == 2 and agent.recovery_attempts == 1


@pytest.mark.asyncio
async def test_a_refusal_decided_at_the_wall_is_journaled_with_its_reason(caplog):
    import asyncio

    from src.agents.manager import AgentInfo, AgentState, _call_llm_with_recovery
    from src.llm.openai_codex import _note_attempt_refusal

    agent = AgentInfo(id="wall-log", label="t", goal="t", channel_id="c1", requester_id="u1",
                      requester_name="user", iteration_timeout=0.2)
    agent.transition(AgentState.READY)
    agent.transition(AgentState.EXECUTING)

    async def callback(*_args, **_kwargs):
        _note_attempt_refusal()
        await asyncio.sleep(30)

    with caplog.at_level("ERROR"):
        await _call_llm_with_recovery(agent, callback, "sys", [],
                                      generation_state={"plan": {"is_codex": True}})
    record = [r for r in caplog.records if "iteration wall" in r.getMessage()][-1]
    assert record.exc_info and record.exc_info[0] is TimeoutError
    assert record.exc_info[2] is not None and "refused by the model" in record.getMessage()
