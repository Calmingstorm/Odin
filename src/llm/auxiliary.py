"""Auxiliary LLM client — cheap-model wrapper for fixed background jobs.

Wraps a separate ``CodexChatClient`` configured with a cheaper/faster model for
the background jobs that don't need the full-power model: session compaction,
learning reflection/consolidation, and background-task follow-up.

The wrapper is only constructed/used when the operator has enabled it, and the
gateway only routes those specific jobs here — so every call SHOULD use the aux
model. It falls back to the primary client transparently on error.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

from ..odin_log import get_logger
from .circuit_breaker import CircuitOpenError
from .codex_throttle import ThrottleRoute, throttle_scope
from .cost_tracker import CostTracker
from .errors import (
    CodexThrottleError,
    LLMIncompleteResponseError,
    LLMRequestError,
    is_content_refusal,
)

if TYPE_CHECKING:
    pass

log = get_logger("auxiliary_llm")


class AuxiliaryLLMClient:
    """Cheap-model client for auxiliary background jobs with automatic fallback.

    Parameters
    ----------
    aux_client:
        A ``CodexChatClient`` configured with the cheap model.
    primary_client:
        The main ``CodexChatClient`` used as fallback on auxiliary failure.
    cost_tracker:
        Optional cost tracker for recording auxiliary model usage.
    """

    def __init__(
        self,
        aux_client: Any,
        primary_client: Any,
        cost_tracker: CostTracker | None = None,
        *,
        provider: str = "codex",
        model: str | None = None,
        owns_aux_client: bool = True,
        primary_model: str | None = None,
    ) -> None:
        self.aux_client = aux_client
        self.primary_client = primary_client
        self.primary_model = primary_model
        self.cost_tracker = cost_tracker
        self.provider = provider
        self.model = model or getattr(aux_client, "model", None)
        self.owns_aux_client = owns_aux_client
        self._aux_calls: int = 0
        self._fallback_calls: int = 0
        # Lease refcount so a live-reload swap can drain the RETIRED wrapper
        # without cutting an in-flight call. Every entry point brackets its
        # work with _lease(); close_when_idle() waits for the count to reach
        # zero (bounded) before closing the aiohttp session.
        self._inflight: int = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @contextlib.asynccontextmanager
    async def _lease(self):
        """Bracket one auxiliary call so a retiring wrapper can drain."""
        self._inflight += 1
        self._idle.clear()
        try:
            yield
        finally:
            self._inflight -= 1
            if self._inflight == 0:
                self._idle.set()

    async def drain_and_close(self) -> None:
        """Wait for ALL in-flight leased calls to finish, then close the aux
        client's session — no wall-clock cut, so a legitimately long request
        (auxiliary turns can run minutes) is never severed. Called on a
        RETIRED wrapper AFTER the live pointer has been swapped away and the
        provider_lock released, typically as a tracked background task (an
        hour-long call must never block a reload)."""
        await self._idle.wait()
        if self.owns_aux_client:
            await self.aux_client.close()

    async def chat(
        self,
        messages: list[dict],
        system: str,
        *,
        task: str,
        max_tokens: int | None = None,
    ) -> str:
        """Send a background-job chat request through the auxiliary model.

        The caller (the gateway's job router) only invokes this when the aux
        model should handle the job, so it always tries the aux client; on any
        failure (circuit open, API error, empty response) it falls back to the
        primary client transparently. ``task`` labels the job for cost/metrics.
        """
        async with self._lease():
            # A reload may rebind the wrapper while the cheap call is pending.
            # Its fallback belongs to this call's captured primary generation.
            primary = self.primary_client
            primary_model = self.primary_model
            lease = getattr(primary, "generation_lease", None)
            aux_lease = getattr(self.aux_client, "generation_lease", None)
            async with aux_lease() if aux_lease else contextlib.nullcontext():
                async with lease() if lease else contextlib.nullcontext():
                    # A transport/empty fallback after a throttle must inherit
                    # outstanding account delays and the time already spent.
                    policy = getattr(self.aux_client, "recovery_policy", None)
                    scope = (
                        throttle_scope(ThrottleRoute(policy().deadline_seconds))
                        if self.provider == "codex" and policy is not None
                        else contextlib.nullcontext()
                    )
                    with scope:
                        return await self._chat_aux(
                            messages, system, task, max_tokens, primary, primary_model,
                        )

    async def _chat_aux(
        self,
        messages: list[dict],
        system: str,
        task: str,
        max_tokens: int | None,
        primary_client=None,
        primary_model=None,
    ) -> str:
        primary = primary_client if primary_client is not None else self.primary_client
        auth = getattr(self.aux_client, "auth", None)
        shared = primary is self.aux_client or (
            auth is not None and getattr(primary, "auth", None) is auth
        )
        try:
            kwargs: dict[str, Any] = {"max_tokens": max_tokens}
            if self.provider != "codex":
                kwargs["model"] = self.model
            # A distinct primary is itself a ready alternative. Try the other
            # Codex logins first, but don't sleep before using that fallback.
            immediate = self.provider == "codex" and primary is not None and not shared
            with throttle_scope(ThrottleRoute(0)) if immediate else contextlib.nullcontext():
                result = await self.aux_client.chat(messages, system, **kwargs)
            if result:
                self._aux_calls += 1
                self._track_cost(task, client=self.aux_client, model=self.model, result=result)
                return result
            log.warning("Auxiliary LLM returned empty response for %s, falling back", task)
        except CodexThrottleError:
            if shared or primary is None:
                raise  # Don't restart the wait budget on the same accounts.
        except LLMIncompleteResponseError:
            # An accepted partial generation must not be retried away via fallback.
            raise
        except LLMRequestError as exc:
            # A content refusal must never be resent, not even to the primary
            # (#800); other rejected requests keep today's fallback.
            if is_content_refusal(exc):
                log.warning(
                    "Auxiliary LLM refused the request for %s (%s); not falling back", task, exc,
                    exc_info=exc,
                )
                raise
            log.warning("Auxiliary LLM error for %s: %s, falling back", task, exc)
        except CircuitOpenError:
            log.warning("Auxiliary LLM circuit open for %s, falling back", task)
        except Exception as exc:
            log.warning("Auxiliary LLM error for %s: %s, falling back", task, exc)

        self._fallback_calls += 1
        kwargs = {"max_tokens": max_tokens}
        if primary_model:
            kwargs["model"] = primary_model
        result = await primary.chat(messages, system, **kwargs)
        self._track_cost(task, client=primary, model=primary_model, result=result)
        return result

    def make_chat_fn(self, task: str):
        """Return an ``async (messages, system) -> str`` callable for a specific task.

        This matches the ``CompactionFn`` / ``TextFn`` signatures used by
        ``SessionManager`` and ``ConversationReflector``.
        """

        async def _fn(messages: list[dict], system: str) -> str:
            return await self.chat(messages, system, task=task)

        return _fn

    def make_codex_callback(self, task: str = "background_followup"):
        """Return a ``CodexCallback``-compatible callable.

        Matches ``async (messages, system, max_tokens) -> str`` used by
        ``background_task._send_conversational_followup``.
        """

        async def _fn(messages: list[dict], system: str, max_tokens: int) -> str:
            return await self.chat(messages, system, task=task, max_tokens=max_tokens)

        return _fn

    def get_metrics(self) -> dict:
        """Return usage metrics for observability."""
        return {
            "aux_model": self.model,
            "primary_model": self.primary_client.model,
            "aux_calls": self._aux_calls,
            "fallback_calls": self._fallback_calls,
            "aux_breaker_state": self.aux_client.breaker.state,
        }

    async def close(self) -> None:
        """Close the auxiliary client's HTTP session."""
        if self.owns_aux_client:
            await self.aux_client.close()

    def _track_cost(self, task: str, *, client: Any, model: str | None = None, result=None) -> None:
        if self.cost_tracker is None:
            return
        self.cost_tracker.record(
            input_tokens=getattr(result, "input_tokens", getattr(client, "_last_input_tokens", 0)),
            output_tokens=getattr(
                result, "output_tokens", getattr(client, "_last_output_tokens", 0)
            ),
            model=getattr(result, "model", None) or model or client.model,
            user_id=f"auxiliary:{task}",
            channel_id="system",
        )
