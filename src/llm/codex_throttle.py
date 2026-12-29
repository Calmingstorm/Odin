"""Per-generation routing for temporary OpenAI refusals, never pool health."""
from __future__ import annotations

from asyncio import sleep, wait_for
from contextlib import contextmanager
from contextvars import ContextVar
from random import uniform
from time import monotonic

from ..odin_log import get_logger
from .circuit_breaker import CircuitBreaker
from .errors import CodexThrottleError
from .model_breaker import AdmissionToken, ModelCapacityBreaker
from .progress import GenerationProgress, emit_progress

log = get_logger("codex_throttle")


class ThrottleRoute:
    """One request's exclusions and wait budget, shared across transport retries."""

    def __init__(self, deadline_seconds: float, *, wait_first=False, step_deadline=None,
                 cancel_event=None, observer=None):
        self.cancel_event = cancel_event
        self.observer = observer
        self.remaining = deadline_seconds
        self.deadline = monotonic() + deadline_seconds
        if step_deadline is not None:
            self.deadline = min(self.deadline, step_deadline)
        self.wait_first = wait_first
        self.retry_at: dict[str, float] = {}
        self.transport: CircuitBreaker | None = None
        self.model: ModelCapacityBreaker | None = None
        self.admission: AdmissionToken | None = None

    def _fits(self, seconds: float) -> bool:
        return seconds <= self.remaining and monotonic() + seconds < self.deadline

    async def _wait(self, key, seconds, observer):
        # A sleeping request must not monopolize either half-open probe.
        if self.transport is not None:
            self.transport.abandon()
        if self.model is not None and self.admission is not None:
            self.model.abandon(self.admission)
        emit_progress(observer or self.observer,
                      GenerationProgress("throttle", "codex", wait_seconds=seconds))
        if self.cancel_event is None:
            await sleep(seconds)
        else:
            # Image tools must not be cancelled during an ambiguous delivery.
            # A clear refusal, on the other hand, is safe to stop immediately.
            try:
                await wait_for(self.cancel_event.wait(), seconds)
            except TimeoutError:
                pass
            else:
                raise CodexThrottleError("Stopped during Codex throttle", provider="codex")
        self.remaining -= seconds
        del self.retry_at[key]
        if self.model is not None:
            admission = self.model.acquire_attempt()
            if not isinstance(admission, AdmissionToken):
                raise CodexThrottleError("Codex still unavailable after throttle", provider="codex")
            self.admission = admission
        if self.transport is not None:
            self.transport.check()

    async def reroute(self, pool, index, delay: float, open_requests: int, *,
                      get_pool=None, observer=None, replay=True):
        key, label = (pool.request_account(index) if hasattr(pool, "request_account")
                      else ("single", "account 1"))
        wait = delay + uniform(0.5, 3.0)
        log.warning("Codex throttle on %s: retry after %.3fs (%.3fs with jitter), "
                    "%d open requests", label, delay, wait, open_requests)
        if not replay:
            raise CodexThrottleError("Codex throttled after output started", provider="codex")
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise CodexThrottleError("Stopped during Codex throttle", provider="codex")
        self.retry_at[key] = monotonic() + wait
        if self.wait_first and self._fits(wait):
            await self._wait(key, wait, observer)
            return await self._ready(pool, get_pool, observer, key)
        return await self._ready(pool, get_pool, observer)

    async def after_rotation(self, pool, *, get_pool=None, observer=None):
        """Keep ordinary acquisition unchanged unless this request met a throttle."""
        if self.retry_at:
            return await self._ready(pool, get_pool, observer)
        return await self._acquire(pool, get_pool)

    @staticmethod
    async def _acquire(pool, get_pool):
        if get_pool:
            pool = get_pool()
        while pool is not None:
            if hasattr(pool, "acquire"):
                result = await pool.acquire()
            else:
                result = await pool.get_access_token(), pool.get_account_id(), 0
            if not get_pool or (current := get_pool()) is pool:
                return result
            pool = current
        raise CodexThrottleError("Codex account removed", provider="codex")

    async def _ready(self, pool, get_pool, observer, preferred=None):
        # A chat can meet different delays on A, B and C. Once no untried
        # account remains, retry the earliest one, never before its own hint.
        while (pool := get_pool() if get_pool else pool) is not None:
            if hasattr(pool, "acquire_ready_for_request"):
                result = await pool.acquire_ready_for_request(set(self.retry_at), preferred)
                if get_pool and get_pool() is not pool:
                    continue
                if result is not None:
                    return result
            elif "single" not in self.retry_at:
                return await self._acquire(pool, get_pool)
            if not self.retry_at:
                break
            preferred = min(self.retry_at, key=self.retry_at.__getitem__)
            delay = max(0.0, self.retry_at[preferred] - monotonic())
            if not self._fits(delay):
                break
            await self._wait(preferred, delay, observer)
        raise CodexThrottleError("Codex temporarily throttled; no ready account", provider="codex")


# Recovery owns the logical deadline. The client owns refusal handling, including
# calls without recovery (judge, compaction, scheduled jobs and auxiliary).
current_route: ContextVar[ThrottleRoute | None] = ContextVar("codex_route", default=None)


@contextmanager
def throttle_scope(route):
    token = current_route.set(route)
    try:
        yield
    finally:
        current_route.reset(token)
