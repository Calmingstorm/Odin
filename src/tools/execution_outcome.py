"""Code-owned outcome provenance, never inferred from handler output bytes."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class DispatchEvidence:
    uncertain: bool = False


dispatch_evidence: ContextVar[DispatchEvidence | None] = ContextVar(
    "tool_dispatch_evidence", default=None
)


def mark_dispatch_uncertain() -> None:
    """Transport lost settlement after dispatch; cleanup is not absence proof."""
    evidence = dispatch_evidence.get()
    if evidence is not None:
        # Nested transport tasks inherit this invocation's evidence object.
        # The next attempt installs a distinct object, never a global flag.
        evidence.uncertain = True


@dataclass
class OrderEvidence:
    """What one scheduled run ordered from outside services. Agents and tasks started in the
    run share the object, also when they outlive it."""

    # Only a recurring schedule's retry needs a durable guard around dispatch.
    mark_retry: Callable[[OrderEvidence], Awaitable[None]] | None = None
    orders: int = 0  # sent and not refused, answered or not
    refused: bool = False
    repeated: bool = False  # the run failed and starts over: the rest of it orders nothing
    other_step_started: bool = False  # a refused order cannot vouch for another tool


order_evidence: ContextVar[OrderEvidence | None] = ContextVar(
    "tool_order_evidence", default=None
)


async def order_begins() -> bool:
    """Call it before an order is sent. False: the run starts over and will order this itself."""
    run = order_evidence.get()
    if run is None:
        return True
    if run.repeated:
        return False
    run.orders += 1  # before anything is awaited: from here on the run is not retried
    if run.mark_retry is not None:
        try:
            await run.mark_retry(run)
        except BaseException:
            run.orders -= 1
            raise
        if run.repeated:  # the scheduler stopped while we waited for its lock
            run.orders -= 1
            return False
    return True


async def order_refused() -> None:
    """The service turned the order down before it made anything."""
    run = order_evidence.get()
    if run is not None:
        run.orders -= 1
        run.refused = True
        if not run.orders and run.mark_retry is not None:
            await run.mark_retry(run)


class ToolFailure(str):
    """A backward-compatible string with a trusted failure contract."""

    uncertain_outcome: bool

    def __new__(cls, text: str, *, uncertain_outcome: bool = False):
        value = super().__new__(cls, text)
        value.uncertain_outcome = uncertain_outcome
        return value


class ToolSuccess(str):
    """Successful settlement with uncertainty about an earlier dispatch."""

    uncertain_outcome = True


def is_tool_failure(value: object) -> bool:
    from .tool_text import _ERROR_RESULT_PREFIXES

    if isinstance(value, ToolSuccess):
        return False
    return isinstance(value, ToolFailure) or (
        isinstance(value, str) and value.startswith(_ERROR_RESULT_PREFIXES)
    )


def result_text(value: object) -> str:
    """String API compatibility without erasing a nested tool's provenance."""
    from .result_validator import ToolResult

    if isinstance(value, ToolResult):
        if value.uncertain_outcome:
            mark_dispatch_uncertain()
        if not value.ok:
            return ToolFailure(value.output, uncertain_outcome=value.uncertain_outcome)
        if value.uncertain_outcome:
            return ToolSuccess(value.output)
        return value.output
    if isinstance(value, (ToolFailure, ToolSuccess)) and value.uncertain_outcome:
        mark_dispatch_uncertain()
    return value if isinstance(value, str) else str(value)
