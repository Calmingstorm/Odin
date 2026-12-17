from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from ..async_utils import to_thread_settled
from ..odin_log import get_logger

if TYPE_CHECKING:
    from ..sessions.manager import Message, Session

# Type alias: async (messages: list[dict], system: str) -> str
TextFn = Callable[[list[dict], str], Awaitable[str]]

log = get_logger("learning")


_ENTRY_TIMESTAMP_FIELDS = ("updated_at", "created_at", "last_used_at")


def _parse_entry_timestamp(value: object) -> datetime | None:
    """Parse a learned-entry timestamp into an aware UTC datetime.

    Legacy stores may contain offset-naive ISO strings. Treat those as UTC —
    the timestamps were always written as UTC — so consumers never mix naive
    values with ``datetime.now(UTC)``. Malformed values return ``None`` rather
    than escaping into expiry/sorting code.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        return None


def _entry_string(entry: dict, field: str) -> str:
    """Return a consumer-safe string for optional or externally loaded data."""
    value = entry.get(field)
    return value if isinstance(value, str) else ""


def _entry_tags(entry: dict) -> list[str]:
    """Return only usable string tags; malformed values can never break joins."""
    value = entry.get("tags")
    if not isinstance(value, list):
        return []
    return [tag for tag in value if isinstance(tag, str)]


def _entry_search_text(entry: dict) -> str:
    """Render the fields used by relevance ranking without trusting their types."""
    return " ".join(
        (
            _entry_string(entry, "content"),
            _entry_string(entry, "topic"),
            " ".join(_entry_tags(entry)),
            _entry_string(entry, "key"),
        )
    )


def _neg_iso(iso: object) -> float:
    """Negative epoch seconds for an ISO timestamp — sorts newest-first when
    used ascending. Missing/unparseable timestamps sort last (oldest)."""
    parsed = _parse_entry_timestamp(iso)
    if parsed is None:
        return 0.0
    try:
        return -parsed.timestamp()
    except (OSError, OverflowError, ValueError):
        return 0.0

# Content length policy. The soft limit is prompt guidance to the LLM; the
# hard limit is enforced at storage time — but never as a silent chop.
# Oversized content is clipped at a sentence boundary, suffixed with
# _TRUNCATION_MARKER, and flagged damaged=True so it can be resummarized
# rather than degrading further through future consolidation cycles.
_SOFT_CONTENT_CHARS = 700
_HARD_CONTENT_CHARS = 1000
_TRUNCATION_MARKER = " [truncated: needs resummary]"
_SENTENCE_TERMINATORS = (".", "!", "?", "…", '"', "'", ")", "]", "`")

# Damaged-entry repair (runs inside _consolidate): at most this many LLM
# resummarization attempts per consolidation cycle, so a large damaged
# backlog can never turn consolidation into a rewrite engine.
_REPAIR_BUDGET = 5
_REPAIR_SYSTEM = (
    "You repair truncated learned-memory entries. "
    "Return only the rewritten lesson text."
)

_LEARNED_SCHEMA_VERSION = 2

# Category-aware expiry: corrections and preferences never auto-expire
# (removed only via supersession); operational/fact entries go stale when
# neither used nor updated within the window.
_CATEGORY_EXPIRY_DAYS: dict[str, int] = {"operational": 180, "fact": 180}

_REFLECTION_HEADER = """\
Extract clear, explicit lessons from this conversation. Return a JSON array.
Each element: {"key": "snake_case_id", "category": "correction|preference|operational|fact",
"content": "ONE lesson, max 700 chars", "topic": "short-project-or-area-slug", "tags": ["optional"]}
Rules:
- Max 5 insights per reflection
- ONE lesson per entry — never combine unrelated lessons into a single entry
- Reuse existing keys when updating a known fact
- Return [] if nothing worth learning
- Categories: correction (user corrected the bot), preference (how user likes things done), operational (system/infra knowledge), fact (general truth)
Anti-hallucination rules:
- ONLY record preferences the user EXPLICITLY stated — never infer unstated preferences
- Never generalize a specific correction into a broad prohibition (e.g. user corrects a refusal to discuss earthquakes → record "do not refuse news requests", NOT "avoid political topics")
- If a user corrects the bot's refusal to do something, the lesson is "do not refuse [specific thing]" — never "avoid [broad topic]"
- Never invent behavioral rules the user did not ask for
- When in doubt, return [] — a missed insight is better than a hallucinated one"""

_CONSOLIDATION_HEADER = """\
Consolidate these learned entries to """


def _clip_content(entry: dict) -> dict:
    """Enforce the hard content limit without silent data loss.

    Content over _HARD_CONTENT_CHARS is clipped at the latest sentence
    boundary, suffixed with an explicit marker, and the entry is flagged
    damaged=True so consolidation leaves it alone until resummarized.
    """
    content = entry.get("content", "")
    if len(content) <= _HARD_CONTENT_CHARS:
        return entry
    limit = _HARD_CONTENT_CHARS - len(_TRUNCATION_MARKER)
    clipped = content[:limit]
    boundary = -1
    for term in _SENTENCE_TERMINATORS:
        boundary = max(boundary, clipped.rfind(term))
    if boundary > limit // 2:
        clipped = clipped[: boundary + 1]
    else:
        last_space = clipped.rfind(" ")
        if last_space > 0:
            clipped = clipped[:last_space]
    entry["content"] = clipped.rstrip() + _TRUNCATION_MARKER
    entry["damaged"] = True
    log.warning(
        "Learned entry %r exceeded %d chars; clipped at sentence boundary and flagged damaged",
        entry.get("key"), _HARD_CONTENT_CHARS,
    )
    return entry


def _looks_chopped(content: str) -> bool:
    """Heuristic for legacy entries damaged by the old silent [:800] chop."""
    stripped = content.rstrip()
    if len(stripped) < 780:
        return False
    return not stripped.endswith(_SENTENCE_TERMINATORS)


def _default_confidence(category: str) -> str:
    """Explicit user signals are high-confidence; inferred lessons are medium."""
    return "high" if category in ("correction", "preference") else "medium"


class AmbiguousLearnedEntryError(ValueError):
    """The requested selector matches more than one stored lesson."""


# Omitted means a legacy key-only lookup. Explicit None selects a shared lesson.
_ANY_OWNER = object()


class ConversationReflector:
    """Reviews conversations after they end and extracts reusable insights."""

    def __init__(
        self,
        learned_path: str,
        *,
        max_entries: int = 150,
        consolidation_target: int = 120,
        injection_token_budget: int = 4000,
        enabled: bool = True,
        enabled_provider: Callable[[], bool] | None = None,
    ) -> None:
        self._path = Path(learned_path)
        self._lock = asyncio.Lock()
        self._max_entries = max_entries
        self._consolidation_target = consolidation_target
        self._injection_token_budget = injection_token_budget
        self._enabled = enabled
        self._enabled_provider = enabled_provider
        self._enabled_state = enabled
        self._policy_generation = 0
        self._text_fn: TextFn | None = None
        self._consolidation_fn: TextFn | None = None
        self._injection_cache: tuple[float, dict] | None = None
        self._use_stamps: dict[tuple[str, str | None], str] = {}

    def is_enabled(self) -> bool:
        """Return the live master switch for automatic learned behavior.

        CRUD deliberately ignores this switch. A failed provider read fails
        closed so learned context cannot leak or publish against operator intent.
        """
        if self._enabled_provider is None:
            return self._enabled_state
        try:
            enabled = bool(self._enabled_provider())
        except Exception:  # noqa: BLE001 — automatic learning must fail closed
            log.warning("Learning enabled-state provider failed; disabling automatic learning")
            enabled = False
        self.observe_enabled_state(enabled)
        return enabled

    def observe_enabled_state(self, enabled: bool) -> None:
        """Publish live policy and advance the ABA-safe disable generation."""
        enabled = bool(enabled)
        if self._enabled_state and not enabled:
            self._policy_generation += 1
        self._enabled_state = enabled
        self._enabled = enabled

    def _policy_token(self) -> int | None:
        return self._policy_generation if self.is_enabled() else None

    def _policy_allows(self, token: int | None) -> bool:
        return token is not None and self.is_enabled() and token == self._policy_generation

    def set_text_fn(self, fn: TextFn) -> None:
        """Register an async callable for LLM text generation.

        The callable signature is ``async (messages, system) -> str``.
        When set, the reflection paths (``_reflect()`` /
        ``reflect_on_operation()``) use this instead of direct API calls.
        """
        self._text_fn = fn

    def set_consolidation_fn(self, fn: TextFn) -> None:
        """Register a distinct async callable for the consolidation paths
        (``_consolidate()`` / ``_repair_damaged()``).

        Same signature as ``set_text_fn``. Kept separate so consolidation and
        reflection can route to different auxiliary tasks (a single shared
        ``_text_fn`` erased that distinction). Falls back to ``_text_fn`` when
        unset, preserving the prior single-callback behavior.
        """
        self._consolidation_fn = fn

    @property
    def _consolidation_text_fn(self) -> TextFn | None:
        """The callable the consolidation paths use — the dedicated
        consolidation fn when set, else the reflection ``_text_fn``."""
        return self._consolidation_fn or self._text_fn

    def _empty_store(self) -> dict:
        return {
            "version": _LEARNED_SCHEMA_VERSION,
            "last_reflection": None,
            "entries": [],
        }

    @staticmethod
    def _validate_learned_shape(data: dict) -> None:
        """Full nested-shape check run inside json_store's backup boundary, so
        NOTHING malformed reaches _migrate (which compares ``version`` and does
        ``entry.get(...)``) or the injection/prompt formatting (which indexes
        ``entry["category"]``) outside the safe boundary. A non-int version, a
        non-list entries, a non-object entry, or an entry missing its string
        ``key`` / ``category`` / ``content`` is corruption — backed up, degraded
        on reads, refused on writes. Valid legacy v1 entries (which carry those
        three fields) still migrate."""
        from ..json_store import StoreCorruptError

        version = data.get("version", 1)
        if not isinstance(version, int) or isinstance(version, bool):
            raise StoreCorruptError(
                f"learned.json 'version' must be an int (got {type(version).__name__})"
            )
        entries = data.get("entries", [])
        if not isinstance(entries, list):
            raise StoreCorruptError("learned.json 'entries' is not a list")
        for e in entries:
            if not isinstance(e, dict):
                raise StoreCorruptError(
                    f"learned.json contains a non-object entry ({type(e).__name__})"
                )
            for field in ("key", "category", "content"):
                if not isinstance(e.get(field), str):
                    raise StoreCorruptError(
                        f"learned.json entry has a missing/invalid {field!r} field"
                    )
            # Optional consumer-facing fields are strict when PRESENT. In
            # particular, explicit null is data, not absence: ``tags: null``
            # used to escape validation and crash both relevance joins.
            if "topic" in e and not isinstance(e["topic"], str):
                raise StoreCorruptError("learned.json entry 'topic' is not a string")
            if "tags" in e:
                tags = e["tags"]
                if not isinstance(tags, list) or not all(
                    isinstance(tag, str) for tag in tags
                ):
                    raise StoreCorruptError(
                        "learned.json entry 'tags' is not a list of strings"
                    )
            for field in _ENTRY_TIMESTAMP_FIELDS:
                if field not in e:
                    continue
                if not isinstance(e[field], str):
                    raise StoreCorruptError(
                        f"learned.json entry {field!r} is not a string"
                    )
                if _parse_entry_timestamp(e[field]) is None:
                    raise StoreCorruptError(
                        f"learned.json entry {field!r} is not a valid ISO timestamp"
                    )

    @staticmethod
    def _normalize_learned_data(data: dict) -> dict:
        """Normalize valid loaded timestamps before any consumer sees them.

        Validation remains fail-closed for malformed data. This second layer
        handles valid legacy offset-naive timestamps and makes every consumer
        receive an aware UTC value, even before a later mutation persists it.
        """
        entries = data.get("entries", [])
        if not isinstance(entries, list):
            return data
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for field in _ENTRY_TIMESTAMP_FIELDS:
                if field not in entry:
                    continue
                parsed = _parse_entry_timestamp(entry[field])
                if parsed is not None:
                    entry[field] = parsed.isoformat()
        return data

    def _load(self) -> dict:
        """READ path — corruption (top-level OR nested) degrades to an empty
        store (never raises) so prompt injection and WebUI reads can't be taken
        down by a damaged file. A corrupt copy is preserved by load_json_store."""
        from ..json_store import load_json_store_safe

        data, ok = load_json_store_safe(
            self._path, container=dict, what="learned.json",
            validate=self._validate_learned_shape,
        )
        if not ok or not data:
            return self._empty_store()
        return self._migrate(self._normalize_learned_data(data))

    def _load_for_write(self) -> dict:
        """MUTATION path — raises ``StoreCorruptError`` on a damaged file
        (top-level OR nested) so the caller REFUSES to overwrite. A silent
        empty-and-save here would wipe the entire learned corpus."""
        from ..json_store import load_json_store

        data = load_json_store(
            self._path, container=dict, validate=self._validate_learned_shape
        )
        if not data:
            return self._empty_store()
        return self._migrate(self._normalize_learned_data(data))

    def _migrate(self, data: dict) -> dict:
        """One-time v1→v2 migration: flag legacy chop damage, backfill metadata.

        Idempotent — guarded by the stored schema version. Entries silently
        truncated by the old [:800] policy are detected heuristically (long
        content not ending at a sentence boundary), marked damaged, and given
        an explicit truncation marker so the loss is visible and they are
        excluded from further consolidation until resummarized.
        """
        if data.get("version", 1) >= _LEARNED_SCHEMA_VERSION:
            return data
        damaged_count = 0
        for entry in data.get("entries", []):
            content = entry.get("content", "")
            if not entry.get("damaged") and _looks_chopped(content):
                entry["content"] = content.rstrip() + _TRUNCATION_MARKER
                entry["damaged"] = True
                damaged_count += 1
            entry.setdefault("confidence", _default_confidence(entry.get("category", "")))
            entry.setdefault("source", {"created_by": "legacy"})
        data["version"] = _LEARNED_SCHEMA_VERSION
        try:
            self._save(data)
        except OSError as e:
            log.error("Failed to persist learned.json migration: %s", e)
        log.info(
            "Migrated learned.json to schema v%d (%d entries, %d flagged damaged)",
            _LEARNED_SCHEMA_VERSION, len(data.get("entries", [])), damaged_count,
        )
        return data

    def _save(self, data: dict) -> None:
        # Every write funnels through the same full schema check. Callers may
        # build entries in memory without going through the disk loader; never
        # let one malformed result poison a store that the next read rejects.
        self._validate_learned_shape(data)
        self._normalize_learned_data(data)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic temp+replace — a crash mid-write must never corrupt the
        # learned store (the whole point of this subsystem is integrity).
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(self._path)

    def get_all_entries(self) -> list[dict]:
        return self._load().get("entries", [])

    def get_metadata(self) -> dict:
        data = self._load()
        return {
            "count": len(data.get("entries", [])),
            "last_reflection": data.get("last_reflection"),
            "version": data.get("version", 1),
        }

    def _entry_index(self, entries: list[dict], key: str, user_id: object) -> int | None:
        match = None
        for index, entry in enumerate(entries):
            entry_key, owner = self._entry_identity(entry)
            if entry_key != key or (user_id is not _ANY_OWNER and owner != user_id):
                continue
            if match is not None:
                raise AmbiguousLearnedEntryError("entry is ambiguous; specify a unique key and owner")
            match = index
        return match

    def delete_entry(self, key: str, *, user_id: object = _ANY_OWNER) -> bool:
        """Synchronous delete. Prefer delete_entry_async from async callers —
        without the lock a delete racing an in-flight reflection is undone when
        the reflection writes back its pre-delete snapshot."""
        from ..json_store import StoreCorruptError

        try:
            data = self._load_for_write()
        except StoreCorruptError as exc:
            log.error("Refusing to delete from learned.json (corrupt; backup preserved): %s", exc)
            return False
        entries = data.get("entries", [])
        index = self._entry_index(entries, key, user_id)
        if index is None:
            return False
        del entries[index]
        self._save(data)
        return True

    async def delete_entry_async(self, key: str, *, user_id: object = _ANY_OWNER) -> bool:
        """Delete an entry under the reflection lock, so it can't be resurrected
        by a concurrent reflection/consolidation writing a stale snapshot."""
        async with self._lock:
            result = await to_thread_settled(self.delete_entry, key, user_id=user_id)
        self.invalidate_cache()
        return result

    def update_entry(
        self, key: str, content: str | None = None, category: str | None = None,
        *, user_id: object = _ANY_OWNER,
    ) -> dict | None:
        """Synchronous update. Prefer update_entry_async from async callers."""
        from ..json_store import StoreCorruptError

        if content is None and category is None:
            return None
        if content is not None and not isinstance(content, str):
            return None
        if category is not None and not isinstance(category, str):
            return None

        try:
            data = self._load_for_write()
        except StoreCorruptError as exc:
            log.error("Refusing to update learned.json (corrupt; backup preserved): %s", exc)
            return None
        entries = data.get("entries", [])
        index = self._entry_index(entries, key, user_id)
        if index is None:
            return None
        entry = entries[index]
        if content is not None:
            entry["content"] = content
        if category is not None:
            entry["category"] = category
        entry["updated_at"] = datetime.now(UTC).isoformat()
        # Enforce the full schema on the RESULT before persisting, so no
        # caller (e.g. the update API) can write a document the read path
        # would then reject and degrade the whole corpus over.
        try:
            self._validate_learned_shape(data)
        except StoreCorruptError:
            log.warning("Refusing learned update for %r — result malformed", key)
            return None
        self._save(data)
        return entry

    async def update_entry_async(
        self, key: str, content: str | None = None, category: str | None = None,
        *, user_id: object = _ANY_OWNER,
    ) -> dict | None:
        """Update an entry under the reflection lock (see delete_entry_async)."""
        async with self._lock:
            result = await to_thread_settled(self.update_entry, key, content, category, user_id=user_id)
        self.invalidate_cache()
        return result

    # Injection selection caps, applied only when the corpus exceeds the
    # token budget. Corrections and the requester's preferences are pinned;
    # operational/fact entries compete on relevance to the current query.
    _PIN_CORRECTIONS_CAP = 30
    _PIN_PREFERENCES_CAP = 25
    _OPERATIONAL_TOP_K = 12
    _FACTS_TOP_K = 5

    def _read_for_injection(self) -> dict:
        """mtime-cached read for the hot injection path.

        Write paths always use _load() directly for fresh data; this cache
        only avoids re-parsing the file on every message.
        """
        try:
            mtime = self._path.stat().st_mtime
        except OSError:
            mtime = 0.0
        cached = getattr(self, "_injection_cache", None)
        if cached and cached[0] == mtime:
            return cached[1]
        data = self._load()
        self._injection_cache = (mtime, data)
        return data

    def invalidate_cache(self) -> None:
        self._injection_cache = None

    def get_prompt_section(
        self, user_id: str | None = None, query: str | None = None,
        trace=None,
    ) -> str:
        """Format learned entries for injection into the system prompt.

        Scope: global entries plus entries tagged for *user_id*; other
        users' entries are excluded.

        Selection: when the whole scoped corpus fits the injection token
        budget, ALL of it is included — relevance gating only engages when
        the corpus outgrows the budget. Gated selection pins corrections
        and the requester's preferences, then fills with the operational
        and fact entries most relevant to *query*.
        """
        if not self.is_enabled():
            return ""

        from ..relevance import rank as relevance_rank

        data = self._read_for_injection()
        entries = data.get("entries", [])
        if not entries:
            return ""
        filtered = []
        for e in entries:
            entry_uid = e.get("user_id")
            if entry_uid is None:
                # Global entry — always include
                filtered.append(e)
            elif user_id and entry_uid == user_id:
                # Entry belongs to the requesting user
                filtered.append(e)
            # else: entry belongs to another user — skip
        if not filtered:
            return ""

        def fmt(e: dict) -> str:
            return f"- [{e['category']}] {e['content']}"

        corrections_available = [
            e["key"] for e in filtered if e["category"] == "correction"
        ]
        total_tokens = sum(len(fmt(e)) for e in filtered) // 4
        if total_tokens <= self._injection_token_budget or not query:
            selected = filtered
            selection_mode = "include_all"
            gated_records: list[dict] = []
            # If we're over budget (e.g. a query-less caller with a big
            # corpus), the trim order is priority then recency.
            priority_order = sorted(
                filtered,
                key=lambda e: (
                    self._INJECTION_PRIORITY.get(e.get("category", ""), 4),
                    _neg_iso(e.get("updated_at", "")),
                ),
            )
        else:
            def entry_text(e: dict) -> str:
                return _entry_search_text(e)

            corrections = [e for e in filtered if e["category"] == "correction"]
            corrections = corrections[-self._PIN_CORRECTIONS_CAP:]
            preferences = [e for e in filtered if e["category"] == "preference"]
            preferences = preferences[-self._PIN_PREFERENCES_CAP:]
            operational = relevance_rank(
                query,
                [e for e in filtered if e["category"] == "operational"],
                entry_text, top_k=self._OPERATIONAL_TOP_K,
            )
            facts = relevance_rank(
                query,
                [e for e in filtered if e["category"] == "fact"],
                entry_text, top_k=self._FACTS_TOP_K,
            )
            # Preserve original corpus order for stable prompts
            chosen = {id(e) for e in (*corrections, *preferences, *operational, *facts)}
            selected = [e for e in filtered if id(e) in chosen]
            # Budget-trim order keeps the relevance ranking already computed:
            # corrections, preferences, then operational/facts most relevant to
            # the query. This is why the enforcement can't just re-sort by
            # recency — it would drop the most relevant operational entry.
            priority_order = [*corrections, *preferences, *operational, *facts]
            selection_mode = "gated"
            gated_records = []
            if trace is not None:
                pin_capped = {id(e) for e in filtered
                              if e["category"] in ("correction", "preference")} - chosen
                for e in filtered:
                    if id(e) in chosen:
                        continue
                    reason = "pin_cap" if id(e) in pin_capped else "low_relevance"
                    gated_records.append({"key": trace.key(e["key"]), "reason": reason})
            log.debug(
                "Learned injection gated: %d/%d entries selected",
                len(selected), len(filtered),
            )

        # Hard token cap. Two paths could previously blow the nominal budget:
        # a query-less caller took the include-all branch regardless of size,
        # and the gated branch unioned up to 72 fixed top-K entries without a
        # token re-check. Enforce the cap on the final selection either way,
        # trimming along priority_order (lowest priority/relevance first).
        selected = self._enforce_injection_budget(selected, priority_order)

        self._note_used(selected)
        lines = [fmt(e) for e in selected]
        section_text = "## Learned Context\n" + "\n".join(lines)
        if trace is not None:
            injected_correction_keys = [
                e["key"] for e in selected if e["category"] == "correction"
            ]
            trace.learned(
                available=len(filtered),
                injected_keys=[trace.key(e["key"]) for e in selected],
                pinned_available=[trace.key(k) for k in corrections_available],
                pinned_injected=[trace.key(k) for k in injected_correction_keys],
                gated_out=gated_records,
                tokens=len(section_text) // 4,
                mode=selection_mode,
            )
        return section_text

    # Priority order for trimming when the selection exceeds the token budget.
    _INJECTION_PRIORITY = {"correction": 0, "preference": 1, "operational": 2, "fact": 3}

    def _enforce_injection_budget(
        self, selected: list[dict], priority_order: list[dict],
    ) -> list[dict]:
        """Trim *selected* to the injection token budget.

        *priority_order* lists the same entries from most to least important
        (corrections, preferences, then relevance-ranked operational/facts).
        We keep the longest prefix of that order which fits the budget — but
        always at least one entry, so a non-empty corpus never injects nothing.
        The kept entries are returned in *selected*'s (corpus) order for
        stable prompts."""
        def cost(e: dict) -> int:
            return len(f"- [{e.get('category', '')}] {e.get('content', '')}") // 4

        if sum(cost(e) for e in selected) <= self._injection_token_budget:
            return selected

        kept: set[int] = set()
        running = 0
        for e in priority_order:
            c = cost(e)
            if running + c > self._injection_token_budget and kept:
                break  # keep the first entry even if it alone exceeds budget
            running += c
            kept.add(id(e))
        return [e for e in selected if id(e) in kept]

    _REFLECTION_CONTEXT_TOP_K = 30

    @staticmethod
    def _relevant_existing_text(entries: list[dict], context_text: str) -> str:
        """Render the existing entries most relevant to *context_text* for a
        reflection prompt. Embedding the whole corpus made every reflection
        pay for (and be biased by) all stored knowledge; the model only
        needs nearby entries to reuse keys and avoid duplicates."""
        if not entries:
            return "(none)"
        if len(entries) > ConversationReflector._REFLECTION_CONTEXT_TOP_K:
            from ..relevance import rank as relevance_rank
            ranked = relevance_rank(
                context_text, entries,
                _entry_search_text,
                top_k=ConversationReflector._REFLECTION_CONTEXT_TOP_K,
            )
            chosen = {id(e) for e in ranked}
            entries = [e for e in entries if id(e) in chosen]
        return "\n".join(
            f"- [{_entry_string(e, 'category')}] {_entry_string(e, 'key')}: "
            f"{_entry_string(e, 'content')}"
            for e in entries
        )

    def _note_used(self, entries: list[dict]) -> None:
        """Record injection usage in memory; persisted opportunistically by
        the next locked write (merge/consolidation). last_used_at only feeds
        the 180-day staleness window, so eventual persistence is fine."""
        now = datetime.now(UTC).isoformat(timespec="seconds")
        for e in entries:
            self._use_stamps[self._entry_identity(e)] = now

    def _apply_use_stamps(self, entries: list[dict]) -> None:
        """Fold pending in-memory usage stamps into entries (call under lock)."""
        if not self._use_stamps:
            return
        for e in entries:
            stamp = self._use_stamps.get(self._entry_identity(e))
            if stamp:
                e["last_used_at"] = stamp
        self._use_stamps.clear()

    async def reflect_on_operation(
        self,
        user_request: str,
        tools_used: list[str],
        tool_details: list[dict],
        final_response: str,
        is_error: bool = False,
        user_id: str | None = None,
    ) -> None:
        """Post-operation reflection using structured tool call data.

        Runs after a tool loop completes. Extracts durable operational
        lessons from what actually happened — tool calls, results, errors,
        and the final response — rather than raw conversation text.
        """
        policy_token = self._policy_token()
        if policy_token is None or not self._text_fn:
            return
        if not tools_used:
            return

        detail_lines = []
        for d in tool_details[:15]:
            tool = d.get("tool", "?")
            inp = d.get("input", "")
            result = d.get("result", "")
            if isinstance(inp, dict):
                inp = json.dumps(inp)
            inp_preview = str(inp)[:120]
            result_preview = str(result)[:120]
            status = "ERROR" if d.get("error") else "OK"
            detail_lines.append(f"  {tool}({inp_preview}) → {status}: {result_preview}")

        operation_summary = (
            f"User request: {user_request[:300]}\n"
            f"Tools used: {', '.join(tools_used[:20])}\n"
            f"Outcome: {'ERROR' if is_error else 'SUCCESS'}\n"
            f"Tool call details:\n" + "\n".join(detail_lines) + "\n"
            f"Final response: {final_response[:500]}"
        )

        existing = self._load().get("entries", [])
        visible = [e for e in existing if e.get("user_id") in (None, user_id)]
        existing_text = self._relevant_existing_text(visible, operation_summary)

        prompt = (
            "Review this completed operation and extract ONLY durable operational "
            "lessons worth remembering for future similar tasks. Focus on:\n"
            "- Corrections the results revealed (wrong assumptions, unexpected behavior)\n"
            "- Operational facts discovered (API formats, file locations, tool quirks)\n"
            "- What worked well that should be repeated\n"
            "- What failed and why\n\n"
            "Do NOT record:\n"
            "- Ephemeral task details (file paths in /tmp, one-time actions)\n"
            "- Things already known (check existing entries below)\n"
            "- Generic knowledge the bot already has\n\n"
            "Return a JSON array. Each entry: {\"key\": \"snake_case_id\", "
            "\"category\": \"correction|operational|preference\", "
            "\"content\": \"ONE concise lesson, max 700 chars\", "
            "\"topic\": \"short-project-or-area-slug\", \"tags\": [\"optional\"]}\n"
            "ONE lesson per entry — never combine unrelated lessons.\n"
            "Return [] if nothing worth remembering.\n\n"
            "Currently known:\n" + existing_text + "\n\n"
            "Operation:\n" + operation_summary
        )

        user_ids = [user_id] if user_id else []
        try:
            raw = await self._text_fn(
                [{"role": "user", "content": prompt}],
                "You extract operational lessons from tool execution results. "
                "Only record what the operation actually revealed. Return valid JSON.",
            )
            new_entries = self._parse_entries(raw.strip())
            if not new_entries:
                return
            if not self._policy_allows(policy_token):
                return

            new_entries = self._attribute_personal_entries(new_entries, user_ids)
            if not new_entries:
                return
            for entry in new_entries:
                entry.setdefault("source", {"created_by": "operation"})

            async with self._lock:
                from ..json_store import StoreCorruptError

                if not self._policy_allows(policy_token):
                    return
                try:
                    data = await to_thread_settled(self._load_for_write)
                except StoreCorruptError as exc:
                    log.error(
                        "Skipping reflection merge — learned.json corrupt "
                        "(backup preserved): %s", exc,
                    )
                    return
                if not self._policy_allows(policy_token):
                    return
                existing = data.get("entries", [])
                self._apply_use_stamps(existing)
                merged = self._merge_entries(existing, new_entries)
                if len(merged) > self._max_entries:
                    merged = await self._consolidate(merged, policy_token=policy_token)
                if not self._policy_allows(policy_token):
                    return
                data["entries"] = merged
                data["last_reflection"] = datetime.now(UTC).isoformat()
                # Keep the final live check and atomic replace contiguous. A
                # queued worker could otherwise publish after a live disable.
                self._save(data)
                self.invalidate_cache()
                log.info("Operational reflection: %d new entries merged", len(new_entries))
        except Exception as e:
            log.error("Operational reflection failed: %s", e)

    async def reflect_on_session(
        self, session: Session, *, user_id: str | None = None,
        user_ids: list[str] | None = None,
    ) -> None:
        """Full reflection on a completed session."""
        policy_token = self._policy_token()
        if policy_token is None:
            return
        messages = session.messages
        if len(messages) < 3:
            return

        # Prefer explicit user_ids list; fall back to legacy single user_id
        effective_ids = user_ids if user_ids is not None else ([user_id] if user_id else [])
        conversation = self._format_conversation(messages, session.summary)
        await self._reflect(
            conversation, full=True, user_ids=effective_ids, policy_token=policy_token
        )

    async def reflect_on_compacted(
        self, messages: list[Message], summary: str,
        *, user_id: str | None = None,
        user_ids: list[str] | None = None,
    ) -> None:
        """Lighter reflection on messages about to be discarded during compaction."""
        policy_token = self._policy_token()
        if policy_token is None:
            return
        if len(messages) < 5:
            return

        effective_ids = user_ids if user_ids is not None else ([user_id] if user_id else [])
        conversation = self._format_conversation(messages, summary)
        await self._reflect(
            conversation, full=False, user_ids=effective_ids, policy_token=policy_token
        )

    def _format_conversation(
        self, messages: list[Message], summary: str = "",
    ) -> str:
        parts = []
        if summary:
            parts.append(f"[Summary of earlier conversation]: {summary[:500]}")
        for m in messages:
            uid = getattr(m, "user_id", None)
            if uid:
                parts.append(f"{m.role} [user_id={uid}]: {m.content[:500]}")
            else:
                parts.append(f"{m.role}: {m.content[:500]}")
        return "\n".join(parts)

    async def _reflect(
        self, conversation: str, *, full: bool,
        user_ids: list[str] | None = None,
        policy_token: int | None = None,
    ) -> None:
        if policy_token is None:
            policy_token = self._policy_token()
        if not self._policy_allows(policy_token):
            return
        async with self._lock:
            if not self._policy_allows(policy_token):
                return
            from ..json_store import StoreCorruptError

            try:
                data = await to_thread_settled(self._load_for_write)
            except StoreCorruptError as exc:
                log.error(
                    "Skipping reflection — learned.json corrupt (backup preserved): %s", exc
                )
                return
            if not self._policy_allows(policy_token):
                return
            existing = data.get("entries", [])

            visible = [e for e in existing if e.get("user_id") is None
                       or e.get("user_id") in (user_ids or [])]
            existing_text = self._relevant_existing_text(visible, conversation)

            # When multiple users participated, instruct the LLM to attribute entries
            user_hint = ""
            if user_ids and len(user_ids) > 1:
                user_hint = (
                    "\nMultiple users participated. For preference/correction entries, "
                    "include a \"user_id\" field with the user's ID from the conversation. "
                    "Participant IDs: " + ", ".join(user_ids) + "\n"
                )

            prompt = (
                _REFLECTION_HEADER + user_hint
                + "\n\nCurrently known:\n" + existing_text
                + "\n\nConversation:\n" + conversation
            )

            system_instruction = (
                "You extract explicit lessons from conversations. "
                "Only record what the user clearly stated or corrected. "
                "Never infer unstated preferences. Return only valid JSON."
            )

            try:
                if not self._text_fn:
                    log.warning("No text completion backend configured for reflection")
                    return
                raw_text = await self._text_fn(
                    [{"role": "user", "content": prompt}],
                    system_instruction,
                )
            except Exception as e:
                log.error("Reflection API call failed: %s", e)
                return

            if not self._policy_allows(policy_token):
                return
            raw = raw_text.strip()
            new_entries = self._parse_entries(raw)
            if not new_entries:
                log.debug("Reflection produced no new insights")
                return

            # If not full reflection, only keep corrections and operational
            if not full:
                new_entries = [
                    e for e in new_entries
                    if e["category"] in ("correction", "operational")
                ]
                if not new_entries:
                    return

            new_entries = self._attribute_personal_entries(new_entries, user_ids or [])
            if not new_entries:
                return
            for entry in new_entries:
                entry.setdefault("source", {"created_by": "reflection"})

            self._apply_use_stamps(existing)
            merged = self._merge_entries(existing, new_entries)

            # Consolidate if over limit
            if len(merged) > self._max_entries:
                merged = await self._consolidate(merged, policy_token=policy_token)

            if not self._policy_allows(policy_token):
                return
            data["entries"] = merged
            data["last_reflection"] = datetime.now(UTC).isoformat(timespec="seconds")
            # No await between the final enabled check and atomic publication.
            self._save(data)
            self.invalidate_cache()
            log.info(
                "Reflection complete: %d new insights, %d total entries",
                len(new_entries), len(merged),
            )

    @staticmethod
    def _attribute_personal_entries(entries: list[dict], user_ids: list[str]) -> list[dict]:
        """Generated personal lessons require a known participant, never global fallback.

        Explicit operator writes and existing global facts do not pass this gate.
        """
        participants = {uid for uid in user_ids if isinstance(uid, str) and uid.strip()}
        single_user = next(iter(participants)) if len(participants) == 1 else None
        accepted = []
        for entry in entries:
            if entry["category"] in ("preference", "correction"):
                uid = entry.get("user_id", single_user)
                if uid not in participants:
                    log.warning("Dropped personal lesson with uncertain participant attribution")
                    continue
                entry["user_id"] = uid
            accepted.append(entry)
        return accepted

    @staticmethod
    def _entry_identity(entry: dict) -> tuple[str, str | None]:
        """A lesson key is local to its owner; None is the explicit shared scope."""
        return entry.get("key", ""), entry.get("user_id")

    @staticmethod
    def _merge_entries(existing: list[dict], new_entries: list[dict]) -> list[dict]:
        now = datetime.now(UTC).isoformat(timespec="seconds")
        by_key = {ConversationReflector._entry_identity(e): e for e in existing}
        for entry in new_entries:
            identity = ConversationReflector._entry_identity(entry)
            _clip_content(entry)
            entry.setdefault("confidence", _default_confidence(entry.get("category", "")))
            # A new entry may explicitly supersede older ones — remove them,
            # keeping the list on the new entry for provenance.
            for superseded_key in entry.get("supersedes", []):
                superseded = (superseded_key, identity[1])
                if superseded in by_key and superseded != identity:
                    by_key.pop(superseded)
                    log.info(
                        "Learned entry %r superseded by %r", superseded_key, entry["key"],
                    )
            if identity in by_key:
                current = by_key[identity]
                current["content"] = entry["content"]
                current["category"] = entry["category"]
                current["updated_at"] = now
                # Fresh full-length content repairs a previously damaged entry
                if entry.get("damaged"):
                    current["damaged"] = True
                else:
                    current.pop("damaged", None)
                for field in ("user_id", "topic", "tags", "confidence", "source", "supersedes"):
                    if field in entry:
                        current[field] = entry[field]
            else:
                entry["created_at"] = now
                entry["updated_at"] = now
                by_key[identity] = entry
        return list(by_key.values())

    def _expire_entries(self, entries: list[dict]) -> list[dict]:
        """Category-aware expiry.

        Corrections and preferences never auto-expire (only supersession
        removes them). Operational and fact entries go stale when neither
        used nor updated within their _CATEGORY_EXPIRY_DAYS window.
        """
        now = datetime.now(UTC)
        kept = []
        expired = 0
        for e in entries:
            days = _CATEGORY_EXPIRY_DAYS.get(e.get("category", ""))
            if days is None:
                kept.append(e)
                continue
            activity = [parsed for field in _ENTRY_TIMESTAMP_FIELDS
                        if (parsed := _parse_entry_timestamp(e.get(field))) is not None]
            if not activity:
                kept.append(e)
                continue
            ref_dt = max(activity)
            try:
                is_recent = now - ref_dt <= timedelta(days=days)
            except (TypeError, ValueError, OverflowError):
                # Defense in depth for direct/in-memory callers. Disk-backed
                # entries are validated and normalized before reaching here.
                kept.append(e)
                continue
            if is_recent:
                kept.append(e)
            else:
                expired += 1
        if expired:
            log.info("Reflector: expired %d stale operational/fact entries", expired)
        return kept

    @staticmethod
    def _compact_for_prompt(entries: list[dict]) -> str:
        """Serialize entries with only the fields the LLM needs for consolidation.

        Strips timestamps, source, last_used_at, and other metadata that
        bloats the prompt without helping the LLM make merge/drop decisions.
        """
        compact = []
        for e in entries:
            item: dict = {
                "key": e.get("key", ""),
                "category": e.get("category", ""),
                "content": e.get("content", ""),
            }
            if e.get("topic"):
                item["topic"] = e["topic"]
            if e.get("tags"):
                item["tags"] = e["tags"]
            if e.get("confidence"):
                item["confidence"] = e["confidence"]
            if e.get("user_id"):
                item["user_id"] = e["user_id"]
            compact.append(item)
        return json.dumps(compact, indent=2)

    async def _repair_damaged(
        self, damaged: list[dict], *, policy_token: int | None = None,
    ) -> tuple[list[dict], list[dict]]:
        """Resummarize clipped entries so the damage quarantine isn't permanent.

        Attempts up to ``_REPAIR_BUDGET`` entries per cycle. A successful
        repair replaces the content (truncation marker gone, ``damaged`` flag
        cleared) so the entry rejoins the consolidation candidate pool. On
        ANY failure — no backend, LLM error, rejected output, budget spent —
        the original entry object passes through untouched, in order:
        byte-for-byte the pre-repair passthrough behavior. Only ``content``
        and the ``damaged`` flag are ever modified; repair is maintenance,
        not evidence of reuse, so timestamps and expiry semantics stay as-is.
        """
        if policy_token is None:
            policy_token = self._policy_token()
        if (
            not self._policy_allows(policy_token)
            or not damaged
            or not self._consolidation_text_fn
        ):
            return [], damaged
        repaired: list[dict] = []
        still_damaged: list[dict] = []
        attempted = 0
        for entry in damaged:
            if not self._policy_allows(policy_token):
                still_damaged.extend(damaged[attempted:])
                break
            if attempted >= _REPAIR_BUDGET:
                still_damaged.append(entry)
                continue
            attempted += 1
            lesson = entry.get("content", "").replace(_TRUNCATION_MARKER, "").strip()
            prompt = (
                "This learned-memory lesson was truncated mid-thought. "
                "Rewrite it as a complete, self-contained version.\n"
                "STRICT RULES:\n"
                "- Rewrite only the given lesson; do not infer missing details.\n"
                "- Do not add examples, causes, or context that are not present.\n"
                f"- Keep it under {_SOFT_CONTENT_CHARS} characters.\n"
                "- End with a complete sentence.\n"
                "- Return only the rewritten lesson text — no JSON, no quotes, "
                "no commentary.\n\n"
                "Lesson:\n" + lesson
            )
            try:
                raw = await self._consolidation_text_fn(
                    [{"role": "user", "content": prompt}], _REPAIR_SYSTEM
                )
            except Exception as exc:
                log.warning(
                    "Damaged-entry repair errored for %r: %s", entry.get("key"), exc
                )
                still_damaged.append(entry)
                continue
            if not self._policy_allows(policy_token):
                still_damaged.append(entry)
                still_damaged.extend(damaged[attempted:])
                break
            result = (raw or "").strip()
            if not self._repair_output_ok(result):
                log.warning(
                    "Damaged-entry repair rejected for %r (%d chars)",
                    entry.get("key"), len(result),
                )
                still_damaged.append(entry)
                continue
            entry["content"] = result
            entry.pop("damaged", None)
            repaired.append(entry)
        if repaired or still_damaged:
            log.info(
                "Damaged-entry repair: %d repaired, %d still damaged (%d attempted)",
                len(repaired), len(still_damaged), attempted,
            )
        return repaired, still_damaged

    @staticmethod
    def _repair_output_ok(result: str) -> bool:
        """Validation gauntlet for repair output — reject anything suspect.

        Wrapper-shaped output is rejected by its leading character: JSON
        (``[``/``{``), quoted strings (``"``/``'``), and code fences
        (backtick) would all sail past the sentence-boundary heuristic —
        ``]``, ``}``, ``"``, ``'``, and the backtick are every one of them
        in _SENTENCE_TERMINATORS — and replace a lesson with wrapped noise.
        Reject, don't sanitize: a rejected entry stays damaged and gets
        another attempt next cycle.
        """
        if not result or result[0] in "[{\"'`":
            return False
        if _TRUNCATION_MARKER.strip() in result:
            return False
        if len(result) > _HARD_CONTENT_CHARS or _looks_chopped(result):
            return False
        probe = {"content": result}
        _clip_content(probe)
        return not probe.get("damaged")

    async def _consolidate(
        self, entries: list[dict], *, policy_token: int | None = None,
    ) -> list[dict]:
        """Ask the LLM to merge same-topic duplicates down to the target.

        Damaged entries are first offered repair (``_repair_damaged``);
        successful repairs rejoin the candidate pool and give their slots
        back. Entries still damaged pass through unmerged — consolidating
        already clipped text compounds the damage. Unrelated topics are
        never packed together to hit the target count; dropping low-value
        entries is the sanctioned way to shrink.
        """
        if policy_token is None:
            policy_token = self._policy_token()
        if not self._policy_allows(policy_token):
            return entries

        import time as _time
        t0 = _time.monotonic()

        entries = self._expire_entries(entries)
        if not entries:
            return []

        damaged = [e for e in entries if e.get("damaged")]
        candidates = [e for e in entries if not e.get("damaged")]

        # Repair-then-consolidate: the target math below deliberately uses
        # the REMAINING damaged count, so every successful repair reclaims
        # its consolidation slot immediately.
        repaired, damaged = await self._repair_damaged(damaged, policy_token=policy_token)
        if not self._policy_allows(policy_token):
            return entries
        candidates.extend(repaired)
        if not candidates:
            return damaged

        target = max(1, self._consolidation_target - len(damaged))

        if len(candidates) <= target:
            log.info(
                "Consolidation skipped: %d candidates already within target %d (+%d damaged)",
                len(candidates), target, len(damaged),
            )
            return candidates + damaged

        entries_text = self._compact_for_prompt(candidates)
        prompt_chars = len(entries_text)
        prompt = (
            _CONSOLIDATION_HEADER + str(target)
            + " or fewer.\nSTRICT RULES:\n"
            "- Merge ONLY entries that cover the same topic/key/meaning "
            "(true duplicates or updates of the same fact).\n"
            "- NEVER combine unrelated lessons into one entry to reduce "
            "the count — one lesson per entry.\n"
            "- Prefer DROPPING stale or low-value entries over merging unrelated ones.\n"
            "- If the target cannot be reached without merging unrelated "
            "topics, return more entries than the target instead.\n"
            f"- Keep each content under {_SOFT_CONTENT_CHARS} characters.\n"
            "- Preserve key, user_id, topic, tags, and confidence fields "
            "when present.\n"
            " Return a JSON array with the same schema:"
            ' [{"key": ..., "category": ..., "content": ..., "user_id": ...,'
            ' "topic": ..., "tags": ..., "confidence": ...}]'
            "\n\nEntries:\n" + entries_text
        )

        system_instruction = "You consolidate learned entries. Return only valid JSON array."

        def _fallback() -> list[dict]:
            # Pin high-value, never-expire categories (corrections and
            # preferences) so an LLM consolidation failure can't evict a long-
            # standing correction in favor of recent operational trivia. Only
            # the remaining categories compete for the leftover slots by recency.
            pinned = [e for e in candidates
                      if e.get("category") in ("correction", "preference")]
            rest = [e for e in candidates
                    if e.get("category") not in ("correction", "preference")]
            rest.sort(key=lambda e: e.get("updated_at", ""), reverse=True)
            slots = max(0, target - len(pinned))
            kept = pinned + rest[:slots]
            elapsed = _time.monotonic() - t0
            log.warning(
                "Consolidation fallback: kept %d (%d pinned corrections/prefs "
                "+ %d newest of %d others; prompt %d chars, elapsed %.1fs, "
                "%d damaged passed through)",
                len(kept), len(pinned), min(slots, len(rest)), len(rest),
                prompt_chars, elapsed, len(damaged),
            )
            return kept + damaged

        try:
            if not self._consolidation_text_fn:
                log.warning("No text completion backend configured for consolidation")
                return _fallback()
            raw_text = await self._consolidation_text_fn(
                [{"role": "user", "content": prompt}],
                system_instruction,
            )
        except Exception as e:
            log.error(
                "Consolidation API call failed (%s): %s",
                type(e).__name__, e,
            )
            return _fallback()

        if not self._policy_allows(policy_token):
            return entries
        raw = raw_text.strip()
        consolidated = self._parse_entries(raw)
        if not consolidated:
            log.warning("Consolidation returned no entries, keeping originals trimmed")
            return _fallback()

        # Preserve timestamps and metadata from originals where possible
        orig_by_identity = {self._entry_identity(e): e for e in candidates}
        originals_by_key: dict[str, list[dict]] = {}
        for original in candidates:
            originals_by_key.setdefault(original["key"], []).append(original)
        now = datetime.now(UTC).isoformat(timespec="seconds")
        for entry in consolidated:
            _clip_content(entry)
            orig = orig_by_identity.get(self._entry_identity(entry))
            same_key = originals_by_key.get(entry["key"], [])
            if orig is None and same_key:
                # Legacy consolidations may omit ownership of an unambiguous
                # key. Never guess when the same key belongs to multiple users.
                if len(same_key) == 1 and "user_id" not in entry:
                    orig = same_key[0]
                else:
                    log.warning("Consolidation changed or lost ownership; retaining originals")
                    return candidates + damaged
            if orig is not None:
                entry["created_at"] = orig.get("created_at", now)
                entry["updated_at"] = now
                for field in ("user_id", "topic", "tags", "confidence", "source", "last_used_at"):
                    if field not in entry and field in orig:
                        entry[field] = orig[field]
            else:
                entry["created_at"] = now
                entry["updated_at"] = now
                entry.setdefault("confidence", _default_confidence(entry.get("category", "")))
                entry.setdefault("source", {"created_by": "consolidation"})

        # Consolidation is another model publication boundary. A new key must
        # not turn an attributed personal lesson into an unscoped global one;
        # existing keys must not transfer ownership to a different participant.
        participants = {e["user_id"] for e in candidates
                        if isinstance(e.get("user_id"), str) and e["user_id"].strip()}
        for entry in consolidated:
            attributed_original = orig_by_identity.get(self._entry_identity(entry))
            if attributed_original and attributed_original.get("user_id"):
                if entry.get("user_id") != attributed_original["user_id"]:
                    log.warning("Consolidation changed personal ownership; retaining originals")
                    return candidates + damaged
            if entry["category"] in ("preference", "correction"):
                # An existing explicitly global entry may stay global. A model
                # cannot manufacture global personal entries under a new key.
                existing_global = (attributed_original is not None
                                   and not attributed_original.get("user_id")
                                   and attributed_original.get("category") == entry["category"]
                                   and not entry.get("user_id"))
                if not existing_global and entry.get("user_id") not in participants:
                    log.warning("Consolidation lost personal attribution; retaining originals")
                    return candidates + damaged

        elapsed = _time.monotonic() - t0
        log.info(
            "Consolidated %d entries down to %d (+%d damaged) in %.1fs (prompt %d chars)",
            len(candidates), len(consolidated), len(damaged), elapsed, prompt_chars,
        )
        return consolidated + damaged

    @staticmethod
    def _parse_entries(raw: str) -> list[dict]:
        """Parse JSON array from LLM response, tolerating markdown fences."""
        # Strip markdown code fences if present
        if "```" in raw:
            lines = raw.split("\n")
            filtered = []
            inside = False
            for line in lines:
                if line.strip().startswith("```"):
                    inside = not inside
                    continue
                if inside:
                    filtered.append(line)
            raw = "\n".join(filtered)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            # Try to find a JSON array in the response
            start = raw.find("[")
            end = raw.rfind("]")
            if start != -1 and end != -1:
                try:
                    parsed = json.loads(raw[start : end + 1])
                except json.JSONDecodeError:
                    log.warning("Could not parse reflection response: %s", raw[:200])
                    return []
            else:
                log.warning("No JSON array found in reflection response: %s", raw[:200])
                return []

        if not isinstance(parsed, list):
            return []

        valid = []
        for item in parsed:
            if (
                isinstance(item, dict)
                and "key" in item
                and "category" in item
                and "content" in item
                and item["category"] in ("correction", "preference", "operational", "fact")
            ):
                entry = {
                    "key": str(item["key"]),
                    "category": item["category"],
                    "content": str(item["content"]),
                }
                if item.get("user_id"):
                    entry["user_id"] = str(item["user_id"])
                if item.get("topic"):
                    entry["topic"] = str(item["topic"])
                if isinstance(item.get("tags"), list):
                    entry["tags"] = [str(t) for t in item["tags"] if t][:8]
                if item.get("confidence") in ("high", "medium", "low"):
                    entry["confidence"] = item["confidence"]
                if isinstance(item.get("supersedes"), list):
                    entry["supersedes"] = [str(k) for k in item["supersedes"] if k]
                valid.append(entry)
        return valid
