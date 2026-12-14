"""Agents/tasks/loops native tool handlers (RFC-001 P5c, RFC-002 P3).

The fifth handler domain: background-task delegation, autonomous-loop
start/stop, and agent spawn/collect. These
handlers orchestrate the loop pipeline itself, so they take the
ToolLoopRunner directly (constructed before them in
``wiring.build_components``). Narrow-deps since RFC-002 P3: ``get_config``
and ``get_knowledge_store`` are provider callables (config is hot-reload
replaced; the knowledge store is swappable via reload), the LLM surface
is the gateway, and the compression config object is read live through
``get_context_compressor`` (the chat pipeline reads it the same way).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import discord

from ...agents.execution_context import current_agent_dispatch
from ...agents.image_retention import check_request_size
from ...agents.manager import AGENT_BLOCKED_TOOLS, filter_agent_tools
from ...agents.reports import ReportEndpoint, ReportTarget, admit_report
from ...async_utils import fire_and_forget
from ...config.model_defaults import DEFAULT_AGENT_MODEL
from ...llm.cache_session import with_new_session
from ...llm.recovery import generate_with_recovery, preflight_incompatible_effort
from ...llm.tool_history import normalize_tool_calls
from ...odin_log import get_logger
from ...tools.defs.agents import SPAWN_NEUTRAL_REASONING_OPTIONS
from ...tools.execution_outcome import ToolFailure
from ...tools.media_result import MediaRejection, NativeMedia, classify_native_media
from ...tools.nested_payload import ValidatedNestedPayload
from ...tools.result_validator import ToolResult
from ..background_task import (
    MAX_STEPS,
    BackgroundTask,
    _send_progress,
    create_task_id,
    run_background_task,
)
from ..tool_loop import _LoopMessageProxy

if TYPE_CHECKING:
    from ...agents.manager import AgentManager
    from ...agents.trajectory import AgentTrajectorySaver
    from ...audit.logger import AuditLogger
    from ...search.embedder import LocalEmbedder
    from ...tools.autonomous_loop import LoopManager
    from ...tools.executor import ToolExecutor
    from ...tools.mcp import MCPManager
    from ...tools.skill_manager import SkillManager
    from ..channel_state import ChannelStateRegistry
    from ..llm_gateway import LLMGateway
    from ..prompts import PromptBuilder
    from ..tool_catalog import ToolCatalog
    from ..tool_loop import ToolLoopRunner
    from ..turn_recorder import TurnRecorder

log = get_logger("discord")

# How long kill_agent waits to report on the killed agents' jobs.
KILL_JOB_REPORT_SECONDS = 10.0

# How much of a goal a spawn or loop receipt shows.
RECEIPT_GOAL_PREVIEW_CHARS = 100


def _receipt_goal_preview(goal: str, limit: int = RECEIPT_GOAL_PREVIEW_CHARS) -> str:
    """The goal as a receipt shows it: whole when it fits, otherwise cut and marked.

    A longer goal is cut at the last whitespace in the second half of the limit when
    there is one, else at the limit, and ends with an ellipsis, so a cut preview never
    reads as the whole instruction. The agent or loop itself always gets the whole goal.
    """
    if len(goal) <= limit:
        return goal
    cut = goal[:limit]
    boundary = max(cut.rfind(" "), cut.rfind("\n"), cut.rfind("\t"))
    if boundary >= limit // 2:
        cut = cut[:boundary]
    return cut.rstrip() + "\u2026"


def _outliving_channel(channel: Any) -> Any:
    """The channel for work that outlives this turn (a loop, a background task).

    A web or API chat hands out its later-posts view, so such work posts into
    the chat even while the starting turn still runs. A Discord channel is
    itself.
    """
    if getattr(channel, "reads_stored_session", False) is True:
        view = getattr(channel, "later_posts", None)
        if callable(view):
            return view()
    return channel


def _agent_llm_policy(
    config: object,
    client: object,
    *,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve the spawned-agent REQUEST policy from ONE config read.

    Returns ``(agent_effort, resolved_model)``. A per-spawn override, when
    given, is FIXED for that agent's lifetime and wins over live config; when
    None, the value tracks live config at CALL time (a WebUI change reaches
    in-flight agents next iteration). ``resolved_model`` is the exact string
    passed to ``chat_with_tools(model=...)`` (``override ?? agent_model ??
    model``, ""/whitespace = inherit). For providers that pin their model (no
    ``reasoning_effort`` attr = not the Codex client) it is None: the override
    would be ignored. This helper decides what the request ASKS FOR; the
    trajectory stamp is read from the response's provenance fields.
    """
    codex_cfg = getattr(config, "openai_codex", None)
    is_codex = hasattr(client, "reasoning_effort")
    compatible_reasoning = (
        not is_codex
        and getattr(
            getattr(config, "openai_compatible", None),
            "reasoning_dialect",
            None,
        )
        == "openrouter_reasoning"
    )
    # Model auto is admitted only with an explicit choice at spawn. Null
    # inherits the authoritative main identity; fixed uses the canonical axis.
    agent_effort: str | None
    if effort_override is not None:
        agent_effort = effort_override
    else:
        cfg_effort = (
            getattr(
                getattr(getattr(config, "openai_compatible", None), "openrouter", None),
                "reasoning_effort",
                None,
            )
            if compatible_reasoning
            else getattr(codex_cfg, "agent_reasoning_effort", None)
        )
        agent_effort = None if cfg_effort in (None, "auto") else cfg_effort
    if not is_codex:
        # Compatible/Ollama model selection is done by the gateway from the
        # typed reference. Effort is never silently ignored outside Codex,
        # except OpenRouter's verified unified reasoning dialect.
        # Per-entry defaults can use an endpoint's declared native effort
        # dialect. They are validated against that model before this boundary.
        return (
            agent_effort if (compatible_reasoning or effort_override is not None) else None
        ), None
    resolved_model: str | None
    if model_override:
        resolved_model = model_override
    else:
        from ...tools.agent_tool_policy import configured_agent_model

        resolved_model = configured_agent_model(config)
    return agent_effort, resolved_model


def _parse_spawn_reasoning_overrides(
    inp: dict,
    *,
    model_mode: str = "auto",
    effort_mode: str = "auto",
    thinking_mode: str | None = None,
    neutral_reasoning: bool = False,
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    """Extract per-spawn ``(model_override, effort_override, thinking_override, error)`` from a
    spawn/task dict, enforced at the SPAWN BOUNDARY against the axis modes.

    An axis field is only accepted when that axis is ``auto``; on a fixed or
    inherited axis it is HARD-REJECTED (a clear error, never silently dropped —
    a dropped override could run an expensive task on the wrong policy while
    appearing to succeed). The check is on KEY PRESENCE, not truthiness: the
    schema omits the field on a non-auto axis, so even a hand-built
    ``"model": null`` is outside the contract. Empty/whitespace on an accepted
    axis = inherit (None). An invalid ``reasoning_effort`` is rejected (never
    clamped) so a typo fails loudly.
    """
    from ...config.schema import CODEX_REASONING_EFFORTS

    if "model" in inp and model_mode != "auto":
        return (
            None,
            None,
            None,
            None,
            (
                "model is not accepted because Agent Model is not set to Auto — select "
                "'Auto — choose per spawn' in the WebUI to allow per-spawn model selection"
            ),
        )
    if "reasoning_effort" in inp and (effort_mode != "auto" or neutral_reasoning):
        return (
            None,
            None,
            None,
            None,
            (
                "reasoning_effort is not accepted because Agent Reasoning is not set to Auto — "
                "select 'Auto — choose per spawn' in the WebUI to allow per-spawn effort selection"
            ),
        )

    raw_model = inp.get("model")
    try:
        from ...llm.model_ref import parse_model_ref

        model_override = parse_model_ref(raw_model).render() if raw_model else None
    except ValueError as exc:
        return None, None, None, None, str(exc)

    # This is deliberately separate from reasoning_effort. The compatible
    # client follow-up consumes it in the request plan; validate here so a
    # hand-built tool call cannot smuggle an arbitrary provider body.
    raw_thinking = inp.get("thinking_mode")
    if "thinking_mode" in inp and (thinking_mode is not None or neutral_reasoning):
        return (
            None,
            None,
            None,
            None,
            "thinking_mode is not accepted because Agent Thinking is not set to Auto",
        )
    if raw_thinking not in (None, "", "adaptive", "enabled", "disabled"):
        return None, None, None, None, f"invalid thinking_mode {raw_thinking!r}"
    thinking_override = raw_thinking or None
    raw_neutral = inp.get("reasoning")
    if "reasoning" in inp and not neutral_reasoning:
        return None, None, None, None, "reasoning is not accepted for this agent model policy"
    if raw_neutral not in (None, "", *SPAWN_NEUTRAL_REASONING_OPTIONS):
        return None, None, None, None, f"invalid reasoning {raw_neutral!r}"
    neutral_override = raw_neutral or None
    raw_effort = inp.get("reasoning_effort")
    if raw_effort in ("", None):
        return model_override, None, thinking_override, neutral_override, None
    effort = str(raw_effort)
    if effort not in CODEX_REASONING_EFFORTS:
        allowed = ", ".join(sorted(CODEX_REASONING_EFFORTS))
        return None, None, None, None, f"invalid reasoning_effort {effort!r} (allowed: {allowed})"
    return model_override, effort, thinking_override, neutral_override, None


def _parse_spawn_overrides(inp, *, model_mode="auto", effort_mode="auto", thinking_mode=None):
    """Preserve the native four-value parser contract for existing callers."""
    model, effort, thinking, _neutral, error = _parse_spawn_reasoning_overrides(
        inp, model_mode=model_mode, effort_mode=effort_mode, thinking_mode=thinking_mode
    )
    return model, effort, thinking, error


def _entry_native_reasoning(config: object, model: str | None) -> tuple[str | None, str | None]:
    """Resolve a selected allowlist entry's native default, including legacy entries."""
    from ...tools.agent_tool_policy import agent_allowlist_entry, model_reasoning_dialect

    if not model:
        return None, None
    entry = agent_allowlist_entry(config, model)
    if entry is not None and not isinstance(entry, str):
        effort = getattr(entry, "reasoning_effort", None)
        thinking = getattr(entry, "thinking_mode", None)
        # Stored Auto is deliberately distinct from inheritance in the UI,
        # while execution leaves the native choice to this spawn.
        if effort == "auto" or thinking == "auto":
            return None, None
        if effort is not None or thinking is not None:
            return effort, thinking
    dialect = model_reasoning_dialect(config, model)
    if dialect == "codex":
        value = getattr(getattr(config, "openai_codex", None), "agent_reasoning_effort", None)
        return (None if value == "auto" else value), None
    if dialect == "thinking":
        agents = getattr(config, "agents", None)
        value = getattr(agents, "thinking_mode", None)
        if value is None:
            value = getattr(getattr(config, "openai_compatible", None), "thinking_mode", None)
        return None, value or "adaptive"
    if dialect == "effort":
        value = getattr(
            getattr(getattr(config, "openai_compatible", None), "openrouter", None),
            "reasoning_effort",
            None,
        )
        return (None if value == "auto" else value), None
    return None, None


def _native_reasoning_value(
    config: object, model: str | None, effort: str | None, thinking: str | None
) -> str:
    """Provider-native trajectory spelling. Capability-less is explicitly N/A."""
    from ...tools.agent_tool_policy import model_reasoning_dialect

    if not model or model_reasoning_dialect(config, model) == "none":
        return "not applicable"
    return f"thinking: {thinking}" if thinking is not None else (effort or "not applicable")


def _spawn_pair_error(
    config: object, client: object, model_override: str | None, effort_override: str | None
) -> str | None:
    """Spawn boundary: the model/effort pair this spawn would run RIGHT NOW
    (override beats fixed config beats inherited-main) must not be a
    known-incompatible combination — e.g. an explicit ``model=gpt-5.4`` task
    under a ``max`` effort config. Resolved through the same policy helper the
    iteration callbacks use, so the validated pair IS the pair the first
    iteration would request. Live-config drift after spawn is caught by the
    request-construction boundary in the provider."""
    from ...config.schema import effort_incompatibility_error

    provider = getattr(client, "provider", None)
    selected_client = getattr(client, "client", client)
    selected_model = getattr(client, "model", None)
    is_codex = (
        provider == "codex"
        if provider is not None
        else hasattr(selected_client, "reasoning_effort")
    )
    if not is_codex:
        # The selected serving identity is authoritative. The active chat
        # client is irrelevant when an agent explicitly selected compat: or
        # ollama:. A supplied effort must fail loudly, never disappear.
        return None
    agent_effort, resolved_model = _agent_llm_policy(
        config, selected_client, model_override=model_override, effort_override=effort_override
    )
    effort_now = (
        agent_effort
        if agent_effort is not None
        else getattr(selected_client, "reasoning_effort", None)
    )
    model_now = resolved_model or selected_model or getattr(selected_client, "model", None)
    return effort_incompatibility_error(model_now, effort_now)


def _model_choice_error(config: object, model_override: str | None) -> str | None:
    """Reject hand-built auto-model input outside the advertised enum."""
    from ...tools.agent_tool_policy import agent_axis_modes, effective_agent_model_choices

    if agent_axis_modes(config)[0] != "auto":
        return None
    if model_override is None:
        return "model is required when agents.model is auto; choose an eligible model explicitly"

    if model_override not in effective_agent_model_choices(config):
        return f"model {model_override!r} is not an eligible per-spawn model"
    return None


def _compatible_supports_thinking_mode(config: object, model: str | None) -> bool:
    """Canonical compatible-profile capability gate for spawn policy."""
    from ...llm.context_budget import compatible_model_profile

    profile = compatible_model_profile(
        model,
        getattr(config, "openai_compatible", None),
    )
    return bool(getattr(profile, "supports_thinking_mode", False))


def _observer_clamp(observer, model) -> int | None:
    """Total clamp lookup — a broken observer never breaks a spawn."""
    if observer is None:
        return None
    try:
        return observer.active_clamp(model)
    except Exception:
        log.exception("active_clamp failed (non-fatal); treating as unclamped")
        return None


def _agent_scope(agent_id: str | None):
    """This agent's own calibration lineage.

    Keyed on the INDIVIDUAL agent id, never ``root_id``: a child agent has its
    own message history, so importing a parent's density would republish one
    workload's measurement to another. Once a child's result lands in the
    parent's messages, the parent's next accepted generation measures the
    resulting payload itself.
    """
    from ...llm.context_budget import WorkloadScope

    return WorkloadScope("agent", str(agent_id)) if agent_id else None


def _observer_density(observer, scope, model) -> int | None:
    """Total density lookup — a broken observer never breaks a spawn."""
    if observer is None or not model or scope is None:
        return None
    try:
        return observer.density_for(scope, model)
    except Exception:
        log.exception("density_for failed (non-fatal); treating as uncalibrated")
        return None


def _generation_budget_snapshot(
    cfg,
    client,
    resolved_model,
    compressor,
    observer=None,
    *,
    is_codex: bool | None = None,
    scope=None,
):
    """The frozen generation's budget snapshot, from the SAME identity capture
    as the request (collision-gated: non-Codex clients get unknown-model
    math regardless of what their model is named)."""
    from ...llm.context_budget import snapshot_for_codex_config, snapshot_for_compatible_profile

    if is_codex is None:
        # Compatibility callers predate immutable serving identities; their
        # client shape remains the conservative fallback. Production passes
        # the captured provider decision explicitly below.
        is_codex = hasattr(client, "reasoning_effort")
    if is_codex:
        model_for_budget = resolved_model or getattr(client, "model", None)
    else:
        model_for_budget = None
    ceiling = getattr(compressor, "max_context_chars", None) if compressor else None
    if is_codex:
        return snapshot_for_codex_config(
            model_for_budget,
            getattr(cfg, "openai_codex", None),
            max_context_chars=ceiling,
            observed_clamp=_observer_clamp(observer, model_for_budget),
            density_milli=_observer_density(observer, scope, model_for_budget),
        )
    if getattr(client, "provider_name", None) != "compat":
        return snapshot_for_codex_config(
            None,
            getattr(cfg, "openai_codex", None),
            max_context_chars=ceiling,
        )
    return snapshot_for_compatible_profile(
        resolved_model or getattr(client, "model", None),
        getattr(cfg, "openai_compatible", None),
        max_context_chars=ceiling,
    )


def _gateway_serving_for_config(gateway, config, model_override: str | None = None):
    """Resolve one serving identity against an already-read root config.

    Production gateways return the immutable provider/client/model/effort
    tuple. Narrow test doubles retain their historical ``active_client`` shape;
    the generation-plan builder normalizes that legacy value conservatively.
    """
    capture_agent = getattr(gateway, "capture_agent_serving_identity", None)
    if capture_agent is not None:
        configured = model_override
        if configured is None:
            configured = getattr(getattr(config, "agents", None), "model", None)
        if configured not in (None, "auto"):
            return capture_agent(config, model_ref=configured)
    capture = getattr(gateway, "capture_serving_identity", None)
    if capture is not None:
        return capture(config)
    return gateway.active_client


def _capture_agent_generation_plan(
    get_config,
    get_serving,
    get_compressor,
    *,
    model_override: str | None,
    effort_override: str | None,
    thinking_mode: str | None = None,
    observer=None,
    agent_id_cell=None,
) -> dict:
    """Capture one immutable agent-generation identity and budget plan.

    The root configuration is read exactly once. Request policy and the
    context-budget snapshot are therefore derived from the same config object,
    rather than straddling a live config replacement. ``effort`` is the
    resolved effective value for Codex-shaped clients; the ``None`` inherit
    sentinel never enters a frozen Codex plan, where a later in-place client
    mutation could otherwise change a rescue retry.
    """
    cfg = get_config()
    choice_error = _model_choice_error(cfg, model_override)
    if choice_error:
        raise ValueError(choice_error)
    serving = get_serving(cfg)
    if hasattr(serving, "client") and hasattr(serving, "provider"):
        provider = serving.provider
        client = serving.client
    else:
        client = serving
        provider = (
            "codex"
            if client is None or hasattr(client, "reasoning_effort")
            else str(getattr(client, "provider_name", "unknown"))
        )
    requested_effort, resolved_model = _agent_llm_policy(
        cfg,
        client,
        model_override=model_override,
        effort_override=effort_override,
    )
    effective_effort = requested_effort
    if effective_effort is None and hasattr(client, "reasoning_effort"):
        effective_effort = getattr(client, "reasoning_effort", None)
    if effective_effort is None and hasattr(client, "reasoning_effort"):
        raise ValueError("Codex client has no resolved reasoning effort")
    # Provider identity, captured beside this generation's client/model,
    # is authoritative. Model names and Codex-shaped client attributes are
    # not evidence that a non-Codex response carries Codex usage semantics.
    is_codex = provider == "codex" and client is not None
    # Serving selection may be request-scoped (compat:model / ollama:model).
    # Preserve that exact request model rather than falling back to whichever
    # model the client happened to be constructed with.
    if not is_codex:
        resolved_model = (
            getattr(serving, "model", None) or resolved_model or getattr(client, "model", None)
        )
    else:
        if hasattr(serving, "client") and hasattr(serving, "provider"):
            resolved_model = getattr(serving, "model", None) or resolved_model
        resolved_model = resolved_model or getattr(client, "model", None)
    # ``getattr(...)`` widens to ``Any`` even when the attribute is statically
    # ``str | None``; pin the local back to that union so downstream helpers
    # (``model_reasoning_dialect`` etc.) get a type-checkable value. Runtime
    # behaviour is unchanged.
    resolved_model = cast("str | None", resolved_model)
    workload_scope = _agent_scope(
        agent_id_cell.get("id") if isinstance(agent_id_cell, dict) else None
    )
    from ...tools.agent_tool_policy import model_reasoning_dialect

    native_ref = resolved_model if provider == "codex" else f"{provider}:{resolved_model}"
    native_dialect = (
        model_reasoning_dialect(cfg, cast("str", native_ref)) if resolved_model else "none"
    )
    if native_dialect == "thinking" and thinking_mode is None:
        thinking_mode = "adaptive"
    return {
        "provider": provider,
        "client": client,
        "effort": effective_effort,
        "model": resolved_model,
        "reasoning_dialect": native_dialect,
        "thinking_mode": thinking_mode,
        "reasoning_capable": native_dialect != "none",
        "native_reasoning": (
            "not applicable"
            if native_dialect == "none"
            else f"thinking: {thinking_mode}"
            if native_dialect == "thinking"
            else effective_effort
        ),
        # Predictive pre-send admission is Codex-only: no other provider
        # supplies the accepted-token evidence contract calibration needs.
        "is_codex": is_codex,
        "workload_scope": workload_scope,
        "snapshot": _generation_budget_snapshot(
            cfg,
            client,
            resolved_model,
            get_compressor(),
            observer=observer,
            scope=workload_scope,
            is_codex=is_codex,
        ),
    }


def _make_budget_snapshot_provider(
    get_config, get_client, get_compressor, model_override, observer=None, agent_id_cell=None
):
    """Per-generation context-budget snapshot for a spawned agent.

    Resolves the EFFECTIVE agent model exactly like the iteration callback
    (override fixed for life; None tracks live config at call time) and
    derives the budget snapshot the manager compacts against. Overrides and
    utilization are live reads; the explicit character ceiling comes from the
    boot-frozen compression object so its restart-bound classification stays
    truthful. Total: any resolution failure surfaces in the manager as the
    documented fallback, never as an agent failure.
    """

    def provider():
        from ...llm.context_budget import snapshot_for_codex_config

        cfg = get_config()
        client = get_client()
        _, resolved_model = _agent_llm_policy(
            cfg, client, model_override=model_override, effort_override=None
        )
        compressor = get_compressor()
        # Provider identity gates the registry: a non-Codex client whose
        # model happens to be NAMED like a Codex slug (an Ollama model tagged
        # "gpt-5.6-sol") must get conservative unknown-model math, never a
        # Codex capability floor.
        if hasattr(client, "reasoning_effort"):
            model_for_budget = resolved_model or getattr(client, "model", None)
        else:
            model_for_budget = None
        return snapshot_for_codex_config(
            model_for_budget,
            getattr(cfg, "openai_codex", None),
            max_context_chars=(
                getattr(compressor, "max_context_chars", None) if compressor else None
            ),
            observed_clamp=_observer_clamp(observer, model_for_budget),
            density_milli=_observer_density(
                observer,
                _agent_scope(agent_id_cell.get("id") if isinstance(agent_id_cell, dict) else None),
                model_for_budget,
            ),
        )

    return provider


def _make_evidence_recorder(observer):
    """Adapter feeding an agent rescue's (overflow, response-dict) pair to
    the observer. The agent callback returns a plain dict, so the acceptance
    facts are lifted into the attribute shape ``record_rescue`` reads.
    Total — evidence never fails the iteration that just succeeded."""
    if observer is None:
        return None

    async def recorder(
        overflow,
        response,
        rejected_attempt=None,
        accepted_chars=None,
        accepted_images=None,
        workload_scope=None,
    ):
        try:
            if isinstance(response, dict):
                # Accepted-response provenance is authoritative. A non-Codex
                # provider may use a Codex-looking model slug and expose token
                # counts; neither makes it Codex window evidence.
                if response.get("provider") != "codex":
                    return
                from types import SimpleNamespace

                response = SimpleNamespace(
                    account_key=response.get("account_key"),
                    server_input_tokens=response.get("server_input_tokens"),
                    provenance_provider=response.get("provider"),
                    provenance_model=response.get("model"),
                )
            elif getattr(response, "provenance_provider", None) != "codex":
                return
            await observer.record_rescue(
                overflow=overflow,
                response=response,
                rejected_attempt=rejected_attempt,
                accepted_chars=accepted_chars,
                accepted_images=accepted_images,
                workload_scope=workload_scope,
            )
        except Exception:
            log.exception("agent window-evidence recording failed (non-fatal)")

    return recorder


def _make_density_recorder(observer, agent_id_cell=None):
    """Adapter folding one accepted agent request into the density EMA.

    The agent callback returns a plain dict, so provenance and usage are
    lifted out here. Total — calibration never disturbs a succeeded request.
    """
    if observer is None:
        return None

    def recorder(response, chars_sent, images_sent):
        try:
            if not isinstance(response, dict):
                return
            # Immutable response provenance is the authority. A non-Codex
            # provider may legally use a Codex-looking model slug and may even
            # expose a token count; neither may contaminate Codex calibration.
            if response.get("provider") != "codex":
                return
            observer.record_density(
                scope=_agent_scope(
                    agent_id_cell.get("id") if isinstance(agent_id_cell, dict) else None
                ),
                model=response.get("model"),
                chars_sent=chars_sent,
                images_sent=images_sent,
                server_input_tokens=response.get("server_input_tokens"),
            )
        except Exception:
            log.exception("agent density recording failed (non-fatal)")

    return recorder


def _provenance_stamp(resp: object, client: object) -> dict:
    """Execution-provenance fields for an iteration record, from the response.

    The response is the only layer that stays truthful across routing,
    retries, and live reloads. Missing provenance is recorded as UNKNOWN
    (empty/None) — never substituted with a call-site guess, which would
    silently reintroduce false attribution.
    """
    model = getattr(resp, "provenance_model", "") or ""
    if not model:
        log.warning(
            "LLM response from %s carried no execution provenance — "
            "recording iteration model as unknown",
            getattr(client, "provider_name", "?"),
        )
    return {
        "provider": getattr(resp, "provenance_provider", "") or "",
        "model": model,
        "reasoning_effort": getattr(resp, "provenance_reasoning_effort", None),
        "upstream_provider": getattr(resp, "provenance_upstream_provider", None),
    }


def _agent_iteration_cap(agents_cfg, *, provider: str, scheduled: bool) -> int:
    """Resolve one spawn's iteration budget without changing Codex's 120 cap."""
    hard_max = getattr(agents_cfg, "hard_max_iterations", 300) if agents_cfg else 300
    if provider != "codex":
        return hard_max
    configured = (
        (
            getattr(agents_cfg, "scheduled_max_iterations", 180)
            if scheduled
            else getattr(agents_cfg, "max_iterations", 120)
        )
        if agents_cfg
        else (180 if scheduled else 120)
    )
    return min(configured, hard_max)


@dataclass(frozen=True)
class AgentTaskDeps:
    """The true dependency surface of the agents/tasks/loops handlers."""

    get_config: Callable  # live root — replaced by config hot-reload
    llm_gateway: LLMGateway  # owns the swappable provider clients
    channel_state: ChannelStateRegistry  # background-task registry + caps
    tool_executor: ToolExecutor
    skill_manager: SkillManager
    get_knowledge_store: Callable  # swappable via bot.knowledge reloads
    embedder: LocalEmbedder | None
    audit: AuditLogger
    agent_manager: AgentManager
    loop_manager: LoopManager
    agent_trajectory_saver: AgentTrajectorySaver | None
    get_context_compressor: Callable  # live read — tests swap it on the bot
    tool_loop: ToolLoopRunner  # loop iterations + tool dispatch
    turn_recorder: TurnRecorder  # lifecycle webhook emission
    prompt_builder: PromptBuilder
    tool_catalog: ToolCatalog
    # Passive window observer (phase 5): clamp source for agent budget
    # snapshots + evidence sink for agent rescues. None = feature-inert.
    window_observer: object | None = None
    # MCP control plane (P3) — background tasks dispatch published MCP tools
    # through the shared seam. None keeps the branch inert (tests).
    mcp_manager: MCPManager | None = None


class AgentTaskTools:
    def _refresh_learned_prompt(self, prompt: str, user_id: str | None) -> str:
        return self._prompt_builder.refresh_learned_context(prompt, user_id=user_id)

    def __init__(self, deps: AgentTaskDeps) -> None:
        self._get_config = deps.get_config
        self._window_observer = deps.window_observer
        self._mcp_manager = deps.mcp_manager
        self._llm_gateway = deps.llm_gateway
        self._channel_state = deps.channel_state
        self._tool_executor = deps.tool_executor
        self._skill_manager = deps.skill_manager
        self._get_knowledge_store = deps.get_knowledge_store
        self._embedder = deps.embedder
        self._audit = deps.audit
        self._agent_manager = deps.agent_manager
        self._loop_manager = deps.loop_manager
        self._agent_trajectory_saver = deps.agent_trajectory_saver
        self._get_context_compressor = deps.get_context_compressor
        self._tool_loop = deps.tool_loop
        self._turn_recorder = deps.turn_recorder
        self._prompt_builder = deps.prompt_builder
        self._tool_catalog = deps.tool_catalog

    # --- Background task delegation ---

    async def _handle_delegate_task(self, message: discord.Message, inp: dict) -> str:
        """Create and start a background task."""
        # RequestToolAdapter validates Codex payloads before dispatch. Legacy
        # providers supply canonical objects directly and retain their existing
        # permissive delegation contract, including deferred execution checks.
        nested_validated = isinstance(inp, ValidatedNestedPayload)
        description = inp.get("description", "Background task")
        steps = inp.get("steps", [])

        if not steps or not isinstance(steps, list):
            return ToolFailure("No steps provided.")
        if len(steps) > MAX_STEPS:
            return ToolFailure(f"Too many steps ({len(steps)}). Maximum is {MAX_STEPS}.")

        # Validate all steps have tool_name and required tool_input fields
        required_fields = {
            "run_command": "command",
            "run_script": "script",
        }
        for i, step in enumerate(steps):
            if not isinstance(step, dict) or "tool_name" not in step:
                return ToolFailure(f"Step {i}: must have 'tool_name'.")
            tn = step["tool_name"]
            req = required_fields.get(tn)
            if req:
                tool_input = step.get("tool_input", {})
                if req not in tool_input:
                    return ToolFailure(
                        f"Step {i + 1} ({tn}): missing '{req}' in tool_input. "
                        f"Each {tn} step MUST include tool_input with "
                        f"'{req}': 'your_shell_command'. "
                        f"Rebuild the steps with proper tool_input and retry."
                    )

        if nested_validated:
            for i, step in enumerate(steps, 1):
                denied = self._tool_executor.check_permission(
                    step["tool_name"], str(message.author.id)
                )
                if isinstance(denied, str) and denied:
                    return ToolFailure(f"Step {i}: {denied}")
                if step["tool_name"] == "invoke_skill":
                    target = (step.get("tool_input") or {}).get("name")
                    if not isinstance(target, str) or not target:
                        return ToolFailure(f"Step {i}: invoke_skill requires a selected skill name")
                    denied = self._tool_executor.check_permission(target, str(message.author.id))
                    if isinstance(denied, str) and denied:
                        return ToolFailure(f"Step {i}: {denied}")

        task = BackgroundTask(
            task_id=create_task_id(),
            description=description,
            steps=steps,
            channel=_outliving_channel(message.channel),
            requester=str(message.author),
            requester_id=str(message.author.id),
            nested_payload_validated=nested_validated,
        )

        # Prune old completed tasks
        completed = [
            tid
            for tid, t in self._channel_state.background_tasks.items()
            if t.status in ("completed", "failed", "cancelled")
        ]
        while len(completed) > self._channel_state.background_tasks_max:
            old = completed.pop(0)
            del self._channel_state.background_tasks[old]

        self._channel_state.background_tasks[task.task_id] = task

        # Build Codex callback for conversational follow-up. Resolves the
        # auxiliary pointer at CALL TIME so a live reload swap is honored: the
        # background follow-up routes to the aux model when it's enabled and
        # Codex is active; otherwise the active client handles it.
        codex_cb = None
        if self._llm_gateway.active_client:

            async def _codex_followup(messages: list[dict], system: str, max_tokens: int) -> str:
                aux = getattr(self._llm_gateway, "auxiliary_llm_client", None)
                provider_cfg = getattr(self._get_config(), "llm_provider", None)
                active = provider_cfg.active_provider if provider_cfg else "codex"
                if aux is not None and active == "codex":
                    return await aux.chat(
                        messages, system, task="background_followup", max_tokens=max_tokens
                    )
                return await self._llm_gateway.chat(
                    messages=messages,
                    system=system,
                    max_tokens=max_tokens,
                )

            codex_cb = _codex_followup

        # Launch in background, under the job's own cache ID (never the
        # creator's, which a reset may already have replaced).
        @with_new_session
        async def _run():
            try:
                await run_background_task(
                    task,
                    self._tool_executor,
                    self._skill_manager,
                    knowledge_store=self._get_knowledge_store(),
                    embedder=self._embedder,
                    audit_logger=self._audit,
                    codex_callback=codex_cb,
                    mcp_manager=self._mcp_manager,
                )
            except asyncio.CancelledError:
                # cancel_task interrupted a step mid-run: request_cancel already
                # set status='cancelled'. The loop unwound before its own
                # completion path, so post one final progress line (shielded so
                # it isn't re-cancelled), skip summary + follow-up, and re-raise
                # so the task settles as cancelled.
                task.status = "cancelled"
                try:
                    await asyncio.shield(_send_progress(task, None))
                except Exception:
                    pass
                raise
            except Exception as e:
                log.error("Background task %s crashed: %s", task.task_id, e, exc_info=True)
                # Never overwrite a cancellation that already won with 'failed'.
                if task.status != "cancelled":
                    task.status = "failed"

        task._asyncio_task = asyncio.create_task(_run())

        return (
            f"Background task started (ID: `{task.task_id}`): **{description}** "
            f"({len(steps)} steps). Progress will be posted to this channel."
        )

    def _handle_list_tasks(
        self, inp: dict | None = None, *, user_id: str = "", channel_id: str = ""
    ) -> str:
        """List background tasks, or get detailed results for a specific task."""
        permissions = self._tool_executor._permission_manager
        admin = (
            bool(user_id) and permissions is not None and permissions.get_tier(user_id) == "admin"
        )
        tasks = {
            tid: task
            for tid, task in self._channel_state.background_tasks.items()
            if admin
            or (
                bool(user_id)
                and task.requester_id == user_id
                and str(getattr(task.channel, "id", "")) == channel_id
            )
        }

        task_id = (inp or {}).get("task_id")

        # Detailed view for a specific task
        if task_id:
            task = tasks.get(task_id)
            if not task:
                return ToolFailure(f"No task found with ID `{task_id}`.")
            lines = [
                f"**{task.description}** [{task.status}]",
                f"ID: `{task.task_id}` | {len(task.results)}/{len(task.steps)} steps",
                "",
            ]
            for r in task.results:
                icon = {"ok": "+", "error": "!", "skipped": "-", "cancelled": "x"}.get(
                    r.status, "?"
                )
                lines.append(
                    f"[{icon}] **Step {r.index + 1} ({r.description})** ({r.elapsed_ms}ms):"
                )
                lines.append(r.output if r.output else "(no output)")
                lines.append("")
            text = "\n".join(lines)
            if len(text) > 3800:
                text = (
                    text[:3800]
                    + "\n... (truncated, full results were posted in the progress message)"
                )
            return text

        # Overview of all tasks
        if not tasks:
            return "No background tasks."
        lines = []
        for tid, t in tasks.items():
            done = len(t.results)
            total = len(t.steps)
            ok = sum(1 for r in t.results if r.status == "ok")
            errors = sum(1 for r in t.results if r.status == "error")
            lines.append(
                f"- `{tid}` [{t.status}] **{t.description}** "
                f"({done}/{total} steps, {ok} ok, {errors} errors)"
            )
        return "\n".join(lines)

    async def _handle_cancel_task(self, inp: dict) -> str:
        """Cancel a running background task and wait for it to actually stop.

        Uses ``request_cancel`` (not the cooperative ``cancel``) so an in-flight
        step is interrupted rather than run to completion; returns only after
        the task has settled as cancelled.
        """
        task_id = inp.get("task_id", "")
        task = self._channel_state.background_tasks.get(task_id)
        if not task:
            return ToolFailure(f"No task found with ID `{task_id}`.")
        cancelled = await task.request_cancel()
        if not cancelled:
            return ToolFailure(f"Task `{task_id}` is not running (status: {task.status}).")
        return f"Task `{task_id}` cancelled."

    def _handle_start_loop(self, message: discord.Message, inp: dict) -> str:
        """Start an autonomous loop."""
        goal = inp.get("goal", "")
        if not goal:
            return ToolFailure("A 'goal' is required to start a loop.")

        interval = inp.get("interval_seconds", 60)
        mode = inp.get("mode", "notify")
        stop_condition = inp.get("stop_condition")
        max_iterations = inp.get("max_iterations", 50)
        # A silent loop answers a quiet iteration with nothing. start_loop keeps
        # "silent" and turns any unknown mode into notify, so this follows the
        # loop's validated mode.
        silent: dict[str, Any] = {"allow_empty_reply": True} if mode == "silent" else {}

        # Build iteration callback that runs through Codex with tools
        async def _iteration_cb(
            prompt: str,
            channel: object,
            prev_context: str | None,
            cancel_event: asyncio.Event,
        ) -> str:
            return await self._tool_loop.run_autonomous(
                prompt,
                channel,
                prev_context,
                str(message.author.id),
                cancel_event=cancel_event,
                **silent,
            )

        result = self._loop_manager.start_loop(
            goal=goal,
            channel=_outliving_channel(message.channel),
            requester_id=str(message.author.id),
            requester_name=str(message.author),
            iteration_callback=_iteration_cb,
            interval_seconds=interval,
            mode=mode,
            stop_condition=stop_condition,
            max_iterations=max_iterations,
        )

        # If result is a loop ID (short hex), format success message
        if result.startswith("Error"):
            return ToolFailure(result)
        # Lifecycle webhook: loop.started
        fire_and_forget(
            self._turn_recorder._emit_lifecycle_event(
                "loop.started",
                {
                    "loop_id": result,
                    "goal": goal[:200],
                    "interval_seconds": interval,
                    "mode": mode,
                    "max_iterations": max_iterations,
                    "channel_id": str(getattr(message.channel, "id", "")),
                    "requester_id": str(message.author.id),
                },
            ),
            name="lifecycle:loop.started",
        )
        return (
            f"Loop started (ID: `{result}`): **{_receipt_goal_preview(goal)}** "
            f"(every {max(10, interval)}s, mode={mode}, max {max_iterations} iterations)"
        )

    async def _handle_stop_loop(self, inp: dict) -> str:
        """Stop an autonomous loop."""
        loop_id = inp.get("loop_id", "")
        if not loop_id:
            return ToolFailure("A 'loop_id' is required.")
        result = await self._loop_manager.stop_loop(loop_id)
        if result.startswith("No loop found with ID") or (
            result.startswith("Loop `") and "is not running" in result
        ):
            return ToolFailure(result)
        # Lifecycle webhook: loop.stopped
        fire_and_forget(
            self._turn_recorder._emit_lifecycle_event(
                "loop.stopped",
                {
                    "loop_id": loop_id,
                    "result": result,
                },
            ),
            name="lifecycle:loop.stopped",
        )
        return result

    def _handle_list_loops(self) -> str:
        """List all autonomous loops."""
        return self._loop_manager.list_loops()

    # --- Agent tool handlers ---

    async def _agent_generate(
        self,
        client,
        *,
        messages: list[dict],
        sys_prompt: str,
        tool_defs: list[dict],
        agent_effort: str,
        resolved_model,
        provider: str = "codex",
        reasoning_dialect: str = "codex",
        thinking_mode: str | None = None,
        reasoning_capable: bool = True,
        system_provider: Callable[[], str] | None = None,
        progress_observer=None,
    ):
        """One agent LLM generation through the shared recovery policy.

        Replaces the old manager-level bare-``except`` single retry: transient
        classes (capacity/transport/open breaker) recover here for up to the
        generation deadline; auth/malformed/quota-exhausted fail fast. The
        model-scoped breaker is keyed on the agent's EFFECTIVE model, so a
        fleet mixing models coordinates capacity per model. The manager's
        iteration wall (wait_for) hard-bounds this call INCLUDING recovery
        waits; cancellation propagates and releases any held probe.
        """
        if client is None:
            # Removed after the spawn: a setup failure, decided before any
            # breaker admits (or waits on) a request.
            from ...llm.errors import LLMNotConfiguredError

            raise LLMNotConfiguredError("No LLM provider configured")
        # ONE immutable effective effort per generation: the value preflight
        # approves IS the value every attempt of this generation carries (an
        # inherited None used to re-resolve the client's live effort inside
        # each attempt, so a legal live change during an open-breaker wait —
        # xhigh→max — could turn an approved gpt-5.4@xhigh into a rejected
        # gpt-5.4@max at request build). Live config still reaches agents on
        # their NEXT iteration, the contract these callbacks document.
        effective_effort = agent_effort
        # The production callback contract always supplies a concrete resolved
        # effort for Codex-shaped clients; accepting the inherit sentinel here
        # would reintroduce live client reads on later physical retries.
        if effective_effort is None and hasattr(client, "reasoning_effort"):
            raise ValueError("agent generation plan has unresolved reasoning effort")
        # Pre-admission: validate the exact pair this generation will request
        # before touching the breaker — never wait out an open breaker's
        # deadline (or count a capacity failure) for a request that could not
        # legally be sent.
        preflight_incompatible_effort(client, model=resolved_model, effort=effective_effort)
        breaker = self._llm_gateway.capacity_breaker_for(resolved_model, provider=provider)
        policy = self._llm_gateway.recovery_policy()

        async def _attempt():
            request_system = system_provider() if system_provider is not None else sys_prompt
            if provider == "codex":
                # Measured with the prompt and tools this request really carries;
                # one over the documented limit is never sent (the manager fits it).
                check_request_size(messages, request_system, tool_defs,
                                   provider=provider, model=resolved_model)
            request_kwargs = {
                "messages": messages,
                "system": request_system,
                "tools": tool_defs,
                "model": resolved_model,
            }
            if progress_observer is not None and provider in {"codex", "compat"}:
                request_kwargs["progress_observer"] = progress_observer
            if reasoning_dialect in {"codex", "effort"}:
                request_kwargs["reasoning_effort"] = effective_effort
            elif reasoning_dialect == "thinking":
                request_kwargs["thinking_mode"] = thinking_mode
            if provider == "compat":
                request_kwargs["apply_reasoning"] = reasoning_capable
            return await client.chat_with_tools(**request_kwargs)

        resp = await generate_with_recovery(
            _attempt, policy=policy, breaker=breaker, generation_client=client,
        )
        # Bypass-path success clears a latched llm_* guard key — provenance
        # only, never the post-await active provider.
        self._llm_gateway.notify_generation_success(getattr(resp, "provenance_provider", None))
        return resp

    async def _handle_spawn_agent(self, message: object, inp: dict) -> str:
        """Spawn an autonomous agent for a sub-task.

        Supports nested spawning up to ``AgentsConfig.max_nesting_depth``
        (default 2). The caller can pass ``parent_id`` in ``inp`` to nest
        under a parent; child agents inherit an elevated depth via
        AgentManager.spawn(). Each spawned agent's tool_executor_callback
        captures the agent's own id, so if the child itself calls spawn_agent
        the grandchild is correctly nested.
        """
        from ..scheduled_context import consume_scheduled_dispatch

        scheduled = consume_scheduled_dispatch()
        label = inp.get("label", "")
        goal = inp.get("goal", "")
        parent_id_arg = inp.get("parent_id")
        if not label or not goal:
            return ToolFailure("Both 'label' and 'goal' are required.")

        from ...tools.agent_tool_policy import (
            agent_axis_modes,
            configured_agent_model,
            effective_agent_model_choices,
            mixed_agent_reasoning,
        )

        _model_mode, _effort_mode = agent_axis_modes(self._get_config())
        neutral_policy = _model_mode == "auto" and mixed_agent_reasoning(
            self._get_config(), effective_agent_model_choices(self._get_config())
        )
        from ...tools.agent_tool_policy import model_reasoning_dialect

        native_choices = (
            effective_agent_model_choices(self._get_config()) if _model_mode == "auto" else []
        )
        # The fallback branch below always yields a non-empty string at
        # runtime (``getattr(...)`` may widen to ``Any`` for mypy, but the
        # named default ``DEFAULT_AGENT_MODEL`` plus the typed ``model: str`` on
        # the provider config keep the value a real ``str``); annotate the
        # list so the ``model_reasoning_dialect`` consumer below sees a
        # clean ``str`` rather than ``Any | None``.
        if not native_choices and _model_mode != "auto":
            native_choices = [configured_agent_model(self._get_config()) or DEFAULT_AGENT_MODEL]
        if native_choices and all(
            model_reasoning_dialect(self._get_config(), item) == "effort" for item in native_choices
        ):
            _effort_mode = "auto"
        configured_thinking = getattr(
            getattr(self._get_config(), "agents", None), "thinking_mode", None
        )
        model_override, effort_override, thinking_override, neutral_override, ovr_err = (
            _parse_spawn_reasoning_overrides(
                inp,
                model_mode=_model_mode,
                effort_mode=_effort_mode,
                thinking_mode=configured_thinking,
                neutral_reasoning=neutral_policy,
            )
        )
        if ovr_err:
            return ToolFailure(f"Error: {ovr_err}")
        if scheduled and _model_mode == "auto" and "model" not in inp:
            choices = effective_agent_model_choices(self._get_config())
            # Legacy stored steps did not carry a model. Resolve deterministically
            # within CURRENT eligibility, never inherit an unlisted main model.
            main = _gateway_serving_for_config(self._llm_gateway, self._get_config())
            main_model = getattr(main, "model", None)
            provider = getattr(main, "provider", "codex")
            main_ref = main_model if provider == "codex" else f"{provider}:{main_model}"
            model_override = main_ref if main_ref in choices else next(iter(choices), None)
        choice_err = _model_choice_error(self._get_config(), model_override)
        if choice_err:
            return ToolFailure(f"Error: {choice_err}")

        spawn_config = self._get_config()
        selected_serving = _gateway_serving_for_config(
            self._llm_gateway, spawn_config, model_override
        )
        if getattr(selected_serving, "client", selected_serving) is None:
            return ToolFailure("Error: LLM provider not available.")
        # Pin the dynamic ``getattr`` returns to their true unions so
        # ``selected_ref`` below is a precise ``str | None`` instead of
        # ``Any | str | None`` (the latter would break downstream callers
        # that require ``str``). Runtime values are unchanged.
        selected_model: str | None = getattr(selected_serving, "model", None)
        selected_provider: str = getattr(selected_serving, "provider", "codex")
        selected_ref = (
            selected_model
            if selected_provider == "codex"
            else f"{selected_provider}:{selected_model}"
        )
        from ...tools.agent_tool_policy import (
            model_reasoning_dialect,
            resolve_neutral_reasoning,
            supported_native_efforts,
        )

        selected_dialect = (
            model_reasoning_dialect(spawn_config, selected_ref) if selected_ref else "none"
        )
        try:
            if neutral_policy and neutral_override is not None:
                effort_override, thinking_override = resolve_neutral_reasoning(
                    spawn_config, cast("str", selected_ref), neutral_override
                )
            else:
                default_effort, default_thinking = _entry_native_reasoning(
                    spawn_config, selected_ref
                )
                if effort_override is None:
                    effort_override = default_effort
                if thinking_override is None:
                    thinking_override = default_thinking
                if thinking_override is None and configured_thinking not in (None, "auto"):
                    thinking_override = configured_thinking
            if effort_override is not None and selected_dialect not in {"codex", "effort"}:
                return ToolFailure("Error: reasoning_effort is not supported by the selected model")
            if selected_dialect == "effort" and effort_override is not None:
                supported = supported_native_efforts(spawn_config, cast("str", selected_ref))
                if supported is not None and effort_override not in supported:
                    if "reasoning_effort" in inp:
                        return ToolFailure(
                            "Error: reasoning_effort is not supported by the selected model"
                        )
                    effort_override, _ = resolve_neutral_reasoning(
                        spawn_config, cast("str", selected_ref), "medium"
                    )
        except ValueError as exc:
            return ToolFailure(f"Error: {exc}")
        pair_err = _spawn_pair_error(
            spawn_config, selected_serving, model_override, effort_override
        )
        if pair_err:
            return ToolFailure(f"Error: {pair_err}")
        effective_thinking = thinking_override
        if selected_dialect == "thinking" and effective_thinking is None:
            effective_thinking = "adaptive"
        if effective_thinking is not None:
            if (
                getattr(selected_serving, "provider", None) != "compat"
                or not getattr(selected_serving, "model", None)
                or not _compatible_supports_thinking_mode(
                    spawn_config, getattr(selected_serving, "model", None)
                )
            ):
                return ToolFailure("Error: thinking_mode is not supported by the selected model")
        if getattr(selected_serving, "provider", None) == "compat":
            from ...llm.context_budget import compatible_agent_unavailable_reason

            unavailable_reason = compatible_agent_unavailable_reason(
                selected_serving.model, spawn_config.openai_compatible
            )
            if unavailable_reason is not None:
                return ToolFailure(
                    f"Error: selected compatible model is not agent-eligible: {unavailable_reason}"
                )

        channel = getattr(message, "channel", message)
        author = getattr(message, "author", None)
        user_id = str(getattr(author, "id", "0"))
        user_name = str(author) if author else "agent"

        from ...audio import consumer_provider

        agent_audio_provider = selected_provider
        system_prompt = self._prompt_builder.build_full_prompt(channel=channel, user_id=user_id)
        all_tools = (
            self._tool_catalog.merged_definitions() if self._get_config().tools.enabled else []
        )
        if agent_audio_provider != "codex":
            all_tools = [tool for tool in all_tools if tool["name"] != "analyze_audio"]
        # Depth-aware filter: root spawn uses depth 0; nested spawns compute
        # the expected child depth from the parent so terminal children don't
        # even see spawn_agent in their tool list.
        parent_depth = 0
        parent = None
        if parent_id_arg:
            parent = self._agent_manager._agents.get(parent_id_arg)
            if parent is not None:
                parent_depth = parent.depth + 1
        configured_max_depth = getattr(
            getattr(self._get_config(), "agents", None),
            "max_nesting_depth",
            2,
        )
        # A nested tree keeps the root's snapshot in both enforcement and its
        # visible tool catalogue. Using live config here could hide spawn_agent
        # from a tree whose original limit still permits it.
        effective_max_depth = (
            getattr(parent, "max_depth", configured_max_depth)
            if parent is not None
            else configured_max_depth
        )
        from ...tools.agent_tool_policy import with_agent_only_tools

        # Agent-only built-ins (report_to_parent) join both agent catalogs at
        # every depth; the main turn's catalog never carries them.
        tools = with_agent_only_tools(
            filter_agent_tools(all_tools, depth=parent_depth, max_depth=effective_max_depth),
            self._get_config(),
        )

        def _live_agent_tools() -> list[dict]:
            # Freshness at request assembly (MCP P3): dynamic tools (MCP) can
            # publish/unpublish mid-flight, so every newly assembled request
            # re-pulls the live catalog instead of the spawn-time snapshot.
            # The depth filter is identity-stable for the agent's life.
            if not self._get_config().tools.enabled:
                return []
            return with_agent_only_tools(
                filter_agent_tools(
                    self._tool_catalog.merged_definitions(),
                    depth=parent_depth,
                    max_depth=effective_max_depth,
                ),
                self._get_config(),
            )

        # Iteration callback — wraps Codex chat_with_tools, returns dict
        async def _iteration_cb(
            messages: list[dict],
            sys_prompt: str,
            tool_defs: list[dict],
            *,
            generation_state: dict,
        ) -> dict:
            nonlocal agent_audio_provider
            # ONE capture per logical generation: client, model, effort, and
            # budget snapshot are resolved together on the FIRST attempt and
            # reused verbatim by every rescue retry (R2 frozen-generation
            # identity — a live reload between attempts must never split the
            # budget from the request it governs). Live config reaches the
            # NEXT generation, which starts with a fresh state dict.
            plan = generation_state.get("plan")
            if plan is None:
                plan = _capture_agent_generation_plan(
                    self._get_config,
                    lambda config: _gateway_serving_for_config(
                        self._llm_gateway, config, model_override
                    ),
                    self._get_context_compressor,
                    model_override=model_override,
                    effort_override=effort_override,
                    observer=self._window_observer,
                )
                generation_state["plan"] = plan
            client = plan["client"]
            agent_audio_provider = plan["provider"]
            live_tools = _live_agent_tools()
            if agent_audio_provider != "codex":
                live_tools = [tool for tool in live_tools if tool["name"] != "analyze_audio"]
            resp = await self._agent_generate(
                client,
                messages=messages,
                sys_prompt=sys_prompt,
                tool_defs=live_tools,
                agent_effort=plan["effort"],
                resolved_model=plan["model"],
                provider=plan["provider"],
                reasoning_dialect=plan["reasoning_dialect"],
                thinking_mode=plan.get("thinking_mode"),
                reasoning_capable=plan.get("reasoning_capable", True),
                system_provider=lambda: self._refresh_learned_prompt(
                    sys_prompt,
                    user_id,
                ),
                progress_observer=generation_state.get("progress_observer"),
            )
            return {
                "text": resp.text,
                "reasoning_content": getattr(resp, "reasoning_content", None),
                "tool_calls": normalize_tool_calls(resp.tool_calls),
                "stop_reason": resp.stop_reason,
                # Phase 5: server acceptance evidence rides the callback dict
                # so a rescued iteration can qualify a window clamp.
                "input_tokens": getattr(resp, "input_tokens", 0) or 0,
                "output_tokens": getattr(resp, "output_tokens", 0) or 0,
                "server_input_tokens": getattr(resp, "server_input_tokens", None),
                "server_output_tokens": getattr(resp, "server_output_tokens", None),
                "estimated_input_tokens": getattr(resp, "estimated_input_tokens", None),
                "cached_tokens": getattr(resp, "cached_tokens", None),
                "cache_write_tokens": getattr(resp, "cache_write_tokens", None),
                "reasoning_tokens": getattr(resp, "reasoning_tokens", None),
                "input_token_provenance": getattr(resp, "input_token_provenance", "") or "",
                "output_token_provenance": getattr(resp, "output_token_provenance", "") or "",
                "account_key": getattr(resp, "account_key", None),
                "actual_cost_usd": getattr(resp, "actual_cost_usd", None),
                **_provenance_stamp(resp, client),
                # The provider receives a native control, never the neutral
                # word. Keep trajectory provenance equally literal.
                "reasoning_effort": (
                    getattr(resp, "provenance_reasoning_effort", None)
                    if plan.get("is_codex")
                    else plan.get("native_reasoning")
                ),
            }

        msg_proxy = _LoopMessageProxy(channel, user_id, user_name)

        # Mutable container so the callback can learn its own agent_id
        # AFTER agent_manager.spawn() returns and use it as parent_id when
        # this agent itself calls spawn_agent.
        _self_id: dict[str, str | None] = {"id": None}

        async def _tool_exec_cb(tool_name: str, tool_input: dict) -> str | ToolResult:
            if tool_name == "spawn_agent":
                # Nested spawn — forward this agent's id so AgentManager.spawn
                # enforces max_nesting_depth and children linkage.
                if _self_id["id"]:
                    # Invocation ancestry is authoritative. Chat-level callers
                    # may still choose parent_id, but an agent invoking the tool
                    # cannot select a different active tree to evade limits.
                    tool_input = {**tool_input, "parent_id": _self_id["id"]}
            elif tool_name in AGENT_BLOCKED_TOOLS:
                # Other agent-management tools (kill/send_to/wait_for/get_results/
                # list) remain available from within a parent, because they
                # operate on already-spawned agents and aren't the same as
                # spawning new ones.
                pass
            provider_token = consumer_provider.set(agent_audio_provider)
            try:
                result = await self._tool_loop.dispatch_loop_tool(
                    tool_name,
                    tool_input,
                    msg_proxy,
                    user_id,
                )
            finally:
                consumer_provider.reset(provider_token)
            if isinstance(result, ToolResult):
                return result
            media = classify_native_media(result)
            if isinstance(media, NativeMedia):
                # Native image markers (analyze_image) take the typed path MCP
                # media already uses: the agent cycle sends the blocks as native
                # images, never as tool text, trajectory or audit content.
                return ToolResult(media.text, image_blocks=media.blocks, tool_name=tool_name)
            if isinstance(media, MediaRejection):
                return ToolResult(media.message(), ok=False, error="malformed_image_result",
                                  tool_name=tool_name)
            return str(result) if result is not None else ""

        agents_cfg = getattr(self._get_config(), "agents", None)
        iter_cap = _agent_iteration_cap(
            agents_cfg,
            provider=selected_provider,
            scheduled=scheduled,
        )
        warnings = (
            list(getattr(agents_cfg, "final_warning_iterations", [20, 10, 5, 1]))
            if agents_cfg
            else [20, 10, 5, 1]
        )
        # Snapshotted at spawn: a live config change must not move the
        # deadline of an agent already mid-run.
        iteration_timeout = (
            getattr(agents_cfg, "iteration_timeout_seconds", 900) if agents_cfg else 900
        )
        max_lifetime = getattr(agents_cfg, "max_lifetime_seconds", 14400) if agents_cfg else 14400

        message_turn_id = str(getattr(message, "id", "") or "") or None
        # Reports go to the ACTUAL invoker, never to parent_id or turn_id
        # inheritance: an agent's own tool cycle, else the chat/API turn that
        # owns this message. Schedule and loop proxies (message id 0) get none.
        invoker = current_agent_dispatch()
        if invoker is not None:
            report_target: ReportTarget | None = ReportTarget.for_agent(invoker.agent.id)
        elif message_turn_id is not None:
            report_target = ReportTarget.for_turn(
                str(getattr(channel, "id", "0")), message_turn_id
            )
        else:
            report_target = None
        agent_id = self._agent_manager.spawn(
            label=label,
            goal=goal,
            channel_id=str(getattr(channel, "id", "0")),
            requester_id=user_id,
            requester_name=user_name,
            iteration_callback=_iteration_cb,
            tool_executor_callback=_tool_exec_cb,
            tools=tools,
            system_prompt=system_prompt,
            parent_id=parent_id_arg,
            max_depth=configured_max_depth,
            # Root snapshot: config read at spawn time; descendants inherit
            # the root's value inside the manager. Fallback stays the
            # manager's constant for omitted/None.
            max_children=getattr(agents_cfg, "max_children_per_agent", None)
            if agents_cfg
            else None,
            # Use the same effective per-tool outer budget as chat and loops.
            # Passing only the operator override map made built-in budgets such
            # as run_script=900 unreachable inside agents.
            tool_timeout_resolver=self._tool_loop._outer_tool_timeout,
            trajectory_saver=self._agent_trajectory_saver,
            max_iterations=iter_cap,
            budget_warnings=warnings,
            iteration_timeout=iteration_timeout,
            max_lifetime=max_lifetime,
            model_override=model_override,
            reasoning_effort_override=effort_override,
            thinking_mode_override=effective_thinking,
            turn_id=message_turn_id,
            report_target=report_target,
            context_compression_enabled=bool(self._get_context_compressor()),
            max_context_chars=self._get_context_compressor().resolved_max_context_chars
            if self._get_context_compressor()
            else 750000,
            keep_recent_iterations=self._get_context_compressor().keep_recent_iterations
            if self._get_context_compressor()
            else 30,
            generation_plan_provider=lambda: _capture_agent_generation_plan(
                self._get_config,
                lambda config: _gateway_serving_for_config(
                    self._llm_gateway, config, model_override
                ),
                self._get_context_compressor,
                model_override=model_override,
                effort_override=effort_override,
                thinking_mode=effective_thinking,
                observer=self._window_observer,
                agent_id_cell=_self_id,
            ),
            evidence_recorder=_make_evidence_recorder(self._window_observer),
            density_recorder=_make_density_recorder(self._window_observer, _self_id),
        )

        if agent_id.startswith("Error"):
            return ToolFailure(agent_id)
        _self_id["id"] = agent_id
        depth_note = f" (depth {parent_depth})" if parent_id_arg else ""
        return (
            f"Agent '{label}' spawned (ID: `{agent_id}`){depth_note}. "
            f"Working on: {_receipt_goal_preview(goal)}"
        )

    async def _collect_agent_result(
        self,
        agent_id: str,
        timeout: float | None = None,
    ) -> tuple[str, dict]:
        """Wait for an agent to complete and return (formatted_text, raw_data).

        When ``timeout`` is None it resolves to the agent's SNAPSHOTTED
        max_lifetime + 60s — the lifetime deadline guarantees termination, so
        this wait always resolves (a fresh config read could disagree with
        the deadline the agent was actually spawned with).

        The raw_data dict contains status, error, result, and empty_result
        so callers can make ok/fail decisions based on structured state
        rather than parsing markdown.
        """
        if timeout is None:
            agent = self._agent_manager._agents.get(agent_id)
            if agent is not None:
                timeout = agent.max_lifetime + 60
            else:
                agents_cfg = getattr(self._get_config(), "agents", None)
                timeout = (
                    getattr(agents_cfg, "max_lifetime_seconds", 3600) if agents_cfg else 3600
                ) + 60
        results = await self._agent_manager.wait_for_agents([agent_id], timeout=timeout)
        r = results.get(agent_id, {})
        status = r.get("status", "unknown")
        label = r.get("label", agent_id)
        runtime = r.get("runtime_seconds", 0)
        iterations = r.get("iteration_count", 0)
        tools_used = r.get("tools_used", [])
        result_text = r.get("result", "")
        error_text = r.get("error", "")

        parts = [f"**Agent: {label}** ({status})", f"Runtime: {runtime}s, Iterations: {iterations}"]
        if tools_used:
            parts.append(f"Tools: {', '.join(tools_used[:15])}")
        if result_text:
            if len(result_text) > 1500:
                result_text = result_text[:1500] + "..."
            parts.append(f"Result:\n{result_text}")
        if error_text:
            parts.append(f"Error: {error_text}")

        raw = {
            "status": status,
            "error": error_text,
            "result": r.get("result", ""),
            "empty_result": not r.get("result"),
        }
        return "\n".join(parts), raw

    def _handle_report_to_parent(self, inp: dict) -> ToolResult:
        """Queue an interim report for whoever actually spawned this agent.

        The sender comes from the dispatching agent's own tool cycle (trusted
        and task-fenced), never from tool input or audit attribution. Admission
        is synchronous: src/agents/reports.py ``admit_report``.
        """
        return admit_report(current_agent_dispatch(), inp.get("message"), self._report_endpoint)

    def _report_endpoint(self, target: ReportTarget) -> ReportEndpoint:
        if target.kind == "agent":
            return self._agent_manager.report_endpoint(target.agent_id)
        return self._channel_state.report_endpoint(target.channel_id, target.request_id)

    def _handle_send_to_agent(self, inp: dict) -> str:
        """Send a message to a running agent."""
        agent_id = inp.get("agent_id", "")
        message = inp.get("message", "")
        if not agent_id:
            return ToolFailure("'agent_id' is required.")
        if not message:
            return ToolFailure("'message' is required.")
        result = self._agent_manager.send(agent_id, message)
        return ToolFailure(result) if result.startswith("Error:") else result

    def _handle_list_agents(self, message: object) -> str:
        """List all agents, optionally filtered by channel."""
        channel = getattr(message, "channel", message)
        channel_id = str(getattr(channel, "id", "0"))
        agents = self._agent_manager.list(channel_id)
        if not agents:
            return "No agents running."
        from types import SimpleNamespace

        from ...web.api._agent_display import agent_display_policy

        lines = []
        for a in agents:
            policy = agent_display_policy(
                SimpleNamespace(**a), SimpleNamespace(config=self._get_config())
            )
            lines.append(
                f"`{a['id']}` | **{a['label']}** | {a['status']} | "
                f"model={policy['display_model'] or 'unknown'} "
                f"[{policy['display_model_source']}] "
                f"effort={policy['display_reasoning_effort'] or 'unknown'} "
                f"[{policy['display_reasoning_effort_source']}] | "
                f"{a['iteration_count']} iters | {a['runtime_seconds']}s"
                + (f" | {a['activity']}" if a.get("activity") else "")
            )
        return f"**Agents ({len(agents)}):**\n" + "\n".join(lines)

    async def _handle_kill_agent(self, inp: dict) -> str:
        """Kill a running agent and stop the background jobs it started."""
        agent_id = inp.get("agent_id", "")
        if not agent_id:
            return ToolFailure("'agent_id' is required.")
        result, cleanup = self._agent_manager.kill_with_receipt(agent_id)
        if result.startswith("Error:"):
            return ToolFailure(result)
        if cleanup is not None and (cleanup.pids or cleanup.starts):
            # A bounded wait for the report; the cleanup keeps running past it.
            outcome = await cleanup.wait(timeout=KILL_JOB_REPORT_SECONDS)
            result = f"{result} {cleanup.describe(outcome)}"
        return result

    async def _load_agent_result(self, agent_id: str) -> dict | None:
        result = self._agent_manager.get_results(agent_id)
        if result is None and self._agent_trajectory_saver is not None:
            from ...agents.results import read_result

            result = await asyncio.to_thread(
                read_result, self._agent_trajectory_saver.directory, agent_id
            )
        return result

    def _can_read_agent_result(self, result: dict, user_id: str, channel_id: str) -> bool:
        permissions = self._tool_executor._permission_manager
        if user_id and permissions is not None and permissions.get_tier(user_id) == "admin":
            return True
        return (
            bool(user_id)
            and result.get("requester_id") == user_id
            and (result.get("channel_id") == channel_id)
        )

    async def _handle_get_agent_results(
        self, inp: dict, *, user_id: str = "", channel_id: str = ""
    ) -> str:
        """Get results of a completed agent."""
        from ...agents.results import result_page, serialize_page
        from ...tools.output_delivery import get_delivery_budget

        agent_id = inp.get("agent_id", "")
        if not agent_id:
            return ToolFailure("'agent_id' is required.")
        results = await self._load_agent_result(agent_id)
        if results is None or not self._can_read_agent_result(results, user_id, channel_id):
            return ToolFailure(f"Agent '{agent_id}' not found.")
        if results["status"] == "running":
            return (
                f"Agent '{results['label']}' is still running "
                f"({results['iteration_count']} iterations, "
                f"{results['runtime_seconds']}s elapsed)."
            )
        try:
            page = result_page(
                results,
                inp.get("cursor", ""),
                inp.get("limit", 4000),
                max_chars=get_delivery_budget(self._tool_executor.config),
            )
        except ValueError as exc:
            return ToolFailure(str(exc))
        return serialize_page(page)

    async def _handle_wait_for_agents(
        self, inp: dict, *, user_id: str = "", channel_id: str = ""
    ) -> str | ToolResult:
        """Wait for agents to complete and return collected results."""
        from ...tools.input_defaults import default_if_empty

        agent_ids = inp.get("agent_ids", [])
        timeout = inp.get("timeout", 300)
        return_when = default_if_empty(inp.get("return_when"), "all")
        if return_when not in ("all", "any"):
            return ToolFailure("'return_when' must be 'all' or 'any'.")
        if not agent_ids:
            return ToolFailure("'agent_ids' list is required.")
        if not isinstance(agent_ids, list):
            return ToolFailure("'agent_ids' must be a list of agent ID strings.")
        if any(not isinstance(aid, str) or not aid for aid in agent_ids):
            return ToolFailure("'agent_ids' must contain non-empty agent ID strings.")
        agent_ids = list(dict.fromkeys(agent_ids))
        from ...agents.wait_results import render_wait_results, validate_wait_roster
        from ...tools.output_delivery import get_delivery_budget

        budget = get_delivery_budget(self._tool_executor.config)

        authorized = []
        durable = {}
        for aid in agent_ids:
            result = await self._load_agent_result(aid)
            if result is not None and self._can_read_agent_result(result, user_id, channel_id):
                authorized.append(aid)
                durable[aid] = result
        try:
            validate_wait_roster(agent_ids, durable, budget)
        except ValueError as exc:
            return ToolFailure(str(exc))
        if return_when == "any":
            from ...agents.manager import TERMINAL_STATUSES

            # A terminal result held here (cleanup may already have removed
            # its agent from the live registry) satisfies "any" at once.
            results = await self._agent_manager.wait_for_agents(
                authorized,
                timeout=float(timeout),
                return_when="any",
                known_terminal=[
                    aid for aid in authorized
                    if durable[aid].get("status") in TERMINAL_STATUSES
                ],
            )
        else:
            results = await self._agent_manager.wait_for_agents(
                authorized,
                timeout=float(timeout),
            )
        # Invocation metadata must survive replacement by durable snapshots.
        interruptions = {
            aid: r.get("wait_interrupted")
            for aid, r in results.items()
            if r.get("wait_interrupted") == "parent_message"
        }
        for aid in agent_ids:
            if aid not in authorized or not self._can_read_agent_result(
                durable[aid], user_id, channel_id
            ):
                results[aid] = {"status": "not_found", "error": f"Agent '{aid}' not found."}
            elif not results.get(aid) or results[aid].get("status") == "not_found":
                results[aid] = dict(durable[aid])
            if aid in interruptions:
                results[aid] = {**results[aid], "wait_interrupted": interruptions[aid]}

        try:
            text = render_wait_results(agent_ids, results, budget)
        except ValueError as exc:
            text = str(exc)
            if interruptions:
                from ...agents.wait_results import INTERRUPTION_NOTICE

                text = INTERRUPTION_NOTICE + text
                return ToolResult(
                    text, ok=False, error="invalid_wait_result",
                    audit_metadata={"wait_interrupted": "parent_message"},
                )
            return ToolFailure(text)
        if interruptions:
            return ToolResult(
                text,
                audit_metadata={"wait_interrupted": "parent_message"},
            )
        return text
