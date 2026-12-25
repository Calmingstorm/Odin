"""Periodic cache housekeeping (RFC-002 P4).

Bodies moved verbatim from ``OdinBot._cleanup_stale_caches`` /
``_maybe_cleanup_caches``: prune per-channel state for channels without
active sessions, expire the prompt-layer memory cache, agent health
checks, attachment-workspace cleanup, and the periodic FTS batch index.
Throttled by the channel-state
registry's cleanup interval; triggered from the message pipeline after
session prune, and checked on a timer started with the application.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable

from ..odin_log import get_logger

log = get_logger("discord")


class Housekeeping:
    def __init__(
        self,
        *,
        get_config: Callable,
        sessions,
        channel_state,
        prompt_builder,
        agent_manager,
        channel_logger,
        fts_index,
        turn_store=None,
        window_observer=None,
    ) -> None:
        self._get_config = get_config
        self._sessions = sessions
        self._channel_state = channel_state
        self._prompt_builder = prompt_builder
        self._agent_manager = agent_manager
        self._channel_logger = channel_logger
        self._fts_index = fts_index
        self._turn_store = turn_store
        self._window_observer = window_observer
        self._passes = 0
        self._timer: asyncio.Task | None = None

    def cleanup_stale(self) -> None:
        """Remove stale entries from per-channel caches to prevent memory leaks.

        Called periodically (throttled by the channel-state registry's
        cleanup_interval) after session prune. Removes expired per-channel
        state for channels that no longer have active sessions. Every executed
        pass logs one timing summary; it runs synchronously on the event loop.
        """
        started = time.monotonic()
        self._passes += 1
        timing = {"indexing": "not run", "indexed_count": None, "turn_state": "not run"}
        try:
            self._run_pass(timing)
        finally:
            _log_pass_summary(self._passes, time.monotonic() - started, timing)

    def _run_pass(self, timing: dict) -> None:
        now = time.time()
        # Per-channel state (recent actions, locks, pending files, cancel
        # events, active requests) — delegated to the registry.
        active_channels = set(self._sessions.ids())
        self._channel_state.cleanup(active_channels=active_channels)

        # Prompt-layer memory cache pruning — owned by PromptBuilder (P3)
        self._prompt_builder.prune_expired_memory(now)

        # Agent lifecycle: kill stuck agents, log stale ones
        if self._agent_manager is not None:
            self._agent_manager.check_health()

        # Clean up old attachment workspaces
        try:
            from .attachments import AttachmentProcessor

            config = self._get_config()
            cfg = config.attachments if hasattr(config, "attachments") else None
            proc = AttachmentProcessor(
                **(
                    {"temp_dir": cfg.temp_directory, "retention_hours": cfg.retention_hours}
                    if cfg
                    else {}
                )
            )
            proc.cleanup_old_workspaces()
        except Exception:
            pass

        # Batch-index channel logs into FTS (runs every ~5 min with cache cleanup)
        if self._fts_index is not None and self._channel_logger is not None:
            # The indexer returns 0 at once for an unavailable index; the summary
            # must say so rather than report a completed zero-count pass.
            available = getattr(self._fts_index, "available", True) is not False
            timing["indexing_started"] = time.monotonic()
            timing["indexing"] = "interrupted"
            try:
                count = self._channel_logger.index_to_fts(self._fts_index)
                if available:
                    timing["indexed_count"] = count
                    timing["indexing"] = _elapsed(timing["indexing_started"])
                else:
                    timing["indexing"] = "unavailable"
            except Exception:
                timing["indexing"] = "failed after " + _elapsed(timing["indexing_started"])
        else:
            timing["indexing"] = "skipped"

        # Turn-state retention: the three clocks (resumable TTL, diagnostic
        # payload compaction, ledger expiry — OUTCOME_UNKNOWN never expires)
        # plus the expired-ACTIVE defense sweep (a dead owner's turn must
        # become visible to the resume path even if the boot sweep missed it).
        if self._turn_store is not None:
            timing["turn_state_started"] = time.monotonic()
            timing["turn_state"] = "interrupted"
            sweep_failed = False
            try:
                swept_active = self._turn_store.sweep_expired_active_sync()
                if any(swept_active.values()):
                    log.warning(
                        "Expired-active turn sweep: %s (dead-owner turns "
                        "suspended)", swept_active,
                    )
            except Exception:
                sweep_failed = True
            try:
                config = self._get_config()
                ts = getattr(config, "turn_state", None)
                swept = self._turn_store.ttl_sweep_sync(
                    resume_ttl_hours=getattr(ts, "resume_ttl_hours", 24.0),
                    payload_retention_days=getattr(ts, "payload_retention_days", 7.0),
                    ledger_retention_days=getattr(ts, "ledger_retention_days", 90.0),
                )
                expired_keys = swept.get("expired_turn_keys") or []
                if self._window_observer is not None:
                    from ..llm.context_budget import chat_workload_scope

                    for source, channel_id, message_id in expired_keys:
                        scope = chat_workload_scope(source, channel_id, message_id)
                        if scope is not None:
                            self._window_observer.release_workload(scope)
                if any(value for key, value in swept.items() if key != "expired_turn_keys"):
                    log.info("Turn-state TTL sweep: %s", swept)
            except Exception:
                sweep_failed = True
            prefix = "failed after " if sweep_failed else ""
            timing["turn_state"] = prefix + _elapsed(timing["turn_state_started"])
        else:
            timing["turn_state"] = "skipped"

    def start(self, tick_seconds: float = 60.0) -> None:
        """Also run the throttled pass on a timer.

        A successful Discord reply is otherwise the only trigger, so an
        API/WebUI-only install never ran these sweeps, and a quiet Discord
        install skipped them for as long as it was quiet. The pass and its
        cleanup_interval throttle are unchanged; the timer only checks it.
        """
        if self._timer is None or self._timer.done():
            self._timer = asyncio.create_task(self._run_timer(tick_seconds), name="housekeeping")

    async def stop(self) -> None:
        task, self._timer = self._timer, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run_timer(self, tick_seconds: float) -> None:
        while True:
            await asyncio.sleep(tick_seconds)
            self.maybe_cleanup()
            from ..audio.store import sweep_audio_store
            from ..tools.sound import sweep_clips

            try:
                await asyncio.to_thread(sweep_audio_store)
            except ValueError:
                # An unavailable optional store must not stop other cleanup.
                log.debug("Audio store unavailable during expiry sweep")
            try:
                await asyncio.to_thread(sweep_clips)
            except (OSError, sqlite3.Error) as error:
                log.debug("Sound clip cleanup failed: %s", type(error).__name__)

    def maybe_cleanup(self) -> None:
        """Run cache cleanup if enough time has passed since the last run."""
        try:
            now = time.time()
            cs = self._channel_state
            if now - cs.last_cleanup > cs.cleanup_interval:
                self.cleanup_stale()
                cs.last_cleanup = now
        except Exception:
            pass  # Non-critical — don't break message processing


def _elapsed(started: float) -> str:
    return f"{time.monotonic() - started:.2f}s"


def _log_pass_summary(sequence: int, total: float, timing: dict) -> None:
    """One fixed-size line per executed pass; it never replaces the pass's own outcome.

    A component left "interrupted" was entered and then escaped by a
    BaseException; it is reported with the time it had run.
    """
    try:
        for key in ("indexing", "turn_state"):
            if timing[key] == "interrupted":
                timing[key] = "interrupted after " + _elapsed(timing[f"{key}_started"])
        count = timing["indexed_count"]
        log.info(
            "Housekeeping pass %d: %.2fs total; channel indexing %s (indexed_count=%s); "
            "turn-state sweeps %s",
            sequence, total, timing["indexing"], "n/a" if count is None else count,
            timing["turn_state"],
        )
    except Exception:
        pass
