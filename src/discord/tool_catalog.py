"""Merged tool-definition catalog (RFC-001 Phase 3).

Owns the builtin+skill tool-definition merge and its cache. The cache is
also writable through the OdinBot facade property ``_cached_merged_tools``
because ``web/api.py`` invalidates it by assigning ``None`` (Appendix B
starred write path).

``get_config`` is a provider callable, not a captured reference: the web
API's config hot-reload REPLACES ``bot.config``, and the catalog must see
the live object.
"""

from __future__ import annotations

from collections.abc import Callable

from ..odin_log import get_logger
from ..tools import get_tool_definitions
from ..tools.pdf_library import pdf_library_installed

log = get_logger("tools")

_SOUND_TOOLS = frozenset({"generate_audio", "audio_library"})


class ToolCatalog:
    def __init__(
        self,
        *,
        get_config: Callable,
        skill_manager,
        get_mcp_definitions: Callable | None = None,
        computer_available: Callable | None = None,
        get_usage_rollup: Callable | None = None,
        get_email_config: Callable | None = None,
        get_audio_provider: Callable[[], str | None] | None = None,
        sound_available: Callable[[], bool] | None = None,
    ) -> None:
        self.get_config = get_config
        self.computer_available = computer_available
        self.skill_manager = skill_manager
        self.get_usage_rollup = get_usage_rollup
        self.get_email_config = get_email_config
        self.get_audio_provider = get_audio_provider
        self.sound_available = sound_available
        # Published MCP tool definitions (MCP campaign P3). None keeps the
        # catalog MCP-free; the provider returns ONLY tools satisfying the
        # publication predicate, and every publication transition invalidates
        # this cache synchronously via the manager's catalog hook.
        self.get_mcp_definitions = get_mcp_definitions
        # Cached merged tool definitions — invalidated on skill create/edit/delete
        self.cached: list[dict] | None = None

    def merged_definitions(self, *, cache_result: bool = True) -> list[dict]:
        """Merge built-in and skill tool definitions, deduplicating by name.

        Built-in tools take priority over skills with the same name.
        Tools requiring unconfigured backends are excluded. Cached — invalidated
        on skill create/edit/delete.
        """
        config = self.get_config()
        from ..tools.command_shell import apply_shell_contracts

        if self.cached is not None:
            tools = self._live_filter(self.cached)
            return apply_shell_contracts(tools, config.tools.command_shell)
        builtin = get_tool_definitions(command_shell=None)
        computer_cfg = getattr(config, "computer", None)
        if (
            computer_cfg is not None
            and computer_cfg.enabled
            and (self.computer_available is None or self.computer_available())
        ):
            from ..tools.affordances import decorate_description
            from ..tools.defs.computer import assert_no_computer_collisions, computer_definitions

            assert_no_computer_collisions(
                self.skill_manager.get_tool_definitions(),
                self.get_mcp_definitions() if self.get_mcp_definitions else [],
            )
            computer_defs = computer_definitions(computer_cfg)
            for tool in computer_defs:
                tool["description"] = decorate_description(tool["name"], tool["description"])
            builtin = [*builtin, *computer_defs]
        # ALL static built-in names stay reserved even when a tool is
        # disabled or backend-hidden — skills and MCP tools must never
        # shadow one (collision checks below use this set, not post-filter
        # visibility).
        static_names = {t["name"] for t in builtin}
        if computer_cfg is not None and computer_cfg.enabled:
            static_names.update({"computer_session", "computer_observe", "computer_act"})
        # Agent-only built-ins never join this catalog, but stay reserved names.
        from ..tools.defs.agent_only import AGENT_ONLY_TOOL_NAMES

        static_names.update(AGENT_ONLY_TOOL_NAMES)
        # Operator-disabled built-ins (tools.disabled_tools) leave first:
        # a disabled tool does not exist for the model on any surface. The
        # dispatch-time policy guard is the backstop for requests assembled
        # before a disable landed.
        from ..tools.builtin_policy import normalize_disabled_tools

        operator_disabled = set(normalize_disabled_tools(config.tools.disabled_tools))
        if operator_disabled:
            builtin = [t for t in builtin if t["name"] not in operator_disabled]
        # Filter out tools that require unconfigured backends
        hidden = self.backend_hidden_names(config)
        # Audio routing is live and also consumer-specific, and a ChatGPT login
        # comes and goes without a config save. Do not cache those decisions in
        # the shared main/agent/loop catalog.
        hidden -= {"analyze_audio", *_SOUND_TOOLS}
        if hidden:
            builtin = [t for t in builtin if t["name"] not in hidden]
        # Per-spawn agent model/effort catalogue: expose each axis's field +
        # clause on spawn_agent only when that agent config
        # axis is "auto" (operates on clones — never mutates the shared defs).
        from ..tools.agent_tool_policy import apply_agent_axis_policy, apply_agent_limits

        # Guidance includes fresh local latency facts without turning telemetry into config state.
        rollup = self.get_usage_rollup() if self.get_usage_rollup is not None else None
        builtin = apply_agent_limits(
            apply_agent_axis_policy(builtin, config, usage_rollup=rollup), config
        )
        skill_defs = [
            t for t in self.skill_manager.get_tool_definitions() if t["name"] not in static_names
        ]
        merged = builtin + skill_defs
        # Published MCP tools (P3): appended AFTER builtins+skills, which win
        # name conflicts — a server cannot shadow a native tool, INCLUDING a
        # disabled or backend-hidden one (reserved static names). Only tools
        # passing the manager's publication predicate ever appear here.
        if self.get_mcp_definitions is not None:
            taken = static_names | {t["name"] for t in merged}
            for mcp_def in self.get_mcp_definitions():
                if mcp_def["name"] not in taken:
                    merged.append(mcp_def)
        if cache_result:
            self.cached = merged
        return apply_shell_contracts(self._live_filter(merged), config.tools.command_shell)

    def audio_available(self) -> bool:
        from ..audio import enabled

        return enabled(self.get_audio_provider() if self.get_audio_provider is not None else None)

    def _live_hidden_names(self) -> set[str]:
        """What is hidden right now, asked at every request."""
        hidden = set() if self.audio_available() else {"analyze_audio"}
        if self.sound_available is None or not self.sound_available():
            hidden |= _SOUND_TOOLS
        return hidden

    def _live_filter(self, definitions: list[dict]) -> list[dict]:
        hidden = self._live_hidden_names()
        return [tool for tool in definitions if tool["name"] not in hidden]

    def backend_hidden_names(self, config=None) -> set[str]:
        """Built-ins hidden because their backend is not configured or their
        optional dependency is absent — shared by catalog assembly and the
        Tools-management inventory (state ``unavailable``). Behavior-identical
        to the historical inline filters."""
        if config is None:
            config = self.get_config()
        hidden = self._live_hidden_names()
        email = self.get_email_config() if self.get_email_config else getattr(config, "email", None)
        if not email or not email.enabled:
            hidden.update({"email_send", "email_search", "email_read", "email_list_recent"})
        if not getattr(config, "browser", None) or not config.browser.enabled:
            hidden.update({"browser_screenshot", "browser_read_page", "browser_read_table",
                           "browser_click", "browser_fill", "browser_evaluate"})
        if not getattr(config, "search", None) or not config.search.enabled:
            hidden.update({"search_knowledge", "ingest_document", "bulk_ingest_knowledge",
                           "list_knowledge", "delete_knowledge"})
        computer = getattr(config, "computer", None)
        if not computer or not computer.enabled or (
            self.computer_available is not None and not self.computer_available()
        ):
            hidden.update({"computer_session", "computer_observe", "computer_act"})
        # generate_image: visible only when native generation is structurally
        # available (Codex provider selected and native generation enabled).
        from ..tools.image.selector import image_tool_available

        if not image_tool_available(config):
            hidden.add("generate_image")
        # analyze_pdf: PyMuPDF lives in the optional `pdf` extra, and no
        # install path used to install extras — so the tool was advertised on
        # every install while its dependency was present on none of them, and
        # calls died with "No module named 'fitz'" (its old name). Structural
        # availability only; the handler still converts a load failure into a
        # clean result, because a module that can be found may still not load
        # its native library.
        if not pdf_library_installed():
            hidden.add("analyze_pdf")
            log.info(
                "analyze_pdf hidden from the tool catalog: PyMuPDF is not "
                "installed. Install the 'pdf' extra to enable it "
                "(pip install '.[pdf]')."
            )
        return hidden

    def invalidate(self) -> None:
        self.cached = None
