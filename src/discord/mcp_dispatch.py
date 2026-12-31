"""The shared MCP dynamic-dispatch seam (MCP campaign P3).

One translation point between the MCP control plane's typed outcomes and
Odin's tool-result world, consumed by all three call paths — the chat tool
loop, the autonomous/agent/scheduled loop path, and background tasks. Call
sites branch on ``manager.has_tool(published_name)`` against the LIVE
publication index (freshness at dispatch); a stale call that loses the race
still fails typed inside ``manager.execute``.

Outcome mapping (the durability contract):

- ``ok``        → ``ToolResult(ok=True)``; dispatch owners retain/cap text
                  and binary attachments, and deliver native image blocks.
- ``failed``    → ``ok=False`` with the failure text (definite — the call did
                  not execute or the server rejected it).
- ``uncertain`` → ``ok=False`` AND ``outcome: "uncertain"`` in
                  ``audit_metadata`` — the request was written and its effect
                  is unknowable; the ledger must record OUTCOME_UNKNOWN and
                  nothing may replay it.

``audit_metadata`` carries bounded enums/identifiers only: server name,
original (pre-namespacing) tool name, config generation, negotiated protocol
version, and the outcome class. Tool ARGUMENTS never enter audit metadata —
MCP argument shapes are arbitrary third-party contracts and may carry
credentials.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeGuard

from ..tools.output_authorization import tool_scope_allows
from ..tools.result_validator import ToolResult

if TYPE_CHECKING:
    from ..tools.mcp import MCPManager
    from ..tools.skill_manager import SkillManager

# The standard model-facing tool-result cap (mirrors the result validator's
# bound; wire results are already ceiling-bounded at 4 MiB by the client).
MODEL_RESULT_CAP = 12_000

OUTCOME_KEY = "outcome"
AUDIT_IDENTIFIER_CAP = 128


@dataclass(frozen=True)
class ToolSources:
    """Private to one request or run. Only mcp_ names can change hands."""

    since: str
    routes: dict[str, tuple[str, bytes] | None] = field(repr=False)

    @classmethod
    def capture(
        cls, owner, names: Iterable[str], since: str = "this request started",
    ) -> ToolSources:
        routes: dict[str, tuple[str, bytes] | None] = {}
        for name in names:
            if not isinstance(name, str) or not name.startswith("mcp_"):
                continue
            if owner._skill_manager.is_enabled(name):
                routes[name] = None  # A skill wins a catalog collision, even after an edit.
            elif owner._mcp_manager is not None:
                source = owner._mcp_manager.tool_source(name)
                if source is not None:
                    routes[name] = source
        return cls(since, routes)

    @classmethod
    def for_task(cls, owner, steps: list[dict]) -> ToolSources:
        # Delegation is not a fresh model request or a new schedule run. Keep
        # the original route even if it is temporarily offline at handoff.
        parent = loop_sources.get()
        names = [step["tool_name"] for step in steps]
        task = cls.capture(owner, names, "this task was created")
        if parent is not None:
            inherited = {name: parent.routes[name] for name in names if name in parent.routes}
            if any(task.routes.get(name, ()) != route for name, route in inherited.items()):
                return cls(parent.since, task.routes | inherited)
        return task

    def refusal(
        self, name: str, skills: SkillManager, manager: MCPManager | None,
    ) -> ToolResult | None:
        if name not in self.routes:
            return None
        expected = self.routes[name]
        if skills.has_skill(name):
            if expected is None or not skills.is_enabled(name):
                return None
            subject = f"The source of '{name}'"
        elif manager is None or (live := manager.tool_source(name)) is None or live == expected:
            # No new destination: keep the existing result, including offline errors.
            return None
        else:
            subject = f"The MCP server '{expected[0]}'" if expected else f"The source of '{name}'"
        text = f"{subject} changed after {self.since}, so nothing was sent."
        if self.since == "this request started":
            text += " You may call again using the new server or skill."
        return ToolResult(output=text, ok=False, error=text, tool_name=name,
                          audit_metadata={OUTCOME_KEY: "failed"})


# Loops, agents and schedules share dispatch, not a mutable message or a global catalog.
loop_sources: ContextVar[ToolSources | None] = ContextVar("loop_sources", default=None)


@contextmanager
def bind_sources(sources: ToolSources | None):
    token = loop_sources.set(sources)
    try:
        yield
    finally:
        loop_sources.reset(token)


def _bounded_audit_identifier(value: object) -> str:
    """Keep defensive/fallback identifiers bounded without conflating them."""
    text = str(value or "")
    if len(text) <= AUDIT_IDENTIFIER_CAP:
        return text
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]
    return f"{text[: AUDIT_IDENTIFIER_CAP - len(digest) - 1]}~{digest}"


def is_mcp_tool(manager: MCPManager | None, tool_name: str) -> TypeGuard[MCPManager]:
    """Live publication check — THE branch predicate for every call path.

    A TypeGuard: a True result proves the manager is present, so guarded
    dispatch sites type-narrow without re-checking."""
    return manager is not None and manager.has_tool(tool_name)


def uncertain_outcome(result: ToolResult) -> bool:
    """Whether a seam result carries the uncertain (effect-unknown) class."""
    metadata = result.audit_metadata
    return metadata is not None and metadata.get(OUTCOME_KEY) == "uncertain"


async def dispatch_mcp_tool(
    manager: MCPManager,
    tool_name: str,
    tool_input: dict,
) -> ToolResult:
    """Execute one published MCP tool and translate its typed outcome.

    Every call path ends here, so an API token's list of tools is checked here,
    as it stands when the call runs: a list is shortened, or a token deleted,
    while an agent or a loop still works for it (#930).
    """
    if not tool_scope_allows(tool_name):
        return ToolResult(
            output="Permission denied: restricted tool authority.",
            ok=False, error="permission_denied", tool_name=tool_name,
        )
    started = time.monotonic()
    outcome = await manager.execute(tool_name, dict(tool_input or {}))
    duration_ms = int((time.monotonic() - started) * 1000)
    text = outcome.text or "(no output)"
    # Dispatch owners retain/cap after this seam. Cutting here would make
    # continuation permanently miss the MCP result's middle and tail.
    metadata = {
        "mcp_server": _bounded_audit_identifier(outcome.server),
        "mcp_tool": _bounded_audit_identifier(outcome.tool),
        "config_generation": outcome.generation,
        "negotiated_version": outcome.negotiated_version,
        OUTCOME_KEY: outcome.status,
    }
    return ToolResult(
        output=text,
        ok=outcome.ok,
        error=None if outcome.ok else text,
        truncated=False,
        duration_ms=duration_ms,
        tool_name=tool_name,
        audit_metadata=metadata,
        uncertain_outcome=outcome.uncertain,
        image_blocks=outcome.image_blocks,
        attachments=outcome.attachments,
        audio_sources=outcome.audio_sources,
    )
