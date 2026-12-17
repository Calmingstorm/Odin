"""Resume machinery for suspended chat turns.

Two entry points (design settled with Odin, 2026-07-30):

- **Explicit resume** — the user replies ``resume``/``continue`` in the
  channel: ``try_explicit_resume`` runs inside the normal intake pipeline
  (channel lock, delivery, session append all inherited), consuming the
  trigger message as a command — it is NEVER injected into the frozen
  transcript. Allowed even after the session has advanced.
- **Auto-resume** — registered at suspension time, in-process only: a
  per-turn waiter polls the model breaker; when capacity returns AND the
  session has not advanced since suspension, the turn resumes and replies
  against the ORIGINAL message. A process restart drops waiters by design —
  after a restart, resume is explicit-only.

Admission (both paths, per the settled design): re-fetch the original
message; require the same author and unchanged content (digest); re-derive
tools from the CURRENT catalog + permission filter — current security
policy always wins over persisted definitions; a deleted or materially
edited request is terminal (``TERMINAL_REJECTED``), never executable
folklore reconstructed from disk.

Replay safety: unmatched ``tool_use`` blocks (crash between intent
recording and batch settle) are repaired from the ledger — APPLIED ops
replay their stored result; anything else becomes an explicit
"outcome unknown / never ran" result block. Matched blocks are guaranteed;
NOTHING is ever re-executed automatically.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import discord

from ..audio import enabled as audio_enabled
from ..audio.checkpoint import restore_messages as restore_audio_messages
from ..odin_log import get_logger
from ..tools.effect_classifier import ToolEffectClass
from ..tools.output_authorization import request_scope_id, tool_scope_allows
from ..turn_state.codec import compute_content_digest, restore_field_values
from ..turn_state.durability import TurnDurability
from ..turn_state.store import OpState, TurnKey, TurnStateStore, TurnStatus
from .response_guards import scrub_response_secrets
from .tool_loop import CHAT_POLICY, ToolLoopRunner, _ChatTurn

log = get_logger("turn_resume")

RESUME_TRIGGERS = frozenset({"resume", "continue"})


def resume_candidate(raw: str, bot_user: Any) -> str:
    """The lexical text a resume trigger is recognized against.

    Mention-required channels force ``@bot resume``, so ONE leading
    anchored bot mention is stripped before matching. Anchored only:
    ``resume @bot`` (mention elsewhere) must NOT become a command, which
    is why this never reuses intake's strip-anywhere cleaned content.
    Identity/admission checks elsewhere keep the raw message untouched.
    """
    if bot_user is None:
        return raw
    stripped = raw.lstrip()
    for mention in (f"<@{bot_user.id}>", f"<@!{bot_user.id}>"):
        if stripped.startswith(mention):
            return stripped[len(mention):]
    return raw


_AUTO_POLL_SECONDS = 15.0
# Response text cap for the session append on the auto path, for replies
# from turns that used no tools (mirrors the intake pipeline's
# CHAT_RESPONSE_MAX_CHARS discipline without importing it).
_SESSION_RESPONSE_CAP = 4000


class TurnResumeManager:
    def __init__(
        self,
        *,
        store: TurnStateStore,
        tool_loop: ToolLoopRunner,
        llm_gateway,
        channel_state,
        sessions,
        delivery,
        permissions,
        tool_catalog,
        get_config: Callable,
        fetch_message: Callable,
        auto_resume_enabled: bool = True,
        resume_ttl_hours: float = 24.0,
        get_bot_user: Callable | None = None,
        release_workload: Callable | None = None,
    ) -> None:
        self._store = store
        self._tool_loop = tool_loop
        self._llm_gateway = llm_gateway
        self._channel_state = channel_state
        self._sessions = sessions
        self._delivery = delivery
        self._permissions = permissions
        self._tool_catalog = tool_catalog
        self._get_config = get_config
        self._fetch_message = fetch_message  # async (channel_id, message_id) -> msg|None
        self._auto_resume_enabled = auto_resume_enabled
        self._resume_ttl_hours = resume_ttl_hours
        # Live root (None-tolerant): the bot user exists only after login.
        self._get_bot_user = get_bot_user
        self._release_workload = release_workload
        self._waiters: dict[TurnKey, asyncio.Task] = {}

    def _release_calibration(self, key: TurnKey) -> None:
        try:
            if self._release_workload is not None:
                self._release_workload(key)
        except Exception:
            log.exception("resumed-turn calibration release failed (non-fatal)")

    # ── queries ──────────────────────────────────────────────────────

    async def is_suspended(self, channel_id: str, message_id: str) -> bool:
        key = TurnKey(source="discord", channel_id=channel_id, message_id=message_id)
        row = await asyncio.to_thread(self._store.load_resumable_sync, key)
        return row is not None

    async def _latest_suspended_for_channel(
        self, channel_id: str, user_id: str | None = None,
    ) -> dict | None:
        rows = await asyncio.to_thread(self._store.list_suspended_sync, "discord")
        candidates = [r for r in rows if r["channel_id"] == channel_id
                      and (user_id is None or str(r.get("user_id") or "") == user_id)]
        if not candidates:
            return None
        return max(candidates, key=lambda r: r.get("suspended_at") or 0.0)

    # ── suspension registration (auto-resume) ────────────────────────

    def resume_settings(self) -> tuple[bool, float]:
        """The auto-resume flag and resume window (hours) this manager runs with.

        Both are restart settings captured at construction, so a suspension
        notice describes what will really happen to the turn.
        """
        return self._auto_resume_enabled, self._resume_ttl_hours

    def on_turn_suspended(self, key: TurnKey, generation: str) -> None:
        """Called by the tool loop when a turn suspends. In-process only."""
        if not self._auto_resume_enabled:
            return
        # Mutation revision AT SUSPENSION, captured synchronously inside
        # the suspending turn (which still holds the channel lock) — the
        # monotonic advance-check anchor (round-4 blocker #3, PR #242).
        suspend_rev = self._session_revision(key.channel_id)
        existing = self._waiters.pop(key, None)
        # A waiter that re-suspended its own turn still has to record and
        # deliver this pause even though its successor now owns the key.
        if existing is not None and existing is not asyncio.current_task():
            existing.cancel()
        task = asyncio.get_running_loop().create_task(
            self._auto_resume_waiter(key, generation, suspend_rev),
            name=f"turn-resume:{key.channel_id}:{key.message_id}",
        )
        self._waiters[key] = task

        def _cleanup(t: asyncio.Task, *, _key=key) -> None:
            # Ownership-sensitive: a cancelled predecessor must never pop
            # its successor's registry entry (review blocker #6b, PR #242).
            if self._waiters.get(_key) is t:
                self._waiters.pop(_key, None)

        task.add_done_callback(_cleanup)

    async def _auto_resume_waiter(
        self, key: TurnKey, generation: str, suspend_rev: int
    ) -> None:
        """Wait for capacity, then resume IF nothing else happened.

        The advance check anchors on the MONOTONIC session mutation
        revision captured AT SUSPENSION (``suspend_rev``) — message count
        can ABA back to an allowed value via removal or compaction; the
        revision only grows (round-4 blocker #3, PR #242). Production
        ordering: intake appends the USER message BEFORE the turn runs, so
        the capture already includes it and the only legitimate growth is
        the assistant preservation marker — exactly +1 (a directly-driven
        turn adds 0). Anything else — or an unreadable session — stands
        auto-resume down fail-safe; explicit resume stays available.

        Capacity detection is ACTIVE: a quiet breaker is never probed by
        anyone, so the waiter claims the probe slot itself when the cooldown
        elapses and immediately releases it — the resumed generation's own
        attempt is the real probe. If capacity is still gone, that attempt
        re-suspends the turn (remaining budget ≈ 0 → single attempt), which
        re-registers this waiter — the breaker's escalating cooldown paces
        the retry cycle for free.
        """
        give_up_at = time.monotonic() + self._resume_ttl_hours * 3600.0
        breaker = self._llm_gateway.capacity_breaker_for()
        allowed = {suspend_rev, suspend_rev + 1} if suspend_rev >= 0 else set()
        while time.monotonic() < give_up_at:
            await asyncio.sleep(_AUTO_POLL_SECONDS)
            row = await asyncio.to_thread(self._store.load_resumable_sync, key)
            if row is None or row["generation"] != generation:
                return  # resumed elsewhere / rejected / expired
            admission = breaker.acquire_attempt()
            if not isinstance(admission, float):
                breaker.abandon(admission)  # the resume re-acquires for real
                if self._session_revision(key.channel_id) not in allowed:
                    log.info(
                        "Auto-resume for %s stands down: session advanced or "
                        "unreadable (explicit resume still available)", key,
                    )
                    return
                # The authoritative re-check happens UNDER the channel lock
                # inside _run_auto_resume — this pre-check just avoids
                # queueing on a busy channel for nothing.
                await self._run_auto_resume(key, row, allowed)
                return
        log.info("Auto-resume waiter for %s expired", key)

    def _channel_lock(self, channel_id: str) -> asyncio.Lock:
        return self._channel_state.channel_locks.setdefault(channel_id, asyncio.Lock())

    def _session_revision(self, channel_id: str) -> int:
        """The channel's MONOTONIC mutation watermark (round-4 blocker #3,
        PR #242): message COUNT can ABA back to an allowed value via
        removal/compaction; the revision only ever grows. A lookup failure
        returns -1 so a broken peek can never satisfy the baseline check
        and wrongly auto-resume."""
        try:
            fn = getattr(self._sessions, "mutation_revision", None)
            if not callable(fn):
                return -1
            return int(fn(channel_id))
        except Exception:
            return -1

    async def _run_auto_resume(
        self, key: TurnKey, row: dict, allowed: set[int]
    ) -> None:
        if self._unresolved_ops(row):
            # Never auto-continue over ambiguous external effects — a human
            # must look at this (explicit resume delivers the details).
            log.warning(
                "Auto-resume for %s stands down permanently: unresolved "
                "operations require manual resolution", key,
            )
            return
        async with self._channel_lock(key.channel_id):
            if self._channel_state.active_requests.get(key.channel_id):
                log.info("Auto-resume for %s stands down: channel busy", key)
                return
            # Authoritative session re-check UNDER the lock (round-3
            # deviation #3, PR #242): a message that advanced the session
            # while we queued for this lock must stand auto-resume down —
            # the pre-lock check alone was a TOCTOU window.
            if self._session_revision(key.channel_id) not in allowed:
                log.info(
                    "Auto-resume for %s stands down: session advanced while "
                    "waiting for the channel lock", key,
                )
                return
            st, message, reason = await self._validate_and_rebuild(key, row)
            if st is None:
                log.info("Auto-resume for %s rejected: %s", key, reason)
                return
            log.info("Auto-resuming turn %s (capacity returned)", key)
            try:
                result = await self._tool_loop.run_resumed(st)
            except Exception:
                log.exception("Auto-resumed turn failed")
                return
            finally:
                # run_resumed owns the matching task_start. Explicit resume
                # is balanced by intake_pipeline, so only the auto path ends
                # its presence activity here.
                await self._delivery.set_status(None, task_end=True)
            text, already_sent, is_error, tools_used, _handoff = result
            # Scrubbed once, before both consumers, as the intake path does: the
            # reply is delivered and (for a tool-using turn) stored whole.
            text = scrub_response_secrets(text) if text else text
            self._append_session(
                key.channel_id, text, is_error, tools_used,
                suspended=getattr(getattr(st, "durability", None), "suspended", False),
            )
            if not already_sent and message is not None:
                # Only the final send belongs to the transport. Polling and
                # preserved work must not be cancelled by a live reattach.
                track = getattr(self._channel_state, "track_delivery_task", None)
                if track is not None and not track(asyncio.current_task()):
                    self._channel_state.pending_files.pop(key.channel_id, None)
                    return
                try:
                    await self._delivery.send_chunked(message, text)
                except Exception:
                    log.exception("Auto-resume delivery failed")

    def _append_session(
        self, channel_id: str, text: str, is_error: bool, tools_used: list,
        *, suspended: bool = False,
    ) -> None:
        """Minimal mirror of the intake post-turn session bookkeeping (the
        auto path runs outside the intake pipeline; reflection and
        housekeeping deliberately do not run here)."""
        try:
            # Same rule as the intake path (#768): a reply from a tool-using
            # turn is stored whole; only a no-tool reply keeps the cap.
            body = (text or "") if tools_used else (text or "")[:_SESSION_RESPONSE_CAP]
            if suspended:
                # A preserved turn also returns is_error, but it hasn't ended.
                from .intake_pipeline import preserved_turn_marker

                body = preserved_turn_marker(tools_used, self)
            elif is_error:
                body = (
                    "[Resumed request ended with an error"
                    + (f" after tools ({', '.join(tools_used[:5])})" if tools_used else "")
                    + ".]"
                )
            self._sessions.add_message(channel_id, "assistant", body)
            self._sessions.prune()
        except Exception:
            log.exception("Auto-resume session append failed")

    # ── explicit resume (runs inside the intake pipeline) ────────────

    @staticmethod
    def is_resume_trigger(content: str) -> bool:
        # Deliberately exact: the bare command word, tolerating only trailing
        # `!`/`.` — sentences containing "resume"/"continue" are never
        # commands. This contract predates the mention tolerance below and
        # is preserved unchanged.
        return (content or "").strip().lower().rstrip("!.") in RESUME_TRIGGERS

    def _resume_candidate(self, raw: str) -> str:
        """The lexical text a resume trigger is recognized against."""
        user = self._get_bot_user() if self._get_bot_user is not None else None
        return resume_candidate(raw, user)

    def is_resume_command(self, raw: str) -> bool:
        """Whether this raw message text is a resume command: the exact test
        ``try_explicit_resume`` applies before anything else."""
        return self.is_resume_trigger(self._resume_candidate(raw))

    @staticmethod
    def _unresolved_ops(row: dict) -> list[dict]:
        """Operations whose external outcome is not settled. Their presence
        HALTS continuation (round-2 blocker #6, PR #242): 'never auto-rerun'
        is enforced by not generating, not by asking the model nicely."""
        blocked_states = {
            OpState.OUTCOME_UNKNOWN,
            OpState.MANUAL_RESOLUTION_REQUIRED,
            OpState.PREPARED,
            OpState.RUNNING,
        }
        return [
            op for op in (row.get("operations") or [])
            if op.get("state") in blocked_states
            and op.get("effect_class") != ToolEffectClass.EFFECT_FREE_OBSERVATION
        ]

    async def try_explicit_resume(self, message: Any):
        """Resume the channel's suspended turn when *message* is a trigger.

        Returns the run() result tuple, a notice tuple when resume was
        attempted but rejected, or None when this message is not a resume
        trigger (normal processing continues).

        Contract (round-4 blocker #2, PR #242): once a trigger IS
        recognized against preserved work, this NEVER raises and NEVER
        returns None — an internal failure returns a notice tuple, so a
        recognized resume command can never fall through into a fresh
        normal turn.
        """
        content = getattr(message, "content", "") or ""
        if not self.is_resume_trigger(self._resume_candidate(content)):
            return None
        # From lexical trigger recognition onward, every store read lives
        # inside this no-raise boundary. In particular, failure of the
        # initial suspended-row lookup must refuse this command rather than
        # returning None and letting intake start a fresh, tool-capable turn.
        # We cannot prove that no preserved work exists when identity lookup
        # failed, so fail closed with a bounded notice (round-6 task 1).
        try:
            channel_id = str(message.channel.id)
            row_summary = await self._latest_suspended_for_channel(
                channel_id, str(message.author.id),
            )
            if row_summary is None:
                # Preserve recognition/refusal when only another owner's work
                # exists; never turn their resume command into fresh execution.
                row_summary = await self._latest_suspended_for_channel(channel_id)
                if row_summary is None:
                    return None  # lookup succeeded: genuinely nothing to resume
            return await self._explicit_resume_recognized(message, row_summary)
        except Exception:
            log.exception("Explicit resume failed internally")
            return (
                "I recognized the resume command, but resuming failed internally "
                "while safely checking the preserved work. Nothing was resumed or "
                "started fresh — try `resume` again later.",
                False, True, [], False,
            )

    async def _explicit_resume_recognized(self, message: Any, row_summary: dict):
        channel_id = str(message.channel.id)
        key = TurnKey(
            source="discord",
            channel_id=channel_id,
            message_id=row_summary["message_id"],
        )
        row = await asyncio.to_thread(self._store.load_resumable_sync, key)
        if row is None:
            # load_resumable can return None because the payload self-healed
            # to a terminal rejection OR because another resumer acquired the
            # still-live owner. Only a terminal/absent owner releases lineage;
            # racing an ACTIVE winner must not erase its calibration.
            current_status = await asyncio.to_thread(self._store.turn_status_sync, key)
            if current_status is None or current_status in TurnStatus.TERMINAL:
                self._release_calibration(key)
            # row_summary established preserved work moments ago; the
            # detailed load coming back empty means it just became
            # unresumable (corrupt payload self-healed to rejected, another
            # resumer won, TTL expiry). A recognized resume must NEVER fall
            # through into a fresh tool-capable turn (round-5 blocker #1,
            # PR #242) — report what happened instead.
            return (
                "That preserved work is no longer resumable (it was just "
                "rejected as unreadable, claimed by another resume, or "
                "expired). Nothing was resumed — ask fresh for what you need.",
                False, False, [], False,
            )
        # Only the original requester may resume their turn.
        if str(message.author.id) != str(row.get("user_id") or ""):
            return (
                "There is preserved work in this channel, but only the person "
                "who started it can resume it.",
                False, False, [], False,
            )
        # Stand the auto-waiter down — the human took over.
        waiter = self._waiters.pop(key, None)
        if waiter is not None:
            waiter.cancel()
        unresolved = self._unresolved_ops(row)
        if unresolved:
            # Halt: continuation would let a later generation re-issue the
            # same effect under a fresh call id. Hand the ambiguity to the
            # human and close the turn out.
            names = ", ".join(
                sorted({str(op.get("tool_name") or "unknown") for op in unresolved})
            )
            moved = await asyncio.to_thread(
                self._store.mark_ops_manual_sync, key, row["generation"]
            )
            await asyncio.to_thread(
                self._store.reject_resumable_sync, key,
                f"{len(unresolved)} unresolved operation(s) — manual resolution",
            )
            self._release_calibration(key)
            log.warning(
                "Resume of %s halted: %d unresolved op(s) (%d moved to manual)",
                key, len(unresolved), moved,
            )
            return (
                f"I can't safely continue that work: {len(unresolved)} "
                f"interrupted operation(s) ({names}) have UNKNOWN outcomes — "
                "they may or may not have applied, and I will not re-run "
                "them automatically. Verify their current state, then ask "
                "fresh for whatever is still needed.",
                False, False, [], False,
            )
        st, _original, reason = await self._validate_and_rebuild(key, row)
        if st is None:
            return (
                f"I couldn't resume the preserved work: {reason}. "
                "Ask again from scratch if you still need it.",
                False, False, [], False,
            )
        log.info("Explicitly resuming turn %s", key)
        return await self._tool_loop.run_resumed(st)

    # ── admission + rebuild ──────────────────────────────────────────

    def _audio_resume_allowed(self, user_id: str, channel_id: str, tool: str | None) -> bool:
        """Consult live intake, provider and tool policy before touching a clip."""
        config = self._get_config()
        if ((config.discord.allowed_users and user_id not in config.discord.allowed_users)
                or (config.discord.channels and channel_id not in config.discord.channels)
                or not audio_enabled(self._llm_gateway.active_client)):
            return False
        if tool is None:
            return True
        if not config.tools.enabled or not tool_scope_allows(tool):
            return False
        tools = self._permissions.filter_tools(user_id, self._tool_catalog.merged_definitions())
        return any(definition.get("name") == tool for definition in (tools or ()))

    async def _validate_and_rebuild(self, key: TurnKey, row: dict):
        """Full resume admission. Returns (st, original_message, None) or
        (None, None, reason). Hard rejections mark the row terminal."""
        original = None
        # Live updates: bind the Discord attachment before the fetch; a
        # retirement while reconstructing leaves this segment without notes.
        live_generation = None
        live_updates_generation = getattr(self._tool_loop, "live_updates_generation", None)
        if callable(live_updates_generation):
            live_generation = live_updates_generation(
                guild_id=row.get("guild_id"), channel_id=str(key.channel_id)
            )
        try:
            original = await self._fetch_message(key.channel_id, key.message_id)
        except discord.NotFound:
            # Only Discord's positive not-found response proves deletion.
            original = None
        except discord.Forbidden:
            log.warning("Resume admission cannot fetch %s: Discord access forbidden", key)
            return None, None, "Discord currently denies access to the original message"
        except discord.HTTPException as exc:
            log.warning("Resume admission cannot fetch %s: Discord HTTP failure: %s", key, exc)
            return None, None, "Discord could not fetch the original message yet"
        except (ConnectionError, OSError, TimeoutError) as exc:
            log.warning("Resume admission cannot fetch %s: transient failure: %s", key, exc)
            return None, None, "the original message could not be fetched yet"
        except Exception:
            # The injected fetch adapter is outside the store's authority.
            # Preserve the row rather than falsely claiming deletion.
            log.exception("Resume admission fetch failed for %s", key)
            return None, None, "the original message could not be fetched yet"
        if original is None:
            await asyncio.to_thread(
                self._store.reject_resumable_sync, key, "original message unavailable"
            )
            self._release_calibration(key)
            return None, None, "the original message is gone"
        if str(original.author.id) != str(row.get("user_id") or ""):
            await asyncio.to_thread(
                self._store.reject_resumable_sync, key, "author mismatch"
            )
            self._release_calibration(key)
            return None, None, "the original author no longer matches"
        digest = compute_content_digest(getattr(original, "content", "") or "")
        if digest != (row.get("content_digest") or ""):
            await asyncio.to_thread(
                self._store.reject_resumable_sync, key, "content edited"
            )
            self._release_calibration(key)
            return None, None, "the original message was edited"

        # RECONSTRUCT BEFORE ACQUIRING (review blocker #5, PR #242): every
        # fallible step — payload restore, tool derivation, transcript
        # repair, cancellation check — runs while the row is still
        # SUSPENDED, so a failure rejects/aborts cleanly instead of
        # stranding an ACTIVE row invisible to resumable queries.
        # EVERY fallible reconstruction step lives inside this one
        # pre-acquisition rejection boundary (round-4 blocker #2, PR #242):
        # schema validation + restore, current-policy tool derivation, and
        # transcript repair. A failure here rejects terminally — never a
        # SUSPENDED bounce loop, never an escape past the resume flow.
        payload = row["payload"]
        try:
            fields = restore_field_values(
                payload,
                load_blob=self._store.load_blob_sync,
                stuck_tracker_cls=self._tool_loop._stuck_loop_tracker_cls,
                private_audio_for_resume=True,
            )
            # Checkpoints written before learned-context provenance existed
            # cannot be safely scrubbed as text: a deliberate memory value may
            # itself contain ``## Learned Context``. Rebuild only those legacy
            # prompts from live components instead of guessing at boundaries.
            if not self._tool_loop._prompt_builder.has_learned_provenance(
                fields["system_prompt"]
            ):
                fields["system_prompt"] = self._tool_loop._prompt_builder.build_full_prompt(
                    channel=original.channel,
                    user_id=str(original.author.id),
                    query=getattr(original, "content", "") or None,
                )
            # Current security policy wins: tools re-derived from the live
            # catalog + permission filter, never the persisted definitions.
            tools = None
            if self._get_config().tools.enabled:
                tools = self._tool_catalog.merged_definitions()
                tools = self._permissions.filter_tools(str(original.author.id), tools)
            self._repair_unmatched_tool_use(
                fields["messages"], row.get("operations") or [],
                generation_seq=payload["generation_seq"],
            )
            author_id = str(original.author.id)
            await restore_audio_messages(
                fields["messages"], start=fields["_boundary_request_start"],
                owner=author_id, channel=key.channel_id, credential=request_scope_id.get(),
                allowed=lambda tool: (
                    fields["user_id"] == author_id and fields["_ch_id"] == key.channel_id
                    and str(original.channel.id) == key.channel_id
                    and self._audio_resume_allowed(author_id, key.channel_id, tool)
                ),
            )
        except Exception:
            log.exception("Checkpoint reconstruction failed — rejecting")
            await asyncio.to_thread(
                self._store.reject_resumable_sync, key, "checkpoint unreadable"
            )
            self._release_calibration(key)
            return None, None, "the checkpoint could not be restored"

        cancel = self._channel_state.cancel_events.setdefault(
            key.channel_id, asyncio.Event()
        )
        if cancel.is_set():
            return None, None, "the channel is busy stopping another task"

        remaining_budget = 0.0
        deadline_utc = row.get("recovery_deadline_utc")
        if deadline_utc:
            remaining_budget = max(0.0, float(deadline_utc) - time.time())

        # Acquire LAST — the single-winner transition happens only once
        # everything else is ready to run.
        lease = await asyncio.to_thread(
            self._store.acquire_resume_lease_sync, key, row["generation"]
        )
        if lease is None:
            return None, None, "someone else is already resuming it"

        try:
            durability = TurnDurability.resumed(
                self._store,
                lease,
                payload.get("generation_seq", 0),
                first_generation_budget=remaining_budget,
            )
            live_updates = None
            if live_generation is not None:
                original_guild = getattr(original, "guild", None)
                live_updates = self._tool_loop.open_live_updates(
                    original.channel,
                    guild_id=str(original_guild.id) if original_guild is not None else None,
                    generation=live_generation,
                    turn_id=key.message_id,
                )
            st = _ChatTurn(
                message=original,
                policy=CHAT_POLICY,
                trace=None,  # the old segment was closed into the payload
                tools=tools,
                _cancel=cancel,
                durability=durability,
                _live_updates=live_updates,
                **fields,
            )
        except Exception:
            # Residual post-acquire window: release the fenced lease back to
            # SUSPENDED so the turn never strands ACTIVE.
            log.exception("Post-acquire turn construction failed — releasing")
            await asyncio.to_thread(self._store.release_acquired_sync, lease)
            return None, None, "the turn could not be reconstructed"
        return st, original, None

    @staticmethod
    def _repair_unmatched_tool_use(
        messages: list, operations: list[dict], *, generation_seq: int
    ) -> None:
        """Guarantee matched tool_use/tool_result blocks after a crash.

        Missing results are synthesized from the ledger: APPLIED replays the
        stored result; anything else states the truth (unknown / never ran).
        Nothing is re-executed.
        """
        open_uses: list[tuple[int, str, str]] = []
        for message_index, msg in enumerate(messages):
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("id"):
                    open_uses.append((message_index, block["id"], block.get("name", "")))
                elif block.get("type") == "tool_result" and block.get("tool_use_id"):
                    for position, (_index, cid, _name) in enumerate(open_uses):
                        if cid == block["tool_use_id"]:
                            open_uses.pop(position)
                            break
        if not open_uses:
            return
        if any(index != len(messages) - 1 for index, _cid, _name in open_uses):
            raise ValueError("unmatched tool_use outside the checkpoint's final message")
        ops_by_id = {}
        for op in operations:
            identity = (op["generation_seq"], op["tool_call_id"])
            if identity in ops_by_id:
                # A dict-comprehension silently selected the last ledger row.
                # Duplicate durable identities are corrupt/ambiguous; never
                # guess which outcome belongs to this transcript block.
                raise ValueError(f"duplicate operation identity: {identity!r}")
            ops_by_id[identity] = op
        repaired = []
        for _index, cid, name in open_uses:
            matched_op = ops_by_id.get((generation_seq, cid))
            if name == "analyze_audio":
                content = (
                    "[Audio gap: no audio result survived the interruption. "
                    "Do not rerun the original read automatically; ask for reattachment if needed.]"
                )
            elif matched_op is not None and matched_op["state"] in (
                OpState.APPLIED,
                OpState.RECONCILED_APPLIED,
            ):
                content = matched_op.get("result") or "[completed; result recorded]"
            elif matched_op is None:
                content = (
                    "[Interrupted before execution — this call never ran; "
                    "re-issue it if still needed.]"
                )
            elif matched_op.get("effect_class") == ToolEffectClass.EFFECT_FREE_OBSERVATION:
                content = (
                    "[Interrupted observation — no external effect was left "
                    "unresolved; repeat the observation if it is still needed.]"
                )
            else:
                content = (
                    "[Interrupted: outcome unknown — verify current state "
                    "before re-running this operation.]"
                )
            repaired.append(
                {"type": "tool_result", "tool_use_id": cid, "content": content}
            )
        messages.append({"role": "user", "content": repaired})
        log.info("Repaired %d unmatched tool_use block(s) on resume", len(repaired))
