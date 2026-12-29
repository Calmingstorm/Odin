"""RFC-004 P0 — tool-parity contract for src/tools/registry.py.

Pins the EXACT ordered tool list, per-tool schema content, TOOL_MAP
semantics, and the get_tool_definitions() cache behavior BEFORE the
registry carve (docs/plans/tools-decomposition-plan.md §4).

ORDER IS BEHAVIOR: get_tool_definitions() feeds the tool catalog, which
feeds prompt assembly — reordering TOOLS changes prompts. The carve must
reproduce this list exactly, so sections are positional slices and their
concatenation is asserted here.

Registry mutability semantics are pinned AS THEY ARE (R1 advisory #3):
TOOL_MAP builds once at import and is NOT rebuilt by cache invalidation;
the defs cache re-reads the live TOOLS list after invalidate. Do not
"fix" either behavior during the carve.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from src.tools import registry
from src.tools.registry import (
    TOOL_MAP,
    TOOLS,
    get_tool_definitions,
    invalidate_tool_defs_cache,
)

# The exact TOOLS order (70 tools). A failure here means
# a tool was added, removed, renamed, or REORDERED — all of which are
# out of scope for RFC-004 and must be deliberate, reviewed changes.
EXPECTED_TOOL_ORDER = [
    "run_command", "run_script", "run_command_multi", "read_file", "apply_patch",
    "purge_messages", "post_file", "generate_file", "schedule_task", "list_schedules",
    "update_schedule", "delete_schedule", "parse_time", "search_history", "memory_manage",
    "search_audit", "create_skill", "edit_skill", "delete_skill", "list_skills",
    "enable_skill", "disable_skill", "install_skill", "export_skill", "skill_status",
    "invoke_skill", "delegate_task", "list_tasks", "cancel_task", "search_knowledge",
    "ingest_document", "bulk_ingest_knowledge", "list_knowledge", "delete_knowledge",
    "browser_screenshot", "browser_read_page", "browser_read_table", "browser_click",
    "browser_fill", "browser_evaluate",
    "web_search", "fetch_url", "set_permission", "analyze_pdf",
    "read_channel", "add_reaction", "create_poll", "manage_process", "manage_list",
    "analyze_image", "analyze_audio", "start_loop", "stop_loop", "list_loops", "spawn_agent",
    "send_to_agent", "list_agents", "kill_agent", "get_agent_results", "wait_for_agents",
    "http_probe", "generate_image", "generate_audio", "audio_library", "validate_action",
    "email_send", "email_search", "email_read", "email_list_recent",
    "get_tool_output",
]

# sha256[:16] of each tool's canonical JSON (sort_keys, compact separators).
# Deep-equality pin: ANY edit to a tool's schema/description flips its hash.
EXPECTED_TOOL_HASHES = {
    "run_command": "1bacb41b648893ec",  # R5: master body; shell sentence is live
    "run_script": "1fae14b001a37232",
    "run_command_multi": "e671605db0c26dd0",  # R5: remove timeout description additions
    "read_file": "627d738ddf708a6d",
    # #655/#657: native Linux/macOS no-replace, Python 3.9 and case-only move support.
    "apply_patch": "62e4d5a6b3f0b13f",  # names Windows hosts too
    "purge_messages": "db35efc321c205b1",
    "post_file": "0d67044a093fdf6c",
    "generate_file": "2f4687a63e985fdd",
    # Updated for the intentionally closed four-field trigger shape (B2).
    "schedule_task": "249d684c8b7b838b",
    "list_schedules": "6f72cb95cee9eb6c",
    # Updated with schedule_task: shared trigger shape, report_format clearing (B2).
    "update_schedule": "267ad1cb794a3eae",
    "delete_schedule": "01e54d37b70471a8",
    # Explicit-zone support changes the user-facing description, not input shape.
    "parse_time": "e6c8eb695950fdbd",
    "search_history": "72aaa6b1024b0fc0",
    "memory_manage": "f7aa460db948c1d5",
    "search_audit": "8d5b6526775ad71f",  # #819: separate event and call limits
    # C1 (#630): full executable skill module contract replaces unshipped template pointer.
    "create_skill": "8f40a7822fdbadd4",
    "edit_skill": "f4553310fb4d0d81",
    "delete_skill": "b9cfb78dd6a38d2a",
    "list_skills": "7be07140d1e6be5e",
    "enable_skill": "3cd7bc0e5785ba0f",
    "disable_skill": "f6183e060f3be137",
    "install_skill": "98be50df8fb83d61",
    "export_skill": "d223c6528f2c88bd",
    "skill_status": "5177be67a7a1ae1e",
    "invoke_skill": "f80a1610b5a49289",
    "delegate_task": "05c99b6f11821d1c",
    "list_tasks": "a81136a21dc48a2b",
    "cancel_task": "aaffe5a4cdfa32e0",
    "search_knowledge": "a83eb80681b6acc1",
    "ingest_document": "14ece56caaf4fcd2",
    "bulk_ingest_knowledge": "db9fc05af1e13cdf",
    "list_knowledge": "4ea7f4f545878fdc",
    "delete_knowledge": "73268085bef06627",
    "browser_screenshot": "89e8d695b035d5f2",
    # C3: per-call bounded selector waits, including schema-filling blank values.
    "browser_read_page": "e805751fdd5198f9",
    "browser_read_table": "ca6a51b54774f3a5",
    "browser_click": "fa534c7c77e2538a",
    "browser_fill": "233777435df1e582",
    "browser_evaluate": "81933b7d092f5bfe",
    "web_search": "387c3cf486568b5d",
    "fetch_url": "625a3b7ce3439eae",
    "set_permission": "c12a0a66bb423d59",
    "analyze_pdf": "80c80987452ee709",
    # Battery fixes 2026-10-21: in a web or API chat it reads the stored conversation.
    "read_channel": "1721a317c2a2f00b",  # #892: a mention or a name works as well
    "add_reaction": "f466eef6573b0166",
    "create_poll": "744c62b6b6145a4e",  # #899: Discord's limit of 32 days
    # Updated 2026-09-06: zero offset selects status; generation:0 starts paging.
    # Bounded-wait campaign: streaming/pipefail invocation guidance only.
    "manage_process": "a66115ac6abcd907",
    "manage_list": "d1691ca24100640f",  # #903: explicit shared_only beside a personal list
    "analyze_image": "8680a337769f8d09",
    "analyze_audio": "ebe04276e7456e58",  # blank optional SHA-256 is omitted
    "start_loop": "67faa086c9b0987f",
    "stop_loop": "d098afff69b3da0a",
    "list_loops": "c811f88df56a3005",
    # Ranked 6.1 Sol option; the upward-reports sentence naming agents' report_to_parent;
    # gpt-6.1-terra ranked between gpt-6.1-sol and gpt-6-sol (2026-10-26);
    # gpt-6.2-astra then gpt-6.2-sol ranked first (2026-11-17);
    # gpt-6.3-astra ranked first; 6.2 Astra no longer "newest", 6.2 Sol reserves
    # "an available Astra" (2026-12-11).
    "spawn_agent": "5aad9498b555bc2c",
    # Parent-control contract: queued acknowledgement and interruptible child waits.
    "send_to_agent": "2a52cd55271a3b46",  # routes interim reports to report_to_parent
    "list_agents": "89bed3253e8298d8",
    "kill_agent": "a09fb31f1e55ef0c",
    "get_agent_results": "4742878b8c825633",
    "wait_for_agents": "0c3332bec54626bf",
    "http_probe": "96d48f83a43142a8",  # B1: wire header records, not arbitrary-key object
    "generate_image": "e9347378f7e4ccbb",
    # OpenAI Sound. The texts were chosen in live runs: did the model pick the tool?
    "generate_audio": "d91ae834aeff7810",  # 12-25: no advice when to use it
    "audio_library": "bd1e4ac8e23a7cfb",
    "validate_action": "30730425312ab5f3",  # #655: describe launchd targets/states
    "email_send": "1282279440e34e6f",
    "email_search": "3a7584b725d1c134",
    "email_read": "dca9d08fd2c418b6",  # #910: HTML mail as text, optional links
    "email_list_recent": "f673907aa8906746",
    # MCP attachment pages: byte offsets/base64 reconstruction, unchanged input schema.
    # 4.19.1: retention is "up to 24 hours"; the oldest go earlier under quota pressure.
    "get_tool_output": "2d3d4579848f8125",
}


def _canonical_hash(tool_def: dict) -> str:
    return hashlib.sha256(
        json.dumps(tool_def, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]


class TestToolParity:
    def test_exact_names_and_order(self):
        actual = [t["name"] for t in TOOLS]
        assert len(actual) == len(EXPECTED_TOOL_ORDER) == 70
        missing = set(EXPECTED_TOOL_ORDER) - set(actual)
        added = set(actual) - set(EXPECTED_TOOL_ORDER)
        assert not missing and not added, (
            f"tool set drifted:\nmissing={sorted(missing)}\nadded={sorted(added)}"
        )
        assert actual == EXPECTED_TOOL_ORDER, "TOOLS ORDER drifted — order is prompt behavior"

    def test_no_duplicate_names(self):
        names = [t["name"] for t in TOOLS]
        assert len(names) == len(set(names))

    def test_schema_deep_equality(self):
        changed = [
            t["name"] for t in TOOLS
            if _canonical_hash(t) != EXPECTED_TOOL_HASHES[t["name"]]
        ]
        assert not changed, f"tool definitions changed content: {changed} — review schema drift"

    def test_tool_map_completeness_and_identity(self):
        assert set(TOOL_MAP) == set(EXPECTED_TOOL_ORDER)
        for t in TOOLS:
            assert TOOL_MAP[t["name"]] is t, "TOOL_MAP values must BE the TOOLS entries"


class TestBackendGatedVisibility:
    """Backend-gated tools must be INVISIBLE to the model when their
    backend isn't configured (tool_catalog.merged_definitions) — otherwise
    the LLM keeps calling tools that can only fail. Previously untested;
    pinned during RFC-004 soak at Aaron's request (2026-07-06).

    Gated groups: the four email tools (need email.enabled), generate_image
    (needs native Codex image generation) and the two sound tools (need a
    ChatGPT login; both states are in tests/test_native_sound.py).
    """

    GATED = {"email_send", "email_search", "email_read", "analyze_audio",
             "email_list_recent", "generate_image", "generate_audio", "audio_library",
             "browser_screenshot", "browser_read_page",
             "browser_read_table", "browser_click", "browser_fill", "browser_evaluate"}

    @staticmethod
    def _dependency_gated() -> set[str]:
        """Tools gated by an installed DEPENDENCY rather than by config.

        analyze_pdf needs PyMuPDF, which lives in the optional `pdf` extra, so
        whether it is visible depends on the environment rather than the Config
        under test. Computing this instead of hardcoding keeps the arithmetic
        below true on a machine with the extra AND on one without — a fixed
        constant would pass locally and fail in CI, or vice versa.
        """
        import importlib.util

        installed = any(importlib.util.find_spec(name) for name in ("pymupdf", "fitz"))
        return set() if installed else {"analyze_pdf"}

    def _catalog_names(self, *, audio_provider=None, logged_in=False, **config_kwargs) -> set[str]:
        from src.config.schema import Config
        from src.discord.client import OdinBot

        bot = OdinBot(
            Config(discord={"token": "pin"}, permissions={"default_tier": "admin"},
                   **config_kwargs)
        )
        bot.tool_catalog.codex_logged_in = lambda: logged_in
        if audio_provider is not None:
            bot.tool_catalog.get_audio_provider = lambda: audio_provider
        return {t["name"] for t in bot.tool_catalog.merged_definitions()}

    def test_unconfigured_backends_are_invisible(self):
        names = self._catalog_names()
        leaked = self.GATED & names
        assert not leaked, f"backend-gated tools visible without config: {sorted(leaked)}"
        dependency_gated = self._dependency_gated()
        assert not (dependency_gated & names), (
            f"tools with a missing dependency are advertised: {sorted(dependency_gated & names)}"
        )
        # exact arithmetic: full registry minus config-gated minus
        # dependency-gated tools
        assert "spawn_agent" not in names  # no available provider: no auto candidates
        assert len(names) == len(EXPECTED_TOOL_ORDER) - len(self.GATED) - len(dependency_gated) - 1

    def test_analyze_pdf_follows_its_dependency(self):
        """analyze_pdf must be advertised exactly when PyMuPDF can be imported.

        It was previously advertised unconditionally while no install path
        installed the `pdf` extra, so every call failed with
        "No module named 'fitz'" (found in the v3.65.0 smoke test).
        """
        visible = "analyze_pdf" in self._catalog_names()
        assert visible is not bool(self._dependency_gated())

    @pytest.mark.usefixtures("audio_worker_available")
    def test_analyze_audio_follows_the_live_codex_route(self):
        assert "analyze_audio" in self._catalog_names(
            audio_provider="codex", logged_in=True, openai_codex={"enabled": True},
        )
        assert "analyze_audio" not in self._catalog_names(
            audio_provider="ollama", logged_in=True, openai_codex={"enabled": True},
        )

    def test_generate_image_follows_codex_auth_not_chat_provider(self):
        native = self._catalog_names(
            logged_in=True,
            openai_codex={"enabled": True},
            llm_provider={"active_provider": "codex"},
            image={"openai": {"enabled": True}},
        )
        non_codex = self._catalog_names(
            logged_in=True,
            openai_codex={"enabled": True},
            llm_provider={"active_provider": "kimi"},
            image={"openai": {"enabled": True}},
        )
        assert "generate_image" in native
        assert "generate_image" in non_codex



class TestRegistryMutabilitySemantics:
    """Current semantics, pinned as-is (R1 advisory #3): TOOL_MAP builds once;
    the defs cache rebuilds from the live TOOLS list on invalidation."""

    def test_tool_map_static_but_defs_cache_rebuilds(self):
        fake = {"name": "zz_parity_probe", "description": "probe", "input_schema": {}}
        invalidate_tool_defs_cache()
        baseline = get_tool_definitions()
        assert all(d["name"] != "zz_parity_probe" for d in baseline)
        TOOLS.append(fake)
        try:
            # TOOL_MAP was built at import — mutation does NOT appear there.
            assert "zz_parity_probe" not in TOOL_MAP
            # Cached defs also unchanged until invalidated…
            assert get_tool_definitions() is baseline
            # …but invalidation re-reads the live TOOLS list.
            invalidate_tool_defs_cache()
            rebuilt = get_tool_definitions()
            assert any(d["name"] == "zz_parity_probe" for d in rebuilt)
        finally:
            TOOLS.remove(fake)
            invalidate_tool_defs_cache()

    def test_defs_cache_identity(self):
        invalidate_tool_defs_cache()
        first = get_tool_definitions()
        assert get_tool_definitions() is first, "cache must return the same object"
        invalidate_tool_defs_cache()
        assert registry._tool_defs_cache is None

    def test_defs_shape_and_schema_identity(self):
        invalidate_tool_defs_cache()
        defs = get_tool_definitions()
        assert [d["name"] for d in defs] == EXPECTED_TOOL_ORDER
        by_name = {t["name"]: t for t in TOOLS}
        for d in defs:
            src = by_name[d["name"]]
            # input_schema passes through by REFERENCE (same object)…
            assert d["input_schema"] is src["input_schema"]
            # …while the description is affordance-decorated from the raw one.
            assert src["description"] in d["description"]
