"""Resume admission + execution pins (src/discord/turn_resume.py).

Drives real suspend→resume cycles through the actual runner and store:
explicit resume completes the preserved work with full transcript
continuity; every admission rejection (deleted / edited / wrong author) is
terminal; the unmatched-block repair synthesizes truthful results from the
ledger and never re-executes anything.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import src.discord.turn_resume as tr
from src.discord.turn_resume import TurnResumeManager
from src.llm.errors import LLMCapacityError, LLMRequestError
from src.llm.recovery import RecoveryPolicy
from src.turn_state import OpState, TurnStateStore, TurnStatus
from tests.fakes import FakeLLM, FakeMessage, make_bot, text_response, tool_call_response

FAST_POLICY = RecoveryPolicy(
    deadline_seconds=0.15, backoff_base=0.01, backoff_cap=0.02, retry_after_cap=0.05
)


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def capacity_forever(fake):
    def _raise():
        fake.responses.append(_raise)
        raise LLMCapacityError(
            "Codex capacity: server_is_overloaded", provider="codex", model="fake-model"
        )

    return _raise


class Harness:
    """A bot + store + resume manager sharing one fetchable message registry."""

    def __init__(self, script, tmp_path):
        self.fake = FakeLLM(script)
        self.bot = make_bot(fake_llm=self.fake)
        self.store = TurnStateStore(tmp_path / "ts" / "turns.sqlite3")
        self.bot.tool_loop._turn_store = self.store
        self.bot.llm_gateway._recovery_policy_source = lambda: FAST_POLICY
        self.messages: dict[tuple[str, str], object] = {}
        self.released_workloads = []

        async def fetch(channel_id: str, message_id: str):
            return self.messages.get((channel_id, message_id))

        self.manager = TurnResumeManager(
            store=self.store,
            tool_loop=self.bot.tool_loop,
            llm_gateway=self.bot.llm_gateway,
            channel_state=self.bot.channel_state,
            sessions=self.bot.sessions,
            delivery=self.bot.delivery,
            permissions=self.bot.permissions,
            tool_catalog=self.bot.tool_catalog,
            get_config=lambda: self.bot.config,
            fetch_message=fetch,
            release_workload=self.released_workloads.append,
        )
        self.bot.tool_loop._on_turn_suspended = self.manager.on_turn_suspended

    def register(self, msg):
        self.messages[(str(msg.channel.id), str(msg.id))] = msg

    async def run(self, msg):
        self.register(msg)
        return await self.bot.tool_loop.run(
            msg, [{"role": "user", "content": msg.content}]
        )

    def row(self, cols="status, payload"):
        return self.store._conn.execute(f"SELECT {cols} FROM turns").fetchone()


async def suspend_turn(tmp_path, script=None):
    h = Harness(
        script
        if script is not None
        else [tool_call_response(("parse_time", {"text": "tomorrow"}))],
        tmp_path,
    )
    h.fake.responses.append(capacity_forever(h.fake))
    original = FakeMessage("do the long thing")
    text, _, is_error, *_ = await h.run(original)
    assert is_error is True
    assert h.row()[0] == TurnStatus.SUSPENDED
    # Cancel any auto-waiter the suspension registered — these tests drive
    # the explicit path deterministically.
    for task in list(h.manager._waiters.values()):
        task.cancel()
    await asyncio.sleep(0)
    return h, original


def resume_msg(original, content="resume", author=None):
    return FakeMessage(content, author=author or original.author, channel=original.channel)


def rewrite_payload_with_valid_digest(store, payload_text: str) -> None:
    """Bypass payload-integrity only when a test targets codec validation."""
    import hashlib

    digest = hashlib.sha256(payload_text.encode()).hexdigest()
    store._conn.execute(
        "UPDATE turns SET payload=?, payload_digest=?", [payload_text, digest]
    )
    store._conn.commit()


def make_breaker_probe_ready(h):
    """Model the production timeline where the breaker cooldown has elapsed
    by the time a resume happens (suspension→resume is minutes, cooldown is
    seconds-to-minutes): admit + succeed one probe so the breaker closes."""
    breaker = h.bot.llm_gateway.capacity_breaker_for()
    token = breaker.acquire_attempt()
    if not isinstance(token, float):
        breaker.attempt_succeeded(token)
    else:  # still pacing — force the window open for the test
        breaker._opened_at = 0.0
        token = breaker.acquire_attempt()
        if not isinstance(token, float):
            breaker.attempt_succeeded(token)


def heal_capacity(h, *responses):
    """Capacity is back: replace the self-rearming raiser and close the breaker."""
    h.fake.responses.clear()
    h.fake.responses.extend(responses)
    make_breaker_probe_ready(h)


class TestCalibrationReleaseTotality:
    def test_release_callback_failure_never_breaks_terminal_resolution(self, tmp_path):
        h = Harness([], tmp_path)

        def broken(_key):
            raise RuntimeError("observer down")

        h.manager._release_workload = broken
        h.manager._release_calibration(tr.TurnKey("discord", "c", "m"))


    async def test_rebuild_author_mismatch_is_terminal_and_releases(self, tmp_path):
        from tests.fakes.discord_objects import FakeAuthor

        h, original = await suspend_turn(tmp_path)
        key = tr.TurnKey("discord", str(original.channel.id), str(original.id))
        row = h.store.load_resumable_sync(key)
        assert row is not None
        h.messages[(str(original.channel.id), str(original.id))] = FakeMessage(
            original.content,
            author=FakeAuthor(id=999999, name="intruder"),
            channel=original.channel,
        )

        rebuilt, message, reason = await h.manager._validate_and_rebuild(key, row)

        assert rebuilt is None and message is None
        assert reason == "the original author no longer matches"
        assert h.row()[0] == TurnStatus.TERMINAL_REJECTED
        assert h.released_workloads == [key]


class TestExplicitResume:
    async def test_resume_completes_preserved_work_with_continuity(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("Finished what I started."))

        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        text, _, is_error, tools_used, _ = result
        assert text == "Finished what I started."
        assert is_error is False
        assert tools_used == ["parse_time"]  # restored, not re-run

        # Transcript continuity: the resumed LLM call saw the earlier
        # tool_use + matched tool_result from before the outage.
        resumed_call = h.fake.calls[-1]["messages"]
        blocks = [
            b
            for m in resumed_call
            if isinstance(m.get("content"), list)
            for b in m["content"]
            if isinstance(b, dict)
        ]
        assert any(b.get("type") == "tool_use" for b in blocks)
        assert any(b.get("type") == "tool_result" for b in blocks)
        # The tool was NOT re-executed on resume (ledger untouched, still 1 op).
        ops = h.store._conn.execute("SELECT COUNT(*) FROM operations").fetchone()
        assert ops[0] == 1
        assert h.row()[0] == TurnStatus.TERMINAL_COMPLETED

    async def test_consumed_guard_budget_survives_resume(self, tmp_path):
        # Suspended AFTER the hedging guard consumed its one-shot budget:
        # the resumed turn must NOT get a fresh one — hedging again ends the
        # turn (guard-terminal), it is not retried a second time.
        h, original = await suspend_turn(
            tmp_path, script=[text_response("Shall I proceed with the deployment now?")]
        )
        payload = json.loads(h.row()[1])
        assert payload["fields"]["hedging_retried"] is True

        heal_capacity(h, text_response("Shall I proceed with the deployment now?"))
        calls_before = len(h.fake.calls)
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        # One LLM call on resume: the guard flag was restored as consumed, so
        # no second hedging retry generation was granted (hedging again is
        # guard-terminal, not another free retry).
        assert len(h.fake.calls) - calls_before == 1

    async def test_wrong_author_gets_notice(self, tmp_path):
        from tests.fakes.discord_objects import FakeAuthor

        h, original = await suspend_turn(tmp_path)
        intruder = FakeAuthor(id=999999, name="intruder")
        result = await h.manager.try_explicit_resume(
            resume_msg(original, author=intruder)
        )
        assert result is not None
        assert "only the person" in result[0]
        assert h.row()[0] == TurnStatus.SUSPENDED  # untouched

    async def test_edited_original_is_terminal_rejected(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        original.content = "do the long thing (edited)"
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert "edited" in result[0]
        assert h.row()[0] == TurnStatus.TERMINAL_REJECTED
        assert h.row()[1] is None  # payload compacted
        assert len(h.released_workloads) == 1

    async def test_deleted_original_is_terminal_rejected(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        h.messages.clear()  # fetch returns None
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert "gone" in result[0]
        assert h.row()[0] == TurnStatus.TERMINAL_REJECTED
        assert len(h.released_workloads) == 1

    @staticmethod
    def _discord_error(error_type, *, code: int, status: int):
        response = type("Response", (), {"status": status, "reason": "test", "headers": {}})()
        return error_type(response, {"code": code, "message": "test"})

    async def test_confirmed_not_found_is_terminal_but_fetch_outage_preserves_lease(self, tmp_path):
        import discord

        h, original = await suspend_turn(tmp_path)
        key = tr.TurnKey("discord", str(original.channel.id), str(original.id))

        async def missing(*_args):
            raise self._discord_error(discord.NotFound, code=10008, status=404)

        h.manager._fetch_message = missing
        rebuilt, message, reason = await h.manager._validate_and_rebuild(
            key, h.store.load_resumable_sync(key)
        )

        assert rebuilt is None and message is None
        assert reason == "the original message is gone"
        assert h.row()[0] == TurnStatus.TERMINAL_REJECTED

        h2, original2 = await suspend_turn(tmp_path / "outage")
        key2 = tr.TurnKey("discord", str(original2.channel.id), str(original2.id))

        async def unavailable(*_args):
            raise ConnectionError("gateway reset")

        h2.manager._fetch_message = unavailable
        rebuilt, message, reason = await h2.manager._validate_and_rebuild(
            key2, h2.store.load_resumable_sync(key2)
        )

        assert rebuilt is None and message is None
        assert reason == "the original message could not be fetched yet"
        assert h2.row()[0] == TurnStatus.SUSPENDED
        assert h2.released_workloads == []

    async def test_fetch_permission_failure_is_truthful_and_keeps_turn_resumable(self, tmp_path):
        import discord

        h, original = await suspend_turn(tmp_path)
        key = tr.TurnKey("discord", str(original.channel.id), str(original.id))

        async def forbidden(*_args):
            raise self._discord_error(discord.Forbidden, code=50013, status=403)

        h.manager._fetch_message = forbidden
        rebuilt, message, reason = await h.manager._validate_and_rebuild(
            key, h.store.load_resumable_sync(key)
        )

        assert rebuilt is None and message is None
        assert reason == "Discord currently denies access to the original message"
        assert h.row()[0] == TurnStatus.SUSPENDED
        assert h.released_workloads == []

    async def test_non_trigger_and_no_checkpoint_pass_through(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        assert await h.manager.try_explicit_resume(
            resume_msg(original, content="what's the weather")
        ) is None
        # A trigger in a channel WITHOUT preserved work is a normal message.
        from tests.fakes.discord_objects import FakeChannel

        other_channel_msg = FakeMessage("resume", channel=FakeChannel(id=999888777))
        assert await h.manager.try_explicit_resume(other_channel_msg) is None

    async def test_second_resume_finds_nothing(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("done"))
        assert await h.manager.try_explicit_resume(resume_msg(original)) is not None
        # Terminal now — a second `resume` is just a normal message.
        assert await h.manager.try_explicit_resume(resume_msg(original)) is None

    async def test_resumed_generation_budget_is_remaining_not_fresh(self, tmp_path):
        # Capacity STILL down at resume: the interrupted generation gets its
        # REMAINING budget (~0 → one attempt), then re-suspends. No fresh
        # five minutes for a generation that already spent its budget.
        h, original = await suspend_turn(tmp_path)
        make_breaker_probe_ready(h)
        attempts_before = len(h.fake.calls)
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        text = result[0]
        assert "preserved" in text  # re-suspended, work still safe
        assert h.row()[0] == TurnStatus.SUSPENDED
        # Exactly ONE attempt was made (zero-budget semantics).
        assert len(h.fake.calls) == attempts_before + 1
        for task in list(h.manager._waiters.values()):
            task.cancel()


class TestAutoResume:
    async def test_auto_resume_fires_when_capacity_returns(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tr, "_AUTO_POLL_SECONDS", 0.02)
        h, original = await suspend_turn(tmp_path)
        delivery_started = asyncio.Event()
        allow_delivery = asyncio.Event()
        send_chunked = h.bot.delivery.send_chunked

        async def gated_delivery(message, text):
            delivery_started.set()
            await allow_delivery.wait()
            await send_chunked(message, text)

        # The terminal state is persisted before delivery. Hold that boundary
        # open so the test proves terminal state alone is not delivery proof.
        monkeypatch.setattr(h.bot.delivery, "send_chunked", gated_delivery)
        # Heal capacity + re-register the waiter (suspend_turn cancelled it).
        heal_capacity(h, text_response("Auto-finished."))
        rows = h.store.list_suspended_sync("discord")
        from src.turn_state import TurnKey

        key = TurnKey("discord", rows[0]["channel_id"], rows[0]["message_id"])
        h.manager.on_turn_suspended(key, rows[0]["generation"])
        try:
            await asyncio.wait_for(delivery_started.wait(), timeout=12)
            assert h.row()[0] == TurnStatus.TERMINAL_COMPLETED
            assert original.replies == []  # held at the delivery boundary
        finally:
            allow_delivery.set()

        async def reply_landed():
            while not any("Auto-finished." in (r["content"] or "") for r in original.replies):
                await asyncio.sleep(0.01)

        # Check the externally observable contract, not merely terminal state.
        await asyncio.wait_for(reply_landed(), timeout=2)
        assert h.row()[0] == TurnStatus.TERMINAL_COMPLETED

    async def test_auto_resume_stands_down_when_session_advances(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(tr, "_AUTO_POLL_SECONDS", 0.02)
        h, original = await suspend_turn(tmp_path)
        # Capacity text is scripted but the breaker stays OPEN (pacing) so
        # the waiter loops without resuming yet.
        h.fake.responses.clear()
        h.fake.responses.append(text_response("should never send"))
        rows = h.store.list_suspended_sync("discord")
        from src.turn_state import TurnKey

        key = TurnKey("discord", rows[0]["channel_id"], rows[0]["message_id"])
        h.manager.on_turn_suspended(key, rows[0]["generation"])
        await asyncio.sleep(0.06)  # waiter parked while the breaker paces
        # A real intervening turn appends user + assistant (+2) — beyond the
        # single preservation-marker growth (+1) the waiter tolerates.
        h.bot.sessions.add_message(str(original.channel.id), "user", "new topic")
        h.bot.sessions.add_message(str(original.channel.id), "assistant", "answered")
        await asyncio.sleep(0.02)
        make_breaker_probe_ready(h)  # capacity "returns" AFTER the advance
        await asyncio.sleep(0.3)
        assert h.row()[0] == TurnStatus.SUSPENDED  # stood down, still resumable
        for task in list(h.manager._waiters.values()):
            task.cancel()


class TestUnmatchedBlockRepair:
    def test_repair_synthesizes_truthful_results(self):
        messages = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "a", "name": "run_command", "input": {}},
                {"type": "tool_use", "id": "b", "name": "run_command", "input": {}},
                {"type": "tool_use", "id": "c", "name": "run_command", "input": {}},
            ]},
        ]
        operations = [
            {"tool_call_id": "a", "state": OpState.APPLIED, "result": "real output",
             "tool_name": "run_command", "generation_seq": 1},
            {"tool_call_id": "b", "state": OpState.OUTCOME_UNKNOWN, "result": None,
             "tool_name": "run_command", "generation_seq": 1},
            # "c" has no ledger row: intent was never recorded → never ran.
        ]
        TurnResumeManager._repair_unmatched_tool_use(messages, operations, generation_seq=1)
        assert messages[-1]["role"] == "user"
        by_id = {b["tool_use_id"]: b["content"] for b in messages[-1]["content"]}
        assert by_id["a"] == "real output"
        assert "outcome unknown" in by_id["b"]
        assert "never ran" in by_id["c"]

    def test_matched_transcript_is_untouched(self):
        messages = [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "a", "name": "t", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "a", "content": "ok"},
            ]},
        ]
        before = json.loads(json.dumps(messages))
        TurnResumeManager._repair_unmatched_tool_use(messages, [], generation_seq=1)
        assert messages == before


class TestReusedToolCallIdRepair:
    def test_duplicate_operation_identity_is_refused(self):
        messages = [{"role": "assistant", "content": [
            {"type": "tool_use", "id": "X"}
        ]}]
        operations = [
            {"generation_seq": 2, "tool_call_id": "X", "state": OpState.APPLIED,
             "result": "first result"},
            {"generation_seq": 2, "tool_call_id": "X", "state": OpState.APPLIED,
             "result": "second result"},
        ]

        with pytest.raises(ValueError, match="duplicate operation identity"):
            TurnResumeManager._repair_unmatched_tool_use(
                messages, operations, generation_seq=2
            )

    @pytest.mark.parametrize(
        ("generation_two", "expected"),
        [
            (dict(state=OpState.APPLIED, result="second output"), "second output"),
            (dict(state=OpState.DEFINITELY_FAILED, result=None), "outcome unknown"),
            (dict(state=OpState.DEFINITELY_FAILED, result=None,
                  effect_class="EFFECT_FREE_OBSERVATION"), "Interrupted observation"),
            (None, "never ran"),
        ],
    )
    def test_reused_id_is_answered_from_its_own_generation(self, generation_two, expected):
        messages = [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "X"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "X",
                                          "content": "first output"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "X"}]},
        ]
        operations = [{"generation_seq": 1, "tool_call_id": "X", "state": OpState.APPLIED,
                       "result": "first output"}]
        if generation_two is not None:
            operations.append({"generation_seq": 2, "tool_call_id": "X", **generation_two})
        TurnResumeManager._repair_unmatched_tool_use(messages, operations, generation_seq=2)
        assert len(messages) == 4
        (result,) = messages[-1]["content"]
        assert result["tool_use_id"] == "X"
        assert expected in result["content"]
        assert "first output" not in result["content"]

    def test_duplicate_ids_in_final_message_each_receive_one_result(self):
        messages = [{"role": "assistant", "content": [
            {"type": "tool_use", "id": "X"}, {"type": "tool_use", "id": "X"}
        ]}]
        TurnResumeManager._repair_unmatched_tool_use(messages, [], generation_seq=2)
        assert [block["tool_use_id"] for block in messages[-1]["content"]] == ["X", "X"]

    def test_unmatched_use_outside_final_message_is_rejected(self):
        messages = [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "X"}]},
            {"role": "user", "content": "unrelated"},
        ]
        with pytest.raises(ValueError, match="outside the checkpoint"):
            TurnResumeManager._repair_unmatched_tool_use(messages, [], generation_seq=1)

    async def test_crash_with_reused_id_resumes_with_every_call_answered(self, tmp_path):
        import shutil
        import sqlite3

        from src.llm.types import LLMResponse, ToolCall
        from src.tools.result_validator import ToolResult

        def calls(*specs):
            return LLMResponse(
                text="",
                tool_calls=[ToolCall(id=i, name=n, input=a) for i, n, a in specs],
                stop_reason="tool_use",
                input_tokens=10,
                output_tokens=5,
            )

        h = Harness(
            [
                calls(("X", "run_command", {"command": "first"})),
                calls(
                    ("X", "run_command", {"command": "second"}),
                    ("W", "wait_for_agents", {"agent_ids": ["a"]}),
                ),
            ],
            tmp_path,
        )
        executed: list[str] = []
        blocked = asyncio.Event()

        async def execute(tool_name, tool_input, *, user_id=None):
            executed.append(tool_input["command"])
            return ToolResult(output=f"applied {tool_input['command']}", tool_name=tool_name)

        async def blocking_wait(*_args, **_kwargs):
            blocked.set()
            await asyncio.sleep(3600)

        h.bot.tool_executor.execute = execute
        h.bot.native_tools.dispatch = blocking_wait
        original = FakeMessage("do the long thing")
        h.register(original)
        task = asyncio.create_task(
            h.bot.tool_loop.run(original, [{"role": "user", "content": original.content}])
        )
        await asyncio.wait_for(blocked.wait(), timeout=5)
        for _ in range(200):
            settled = h.store._conn.execute(
                "SELECT state FROM operations WHERE generation_seq=2 AND tool_call_id='X'"
            ).fetchone()
            if settled and settled[0] == OpState.APPLIED:
                break
            await asyncio.sleep(0.01)
        assert settled and settled[0] == OpState.APPLIED
        crash_dir = tmp_path / "crash"
        crash_dir.mkdir()
        target = sqlite3.connect(crash_dir / "turns.sqlite3")
        h.store._conn.backup(target)
        target.close()
        shutil.copytree(tmp_path / "ts" / "blobs", crash_dir / "blobs")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        restarted = TurnStateStore(crash_dir / "turns.sqlite3")
        h.store = restarted
        h.manager._store = restarted
        assert h.row()[0] == TurnStatus.SUSPENDED

        heal_capacity(h, text_response("resumed and done"))
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None and result[0] == "resumed and done"
        assert executed == ["first", "second"]

        sent = h.fake.calls[-1]["messages"]
        open_uses: list[str] = []
        answers: list[tuple[str, str]] = []
        for msg in sent:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if block.get("type") == "tool_use":
                    open_uses.append(block["id"])
                elif block.get("type") == "tool_result":
                    open_uses.remove(block["tool_use_id"])
                    answers.append((block["tool_use_id"], str(block["content"])))
        assert open_uses == []
        assert answers[1] == ("X", "applied second")
        assert answers[2][0] == "W" and "Interrupted observation" in answers[2][1]


class TestPostAcquireSafety:
    async def test_corrupt_checkpoint_rejects_before_acquiring(self, tmp_path):
        """Review blocker #5 (PR #242): reconstruction runs BEFORE the
        execution lease is acquired, so a corrupt checkpoint becomes
        TERMINAL_REJECTED — never a stranded ACTIVE row invisible to
        resumable queries."""
        h, original = await suspend_turn(tmp_path)
        rewrite_payload_with_valid_digest(h.store, '{"broken": ')
        result = await h.manager.try_explicit_resume(resume_msg(original))
        # Malformed JSON self-heals inside load_resumable (rejected
        # terminally). Round-5 blocker #1: once row_summary established
        # preserved work, the trigger must get a NOTICE — never fall
        # through into a fresh tool-capable turn.
        assert result is not None
        assert "no longer resumable" in result[0]
        (status,) = h.store._conn.execute("SELECT status FROM turns").fetchone()
        assert status == TurnStatus.TERMINAL_REJECTED
        # A structurally-valid-but-unrestorable payload rejects explicitly:
        h2, original2 = await suspend_turn(tmp_path / "second")
        rewrite_payload_with_valid_digest(
            h2.store, '{"fields": {"stuck_tracker": 42}}'
        )
        result2 = await h2.manager.try_explicit_resume(resume_msg(original2))
        assert result2 is not None
        assert "could not be restored" in result2[0]
        (status,) = h2.store._conn.execute("SELECT status FROM turns").fetchone()
        assert status == TurnStatus.TERMINAL_REJECTED  # not stranded ACTIVE


class TestWaiterRegistry:
    async def test_replaced_waiter_cannot_orphan_successor(self, tmp_path, monkeypatch):
        """Review blocker #6b (PR #242): a cancelled predecessor's done
        callback must not pop its successor's registry entry."""
        monkeypatch.setattr(tr, "_AUTO_POLL_SECONDS", 5.0)  # keep waiters parked
        h, original = await suspend_turn(tmp_path)
        rows = h.store.list_suspended_sync("discord")
        from src.turn_state import TurnKey

        key = TurnKey("discord", rows[0]["channel_id"], rows[0]["message_id"])
        h.manager.on_turn_suspended(key, rows[0]["generation"])
        first = h.manager._waiters[key]
        h.manager.on_turn_suspended(key, rows[0]["generation"])  # replaces
        second = h.manager._waiters[key]
        assert second is not first
        await asyncio.sleep(0.05)  # predecessor's done callback has run
        assert h.manager._waiters.get(key) is second  # successor survives
        second.cancel()
        await asyncio.sleep(0)


class TestUnknownOutcomeHaltsContinuation:
    """Round-2 blocker #6 (PR #242): unresolved OUTCOME_UNKNOWN operations
    HALT continuation — enforcement, not model-facing advice."""

    async def _suspend_with_unknown(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        h.store._conn.execute(
            "UPDATE operations SET state=?", [OpState.OUTCOME_UNKNOWN]
        )
        h.store._conn.commit()
        return h, original

    async def test_explicit_resume_halts_and_hands_to_human(self, tmp_path):
        h, original = await self._suspend_with_unknown(tmp_path)
        heal_capacity(h, text_response("must never generate"))
        calls_before = len(h.fake.calls)
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert "UNKNOWN outcomes" in result[0]
        assert "parse_time" in result[0]
        assert len(h.fake.calls) == calls_before  # NO generation happened
        status = h.store._conn.execute("SELECT status FROM turns").fetchone()[0]
        assert status == TurnStatus.TERMINAL_REJECTED
        op_state = h.store._conn.execute(
            "SELECT state FROM operations"
        ).fetchone()[0]
        assert op_state == OpState.MANUAL_RESOLUTION_REQUIRED

    async def test_auto_resume_stands_down_on_unknowns(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tr, "_AUTO_POLL_SECONDS", 0.02)
        h, original = await self._suspend_with_unknown(tmp_path)
        heal_capacity(h, text_response("must never generate"))
        rows = h.store.list_suspended_sync("discord")
        from src.turn_state import TurnKey

        key = TurnKey("discord", rows[0]["channel_id"], rows[0]["message_id"])
        h.manager.on_turn_suspended(key, rows[0]["generation"])
        await asyncio.sleep(0.3)
        status = h.store._conn.execute("SELECT status FROM turns").fetchone()[0]
        assert status == TurnStatus.SUSPENDED  # untouched, awaiting a human
        for task in list(h.manager._waiters.values()):
            task.cancel()


class TestProductionPipelinePath:
    async def test_suspension_bookkeeping_is_plus_one_and_auto_resume_admits(
        self, tmp_path, monkeypatch
    ):
        """Round-2 blocker #3 (PR #242): drive the REAL MessagePipeline
        (user message appended BEFORE the turn, preservation marker after
        → +1), then prove the waiter's arithmetic admits auto-resume."""
        monkeypatch.setattr(tr, "_AUTO_POLL_SECONDS", 0.05)
        h2 = Harness([tool_call_response(("parse_time", {"text": "x"}))], tmp_path)
        h2.fake.responses.append(capacity_forever(h2.fake))
        h2.bot.pipeline._turn_resume = h2.manager
        original = FakeMessage("please do the long thing")
        h2.register(original)
        await h2.bot.pipeline.run(original, original.content)

        ch_id = str(original.channel.id)
        session = h2.bot.sessions._sessions.get(ch_id)
        assert session is not None
        # +1 bookkeeping: the suspension callback captured a length that
        # already included the user message; only the marker follows.
        marker = session.messages[-1].content
        assert "PRESERVED" in marker
        assert h2.row()[0] == TurnStatus.SUSPENDED

        heal_capacity(h2, text_response("Pipeline auto-finish."))

        def delivered() -> bool:
            return any(
                "Pipeline auto-finish." in (r["content"] or "")
                for r in original.replies
            )

        # Wait for the USER-VISIBLE outcome, not just the row status: the
        # turn settles TERMINAL a moment before delivery completes, and
        # asserting on the status alone raced the reply under coverage
        # instrumentation on CI.
        for _ in range(600):
            await asyncio.sleep(0.05)
            if h2.row()[0] in TurnStatus.TERMINAL and delivered():
                break
        assert h2.row()[0] == TurnStatus.TERMINAL_COMPLETED
        assert delivered()
        for task in list(h2.manager._waiters.values()):
            task.cancel()


class TestSessionRecheckUnderLock:
    async def test_advance_while_waiting_for_the_lock_stands_down(self, tmp_path):
        """Round-3 deviation #3 (PR #242): the authoritative session check
        runs UNDER the channel lock — a message advancing the session while
        auto-resume queues for the lock must stand it down."""
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("stale reply that must never send"))
        rows = h.store.list_suspended_sync("discord")
        row = h.store.load_resumable_sync(
            __import__("src.turn_state", fromlist=["TurnKey"]).TurnKey(
                "discord", rows[0]["channel_id"], rows[0]["message_id"]
            )
        )
        from src.turn_state import TurnKey

        key = TurnKey("discord", rows[0]["channel_id"], rows[0]["message_id"])
        ch_id = key.channel_id
        baseline = h.manager._session_revision(ch_id)
        allowed = {baseline, baseline + 1}

        lock = h.manager._channel_lock(ch_id)
        await lock.acquire()  # another turn holds the channel
        resume_task = asyncio.get_running_loop().create_task(
            h.manager._run_auto_resume(key, row, allowed)
        )
        await asyncio.sleep(0.05)  # auto-resume is now queued on the lock
        # The session advances by a full turn while auto-resume waits.
        h.bot.sessions.add_message(ch_id, "user", "new topic")
        h.bot.sessions.add_message(ch_id, "assistant", "answered")
        lock.release()
        await asyncio.wait_for(resume_task, timeout=5)
        assert h.row()[0] == TurnStatus.SUSPENDED  # stood down under the lock


class TestStructuralPayloadValidation:
    async def test_empty_object_payload_terminally_rejects(self, tmp_path):
        """Round-3 deviation #5 (PR #242): a syntactically-valid but
        structurally-invalid payload rejects BEFORE any lease exists —
        never bounced back to SUSPENDED for an infinite retry loop."""
        h, original = await suspend_turn(tmp_path)
        rewrite_payload_with_valid_digest(h.store, "{}")
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert "could not be restored" in result[0]
        (status,) = h.store._conn.execute("SELECT status FROM turns").fetchone()
        assert status == TurnStatus.TERMINAL_REJECTED

    def test_validate_payload_rejects_each_structural_deviation(self):
        import pytest as _pytest

        from src.turn_state.codec import (
            CODEC_VERSION,
            CheckpointInvalidError,
            snapshot_chat_turn,
            validate_payload,
        )
        from tests.test_turn_checkpoint_codec import _blob_dict, _full_turn

        # The baseline is a REAL snapshot — the exhaustive round-5 schema
        # validates every persisted field, so a hand-built skeleton cannot
        # stay in sync.
        _, store_blob, _ = _blob_dict()
        base = snapshot_chat_turn(_full_turn(), store_blob=store_blob,
                                  generation_seq=0)
        good_fields = base["fields"]
        validate_payload(base)  # sane baseline passes

        for broken in (
            {},  # everything missing
            "not-an-object",  # payload must be a dict
            {**base, "codec_version": CODEC_VERSION + 1},  # future codec
            {**base, "policy": "loop"},  # wrong policy
            {**base, "generation_seq": "bad"},  # round-4: exact int required
            {**base, "generation_seq": True},  # round-4: bools excluded
            {**base, "generation_seq": -1},
            {**base, "fields": "nope"},  # fields envelope must be a dict
            {**base, "fields": {}},  # missing persisted fields
            {**base, "fields": {**good_fields, "messages": "not-a-list"}},
            {**base, "fields": {**good_fields, "messages": [None]}},  # round-4
            {**base, "fields": {**good_fields,
                                "messages": [{"role": "user", "content": 42}]}},
            {**base, "fields": {**good_fields,
                                "messages": [{"role": "user", "content": [42]}]}},
            {**base, "fields": {**good_fields, "chat_cap": True}},
            # Round-5: exact bool for guard flags (0 would re-arm a
            # consumed budget), no unknown fields, invariants hold.
            {**base, "fields": {**good_fields, "hedging_retried": 0}},
            {**base, "fields": {**good_fields, "fabrication_retried": None}},
            {**base, "fields": {**good_fields, "continuation_count": -1}},
            {**base, "fields": {**good_fields, "continuation_count": 99,
                                "max_continuations": 3}},
            {**base, "fields": {**good_fields, "field_from_nowhere": 1}},
            {**base, "fields": {**good_fields, "tools_used_in_loop": [1]}},
            {**base, "fields": {**good_fields,
                                "stuck_tracker": {"warned": True}}},
            {**base, "fields": {**good_fields,
                                "stuck_tracker": {**good_fields["stuck_tracker"],
                                                  "warned": 1}}},
            {**base, "fields": {**good_fields,
                                "_trajectory": {**good_fields["_trajectory"],
                                                "iteration_revision": True}}},
            {**base, "fields": {**good_fields, "system_prompt": 42}},
            {**base, "fields": {**good_fields, "_trajectory": "not-a-dict"}},
            {**base, "fields": {**good_fields, "pending_image_blocks": [1]}},
            {**base, "fields": {**good_fields, "_validation_retries": 5,
                                "_max_validation_retries": 2}},
            {**base, "fields": {**good_fields, "iteration": 501,
                                "chat_cap": 500}},
            {**base, "fields": {**good_fields,
                                "stuck_tracker": {**good_fields["stuck_tracker"],
                                                  "window_size": 0}}},
            {**base, "fields": {**good_fields,
                                "stuck_tracker": {**good_fields["stuck_tracker"],
                                                  "fingerprints": [1]}}},
            {**base, "fields": {**good_fields,
                                "_trajectory": {**good_fields["_trajectory"],
                                                "iterations": [1]}}},
            {**base, "fields": {**good_fields,
                                "_trajectory": {**good_fields["_trajectory"],
                                                "history": "not-a-list"}}},
        ):
            with _pytest.raises(CheckpointInvalidError):
                validate_payload(broken)


class TestRecoveryCodecPreLeaseRejection:
    async def test_malformed_generation_identity_rejects_before_lease(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        (payload_text,) = h.store._conn.execute("SELECT payload FROM turns").fetchone()
        payload = json.loads(payload_text)
        payload["fields"]["_rescue_passes"] = 1
        payload["fields"]["_gen_identity"] = {
            "provider": "codex", "model": "gpt-5.5", "effort": "low",
            "ladder": [400_000, "oops"],
            "budget": {"primary_chars": 500_000}, "attempts": "bad",
        }
        rewrite_payload_with_valid_digest(h.store, json.dumps(payload, sort_keys=True))
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert "could not be restored" in result[0]
        (status,) = h.store._conn.execute("SELECT status FROM turns").fetchone()
        assert status == TurnStatus.TERMINAL_REJECTED
        (active,) = h.store._conn.execute(
            "SELECT COUNT(*) FROM turns WHERE status='ACTIVE'"
        ).fetchone()
        assert active == 0


class TestCustomEndpointResume:
    """#924: a custom endpoint has its own words for reasoning, and a saved turn keeps them."""

    @pytest.mark.parametrize("automatic", [False, True], ids=["resume", "automatic"])
    @pytest.mark.parametrize("dialect,setting,sent", [
        ("none", "medium", None),
        ("openai_reasoning_effort", "medium", "medium"),
        ("thinking_type", "medium", "adaptive"),
        ("openrouter_reasoning", "high", "high"),
    ])
    async def test_a_turn_whose_context_was_shortened_is_finished(
        self, tmp_path, monkeypatch, dialect, setting, sent, automatic
    ):
        model = "deepseek-v4-flash"

        def too_long():
            raise LLMRequestError("too long", provider="compat", model=model,
                                  code="context_length_exceeded")

        h = Harness([too_long], tmp_path)
        h.fake.model = model
        h.fake.responses.append(capacity_forever(h.fake))
        # Shortening counts against the generation's time, so it gets more than FAST_POLICY.
        h.bot.llm_gateway._recovery_policy_source = lambda: RecoveryPolicy(
            deadline_seconds=1.2, backoff_base=0.05, backoff_cap=0.1, retry_after_cap=0.1)
        h.bot.llm_gateway.compatible_client = h.fake
        endpoint = h.bot.config.openai_compatible
        endpoint.enabled, endpoint.model = True, model
        endpoint.reasoning_dialect, endpoint.reasoning_effort = dialect, setting
        h.bot.config.llm_provider.model = f"compat:{model}"

        original = FakeMessage("do the long thing")
        h.register(original)
        history = [{"role": ("user", "assistant")[i % 2], "content": f"{i} " + "y" * 20_000}
                   for i in range(120)]
        await h.bot.tool_loop.run(
            original, [*history, {"role": "user", "content": original.content}])
        saved = json.loads(h.row("payload")[0])["fields"]["_gen_identity"]
        assert (h.row("status")[0], saved["provider"], saved["effort"]) == (
            TurnStatus.SUSPENDED, "compat", sent)
        for task in list(h.manager._waiters.values()):
            task.cancel()
        await asyncio.sleep(0)

        before = len(h.fake.calls)
        h.fake.responses[:] = [text_response("Finished the long thing.")]
        breaker = h.bot.llm_gateway.capacity_breaker_for(model, provider="compat")
        breaker._opened_at = 0.0
        breaker.attempt_succeeded(breaker.acquire_attempt())
        if automatic:
            monkeypatch.setattr(tr, "_AUTO_POLL_SECONDS", 0.02)
            [row] = h.store.list_suspended_sync("discord")
            h.manager.on_turn_suspended(
                tr.TurnKey("discord", row["channel_id"], row["message_id"]), row["generation"])
            async with asyncio.timeout(10):
                while not original.replies:
                    await asyncio.sleep(0.02)
            assert "Finished the long thing." in original.replies[0]["content"]
        else:
            text, _, is_error, *_ = await h.manager.try_explicit_resume(resume_msg(original))
            assert (text, is_error) == ("Finished the long thing.", False)
        assert h.row("status")[0] == TurnStatus.TERMINAL_COMPLETED
        [call] = h.fake.calls[before:]
        assert call["kwargs"].get("reasoning_effort") == sent


class TestExplicitResumeOrdering:
    async def test_resume_trigger_skips_history_compaction(self, tmp_path):
        """Round-3 deviation #6 (PR #242): the explicit-resume check runs
        BEFORE prompt/history assembly — get_task_history (which can invoke
        the compaction LLM) must never be called for a resume trigger."""
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("Resumed through the pipeline."))
        h.bot.pipeline._turn_resume = h.manager

        calls = []
        real_gth = h.bot.sessions.get_task_history

        async def recording_gth(*a, **k):
            calls.append(a)
            return await real_gth(*a, **k)

        h.bot.sessions.get_task_history = recording_gth
        trigger = resume_msg(original)
        await h.bot.pipeline.run(trigger, trigger.content)
        assert calls == []  # resume never touched history assembly
        assert h.row()[0] == TurnStatus.TERMINAL_COMPLETED
        assert any(
            "Resumed through the pipeline." in (r["content"] or "")
            for r in trigger.replies
        )


class TestMonotonicSessionFence:
    async def test_add_then_remove_aba_still_stands_down(self, tmp_path):
        """Round-4 blocker #3 (PR #242): an add+remove pair returns the
        MESSAGE COUNT to an allowed value, but the mutation revision only
        grows — the ABA collision must stand auto-resume down."""
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("stale reply that must never send"))
        rows = h.store.list_suspended_sync("discord")
        from src.turn_state import TurnKey

        key = TurnKey("discord", rows[0]["channel_id"], rows[0]["message_id"])
        row = h.store.load_resumable_sync(key)
        ch_id = key.channel_id
        baseline = h.manager._session_revision(ch_id)
        allowed = {baseline, baseline + 1}

        lock = h.manager._channel_lock(ch_id)
        await lock.acquire()
        resume_task = asyncio.get_running_loop().create_task(
            h.manager._run_auto_resume(key, row, allowed)
        )
        await asyncio.sleep(0.05)
        # ABA: append a message, then remove it — count restored, revision +2.
        h.bot.sessions.add_message(ch_id, "user", "intervening")
        h.bot.sessions.remove_last_message(ch_id, "user")
        lock.release()
        await asyncio.wait_for(resume_task, timeout=5)
        assert h.row()[0] == TurnStatus.SUSPENDED  # stood down on the revision

    def test_mutation_revision_is_monotonic_across_mutations(self, tmp_path):
        h = Harness([text_response("x")], tmp_path)
        sess = h.bot.sessions
        assert sess.mutation_revision("chX") == 0
        sess.add_message("chX", "user", "a")
        created_revision = sess.mutation_revision("chX")
        assert created_revision > 0
        sess.add_message("chX", "assistant", "b")
        assert sess.mutation_revision("chX") == created_revision + 1
        sess.remove_last_message("chX", "assistant")
        assert sess.mutation_revision("chX") == created_revision + 2  # removal GROWS it


class _FakeBotUser:
    def __init__(self, id: int) -> None:
        self.id = id


class TestMentionAnchoredResumeTrigger:
    """Tag-mode channels force `@bot resume` — ONE leading anchored bot
    mention is stripped before trigger matching. Anchored only; the exact
    bare-command contract (trailing `!`/`.` tolerance included) is
    otherwise unchanged."""

    BOT_ID = 424242

    def _arm(self, h):
        h.manager._get_bot_user = lambda: _FakeBotUser(self.BOT_ID)

    async def test_leading_mention_resume_triggers(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        self._arm(h)
        heal_capacity(h, text_response("resumed output"))
        make_breaker_probe_ready(h)
        result = await h.manager.try_explicit_resume(
            resume_msg(original, content=f"<@{self.BOT_ID}> resume")
        )
        assert result is not None  # recognized as the resume command
        assert h.row()[0] != TurnStatus.SUSPENDED  # it acted on the turn

    async def test_nickname_mention_form_triggers(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        self._arm(h)
        heal_capacity(h, text_response("resumed output"))
        make_breaker_probe_ready(h)
        result = await h.manager.try_explicit_resume(
            resume_msg(original, content=f"<@!{self.BOT_ID}> resume!")
        )
        assert result is not None  # <@!id> form + trailing-! contract intact

    async def test_trailing_mention_is_not_a_command(self, tmp_path):
        """`resume @bot` must run as a normal message — the strip is
        anchored, never intake's strip-anywhere cleaning."""
        h, original = await suspend_turn(tmp_path)
        self._arm(h)
        result = await h.manager.try_explicit_resume(
            resume_msg(original, content=f"resume <@{self.BOT_ID}>")
        )
        assert result is None
        assert h.row()[0] == TurnStatus.SUSPENDED  # untouched

    async def test_mention_plus_sentence_is_not_a_command(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        self._arm(h)
        result = await h.manager.try_explicit_resume(
            resume_msg(
                original,
                content=f"<@{self.BOT_ID}> resume what you were doing",
            )
        )
        assert result is None
        assert h.row()[0] == TurnStatus.SUSPENDED

    async def test_foreign_mention_is_not_stripped(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        self._arm(h)
        result = await h.manager.try_explicit_resume(
            resume_msg(original, content="<@777> resume")
        )
        assert result is None  # someone ELSE's mention is ordinary text

    async def test_mention_recognized_trigger_still_fails_closed(self, tmp_path):
        """The no-raise boundary anchors on CANDIDATE recognition: a store
        read failure after a mention-form trigger refuses, never falls
        through to a fresh turn."""
        h, original = await suspend_turn(tmp_path)
        self._arm(h)
        heal_capacity(h, text_response("fresh turn that must never run"))
        calls_before = len(h.fake.calls)

        def boom(source=None):
            raise OSError("forced read failure")

        h.store.list_suspended_sync = boom
        result = await h.manager.try_explicit_resume(
            resume_msg(original, content=f"<@{self.BOT_ID}> resume")
        )
        assert result is not None
        assert "Nothing was resumed or started fresh" in result[0]
        assert len(h.fake.calls) == calls_before
        assert h.row()[0] == TurnStatus.SUSPENDED


class TestResumeLookupFailureFailClosed:
    async def test_first_store_read_failure_refuses_before_fresh_generation(
        self, tmp_path
    ):
        """Round-6 task 1: the first store read after recognizing `resume`
        is inside the no-raise boundary. An unverifiable identity produces a
        bounded refusal through the real pipeline, never a fresh LLM turn."""
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("fresh turn that must never run"))
        h.bot.pipeline._turn_resume = h.manager
        calls_before = len(h.fake.calls)

        real_list = h.store.list_suspended_sync
        failed = False

        def fail_once(source=None):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("forced one-read failure")
            return real_list(source)

        h.store.list_suspended_sync = fail_once
        trigger = resume_msg(original)
        await h.bot.pipeline.run(trigger, trigger.content)

        assert failed is True
        assert len(h.fake.calls) == calls_before  # ZERO fresh generation
        assert h.row()[0] == TurnStatus.SUSPENDED
        delivered = "\n".join(trigger.all_delivered_texts())
        assert "Nothing was resumed or started fresh" in delivered


class TestRecognizedResumeNeverFallsThrough:
    async def test_internal_failure_returns_notice_not_fresh_turn(self, tmp_path):
        """Round-4 blocker #2 (PR #242): once the resume trigger is
        recognized against preserved work, an internal failure yields a
        notice — NEVER None (which would run a fresh normal turn)."""
        h, original = await suspend_turn(tmp_path)

        async def boom(message, row_summary):
            raise RuntimeError("internal resume machinery exploded")

        h.manager._explicit_resume_recognized = boom
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert "resuming failed internally" in result[0]
        assert result[2] is True  # surfaced as an error, not silence
        # The preserved work is untouched and still resumable.
        assert h.row()[0] == TurnStatus.SUSPENDED

    async def test_bad_generation_seq_rejects_terminally_not_loop(self, tmp_path):
        """Odin's round-4 repro: generation_seq="bad" used to pass
        validation, fail post-acquisition, and bounce back to SUSPENDED
        forever. Now it rejects terminally on the FIRST attempt."""
        import json as _json

        h, original = await suspend_turn(tmp_path)
        (payload_text,) = h.store._conn.execute(
            "SELECT payload FROM turns"
        ).fetchone()
        payload = _json.loads(payload_text)
        payload["generation_seq"] = "bad"
        rewrite_payload_with_valid_digest(h.store, _json.dumps(payload))
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert "could not be restored" in result[0]
        (status,) = h.store._conn.execute("SELECT status FROM turns").fetchone()
        assert status == TurnStatus.TERMINAL_REJECTED  # no SUSPENDED loop

    async def test_none_message_entry_rejects_inside_the_boundary(self, tmp_path):
        """Odin's round-4 repro: messages=[None] used to explode in
        transcript repair OUTSIDE the rejection boundary and fall through
        to a fresh turn. Now it rejects terminally, zero fresh generation."""
        import json as _json

        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("fresh turn that must never run"))
        (payload_text,) = h.store._conn.execute(
            "SELECT payload FROM turns"
        ).fetchone()
        payload = _json.loads(payload_text)
        payload["fields"]["messages"] = [None]
        rewrite_payload_with_valid_digest(h.store, _json.dumps(payload))
        calls_before = len(h.fake.calls)
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert "could not be restored" in result[0]
        assert len(h.fake.calls) == calls_before  # no fresh LLM response
        (status,) = h.store._conn.execute("SELECT status FROM turns").fetchone()
        assert status == TurnStatus.TERMINAL_REJECTED


class TestGuardRearmImpossible:
    async def test_tampered_guard_flag_rejects_instead_of_rearming(self, tmp_path):
        """Odin's round-5 repro: hedging_retried changed to integer 0 used
        to pass validation, resume, RE-ARM the consumed guard, and make two
        LLM calls. Exact-bool validation now rejects it terminally with
        zero generation — the hard rule holds."""
        import json as _json

        h, original = await suspend_turn(
            tmp_path, script=[text_response("Shall I proceed with the deployment now?")]
        )
        heal_capacity(h, text_response("must never generate"))
        (payload_text,) = h.store._conn.execute(
            "SELECT payload FROM turns"
        ).fetchone()
        payload = _json.loads(payload_text)
        assert payload["fields"]["hedging_retried"] is True  # consumed
        payload["fields"]["hedging_retried"] = 0  # the tamper
        rewrite_payload_with_valid_digest(h.store, _json.dumps(payload))

        calls_before = len(h.fake.calls)
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert "could not be restored" in result[0]
        assert len(h.fake.calls) == calls_before  # ZERO fresh generation
        (status,) = h.store._conn.execute("SELECT status FROM turns").fetchone()
        assert status == TurnStatus.TERMINAL_REJECTED


class TestExternalizedBlobIntegrity:
    async def test_tampered_externalized_blob_halts_zero_generation(self, tmp_path):
        """Externalized transcript bytes remain bound to their blob ref.

        The inline payload digest covers the content-addressed ref. If the
        referenced file is edited out of band, reconstruction must reject
        before lease acquisition rather than show substituted content to the
        model.
        """
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("must never generate"))

        image_data = b"aGVsbG8="
        ref = h.store.store_blob_sync(image_data)
        (payload_text,) = h.store._conn.execute(
            "SELECT payload FROM turns"
        ).fetchone()
        payload = json.loads(payload_text)
        payload["fields"]["messages"].append({
            "role": "user",
            "content": [{
                "type": "image",
                "source": {
                    "type": "blob_ref",
                    "media_type": "image/png",
                    "ref": ref,
                },
            }],
        })
        rewrite_payload_with_valid_digest(h.store, json.dumps(payload))

        digest = ref.split(":", 1)[1]
        (h.store._blob_dir / digest).write_bytes(b"dGFtcGVyZWQ=")
        calls_before = len(h.fake.calls)

        result = await h.manager.try_explicit_resume(resume_msg(original))

        assert result is not None
        assert "could not be restored" in result[0]
        assert len(h.fake.calls) == calls_before
        assert h.row()[0] == TurnStatus.TERMINAL_REJECTED


class TestCheckpointIntegrityRejectsSameTypeTampering:
    @staticmethod
    def _tamper_payload(h, mutate):
        (payload_text,) = h.store._conn.execute(
            "SELECT payload FROM turns"
        ).fetchone()
        payload = json.loads(payload_text)
        mutate(payload["fields"])
        # Deliberately bypass the store write API: the stored digest remains
        # bound to the original bytes, as it would under external corruption.
        h.store._conn.execute(
            "UPDATE turns SET payload=?", [json.dumps(payload, sort_keys=True)]
        )
        h.store._conn.commit()

    async def test_concurrent_resume_winner_keeps_workload_calibration(self, tmp_path):
        """An ACTIVE winner still owns the lineage; the loser cannot release it."""
        h, original = await suspend_turn(tmp_path)
        summary = (await h.manager._latest_suspended_for_channel(str(original.channel.id)))
        key = tr.TurnKey("discord", str(original.channel.id), str(original.id))
        row = h.store.load_resumable_sync(key)
        assert row is not None
        assert h.store.acquire_resume_lease_sync(key, row["generation"]) is not None

        released = []
        h.manager._release_workload = released.append
        result = await h.manager._explicit_resume_recognized(resume_msg(original), summary)

        assert result is not None and "no longer resumable" in result[0]
        assert h.store.turn_status_sync(key) == TurnStatus.ACTIVE
        assert released == []

    async def test_payload_self_heal_releases_terminal_lineage(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        summary = (await h.manager._latest_suspended_for_channel(str(original.channel.id)))
        key = tr.TurnKey("discord", str(original.channel.id), str(original.id))
        h.store._conn.execute("UPDATE turns SET payload=?", ['{"tampered":true}'])
        h.store._conn.commit()

        result = await h.manager._explicit_resume_recognized(resume_msg(original), summary)

        assert result is not None and "no longer resumable" in result[0]
        assert h.store.turn_status_sync(key) == TurnStatus.TERMINAL_REJECTED
        assert h.released_workloads == [key]

    async def test_consumed_true_guard_flipped_false_halts_zero_generation(
        self, tmp_path
    ):
        """Round-6 task 2: same-type True→False cannot re-arm a guard."""
        h, original = await suspend_turn(
            tmp_path,
            script=[text_response("Shall I proceed with the deployment now?")],
        )
        heal_capacity(h, text_response("must never generate"))
        calls_before = len(h.fake.calls)
        self._tamper_payload(
            h, lambda fields: fields.__setitem__("hedging_retried", False)
        )

        result = await h.manager.try_explicit_resume(resume_msg(original))

        assert result is not None
        assert "no longer resumable" in result[0]
        assert len(h.fake.calls) == calls_before
        assert h.row()[0] == TurnStatus.TERMINAL_REJECTED

    @pytest.mark.parametrize(
        ("cap_name", "expected"),
        [
            ("max_continuations", 3),
            ("_max_validation_retries", 2),
            ("chat_cap", 500),
        ],
    )
    async def test_same_type_cap_inflation_halts_zero_generation(
        self, tmp_path, cap_name, expected
    ):
        """Continuation, validation, and iteration caps are digest-bound."""
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("must never generate"))
        calls_before = len(h.fake.calls)

        def inflate(fields):
            assert fields[cap_name] == expected
            fields[cap_name] = expected + 1

        self._tamper_payload(h, inflate)
        result = await h.manager.try_explicit_resume(resume_msg(original))

        assert result is not None
        assert "no longer resumable" in result[0]
        assert len(h.fake.calls) == calls_before
        assert h.row()[0] == TurnStatus.TERMINAL_REJECTED


class TestRestoredTrackerJudgedBeforeGeneration:
    """PR #244 round-2 blocker #2: the wait fingerprint survives WI-4, so
    its pending judgment must survive too — a crash between checkpoint and
    judgment must not buy the resumed turn a free generation-plus-poll."""

    @staticmethod
    def _trip_tracker(h, *, warned: bool, fp: str = "wait:mp:77:running::500",
                      pending: bool = True):
        (payload_text,) = h.store._conn.execute(
            "SELECT payload FROM turns"
        ).fetchone()
        payload = json.loads(payload_text)
        payload["fields"]["stuck_tracker"]["fingerprints"] = [fp, fp, fp]
        payload["fields"]["stuck_tracker"]["warned"] = warned
        # The crash window this class models: the fingerprint's WI-4 landed
        # but its judgment never ran — the EXPLICIT persisted phase
        # (round-3 blocker #1), never inferred from fingerprints.
        payload["fields"]["wait_judgment_pending"] = pending
        rewrite_payload_with_valid_digest(
            h.store, json.dumps(payload, sort_keys=True)
        )

    async def test_unconsumed_warning_nudges_before_first_generation(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("acted on the nudge"))
        make_breaker_probe_ready(h)
        self._trip_tracker(h, warned=False)
        calls_before = len(h.fake.calls)

        result = await h.manager.try_explicit_resume(resume_msg(original))

        assert result is not None and result[0] == "acted on the nudge"
        assert len(h.fake.calls) == calls_before + 1  # exactly one generation
        # The FIRST resumed generation already carried the wait nudge.
        devs = h.fake.developer_messages_of_call(calls_before)
        assert any("wait_seconds" in d for d in devs)

    async def test_consumed_warning_terminates_with_zero_generations(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("must never generate"))
        make_breaker_probe_ready(h)
        self._trip_tracker(h, warned=True)
        calls_before = len(h.fake.calls)

        result = await h.manager.try_explicit_resume(resume_msg(original))

        assert result is not None
        assert "already" in result[0] and "not touched" in result[0]
        assert len(h.fake.calls) == calls_before  # ZERO generations

    async def test_restored_agents_fp_gets_agents_nudge(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("adjusted the wait"))
        make_breaker_probe_ready(h)
        self._trip_tracker(h, warned=False, fp="wait:agents:a1,a2:deadbeef")
        calls_before = len(h.fake.calls)
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None and result[0] == "adjusted the wait"
        devs = h.fake.developer_messages_of_call(calls_before)
        assert any("get_agent_results" in d for d in devs)

    async def test_restored_terminal_target_fp_gets_ordinary_guidance(self, tmp_path):
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("acted on it"))
        make_breaker_probe_ready(h)
        self._trip_tracker(h, warned=False, fp="wait:mp:77:completed:0:500")
        calls_before = len(h.fake.calls)
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        devs = h.fake.developer_messages_of_call(calls_before)
        assert any("finished or missing target" in d for d in devs)

    async def test_delivered_nudge_is_never_rejudged_on_resume(self, tmp_path):
        """PR #244 round-3 blocker #1 (tampered form): a tripped tracker
        with warned=True but NO pending judgment is a nudge that was
        already delivered — the resumed turn gets its post-nudge
        generation, never a zero-generation kill."""
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("acted on the earlier nudge"))
        make_breaker_probe_ready(h)
        self._trip_tracker(h, warned=True, pending=False)
        calls_before = len(h.fake.calls)
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None and result[0] == "acted on the earlier nudge"
        assert len(h.fake.calls) == calls_before + 1  # generation GRANTED

    async def test_real_nudge_then_suspension_resumes_into_generation(self, tmp_path):
        """PR #244 round-3 blocker #1 (Odin's exact repro, no tamper):
        frozen polls → nudge delivered in-turn (WI-5) → capacity failure
        suspends → resume must generate, not terminate."""
        h, original = await suspend_turn(
            tmp_path,
            script=[
                tool_call_response(("manage_process", {"action": "poll", "pid": 9})),
                tool_call_response(("manage_process", {"action": "poll", "pid": 9})),
                tool_call_response(("manage_process", {"action": "poll", "pid": 9})),
                # 4th generation (post-nudge) hits capacity → suspends
            ],
        )
        # Suspension happened AFTER the nudge: warned consumed, judgment
        # NOT pending (it completed by delivering the nudge).
        payload = json.loads(h.row()[1])
        assert payload["fields"]["stuck_tracker"]["warned"] is True
        assert payload["fields"]["wait_judgment_pending"] is False

        heal_capacity(h, text_response("resumed and acted on the nudge"))
        calls_before = len(h.fake.calls)
        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert result[0] == "resumed and acted on the nudge"
        assert len(h.fake.calls) == calls_before + 1  # generation GRANTED


class TestLegacyCheckpointCompatibility:
    async def test_pre_pr244_v1_checkpoint_resumes_with_default_pending(self, tmp_path):
        """PR #244 round-4 blocker #2: suspended checkpoints written by
        v3.67.0 (codec v1, no wait_judgment_pending) must resume after
        upgrade — the field defaults to False during validation, AFTER
        the store's digest verification."""
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("resumed a legacy checkpoint"))
        make_breaker_probe_ready(h)
        (payload_text,) = h.store._conn.execute("SELECT payload FROM turns").fetchone()
        payload = json.loads(payload_text)
        del payload["fields"]["wait_judgment_pending"]  # the v3.67.0 shape
        payload["codec_version"] = 1  # written by the older codec
        rewrite_payload_with_valid_digest(h.store, json.dumps(payload, sort_keys=True))

        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert result[0] == "resumed a legacy checkpoint"
        assert h.row()[0] == TurnStatus.TERMINAL_COMPLETED

    async def test_new_writers_emit_current_version(self, tmp_path):
        h, _original = await suspend_turn(tmp_path)
        payload = json.loads(h.row()[1])
        assert payload["codec_version"] == 4

    async def test_v2_payload_missing_the_field_is_malformed(self, tmp_path):
        """Round-5 blocker #3: version scoping makes the two cases
        distinguishable — a CURRENT payload missing the field is corrupt
        and must still be rejected, never silently defaulted."""
        h, original = await suspend_turn(tmp_path)
        heal_capacity(h, text_response("must never generate"))
        make_breaker_probe_ready(h)
        (payload_text,) = h.store._conn.execute("SELECT payload FROM turns").fetchone()
        payload = json.loads(payload_text)
        assert payload["codec_version"] == 4
        del payload["fields"]["wait_judgment_pending"]
        rewrite_payload_with_valid_digest(h.store, json.dumps(payload, sort_keys=True))
        calls_before = len(h.fake.calls)

        result = await h.manager.try_explicit_resume(resume_msg(original))
        assert result is not None
        assert "could not be restored" in result[0]
        assert len(h.fake.calls) == calls_before  # ZERO generation
        assert h.row()[0] == TurnStatus.TERMINAL_REJECTED
