"""Write-invariant driver for one chat turn.

`TurnDurability` is the seam between the tool loop and the store: the loop
calls the five invariant hooks (Odin's write invariant, round-2) and this
module does the snapshot + fenced persistence. A disabled instance (store
missing/unavailable, admission refused, non-Discord source) no-ops every
hook so the loop keeps ONE code path.

The invariant, mapped to hooks:

1. `on_llm_response`  — the successful LLM response (transcript incl. the
   assistant tool_use message) and ALL proposed tool intents are durable
   BEFORE any execution.
2. `before_tool`      — each intent transitions PREPARED→RUNNING before its
   external effect; a persistence failure here BLOCKS the effect
   (fail-closed).
3. `after_tool`       — each result is persisted immediately after
   completion (APPLIED / DEFINITELY_FAILED / OUTCOME_UNKNOWN for
   timeouts-and-interruptions, which may have applied).
4. `on_batch_settled` — after the parallel batch settles: the tool-result
   continuation message, trajectory/guard/validation/stuck state, and the
   advanced iteration go durable atomically (one fenced checkpoint).
5. `on_guard_injection` — a guard nudge and its consumed one-shot flag are
   durable BEFORE the LLM retry that consumes them.

`on_generation_start` additionally persists the absolute UTC recovery
deadline before each LLM call, so a process restart reconstructs only the
REMAINING budget (never a fresh five minutes).

Failure semantics: hooks raise `TurnStateUnavailableError` / `StaleTurnError`
— the loop halts (fail-closed). Terminal bookkeeping (`settle_terminal`,
`suspend`) is best-effort where no further external effect can follow.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import Any

from ..odin_log import get_logger
from ..tools.effect_classifier import classify_tool_effect
from .codec import compute_content_digest, scrub_stored_tool_input, snapshot_chat_turn
from .store import (
    OpState,
    StaleTurnError,
    TurnKey,
    TurnLease,
    TurnStateStore,
    TurnStateUnavailableError,
    TurnStatus,
)

log = get_logger("turn_state")

# Bound stored per-op result text (the model-visible copy already rides the
# transcript; the ledger copy is for replay/reconciliation).
_OP_RESULT_CAP = 4000

# Heartbeat cadence floor — the interval is lease_ttl/3 but never busier
# than this (module-level so tests can drive real beats fast).
_HEARTBEAT_FLOOR_SECONDS = 5.0


def _hash_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()


class TurnDurability:
    """Per-turn durability handle. Carried on the turn state object
    (classified RECONSTRUCTED in the codec — always process-local)."""

    def __init__(self, store: TurnStateStore | None, lease: TurnLease | None) -> None:
        self._store = store
        self._lease = lease
        self.generation_seq = 0
        self.suspended = False
        self.settled = False
        # Set by the loop's /stop path: _clear_active clears the shared
        # cancel EVENT before terminal settlement can read it, so the fact
        # must be carried here (a cancelled turn is terminal by design).
        self.cancelled = False
        # One-shot remaining budget for a resumed generation (see resumed()).
        self._resume_budget: float | None = None
        # Auto-steered follow-ups whose absorbed rows this handle committed
        # (process-local; a resumed handle seeds them from its checkpoint).
        self._absorbed_committed: set[str] = set()
        # (loop, dispatched, settled): the channel registry's claim-lifetime
        # hooks for a Discord chat turn's absorbed follow-ups, or None.
        self._absorption_hooks: tuple | None = None
        # Admission refusal disposition (review blocker #2, PR #242):
        # "already_processed" / "in_progress" / "resumable" /
        # "admission_error" — the loop must REFUSE fresh execution, never
        # run unledgered. None = no refusal.
        self.blocked: str | None = None
        # Lease maintenance (round-2 blocker #1): tools run up to 3660s and
        # generations up to 3600s against a 120s lease — the owner beats it
        # alive for the turn's whole life.
        self._heartbeat_task: asyncio.Task | None = None

    # -- construction --------------------------------------------------

    @classmethod
    def disabled(cls) -> TurnDurability:
        return cls(None, None)

    @classmethod
    async def admit(
        cls,
        store: TurnStateStore | None,
        *,
        message: Any,
        system_prompt: str,
        tools: list | None,
        session_snapshot: dict | None,
    ) -> TurnDurability:
        """Admit a fresh Discord chat turn.

        Store-unavailable (feature off / I/O failure) → a disabled handle
        (legacy run). An EXISTING identity is different: the handle comes
        back with ``blocked`` set and the loop must refuse fresh execution —
        a redelivered message must never re-run its effects unledgered.
        """
        if store is None:
            # Durability was off (or failed) at wiring — legacy run is the
            # designed behavior; no ledger can exist to contradict it.
            return cls.disabled()
        if not store.available:
            # The store WAS wired available (wiring nulls out failed inits)
            # and has since died: this identity cannot be checked — refuse
            # (round-3 deviation #2, PR #242).
            handle = cls.disabled()
            handle.blocked = "admission_error"
            return handle
        try:
            key = TurnKey(
                source="discord",
                channel_id=str(message.channel.id),
                message_id=str(message.id),
            )
            tool_names = sorted(t.get("name", "") for t in (tools or []))
            lease, disposition = await asyncio.to_thread(
                store.admit_turn_sync,
                key,
                guild_id=str(getattr(getattr(message, "guild", None), "id", "") or ""),
                user_id=str(message.author.id),
                content_digest=compute_content_digest(
                    getattr(message, "content", "") or ""
                ),
                code_version=_code_version(),
                prompt_policy_hash=_hash_text(system_prompt),
                tool_catalog_hash=_hash_text(",".join(tool_names)),
                session_snapshot=session_snapshot,
            )
        except Exception:
            # The store was wired available; an admission failure here means
            # the identity could not be checked — refuse (round-2 blocker #2).
            log.exception("Turn admission raised — refusing execution (fail closed)")
            handle = cls.disabled()
            handle.blocked = "admission_error"
            return handle
        if lease is not None:
            handle = cls(store, lease)
            handle._start_heartbeats()
            return handle
        if disposition == "store_unavailable":
            # The store was wired available but an admission I/O failure
            # means this message's identity COULD NOT be checked — refusing
            # is the only safe answer (round-2 blocker #2, PR #242). Legacy
            # execution is reserved for durability being off/failed at
            # wiring, where no ledger can exist to contradict.
            handle = cls.disabled()
            handle.blocked = "admission_error"
            return handle
        handle = cls.disabled()
        handle.blocked = disposition
        return handle

    @classmethod
    def resumed(
        cls,
        store: TurnStateStore,
        lease: TurnLease,
        generation_seq: int,
        *,
        first_generation_budget: float | None = None,
    ) -> TurnDurability:
        """Handle for a resumed turn.

        ``first_generation_budget`` is the REMAINING recovery budget of the
        interrupted generation (from the persisted UTC deadline) — usually
        ~0, which means one attempt then re-suspend. A restart never grants
        a fresh five minutes to the generation that already spent its
        budget; later generations budget normally.
        """
        handle = cls(store, lease)
        handle.generation_seq = int(generation_seq)
        handle._resume_budget = first_generation_budget
        handle._start_heartbeats()
        return handle

    def pop_resume_budget(self) -> float | None:
        """One-shot: the restored generation's remaining budget, then None."""
        budget = self._resume_budget
        self._resume_budget = None
        return budget

    # -- state ---------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return (
            self._store is not None
            and self._lease is not None
            and not self.suspended
            and not self.settled
        )

    @property
    def lease(self) -> TurnLease | None:
        return self._lease

    # -- lease maintenance ---------------------------------------------

    def _start_heartbeats(self) -> None:
        if self._store is None or self._lease is None:
            return
        interval = max(_HEARTBEAT_FLOOR_SECONDS, float(self._store.lease_ttl) / 3.0)
        store, lease = self._store, self._lease

        async def _beat() -> None:
            while True:
                await asyncio.sleep(interval)
                if not self.enabled:
                    return
                try:
                    await asyncio.to_thread(store.heartbeat_sync, lease)
                except StaleTurnError:
                    log.warning(
                        "Turn %s lost its lease during heartbeat — another "
                        "owner or a sweep took it; the next fenced write "
                        "fail-closes this turn", lease.key,
                    )
                    return
                except TurnStateUnavailableError:
                    log.warning(
                        "Turn heartbeat write failed for %s (store trouble); "
                        "the next fenced write fail-closes the turn", lease.key,
                    )
                    return

        self._heartbeat_task = asyncio.get_running_loop().create_task(
            _beat(), name=f"turn-heartbeat:{lease.key.channel_id}:{lease.key.message_id}"
        )

    def _stop_heartbeats(self) -> None:
        task, self._heartbeat_task = self._heartbeat_task, None
        if task is not None:
            task.cancel()

    # -- snapshot plumbing (runs in a worker thread: blob writes + sqlite) --

    def _checkpoint_sync(
        self,
        st,
        *,
        progressed: bool,
        recovery_deadline_utc: float | None = None,
        extra: dict | None = None,
        absorbed: tuple[dict, ...] | None = None,
    ) -> None:
        assert self._store is not None and self._lease is not None
        if absorbed is None:
            absorbed = self._absorbed_pending(st)
        try:
            payload = snapshot_chat_turn(
                st,
                store_blob=self._store.store_blob_sync,
                generation_seq=self.generation_seq,
                extra=extra,
            )
            if absorbed:
                # One fenced transaction: the checkpoint carrying the
                # follow-ups and their absorbed rows commit together or not
                # at all.
                self._store.checkpoint_sync(
                    self._lease,
                    payload,
                    progressed=progressed,
                    recovery_deadline_utc=recovery_deadline_utc,
                    absorbed=absorbed,
                )
                self._absorbed_committed.update(row["message_id"] for row in absorbed)
            else:
                self._store.checkpoint_sync(
                    self._lease,
                    payload,
                    progressed=progressed,
                    recovery_deadline_utc=recovery_deadline_utc,
                )
        finally:
            if absorbed:
                self._absorption_settled(absorbed)

    def bind_absorption(self, dispatched, settled) -> None:
        """Report which absorbed ids each checkpoint write carries: before it
        is dispatched, and when the WORKER finishes (success or failure; a
        cancelled await does not stop the thread)."""
        self._absorption_hooks = (asyncio.get_running_loop(), dispatched, settled)

    def _absorption_settled(self, absorbed: tuple[dict, ...]) -> None:
        hooks = self._absorption_hooks
        if hooks is None:
            return
        loop, _dispatched, settled = hooks
        try:
            loop.call_soon_threadsafe(settled, tuple(row["message_id"] for row in absorbed))
        except RuntimeError:  # the loop is closed: the process is going away
            pass

    async def _dispatch_checkpoint(self, st, **kwargs) -> None:
        """Run ``_checkpoint_sync`` in a worker, announcing absorbed ids first."""
        absorbed = self._absorbed_pending(st)
        if absorbed and self._absorption_hooks is not None:
            self._absorption_hooks[1](tuple(row["message_id"] for row in absorbed))
        await asyncio.to_thread(self._checkpoint_sync, st, absorbed=absorbed, **kwargs)

    def seed_absorbed(self, messages) -> None:
        """A resumed owner: every follow-up in the validated checkpoint was
        committed atomically with it, so only new ones are offered again."""
        for m in messages or ():
            if isinstance(m, dict) and m.get("provenance") == "human_message":
                message_id = str(m.get("discord_message_id") or "")
                if message_id:
                    self._absorbed_committed.add(message_id)

    def _absorbed_pending(self, st) -> tuple[dict, ...]:
        """Consumed auto-steered follow-ups (``human_message`` rows) whose
        absorbed rows this handle has not committed yet, once each."""
        rows: list[dict] = []
        seen: set[str] = set()
        for m in getattr(st, "messages", None) or ():
            if not isinstance(m, dict) or m.get("provenance") != "human_message":
                continue
            message_id = str(m.get("discord_message_id") or "")
            if not message_id or message_id in seen or message_id in self._absorbed_committed:
                continue
            seen.add(message_id)
            rows.append({
                "message_id": message_id,
                "user_id": str(m.get("user_id") or ""),
                "content_digest": str(m.get("discord_content_digest") or ""),
            })
        if not rows:
            return ()
        guild = getattr(getattr(st, "message", None), "guild", None)
        guild_id = str(getattr(guild, "id", "") or "")
        version = _code_version()
        return tuple({**row, "guild_id": guild_id, "code_version": version} for row in rows)

    # -- the invariant hooks -------------------------------------------

    async def on_generation_start(self, st, deadline_seconds: float) -> None:
        """Persist the absolute recovery deadline before the LLM call."""
        if not self.enabled:
            return
        await self._dispatch_checkpoint(
            st,
            progressed=False,
            recovery_deadline_utc=time.time() + max(0.0, deadline_seconds),
        )

    async def on_context_recovery(self, st) -> None:
        """Persist the rescued transcript + ladder phase BEFORE the retry.

        The settled six-step sequence (campaign phase 4, contract §7):
        compression already succeeded locally and the recovery record is on
        the trajectory; this checkpoint makes the mutated transcript, the
        boundary state, and the rung phase durable with ``progressed=False``
        — no ``generation_seq`` bump, no intents, no progress claim, and the
        stored ``recovery_deadline_utc`` untouched. A durability write
        failure PROPAGATES: the retry must never run ahead of what resume
        can reconstruct.
        """
        if not self.enabled:
            return
        await self._dispatch_checkpoint(st, progressed=False)

    async def on_llm_response(self, st, tool_calls: list) -> None:
        """WI-1: response transcript + PREPARED intents, before any effect.

        Parse-error calls are excluded (they are never executed; on resume a
        tool_use block with no ledger row truthfully means "never ran").
        Raises LedgerIntentError on empty/duplicate executable ids — the
        loop converts that to matched error results WITHOUT executing.
        """
        if not self.enabled:
            return
        self.generation_seq += 1
        await self._dispatch_checkpoint(st, progressed=True)
        executable = [tc for tc in tool_calls if not getattr(tc, "parse_error", None)]
        if not executable:
            return
        intents = [
            {
                "tool_call_id": tc.id,
                "tool_name": tc.name,
                "tool_input": scrub_stored_tool_input(tc.name, tc.input),
                "effect_class": classify_tool_effect(tc.name, tc.input),
            }
            for tc in executable
        ]
        assert self._store is not None and self._lease is not None
        await asyncio.to_thread(
            self._store.record_intents_sync,
            self._lease,
            self.generation_seq,
            intents,
            iteration=st.iteration,
        )

    async def before_tool(self, block) -> None:
        """WI-2: PREPARED→RUNNING gates the external effect (fail-closed)."""
        if not self.enabled:
            return
        assert self._store is not None and self._lease is not None
        await asyncio.to_thread(
            self._store.mark_running_sync, self._lease, self.generation_seq, block.id
        )

    async def after_tool(self, block, *, ok: bool, uncertain: bool, result_text: str) -> None:
        """WI-3: settle each op right after it completes."""
        if not self.enabled:
            return
        if ok:
            state = OpState.APPLIED
        elif uncertain:
            state = OpState.OUTCOME_UNKNOWN
        else:
            state = OpState.DEFINITELY_FAILED
        assert self._store is not None and self._lease is not None
        await asyncio.to_thread(
            self._store.settle_op_sync,
            self._lease,
            self.generation_seq,
            block.id,
            state=state,
            result_text=(result_text or "")[:_OP_RESULT_CAP],
        )

    async def after_tool_interrupted(self, block, result_text: str) -> None:
        """WI-3 for a wait_for-cancelled execution, settled by effect class.

        The guarded store transition may race the tool's own settle at the
        cancellation boundary; an already-settled row wins.
        """
        if not self.enabled:
            return
        assert self._store is not None and self._lease is not None
        await asyncio.to_thread(
            self._store.settle_interrupted_sync,
            self._lease,
            self.generation_seq,
            block.id,
            result_text=(result_text or "")[:_OP_RESULT_CAP],
        )

    async def on_batch_settled(self, st) -> None:
        """WI-4: one fenced checkpoint after the batch + bookkeeping."""
        if not self.enabled:
            return
        await self._dispatch_checkpoint(st, progressed=True)

    async def on_guard_injection(self, st) -> None:
        """WI-5: consumed controls durable before the LLM retry.

        Includes user steering appended at a safe boundary. Neither guard
        nudges nor queued human corrections establish completed tool progress:
        do not extend the resumable TTL or advance generation/intent counters.
        """
        if not self.enabled:
            return
        await self._dispatch_checkpoint(st, progressed=False)

    # -- terminal transitions ------------------------------------------

    async def suspend(self, st, reason: str) -> bool:
        """Suspend with preserved work. Returns False when persistence
        failed (caller reports the legacy error instead of promising a
        preserved checkpoint that does not exist)."""
        if not self.enabled:
            return False
        # Beats stop first; the suspension write still lands inside the
        # last-beat + TTL window, and a failed suspension falls through to
        # settle_terminal which needs no live beats either.
        self._stop_heartbeats()
        extra: dict = {"suspend_reason": reason}
        try:
            if st.trace is not None:
                extra["closed_trace"] = st.trace.finalize()
        except Exception:
            pass
        try:
            store, lease = self._store, self._lease
            assert store is not None and lease is not None
            payload = await asyncio.to_thread(
                lambda: snapshot_chat_turn(
                    st,
                    store_blob=store.store_blob_sync,
                    generation_seq=self.generation_seq,
                    extra=extra,
                )
            )
            await asyncio.to_thread(store.suspend_sync, lease, payload)
        except Exception:
            log.exception("Turn suspension failed — work NOT preserved")
            return False
        self.suspended = True
        return True

    def mark_cancelled(self) -> None:
        self.cancelled = True

    async def settle_terminal(self, *, cancelled: bool, is_error: bool) -> bool:
        """Best-effort terminal bookkeeping; return whether it was confirmed.

        A caller may have computed a reply already, but a truthful /stop
        acknowledgement is not published until this confirms the durable
        ``TERMINAL_CANCELLED`` transition.
        """
        self._stop_heartbeats()  # unconditionally — every turn exit lands here
        if not self.enabled:
            # A disabled handle still represents a terminal non-durable turn.
            # Lifecycle owners must not infer "still active" merely because
            # no SQLite transition was needed.
            if not self.suspended:
                self.settled = True
            return True
        if cancelled or self.cancelled:
            status = TurnStatus.TERMINAL_CANCELLED
        elif is_error:
            status = TurnStatus.TERMINAL_FAILED
        else:
            status = TurnStatus.TERMINAL_COMPLETED
        confirmed = False
        try:
            assert self._store is not None and self._lease is not None
            await asyncio.to_thread(self._store.finish_sync, self._lease, status)
            confirmed = True
        except Exception:
            log.exception("Turn terminal bookkeeping failed (non-fatal)")
        self.settled = True
        return confirmed


def _code_version() -> str:
    try:
        from ..version import get_version

        return str(get_version())
    except Exception:
        return "unknown"
