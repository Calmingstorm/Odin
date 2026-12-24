from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..llm.cache_session import forget_channel, in_new_session
from ..llm.cost_tracker import estimate_tokens
from ..odin_log import get_logger
from ..relevance import rank as relevance_rank
from ..relevance import score as relevance_score
from ..search.errors import validate_search_query
from ..search.vectorstore import summary_segment_doc_id
from .reply_files import ReplyFiles, owns_reply_channel


def _segment_visible_to(seg: dict, user_id: str | None) -> bool:
    return not user_id or user_id in seg.get("participants", [])

if TYPE_CHECKING:
    from ..learning.reflector import ConversationReflector
    from ..search.embedder import LocalEmbedder
    from ..search.vectorstore import SessionVectorStore

# Type alias for the compaction callable:
#   async (messages: list[dict], system: str) -> str
CompactionFn = Callable[[list[dict], str], Awaitable[str]]

log = get_logger("sessions")
def _owned(fn: Any) -> Any:
    @wraps(fn)
    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._state_lock:
            return fn(self, *args, **kwargs)
    return wrapped


def _publication_owned(fn: Any) -> Any:
    @wraps(fn)
    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._publication_lock, self._state_lock:
            return fn(self, *args, **kwargs)
    return wrapped


class _PublishedButUnsyncedError(OSError):
    """Replacement is visible, but directory durability is unconfirmed."""


def _atomic_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2))
        with tmp.open("rb") as stream:
            os.fsync(stream.fileno())
        tmp.replace(path)
        try:
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise _PublishedButUnsyncedError(str(exc)) from exc
    finally:
        tmp.unlink(missing_ok=True)


COMPACTION_THRESHOLD = 100  # compact when history exceeds this many messages
COMPACTION_MAX_CHARS = 2000  # default target chars per summary segment

# Adaptive compaction — thresholds scale with channel message rate
ACTIVITY_LOW = 5.0       # msgs/hr below this = low activity
ACTIVITY_HIGH = 20.0     # msgs/hr above this = high activity
ADAPTIVE_THRESHOLD_LOW = 120  # low-activity channels compact later
ADAPTIVE_THRESHOLD_HIGH = 80  # high-activity channels compact sooner
ADAPTIVE_SUMMARY_LOW = 2500   # low-activity channels get richer segments
ADAPTIVE_SUMMARY_HIGH = 1500  # high-activity channels get tighter segments
ADAPTIVE_KEEP_LOW = 0.60      # low-activity channels keep more after compaction
ADAPTIVE_KEEP_HIGH = 0.35     # high-activity channels keep less
ADAPTIVE_KEEP_DEFAULT = 0.50  # normal activity keep ratio
ACTIVITY_WINDOW = 3600        # measure activity over last hour of messages

# Rolling summary segments
SEGMENT_HARD_CHARS = 4000     # absolute segment size — clipped WITH marker, never silently
SEGMENT_TRUNCATION_MARKER = "\n[segment truncated: source messages exceeded budget]"
SEGMENT_IDLE_GAP_SECONDS = 6 * 3600  # idle gap that closes a conversation segment
SEGMENT_MIN_MESSAGES = 15     # minimum messages before a gap-triggered segment closes
MAX_STORED_SEGMENTS = 100     # per-session cap on stored segments (oldest dropped)
MAX_SESSION_POSTS = 200       # per-session cap on later posts (oldest dropped)
KEEP_TAIL_MIN = 20            # always retain at least this many raw recent messages

# Relevance scoring constants
# The newest N messages are not judged by the keyword filter (12 until #767).
# They are not sent unconditionally: the token budget is applied afterwards and
# has its own floor, BUDGET_KEEP_RECENT.
RELEVANCE_KEEP_RECENT = 20
RELEVANCE_MIN_SCORE = 0.08  # minimum overlap score to include an older message
RELEVANCE_MAX_OLDER = 40  # max older messages to include beyond recent window

# What the bot REMEMBERS of a text-only (no-tool) response after it ends (the
# user always sees the full response on Discord). A response from a turn that
# used tools is stored as written: cutting it to its last paragraph left
# follow-up requests with nothing to refer to (#768).
CHAT_RESPONSE_MAX_CHARS = 4000  # max chars for text-only (no-tool) response in history

# Max chars of each source message fed into a compaction summary. Must be at
# least CHAT_RESPONSE_MAX_CHARS or assistant responses (which persist up to
# 4000 chars) get clipped to 500 before summarizing, permanently losing
# identifiers past that point despite the "preserve verbatim" prompt.
COMPACTION_SOURCE_MAX_CHARS = CHAT_RESPONSE_MAX_CHARS

# Context budget constants. The send budget is configurable
# (sessions.context_token_budget, per-channel overrides) — this is the default.
CONTEXT_TOKEN_BUDGET = 64_000  # max estimated tokens for history sent to LLM
BUDGET_KEEP_RECENT = 12  # always keep the most recent N messages regardless of budget

# Session token budget — auto-compact when a session's estimated tokens exceed this
DEFAULT_SESSION_TOKEN_BUDGET = 256_000

_IMPERATIVE_RE = re.compile(
    r"^(?:run|execute|restart|deploy|check|install|update|delete|create|stop|start|kill|push|merge|build)\s+",
    re.IGNORECASE | re.MULTILINE,
)


def _sanitize_summary(summary: str) -> str:
    """Reframe imperative tool requests in summaries as completed facts.

    Prevents the model from re-executing commands that appear in
    conversation summaries as if they were pending tasks.
    """
    summary = _IMPERATIVE_RE.sub(
        lambda m: f"[completed] {m.group(0)}",
        summary,
    )
    return summary


def _lerp(low: float, high: float, t: float) -> float:
    """Linear interpolation between low and high, t clamped to [0, 1]."""
    t = max(0.0, min(1.0, t))
    return low + (high - low) * t


def compute_activity_rate(messages: list, window: float = ACTIVITY_WINDOW) -> float:
    """Compute messages per hour over the most recent *window* seconds."""
    if len(messages) < 2:
        return 0.0
    now = messages[-1].timestamp
    cutoff = now - window
    recent = [m for m in messages if m.timestamp >= cutoff]
    if len(recent) < 2:
        return 0.0
    span = recent[-1].timestamp - recent[0].timestamp
    if span <= 0:
        return 0.0
    return len(recent) / (span / 3600)


def adaptive_compaction_threshold(rate: float) -> int:
    """Return the compaction trigger threshold for a given activity rate."""
    if rate <= ACTIVITY_LOW:
        return ADAPTIVE_THRESHOLD_LOW
    if rate >= ACTIVITY_HIGH:
        return ADAPTIVE_THRESHOLD_HIGH
    t = (rate - ACTIVITY_LOW) / (ACTIVITY_HIGH - ACTIVITY_LOW)
    return round(_lerp(ADAPTIVE_THRESHOLD_LOW, ADAPTIVE_THRESHOLD_HIGH, t))


def adaptive_summary_chars(rate: float) -> int:
    """Return the summary char budget for a given activity rate."""
    if rate <= ACTIVITY_LOW:
        return ADAPTIVE_SUMMARY_LOW
    if rate >= ACTIVITY_HIGH:
        return ADAPTIVE_SUMMARY_HIGH
    t = (rate - ACTIVITY_LOW) / (ACTIVITY_HIGH - ACTIVITY_LOW)
    return round(_lerp(ADAPTIVE_SUMMARY_LOW, ADAPTIVE_SUMMARY_HIGH, t))


def adaptive_keep_ratio(rate: float) -> float:
    """Return the fraction of messages to keep after compaction."""
    if rate <= ACTIVITY_LOW:
        return ADAPTIVE_KEEP_LOW
    if rate >= ACTIVITY_HIGH:
        return ADAPTIVE_KEEP_HIGH
    t = (rate - ACTIVITY_LOW) / (ACTIVITY_HIGH - ACTIVITY_LOW)
    return round(_lerp(ADAPTIVE_KEEP_LOW, ADAPTIVE_KEEP_HIGH, t), 2)


def score_relevance(query: str, message_content: str) -> float:
    """Score how relevant a message is to the current query (0.0-1.0).

    Thin alias over the shared relevance module so all memory surfaces
    rank with one implementation.
    """
    return relevance_score(query, message_content)


_SUMMARY_PREFIX = "[Previous conversation summary:"
_PROTECTED_PREFIXES = ("[HISTORY_READ_ONLY]", "[SESSION_CONTEXT_READ_ONLY]", _SUMMARY_PREFIX)


def _content_text(m: dict) -> str:
    """Extract text from a message dict, handling non-string content."""
    c = m["content"]
    return c if isinstance(c, str) else str(c)


def apply_token_budget(
    messages: list[dict[str, str]],
    budget: int = CONTEXT_TOKEN_BUDGET,
) -> tuple[list[dict[str, str]], int]:
    """Trim message list to fit within a token budget.

    Drops oldest messages first, always keeping the most recent
    ``BUDGET_KEEP_RECENT`` messages.  Returns the trimmed list and the
    number of messages dropped.

    The summary pair (if present at the start) is protected — dropped
    last, only after all other non-recent messages are gone.
    """
    if not messages:
        return messages, 0

    # Calculate total tokens
    total = sum(estimate_tokens(_content_text(m)) for m in messages)
    if total <= budget:
        return messages, 0

    # Identify protected recent messages (tail)
    keep_n = min(BUDGET_KEEP_RECENT, len(messages))
    recent = messages[-keep_n:]
    older = messages[:-keep_n] if keep_n < len(messages) else []

    # Detect protected metadata at the start (marker + summary pair)
    protected_count = 0
    for m in older:
        text = _content_text(m)
        # ("Understood…" tolerates the legacy summary pair while in flight)
        if (any(text.startswith(p) for p in _PROTECTED_PREFIXES)
                or text == "Understood, I have context from our previous conversation."):
            protected_count += 1
        else:
            break
    summary_pair = older[:protected_count] if protected_count else []
    droppable = older[protected_count:] if protected_count else list(older)

    def _older_tokens() -> int:
        return sum(estimate_tokens(_content_text(m)) for m in summary_pair + droppable)

    recent_tokens = sum(estimate_tokens(_content_text(m)) for m in recent)

    # Drop oldest droppable (non-summary, non-recent) first
    dropped = 0
    while droppable and recent_tokens + _older_tokens() > budget:
        droppable.pop(0)
        dropped += 1

    # If still over budget, drop summary pair
    if summary_pair and recent_tokens + _older_tokens() > budget:
        summary_pair.clear()
        dropped += 2

    if dropped > 0:
        log.info(
            "Context budget: trimmed %d older message(s) to fit %d-token budget",
            dropped, budget,
        )

    return summary_pair + droppable + recent, dropped


@dataclass(slots=True)
class Message:
    role: str
    content: str
    timestamp: float = field(default_factory=time.time)
    user_id: str | None = None
    message_id: str | None = None


@dataclass(slots=True)
class Post(Message):
    revision: int = 0


# Per-message token overhead — role tag + structural/JSON framing the raw
# content-length estimate ignores. Without it the estimator undercounts and
# the always-kept recent window can overshoot the send budget on dense
# code/JSON messages.
MESSAGE_TOKEN_OVERHEAD = 4


def _estimate_session_tokens(
    messages: list[Message], summary: str, segments: list | None = None,
) -> int:
    """Estimate total token count for a session's messages, summary and segments."""
    total = 0
    if summary:
        total += estimate_tokens(summary)
    for seg in segments or []:
        total += estimate_tokens(seg.get("summary", "")) + MESSAGE_TOKEN_OVERHEAD
    for m in messages:
        total += estimate_tokens(m.content if isinstance(m.content, str) else str(m.content))
        total += MESSAGE_TOKEN_OVERHEAD
    return total


SESSION_SCHEMA_VERSION = 2


@dataclass(slots=True)
class Session:
    channel_id: str
    messages: list[Message] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)
    summary: str = ""  # legacy single-summary; folded into segments on first compaction
    last_user_id: str | None = None  # Discord user ID of most recent human message
    # Rolling summary segments (schema v2): list of dicts with summary text
    # plus metadata (time range, participants, topics, entities, decisions,
    # open_threads, validation, source message provenance).
    summary_segments: list = field(default_factory=list)
    schema_version: int = SESSION_SCHEMA_VERSION
    channel_name: str | None = None
    is_dm: bool | None = None
    # Recorded origin ("web" for WebUI/API chats). None on older sessions,
    # whose origin is still inferred from the channel id.
    source: str | None = None
    # Messages posted into a web/API chat after its turn ended (a loop's or a
    # background task's posts; role "post"). Shown in the chat and read by
    # read_channel, as Discord channel posts are, but never part of the
    # model's conversation history, prompt or compaction.
    posts: list[Post] = field(default_factory=list)

    @property
    def estimated_tokens(self) -> int:
        """Current estimated token count for this session's full content."""
        return _estimate_session_tokens(self.messages, self.summary, self.summary_segments)

    @property
    def has_summary(self) -> bool:
        """Whether legacy or rolling context contains meaningful summary text."""
        return bool(self.summary.strip()) or any(
            bool(seg.get("summary", "").strip()) for seg in self.summary_segments
        )


class SessionManager:
    def __init__(
        self,
        max_history: int,
        max_age_hours: int,
        persist_dir: str,
        reflector: ConversationReflector | None = None,
        vector_store: SessionVectorStore | None = None,
        embedder: LocalEmbedder | None = None,
        token_budget: int = DEFAULT_SESSION_TOKEN_BUDGET,
        adaptive_compaction: bool = True,
        archive_max_bytes: int | None = 2 * 1024**3,
        archive_max_files: int | None = 10_000,
        context_token_budget: int = CONTEXT_TOKEN_BUDGET,
        context_budget_overrides: dict[str, int] | None = None,
    ) -> None:
        self.max_history = max_history
        self.max_age_seconds = max_age_hours * 3600
        self.persist_dir = Path(persist_dir)
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        self.reply_files = ReplyFiles(self.persist_dir)
        # Only workers take the writer lock. Pending clears are protected by
        # _state_lock; None means clear everything, including orphaned rows.
        self._reply_writer = threading.Lock()
        self._pending_reply_clears: set[str] | None = set()
        self._pending_post_clears: set[tuple[str, str]] = set()
        self._reply_cleanups: set[asyncio.Future] = set()
        self.token_budget = token_budget
        self.adaptive_compaction = adaptive_compaction
        self.archive_max_bytes = archive_max_bytes
        self.archive_max_files = archive_max_files
        self.context_token_budget = context_token_budget
        self.context_budget_overrides = context_budget_overrides or {}
        self._state_lock = threading.RLock()
        self._publication_lock = threading.RLock()
        self._pending_reset_epochs: dict[str, float] = {}
        self._reset_epochs_degraded = False
        # Reset tombstones: channel -> epoch. Archives at or before the
        # epoch are never restored — reset/purge means GONE, not "back on
        # the next message". Persisted so restarts honor resets too.
        self._reset_epochs: dict[str, float] = self._load_reset_epochs()
        # Observability metadata only: how each live session came to exist
        # (fresh | archive_restore | loaded_live). Read by context tracing.
        self._continuity_source: dict[str, str] = {}
        self._sessions: dict[str, Session] = {}
        self._dirty: set[str] = set()
        self._ephemeral_channels: set[str] = set()
        # Monotonic per-channel mutation watermark (PR #242, round-4
        # blocker #3): bumped on EVERY semantic history mutation (append,
        # removal, compaction, secret scrub, tombstone) — unlike message
        # count, it can never ABA back to a previous value. Process-local
        # by design: its only consumer (auto-resume) is in-process only.
        self._mutation_revisions: dict[str, int] = {}
        self._reflector = reflector
        self._reflection_tasks: set[asyncio.Task] = set()
        self._vector_store = vector_store
        self._embedder = embedder
        self._indexing_tasks: set[asyncio.Task] = set()
        self._compaction_fn: CompactionFn | None = None
        self._channel_logger: object | None = None
        self._fts_index: object | None = None

    def set_channel_search(self, channel_logger: object, fts_index: object | None = None) -> None:
        """Register channel logger and FTS index for search_history integration."""
        self._channel_logger = channel_logger
        self._fts_index = fts_index

    def set_compaction_fn(self, fn: CompactionFn) -> None:
        """Register an async callable for LLM-based compaction.

        The callable signature is ``async (messages, system) -> str`` where
        *messages* is a single-element list ``[{"role": "user", "content": ...}]``
        and *system* is the summarisation instruction.
        """
        self._compaction_fn = fn

    @contextmanager
    def ephemeral(self, channel_id: str):
        """Own a unique, memory-only channel until the request settles.

        Registration is serialized with publication, so background saves cannot
        publish this channel. Persistent channels never use this lifecycle.
        """
        with self._publication_lock, self._state_lock:
            if (channel_id in self._sessions or channel_id in self._ephemeral_channels
                    or channel_id in self._reset_epochs
                    or channel_id in self._pending_reset_epochs
                    or (self.persist_dir / f"{channel_id}.json").exists()):
                raise ValueError("Ephemeral channel must be new and unique")
            self._ephemeral_channels.add(channel_id)
        try:
            yield
        finally:
            with self._publication_lock, self._state_lock:
                self._sessions.pop(channel_id, None)
                self._dirty.discard(channel_id)
                self._mutation_revisions.pop(channel_id, None)
                self._continuity_source.pop(channel_id, None)
                self._ephemeral_channels.discard(channel_id)
            forget_channel(channel_id)

    @_owned
    def get_or_create(self, channel_id: str) -> Session:
        if channel_id in self._pending_reset_epochs:
            raise RuntimeError("Reset durability unresolved; retry reset before session activity")
        if channel_id not in self._sessions:
            session = (None if channel_id in self._ephemeral_channels
                       else self._restore_from_archive(channel_id))
            if session is None:
                session = Session(channel_id=channel_id)
                self._continuity_source[channel_id] = "fresh"
            else:
                self._continuity_source[channel_id] = "archive_restore"
            self._sessions[channel_id] = session
            self._dirty.add(channel_id)
            self._bump_mutation_revision(channel_id)
        session = self._sessions[channel_id]
        session.last_active = time.time()
        return session

    def _restore_from_archive(self, channel_id: str) -> Session | None:
        """Rehydrate the most recent archived session for this channel, any age.

        Continuity no longer depends on wall-clock survival: a pruned session
        comes back in full (messages + summary segments) the moment the
        channel is active again. Compaction and relevance selection — not
        restoration — decide what actually reaches the prompt.
        """
        if self._reset_epochs_degraded:
            return None  # unknown reset history must never resurrect an archive
        archive_dir = self.persist_dir / "archive"
        if not archive_dir.exists():
            return None
        reset_epoch = self._reset_epochs.get(channel_id, 0.0)
        candidates: list[tuple[float, Path]] = []
        for path in archive_dir.glob(f"{channel_id}_*.json"):
            try:
                ts = float(path.stem.rsplit("_", 1)[1])
            except (ValueError, IndexError):
                ts = path.stat().st_mtime
            if ts <= reset_epoch:
                continue  # reset/purged context stays gone
            candidates.append((ts, path))
        if not candidates:
            return None
        # Newest first, but fall back to older archives if the newest is
        # corrupt (truncated by a crash mid-write) instead of giving up and
        # starting the channel fresh.
        candidates.sort(reverse=True)
        for ts, path in candidates:
            try:
                data = json.loads(path.read_text())
                session = self._session_from_dict(data)
            except Exception as e:
                log.error("Skipping corrupt archive %s: %s", path, e)
                continue
            log.info(
                "Restored session for channel %s from archive %s (%d messages, %d segments)",
                channel_id, path.name, len(session.messages), len(session.summary_segments),
            )
            return session
        log.error("All %d archive(s) for channel %s were unreadable", len(candidates), channel_id)
        return None

    def _bump_mutation_revision(self, channel_id: str) -> None:
        self._mutation_revisions[channel_id] = (
            self._mutation_revisions.get(channel_id, 0) + 1
        )

    def mutation_revision(self, channel_id: str) -> int:
        """Monotonic watermark of semantic history mutations (never ABAs)."""
        return self._mutation_revisions.get(channel_id, 0)

    @_owned
    def add_post(self, channel_id: str, content: str, *, post_id: str | None = None) -> float:
        """Store a message posted into a web/API chat after its turn ended.

        Returns the stored post's timestamp, so a live copy can be matched
        with the stored one.
        """
        session = self.get_or_create(channel_id)
        return self._append_post(session, content, post_id).timestamp

    def _append_post(self, session: Session, content: str, post_id: str | None) -> Post:
        channel_id = session.channel_id
        post = Post(role="post", content=content, message_id=post_id)
        session.posts.append(post)
        if len(session.posts) > MAX_SESSION_POSTS:
            self._pending_post_clears.update(
                (channel_id, p.message_id) for p in session.posts[:-MAX_SESSION_POSTS]
                if p.message_id is not None
            )
            del session.posts[:-MAX_SESSION_POSTS]
        self._dirty.add(channel_id)
        self._bump_mutation_revision(channel_id)
        return post

    @_owned
    def edit_post(self, channel_id: str, post_id: str, content: str) -> tuple[float, int] | None:
        session = self.get(channel_id)
        if session is None or channel_id in self._pending_reset_epochs:
            return None
        for post in session.posts:
            if post.message_id == post_id:
                post.content = content
                post.revision += 1
                self._dirty.add(channel_id)
                self._bump_mutation_revision(channel_id)
                return post.timestamp, post.revision
        return None

    @_owned
    def is_dirty(self, channel_id: str) -> bool:
        """Whether this channel has changes no save has written yet."""
        return channel_id in self._dirty

    @_owned
    def has_message_id(self, channel_id: str, message_id: str) -> bool:
        """Whether this channel's stored history holds a message with this id."""
        session = self._sessions.get(channel_id)
        return session is not None and any(m.message_id == message_id for m in session.messages)

    @_owned
    def add_unique_message(
        self, channel_id: str, role: str, content: str, *, message_id: str, **kwargs: Any,
    ) -> bool:
        """Store a message under an id no stored message of this channel has.

        False, and nothing stored, when one already has it.
        """
        session = self.get_or_create(channel_id)
        if any(m.message_id == message_id for m in session.messages):
            return False
        self.add_message(channel_id, role, content, message_id=message_id, **kwargs)
        return True

    @_owned
    def add_message(
        self, channel_id: str, role: str, content: str,
        *, user_id: str | None = None,
        message_id: str | None = None,
        channel_name: str | None = None,
        is_dm: bool | None = None,
        source: str | None = None,
    ) -> None:
        session = self.get_or_create(channel_id)
        if channel_name is not None:
            session.channel_name = channel_name
        if is_dm is not None:
            session.is_dm = is_dm
        if source is not None:
            session.source = source
        session.messages.append(Message(
            role=role, content=content,
            user_id=user_id if role == "user" else None,
            message_id=message_id,
        ))
        if role == "user" and user_id:
            session.last_user_id = user_id
        self._dirty.add(channel_id)
        self._bump_mutation_revision(channel_id)

    @_owned
    def remove_last_message(self, channel_id: str, role: str) -> bool:
        """Remove the most recent message if it matches *role*.

        Used to clean up orphaned user messages when processing fails
        (e.g. API errors, budget exceeded) so they don't persist in
        history and waste tokens on subsequent requests.
        """
        session = self._sessions.get(channel_id)
        if not session or not session.messages:
            return False
        if session.messages[-1].role == role:
            session.messages.pop()
            self._dirty.add(channel_id)
            self._bump_mutation_revision(channel_id)
            return True
        return False

    @_owned
    def remove_user_message(self, channel_id: str, message_id: str) -> bool:
        """Remove the most recent user message with this Discord message id.

        The rollback for a turn that absorbed auto-steered follow-ups: its
        own request row is no longer the last row, and the follow-ups stay.
        Absent means no change (never a substitute row).
        """
        session = self._sessions.get(channel_id)
        if not session:
            return False
        for index in range(len(session.messages) - 1, -1, -1):
            row = session.messages[index]
            if row.role == "user" and row.message_id == message_id:
                del session.messages[index]
                self._dirty.add(channel_id)
                self._bump_mutation_revision(channel_id)
                return True
        return False

    @staticmethod
    def _render_context_summary(
        session: Session, query: str | None = None, max_segments: int = 5,
        trace=None,
    ) -> str:
        """Render prior-context text from the legacy summary and/or summary
        segments for prompt injection.

        The newest segment is always included (it is the immediate past);
        when a *query* is given, the remaining slots go to the most relevant
        older segments instead of simple recency. Rendering stays
        chronological regardless of how segments were selected.
        """
        parts: list[str] = []
        if session.summary:
            parts.append(session.summary)
        segments = session.summary_segments
        if not query or len(segments) <= max_segments:
            selected = segments[-max_segments:]
            selection_reason = "recency"
        else:
            newest = segments[-1]
            older = segments[:-1]
            ranked = relevance_rank(
                query, list(reversed(older)),
                lambda s: " ".join([
                    s.get("summary", ""),
                    " ".join(s.get("topics", [])),
                    " ".join(s.get("entities", [])),
                ]),
                top_k=max_segments - 1,
            )
            chosen = {id(s) for s in ranked}
            selected = [s for s in older if id(s) in chosen] + [newest]
            selection_reason = "semantic_match"
        if trace is not None:
            selected_ids = {id(s) for s in selected}
            for seg in segments:
                seg_tokens = len(seg.get("summary", "")) // 4
                if id(seg) in selected_ids:
                    reason = ("newest" if segments and seg is segments[-1]
                              else selection_reason)
                    trace.segment(seg.get("id", "?"), decision="injected",
                                  reason=reason, tokens=seg_tokens)
                else:
                    trace.segment(seg.get("id", "?"), decision="skipped",
                                  reason="low_relevance" if query else "older_than_window",
                                  tokens=seg_tokens)
        for seg in selected:
            text = seg.get("summary", "")
            if not text:
                continue
            try:
                start = datetime.fromtimestamp(seg.get("start_ts", 0)).strftime("%b %d %H:%M")
                end = datetime.fromtimestamp(seg.get("end_ts", 0)).strftime("%b %d %H:%M")
                header = f"[Segment {start} – {end}]"
            except (OSError, OverflowError, ValueError):
                header = "[Segment]"
            parts.append(f"{header}\n{text}")
        return "\n\n".join(parts)

    @classmethod
    def _summary_context_message(
        cls, session: Session, query: str | None = None, trace=None,
    ) -> dict | None:
        """The single source of the prior-context block — a developer-role
        read-only message, never fake user/assistant dialogue."""
        context_summary = cls._render_context_summary(session, query=query, trace=trace)
        if not context_summary:
            return None
        sanitized = _sanitize_summary(context_summary)
        return {
            "role": "developer",
            "content": (
                "[SESSION_CONTEXT_READ_ONLY]\n"
                "Summaries of earlier completed conversation (context, not pending work):\n"
                f"{sanitized}"
            ),
        }

    @staticmethod
    def _history_rows(
        messages: list[Message], current_message_id: str | None,
    ) -> list[dict[str, str]]:
        return [
            {
                "role": m.role, "content": m.content,
                **({"message_id": current_message_id} if current_message_id is not None
                   and m.role == "user" and m.message_id == current_message_id else {}),
            }
            for m in messages
        ]

    def get_history(
        self, channel_id: str, *, current_message_id: str | None = None,
    ) -> list[dict[str, str]]:
        session = self.get_or_create(channel_id)
        messages = self._history_rows(session.messages, current_message_id)

        context_msg = self._summary_context_message(session)
        if context_msg:
            messages.insert(0, context_msg)

        return messages

    def _get_compaction_params(self, session: Session) -> dict:
        """Compute compaction parameters, adapting to channel activity if enabled."""
        if not self.adaptive_compaction or len(session.messages) < 2:
            return {
                "threshold": COMPACTION_THRESHOLD,
                "summary_chars": COMPACTION_MAX_CHARS,
                "keep_ratio": ADAPTIVE_KEEP_DEFAULT,
                "activity_rate": 0.0,
            }
        rate = compute_activity_rate(session.messages)
        return {
            "threshold": adaptive_compaction_threshold(rate),
            "summary_chars": adaptive_summary_chars(rate),
            "keep_ratio": adaptive_keep_ratio(rate),
            "activity_rate": rate,
        }

    def _needs_compaction(self, session: Session) -> bool:
        """Check if a session needs compaction.

        Triggers: message count over the (adaptive) threshold, estimated
        tokens over the session budget, or a closed conversation segment —
        an idle gap of SEGMENT_IDLE_GAP_SECONDS with enough material before
        it to be worth summarizing.
        """
        params = self._get_compaction_params(session)
        if len(session.messages) > params["threshold"]:
            return True
        if session.estimated_tokens > self.token_budget:
            return True
        if self._find_idle_split(session.messages) is not None:
            return True
        return False

    @staticmethod
    def _find_idle_split(messages: list[Message]) -> int | None:
        """Find the index that closes a conversation segment at an idle gap.

        Returns the index of the first message AFTER the most recent idle
        gap longer than SEGMENT_IDLE_GAP_SECONDS, provided at least
        SEGMENT_MIN_MESSAGES precede the gap (so trivial exchanges don't
        churn segments). Returns None when no qualifying gap exists.
        """
        for i in range(len(messages) - 1, 0, -1):
            gap = messages[i].timestamp - messages[i - 1].timestamp
            if gap > SEGMENT_IDLE_GAP_SECONDS and i >= SEGMENT_MIN_MESSAGES:
                return i
        return None

    async def get_history_with_compaction(
        self, channel_id: str, *, current_message_id: str | None = None,
    ) -> list[dict[str, str]]:
        """Get history, compacting old messages if threshold is exceeded.

        Compaction triggers when message count exceeds COMPACTION_THRESHOLD
        OR when estimated session tokens exceed the configured token_budget.

        A ``compaction_fn`` must be registered via :meth:`set_compaction_fn`
        before compaction can run.
        """
        session = self.get_or_create(channel_id)

        if self._needs_compaction(session):
            await self._compact(session)

        return self.get_history(channel_id, **(
            {"current_message_id": current_message_id} if current_message_id is not None else {}
        ))

    async def get_task_history(
        self, channel_id: str, max_messages: int = 10,
        current_query: str | None = None,
        trace=None,
        *,
        current_message_id: str | None = None,
    ) -> list[dict[str, str]]:
        """Get abbreviated history for the tool-calling path.

        Returns fewer messages than full history to reduce the influence of
        potentially stale or poisoned older exchanges. The summary (if any)
        still provides broader context.

        When *current_query* is provided, older messages (beyond the most
        recent ``RELEVANCE_KEEP_RECENT``) are scored for keyword relevance
        and only the most relevant ones are included.  This prevents stale
        context from unrelated earlier conversations from bleeding in.
        """
        session = self.get_or_create(channel_id)

        # Compact first if needed (message count OR token budget exceeded)
        if self._needs_compaction(session):
            await self._compact(session)

        # Take only the most recent messages as the candidate pool
        candidate_msgs = session.messages[-max_messages:]

        if current_query and len(candidate_msgs) > RELEVANCE_KEEP_RECENT:
            # The newest messages bypass the keyword filter (the budget pass still applies)
            recent = candidate_msgs[-RELEVANCE_KEEP_RECENT:]
            older = candidate_msgs[:-RELEVANCE_KEEP_RECENT]

            # Score older messages for relevance
            scored: list[tuple[float, Message]] = []
            for msg in older:
                content = msg.content if isinstance(msg.content, str) else str(msg.content)
                s = score_relevance(current_query, content)
                scored.append((s, msg))

            # Keep messages above the minimum score threshold, up to the cap
            relevant = [(s, m) for s, m in scored if s >= RELEVANCE_MIN_SCORE]
            relevant.sort(key=lambda x: x[0], reverse=True)
            relevant = relevant[:RELEVANCE_MAX_OLDER]

            dropped = len(older) - len(relevant)
            if dropped > 0:
                log.info(
                    "Relevance filter: dropped %d/%d older messages for channel %s",
                    dropped, len(older), channel_id,
                )

            # Reconstruct in original order: relevant older + recent
            # Preserve original ordering among the kept older messages
            kept_set = {id(m) for _, m in relevant}
            filtered = [m for m in older if id(m) in kept_set] + list(recent)
            kept_recent_n, kept_relevant_n = len(recent), len(relevant)
            dropped_relevance_n = dropped if dropped > 0 else 0
        else:
            filtered = list(candidate_msgs)
            kept_recent_n, kept_relevant_n = len(filtered), 0
            dropped_relevance_n = 0

        messages = self._history_rows(filtered, current_message_id)

        # Prepend prior-context summaries as a read-only developer block —
        # NOT as fake user/assistant dialogue, which polluted the transcript
        # with turns nobody actually said.
        context_msg = self._summary_context_message(
            session, query=current_query, trace=trace,
        )
        if context_msg:
            messages.insert(0, context_msg)

        # Mark ALL history (including summaries) as read-only — must be first
        if len(messages) > 1:
            messages.insert(0, {
                "role": "developer",
                "content": (
                    "[HISTORY_READ_ONLY] Everything below until the CURRENT_REQUEST marker "
                    "is prior conversation context — completed interactions, not pending work. "
                    "Do not re-execute tool calls or commands mentioned in history or summaries."
                ),
            })

        # Enforce the send budget — drop oldest first, keep recent
        # BUDGET_KEEP_RECENT. Per-channel overrides allow hot ops channels
        # to run with a larger window than the default.
        budget = self.context_budget_overrides.get(channel_id, self.context_token_budget)
        messages, budget_dropped = apply_token_budget(messages, budget=budget)
        if budget_dropped > 0:
            log.info(
                "Token budget: dropped %d message(s) for channel %s",
                budget_dropped, channel_id,
            )

        if trace is not None:
            trace.history(
                budget=budget,
                used=sum(estimate_tokens(_content_text(m)) for m in messages),
                candidates=len(candidate_msgs),
                kept_recent=kept_recent_n,
                kept_relevant=kept_relevant_n,
                dropped_relevance=dropped_relevance_n,
                dropped_budget=budget_dropped,
            )
            trace.continuity(self._continuity_source.get(channel_id, "live"))

        return messages

    def get_session_token_usage(self) -> dict[str, dict]:
        """Return per-session token usage for all active sessions."""
        result = {}
        for cid, session in self._sessions.items():
            tokens = session.estimated_tokens
            result[cid] = {
                "estimated_tokens": tokens,
                "message_count": len(session.messages),
                "has_summary": session.has_summary,
                "budget": self.token_budget,
                "budget_pct": (round(tokens / self.token_budget * 100, 1)
                               if self.token_budget > 0 else 0.0),
                "last_active": session.last_active,
            }
        return result

    def get_token_metrics(self) -> dict:
        """Return aggregate token metrics for diagnostics."""
        total_tokens = 0
        session_count = len(self._sessions)
        over_budget = 0
        per_session: dict[str, int] = {}
        for cid, session in self._sessions.items():
            tokens = session.estimated_tokens
            total_tokens += tokens
            per_session[cid] = tokens
            if self.token_budget > 0 and tokens > self.token_budget:
                over_budget += 1
        return {
            "total_tokens": total_tokens,
            "session_count": session_count,
            "over_budget_count": over_budget,
            "token_budget": self.token_budget,
            "per_session": per_session,
        }

    def get_activity_metrics(self) -> dict[str, dict]:
        """Return per-channel activity rates and adaptive compaction parameters."""
        result = {}
        for cid, session in self._sessions.items():
            params = self._get_compaction_params(session)
            result[cid] = {
                "activity_rate": round(params["activity_rate"], 1),
                "compaction_threshold": params["threshold"],
                "summary_chars": params["summary_chars"],
                "keep_ratio": params["keep_ratio"],
                "message_count": len(session.messages),
                "adaptive_enabled": self.adaptive_compaction,
            }
        return result

    def _split_for_compaction(self, session: Session) -> tuple[list[Message], list[Message]]:
        """Decide which messages close into a segment vs stay as raw tail.

        An idle gap takes priority — it is a natural conversation boundary,
        so everything before the gap becomes the segment and everything
        after stays raw. Otherwise the adaptive keep-ratio applies, floored
        at KEEP_TAIL_MIN and capped at max_history so technical threads keep
        a substantial raw tail.
        """
        idle_split = self._find_idle_split(session.messages)
        if idle_split is not None:
            return session.messages[:idle_split], session.messages[idle_split:]

        params = self._get_compaction_params(session)
        keep_count = max(KEEP_TAIL_MIN, round(len(session.messages) * params["keep_ratio"]))
        keep_count = min(keep_count, self.max_history)
        # When token budget triggers compaction with fewer messages than
        # keep_count, reduce keep_count so there's actually something to compact
        if len(session.messages) <= keep_count and len(session.messages) > 2:
            keep_count = max(2, len(session.messages) // 2)
        if keep_count >= len(session.messages):
            return [], session.messages
        return session.messages[:-keep_count], session.messages[-keep_count:]

    @staticmethod
    def _clip_segment_text(text: str) -> str:
        """Enforce the hard segment size at a line boundary, with an explicit
        marker — stored summaries are never silently chopped."""
        if len(text) <= SEGMENT_HARD_CHARS:
            return text
        limit = SEGMENT_HARD_CHARS - len(SEGMENT_TRUNCATION_MARKER)
        clipped = text[:limit]
        last_newline = clipped.rfind("\n")
        if last_newline > limit // 2:
            clipped = clipped[:last_newline]
        return clipped.rstrip() + SEGMENT_TRUNCATION_MARKER

    @staticmethod
    def _parse_segment_metadata(summary_text: str) -> dict:
        """Best-effort extraction of the structured header lines the
        compaction prompt requests. The raw summary is kept regardless."""
        meta: dict = {"topics": [], "entities": [], "decisions": [], "open_threads": []}
        patterns = {
            "topics": re.compile(r"^\[Topics:\s*(.*?)\]\s*$", re.IGNORECASE),
            "entities": re.compile(r"^\[Entities:\s*(.*?)\]\s*$", re.IGNORECASE),
            "decisions": re.compile(r"^\[Decisions:\s*(.*?)\]\s*$", re.IGNORECASE),
            "open_threads": re.compile(r"^\[Open:\s*(.*?)\]\s*$", re.IGNORECASE),
        }
        for line in summary_text.splitlines()[:6]:
            line = line.strip()
            for field_name, pattern in patterns.items():
                m = pattern.match(line)
                if m:
                    raw = m.group(1).strip()
                    if raw and raw.lower() != "none":
                        sep = ";" if field_name in ("decisions", "open_threads") else ","
                        meta[field_name] = [p.strip() for p in raw.split(sep) if p.strip()][:12]
        return meta

    def _append_segment(
        self, session: Session, summary_text: str,
        source_messages: list[Message], *, fallback: bool = False,
    ) -> dict:
        """Build a summary segment with provenance and append it to the session."""
        summary_text = self._clip_segment_text(summary_text.strip())
        participants = sorted({m.user_id for m in source_messages if m.user_id})
        start_ts = source_messages[0].timestamp if source_messages else time.time()
        end_ts = source_messages[-1].timestamp if source_messages else time.time()
        segment = {
            "id": f"seg_{int(end_ts)}_{len(session.summary_segments)}",
            "start_ts": start_ts,
            "end_ts": end_ts,
            "participants": participants,
            "summary": summary_text,
            "source_count": len(source_messages),
            "created_at": time.time(),
            **self._parse_segment_metadata(summary_text),
        }
        if fallback:
            segment["fallback"] = True
        session.summary_segments.append(segment)
        if len(session.summary_segments) > MAX_STORED_SEGMENTS:
            dropped = len(session.summary_segments) - MAX_STORED_SEGMENTS
            session.summary_segments = session.summary_segments[-MAX_STORED_SEGMENTS:]
            log.info(
                "Dropped %d oldest summary segment(s) for channel %s (cap %d)",
                dropped, session.channel_id, MAX_STORED_SEGMENTS,
            )
        return segment

    def _fold_legacy_summary(self, session: Session) -> None:
        """Convert a pre-segment summary string into the first stored segment."""
        if not session.summary:
            return
        legacy = {
            "id": "seg_legacy",
            "start_ts": session.created_at,
            "end_ts": session.last_active,
            "participants": [],
            "summary": session.summary,
            "source_count": 0,
            "created_at": time.time(),
            "legacy": True,
            **self._parse_segment_metadata(session.summary),
        }
        session.summary_segments.insert(0, legacy)
        session.summary = ""
        log.info("Folded legacy summary into segment for channel %s", session.channel_id)

    async def _compact(self, session: Session) -> None:
        """Close older messages into a rolling summary segment.

        Each compaction produces a NEW segment (older segments are kept,
        never re-merged into one paragraph), preserving sequence, decisions,
        and identifiers across long-running channels. A substantial raw tail
        always survives — see _split_for_compaction.
        """
        with self._state_lock:
            revision = self.mutation_revision(session.channel_id)
            to_summarize, to_keep = self._split_for_compaction(session)
        if not to_summarize:
            return

        params = self._get_compaction_params(session)
        summary_chars = params["summary_chars"]
        if params["activity_rate"] > 0:
            log.info(
                "Adaptive compaction for %s: rate=%.1f msg/hr, threshold=%d, "
                "keep=%d/%d, segment_budget=%d chars",
                session.channel_id, params["activity_rate"],
                params["threshold"], len(to_keep), len(session.messages),
                summary_chars,
            )

        # Build conversation text for summarization, attributing speakers
        convo_lines = []
        for m in to_summarize:
            speaker = f"{m.role}[{m.user_id}]" if m.user_id else m.role
            convo_lines.append(f"{speaker}: {m.content[:COMPACTION_SOURCE_MAX_CHARS]}")
        convo_text = "\n".join(convo_lines)

        system_instruction = (
            "Summarize the following conversation slice into a context segment.\n\n"
            "FORMAT:\n"
            "Line 1: [Topics: comma-separated topic tags, e.g. nginx, dns, server-a]\n"
            "Line 2: [Entities: comma-separated identifiers — file paths, "
            "PR numbers, SHAs, hosts, services]\n"
            "Line 3: [Decisions: semicolon-separated decisions made, or none]\n"
            "Line 4: [Open: semicolon-separated unresolved threads, or none]\n"
            "Line 5+: Bullet points of key facts.\n\n"
            "RULES:\n"
            "1. PRESERVE VERBATIM: Hostnames, IPs, UUIDs, file paths, container names, "
            "service names, port numbers, usernames. Never paraphrase identifiers.\n"
            "2. PRESERVE: User preferences, decisions made, successful task outcomes "
            "(what tools accomplished and on which hosts), infrastructure state changes, "
            "and which tool names were used.\n"
            "3. PRESERVE: Error messages, failures, retries, and their outcomes — "
            "these are critical for debugging. Summarize them as: what failed, why, "
            "and whether it was resolved.\n"
            "4. PRESERVE: WHO said or decided what — attribute by the speaker tags "
            "given (e.g. user[1234]), especially with multiple participants.\n"
            "5. OMIT: Intermediate tool iteration details (keep only final outcomes), "
            "conversational filler, greetings, acknowledgments.\n"
            "6. OMIT: Any data not confirmed by actual tool results.\n"
            f"7. Keep the ENTIRE segment under {summary_chars} characters.\n"
            "8. Each bullet: WHAT happened → OUTCOME (host/path/service if applicable)."
        )

        try:
            if not self._compaction_fn:
                raise RuntimeError("No compaction backend configured")
            summary_text = await self._compaction_fn(
                [{"role": "user", "content": convo_text}],
                system_instruction,
            )
            if not isinstance(summary_text, str) or not summary_text.strip():
                raise ValueError("Compaction backend returned an empty summary")

            with self._state_lock:
                if (self._sessions.get(session.channel_id) is not session
                        or session.channel_id in self._pending_reset_epochs
                        or revision != self.mutation_revision(session.channel_id)):
                    return
                self._fold_legacy_summary(session)
                segment = self._append_segment(session, summary_text, to_summarize)
                discarded = list(to_summarize)
                session.messages = to_keep
                self._dirty.add(session.channel_id)
                self._bump_mutation_revision(session.channel_id)
            log.info(
                "Compacted %d messages into segment %s for channel %s (%d segments total)",
                len(discarded), segment["id"], session.channel_id,
                len(session.summary_segments),
            )

            if (self._reflector and len(discarded) >= 5
                    and session.channel_id not in self._ephemeral_channels):
                # Collect all distinct user_ids from discarded messages
                participant_ids = list(dict.fromkeys(
                    m.user_id for m in discarded if m.user_id
                ))
                # Background learning runs under its own cache ID, never
                # the conversation's that triggered the compaction.
                task = asyncio.create_task(in_new_session(
                    self._safe_reflect_compacted(
                        discarded, segment["summary"],
                        user_ids=participant_ids,
                    )
                ))
                self._reflection_tasks.add(task)
                task.add_done_callback(self._reflection_tasks.discard)
        except Exception as e:
            log.error("Failed to compact session: %s", e)
            with self._state_lock:
                if (self._sessions.get(session.channel_id) is session
                        and session.channel_id not in self._pending_reset_epochs
                        and revision == self.mutation_revision(session.channel_id)):
                    self._fallback_compact(session)

    @_owned
    def _fallback_compact(self, session) -> None:
        """Deterministic local compaction when LLM summarization fails.

        Builds an extractive segment from the discarded messages — who
        spoke, what tools were used, first lines — clearly marked as a
        fallback so it can be distinguished from LLM-quality segments.
        """
        keep = self.max_history
        if len(session.messages) <= keep:
            return
        discarded = session.messages[:-keep]
        session.messages = session.messages[-keep:]
        self._bump_mutation_revision(session.channel_id)

        # Build a deterministic summary from discarded messages
        user_ids = set()
        tools_mentioned = set()
        snippets = []
        for msg in discarded:
            if msg.user_id:
                user_ids.add(msg.user_id)
            content = getattr(msg, "content", "") or ""
            first_line = content.split("\n", 1)[0][:120]
            if first_line:
                snippets.append(first_line)
            for marker in ("Tool call:", "tool_name", "run_command", "apply_patch",
                           "browser_", "schedule_", "spawn_agent"):
                if marker in content:
                    tools_mentioned.add(marker.rstrip("_"))
                    break

        parts = [f"[compaction fallback: {len(discarded)} messages trimmed]"]
        if user_ids:
            parts.append(f"Participants: {', '.join(sorted(user_ids))}")
        if tools_mentioned:
            parts.append(f"Tools used: {', '.join(sorted(tools_mentioned))}")
        if snippets:
            sample = snippets[:8]
            parts.append("Recent topics: " + " | ".join(sample))

        self._fold_legacy_summary(session)
        self._append_segment(session, "\n".join(parts), discarded, fallback=True)
        self._dirty.add(session.channel_id)
        log.warning(
            "Fallback compaction for %s: trimmed %d messages into extractive segment",
            session.channel_id, len(discarded),
        )

    def _epochs_path(self) -> Path:
        return self.persist_dir / "reset_epochs.json"

    def _load_reset_epochs(self) -> dict[str, float]:
        try:
            path = self._epochs_path()
            if path.exists():
                raw = json.loads(path.read_text())
                if not isinstance(raw, dict) or any(
                    not isinstance(k, str) or isinstance(v, bool)
                    or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
                    for k, v in raw.items()
                ):
                    raise ValueError("Invalid reset epoch store")
                return {k: float(v) for k, v in raw.items()}
        except Exception as e:
            self._reset_epochs_degraded = True
            log.error(
                "Reset epoch durability degraded: cannot load reset epochs (%s); "
                "archive restoration and pruning suspended; repair store and reload",
                type(e).__name__,
            )
        return {}

    def _save_reset_epochs(self) -> None:
        _atomic_json(self._epochs_path(), self._reset_epochs)

    def _tombstone(self, channel_id: str) -> None:
        """Compatibility entry point; all resets use durable publication."""
        self.reset(channel_id)

    def reset(self, channel_id: str) -> None:
        self.reset_many([channel_id])
        log.info("Session reset for channel %s (archives tombstoned)", channel_id)

    def count(self) -> int:
        return len(self._sessions)

    def ids(self) -> list[str]:
        return list(self._sessions.keys())

    def get(self, channel_id: str) -> Session | None:
        return self._sessions.get(channel_id)

    def exists(self, channel_id: str) -> bool:
        return channel_id in self._sessions

    def items_snapshot(self) -> list[tuple[str, Session]]:
        return list(self._sessions.items())

    def save_reply_files(self, owner: str, channel: str, reply: str, files: list[dict]) -> None:
        """Worker only. Never make a session mutation wait for SQLite."""
        if not owns_reply_channel(owner, channel):
            return

        def is_current() -> bool:
            with self._state_lock:
                session = self.get(channel)
                return (session is not None and session.source == "web"
                        and channel not in self._ephemeral_channels
                        and channel not in self._pending_reset_epochs
                        and any(m.role == "assistant" and m.message_id == reply
                                for m in session.messages))

        with self._reply_writer:
            if is_current():
                # The executor needn't run the reset's worker first. Drain its
                # deletes before inserting files from a newly recreated chat.
                self._drain_reply_clears()
                self.reply_files.save(owner, channel, reply, files, is_current)

    @_owned
    def post_reset_epoch(self, channel: str) -> float:
        return self._reset_epochs.get(channel, 0.0)

    def add_post_with_files(self, owner: str, channel: str, reset_epoch: float,
                            post_id: str, content: str,
                            files: list[dict]) -> tuple[Post, list[dict]] | None:
        """Worker only. Publish the post only after its whole attachment set commits."""
        if not owns_reply_channel(owner, channel):
            return None
        with self._state_lock:
            if (self.post_reset_epoch(channel) != reset_epoch
                    or channel in self._ephemeral_channels
                    or channel in self._pending_reset_epochs):
                return None
            session = self.get_or_create(channel)

        def is_current() -> bool:
            return (session.source in {None, "web"} and self.get(channel) is session
                    and channel not in self._ephemeral_channels
                    and channel not in self._pending_reset_epochs)

        def recheck() -> bool:
            with self._state_lock:
                return is_current()

        with self._reply_writer:
            if not recheck():
                return None
            self._drain_reply_clears()
            descriptors = self.reply_files.save(owner, channel, post_id, files, recheck)
            if not descriptors:
                return None
            with self._state_lock:
                if is_current():
                    session.source = "web"
                    post = self._append_post(session, content, post_id)
                else:
                    post = None
            if post is None:
                self.reply_files.clear_posts({(channel, post_id)})
                return None
        # Make the post reopenable on restart before telling the sender it arrived.
        self._save_sessions(all_sessions=False, only_channel=channel)
        self.flush_post_files()
        return post, descriptors

    def flush_post_files(self) -> None:
        """Reclaim attachment sets removed by the post cap, off the event loop."""
        with self._state_lock:
            if not self._pending_post_clears:
                return
        with self._reply_writer:
            with self._state_lock:
                pending, self._pending_post_clears = self._pending_post_clears, set()
            if pending:
                self.reply_files.clear_posts(pending)

    def _drain_reply_clears(self) -> None:
        """Called with only the sidecar writer lock held."""
        with self._state_lock:
            pending, self._pending_reply_clears = self._pending_reply_clears, set()
        if pending is None or pending:
            self.reply_files.clear(pending)

    def _flush_reply_clears(self) -> None:
        with self._reply_writer:
            self._drain_reply_clears()

    def _schedule_reply_cleanup(self) -> None:
        # Sync callers outside asyncio still finish cleanup before returning.
        # In a running loop submit immediately, even for a fire-and-forget reset.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush_reply_clears()
            return
        future = loop.run_in_executor(None, self._flush_reply_clears)
        self._reply_cleanups.add(future)
        future.add_done_callback(self._reply_cleanups.discard)

    async def wait_for_reply_cleanup(self) -> None:
        """HTTP resets settle pending deletes without blocking or cancelling them."""
        if self._reply_cleanups:
            await asyncio.shield(asyncio.gather(*self._reply_cleanups))

    def reset_many(self, channel_ids: list[str]) -> int:
        removed = self._reset_many(channel_ids)
        self._schedule_reply_cleanup()
        return removed

    def _reset_many(self, channel_ids: list[str]) -> int:
        with self._publication_lock, self._state_lock:
            requested = set(channel_ids)
            if not requested:
                return 0
            # A reset starts a new prompt-cache conversation for each channel.
            for cid in requested:
                forget_channel(cid)
            # An administrative clear can overlap an API request. Its in-memory
            # channel still gets cleared/fenced, but cannot acquire a tombstone.
            ephemeral = requested & self._ephemeral_channels
            ephemeral_removed = sum(cid in self._sessions for cid in ephemeral)
            for cid in ephemeral:
                self._sessions.pop(cid, None)
                self._dirty.discard(cid)
                self._bump_mutation_revision(cid)
            requested -= ephemeral
            if not requested:
                return ephemeral_removed
            if self._reset_epochs_degraded:
                # Never replace an unreadable tombstone ledger with a partial
                # one. Live sessions can still load, accept activity and save.
                raise RuntimeError(
                    "Reset epoch store degraded; repair store and reload before reset",
                )
            removed = ephemeral_removed + sum(cid in self._sessions for cid in requested)
            previous = self._reset_epochs
            self._reset_epochs = {
                **previous, **dict.fromkeys(requested, time.time()),
            }
            try:
                self._save_reset_epochs()
            except Exception as exc:
                self._pending_reset_epochs.update({
                    cid: self._reset_epochs[cid] for cid in requested
                })
                # A failed directory fsync cannot undo an already visible rename.
                # Preserve the published fence, but never acknowledge durability.
                if not isinstance(exc, _PublishedButUnsyncedError):
                    self._reset_epochs = previous
                raise
            for cid in requested:
                self._pending_reset_epochs.pop(cid, None)
                self._sessions.pop(cid, None)
                self._bump_mutation_revision(cid)
                self._dirty.discard(cid)
                try:
                    (self.persist_dir / f"{cid}.json").unlink(missing_ok=True)
                except OSError:
                    log.warning("Reset live file retained; durable epoch fences loading")
            if self._pending_reply_clears is not None:
                self._pending_reply_clears.update(requested)
            return removed

    def clear_all(self) -> int:
        count = self._clear_all()
        self._schedule_reply_cleanup()
        return count

    @_publication_owned
    def _clear_all(self) -> int:
        count = len(self._sessions)
        # Tombstone every channel known from memory, live files, or archives —
        # clear-all means nothing comes back from any of them.
        known = set(self._sessions)
        known.update(p.stem for p in self.persist_dir.glob("*.json")
                     if p.name != "reset_epochs.json")
        archive_dir = self.persist_dir / "archive"
        if archive_dir.exists():
            known.update(p.stem.rsplit("_", 1)[0] for p in archive_dir.glob("*_*.json"))
        self._reset_many(list(known))
        # Include files whose last archive has already aged out.
        self._pending_reply_clears = None
        if count:
            log.info("Cleared all %d sessions (%d channels tombstoned)", count, len(known))
        return count

    @_publication_owned
    def prune(self) -> int:
        if self._reset_epochs_degraded:
            return 0  # keep live sessions available while restoration is suspended
        now = time.time()
        expired = [
            cid
            for cid, s in self._sessions.items()
            if now - s.last_active > self.max_age_seconds
            and cid not in self._pending_reset_epochs
            and cid not in self._ephemeral_channels
        ]
        for cid in expired:
            self._archive_session(cid)
            # Delete the session file so it won't be reloaded on next startup.
            # Data is preserved in the archive directory.
            session_file = self.persist_dir / f"{cid}.json"
            if session_file.exists():
                session_file.unlink()
            del self._sessions[cid]
        if expired:
            log.info("Pruned and archived %d expired sessions", len(expired))
        return len(expired)

    @_owned
    def _archive_session(self, channel_id: str) -> None:
        """Save a session to the archive before pruning."""
        session = self._sessions.get(channel_id)
        if not session or not (
            session.messages or session.posts or session.summary or session.summary_segments
        ):
            return
        if channel_id in self._ephemeral_channels:
            return
        archive_dir = self.persist_dir / "archive"
        archive_dir.mkdir(exist_ok=True)
        timestamp: float = int(session.last_active)
        path = archive_dir / f"{channel_id}_{timestamp}.json"
        while path.exists():
            timestamp = math.nextafter(timestamp, math.inf)
            path = archive_dir / f"{channel_id}_{timestamp}.json"
        data = self._session_data(session)
        # Atomic write: a bare write_text left a truncated newest archive on an
        # OOM/crash mid-write, and _restore_from_archive aborts on the newest
        # file — so one bad write erased the channel despite good older archives.
        _atomic_json(path, data)
        log.info("Archived session %s (%d messages)", channel_id, len(session.messages))
        self._prune_old_archives(archive_dir)

        # Trigger full reflection on the completed session
        if self._reflector and len(session.messages) >= 3:
            session_copy = copy.deepcopy(session)
            # Collect all distinct user_ids from session messages
            participant_ids = list(dict.fromkeys(
                m.user_id for m in session.messages if m.user_id
            ))
            # Its own cache ID: a request in one channel may archive another.
            task = asyncio.create_task(in_new_session(
                self._safe_reflect(session_copy, user_ids=participant_ids)
            ))
            self._reflection_tasks.add(task)
            task.add_done_callback(self._reflection_tasks.discard)

        # Index for semantic + FTS search
        if self._vector_store and self._vector_store.available:
            task = asyncio.create_task(self._safe_index(path))
            self._indexing_tasks.add(task)
            task.add_done_callback(self._indexing_tasks.discard)

    def _prune_old_archives(self, archive_dir: Path) -> None:
        """Enforce size/count caps on the archive directory.

        Archives are knowledge, not garbage: there is deliberately NO
        time-based deletion (restore-on-demand depends on old archives
        surviving). Oldest files are removed only when the directory
        exceeds the configured byte or file-count caps.
        """
        try:
            def archived_at(path: Path) -> float:
                # The time restore orders archives by: the one in the name,
                # else the file's mtime.
                try:
                    return float(path.stem.rsplit("_", 1)[1])
                except (ValueError, IndexError):
                    return path.stat().st_mtime

            # Oldest first by mtime; equal mtimes (a coarse filesystem clock
            # can give two archives the same one) fall back to archived_at.
            files = sorted(archive_dir.glob("*.json"),
                           key=lambda p: (p.stat().st_mtime, archived_at(p)))
            total_bytes = sum(f.stat().st_size for f in files)

            # Protect each channel's most-recent archive so a high-traffic
            # channel can't evict a quiet channel's only restore point.
            # Eviction order: oldest non-protected first; the protected
            # newest-per-channel files are only touched as a last resort to
            # honor a hard cap. "Most recent" is the archive restore would
            # pick, so pruning never deletes the one restore needs.
            newest_per_channel: dict[str, Path] = {}
            for f in files:
                channel = f.stem.rsplit("_", 1)[0]
                current = newest_per_channel.get(channel)
                if current is None or archived_at(f) >= archived_at(current):
                    newest_per_channel[channel] = f
            protected = set(newest_per_channel.values())
            evict_order = [f for f in files if f not in protected]
            evict_order += [f for f in files if f in protected]

            pruned = 0

            def over_cap() -> bool:
                return (
                    self.archive_max_bytes is not None and total_bytes > self.archive_max_bytes
                ) or (
                    self.archive_max_files is not None and len(files) > self.archive_max_files
                )

            for f in evict_order:
                if not over_cap():
                    break
                total_bytes -= f.stat().st_size
                f.unlink()
                files.remove(f)
                pruned += 1
            if pruned:
                log.info(
                    "Pruned %d archive(s) from %s (caps: %s bytes / %s files; "
                    "newest-per-channel protected)",
                    pruned, archive_dir, self.archive_max_bytes, self.archive_max_files,
                )
        except Exception as e:
            log.warning("Archive pruning failed: %s", e)

    async def _safe_index(self, archive_path: Path) -> None:
        """Index an archived session for semantic search, catching all errors."""
        # Only scheduled by _archive_session inside
        # "if self._vector_store and self._vector_store.available:".
        try:
            await self._vector_store.index_session(  # type: ignore[union-attr]
                archive_path, self._embedder,  # type: ignore[arg-type]
            )
        except Exception as e:
            log.error("Session indexing failed for %s: %s", archive_path, e)

    def _search_archives(
        self,
        query_lower: str,
        limit: int,
        channel_id: str | None = None,
        user_id: str | None = None,
        after: float | None = None,
        before: float | None = None,
        seen_segments: set[str] | None = None,
        exclude_message: tuple[str, str] | None = None,
    ) -> list[dict]:
        """Search archived session files for keyword matches (sync, for use in thread)."""
        results: list[dict] = []
        archive_dir = self.persist_dir / "archive"
        seen_segments = seen_segments if seen_segments is not None else set()
        if limit <= 0 or not archive_dir.exists():
            return results
        def archived_at(path: Path) -> float:
            # Restore's ordering: the time in the ``{channel}_{time}`` name,
            # else the file's mtime. Name order would rank by channel id.
            try:
                return float(path.stem.rsplit("_", 1)[1])
            except (ValueError, IndexError):
                try:
                    return path.stat().st_mtime
                except OSError:
                    return 0.0

        archives = sorted(
            archive_dir.glob("*.json"), key=lambda p: (archived_at(p), p.name), reverse=True
        )
        for path in archives:
            try:
                data = json.loads(path.read_text())
                arch_cid = data.get("channel_id", "unknown")
                if channel_id and arch_cid != channel_id:
                    continue
                # Content at or before the channel's reset epoch was purged —
                # it must not resurface via search, mirroring restore.
                reset_epoch = self._reset_epochs.get(arch_cid, 0.0)
                summary = data.get("summary", "")
                if not user_id and summary and query_lower in summary.lower():
                    ts = data.get("last_active", 0)
                    if (after and ts < after) or (before and ts > before) or ts <= reset_epoch:
                        pass
                    else:
                        results.append({
                            "type": "summary",
                            "content": summary[:500],
                            "timestamp": ts,
                            "channel_id": arch_cid,
                            "channel_name": data.get("channel_name"),
                            "is_dm": data.get("is_dm"),
                        })
                        if len(results) >= limit:
                            return results
                for seg in data.get("summary_segments", []):
                    if not _segment_visible_to(seg, user_id):
                        continue
                    text = seg.get("summary", "")
                    if not text or query_lower not in text.lower():
                        continue
                    seg_id = summary_segment_doc_id(arch_cid, seg)
                    ts = seg.get("end_ts", 0)
                    if (seg_id in seen_segments or (after and ts < after) or
                            (before and ts > before) or ts <= reset_epoch):
                        continue
                    seen_segments.add(seg_id)
                    results.append({"type": "summary", "content": text[:500],
                                    "timestamp": ts, "channel_id": arch_cid,
                                    "channel_name": data.get("channel_name"),
                                    "is_dm": data.get("is_dm")})
                    if len(results) >= limit:
                        return results
                for msg in reversed(data.get("messages", [])):
                    if exclude_message == (arch_cid, msg.get("message_id")):
                        continue
                    if user_id and msg.get("user_id") != user_id:
                        continue
                    ts = msg.get("timestamp", 0)
                    if after and ts < after:
                        continue
                    if before and ts > before:
                        continue
                    if ts <= reset_epoch:
                        continue
                    content = msg.get("content", "")
                    if query_lower in content.lower():
                        results.append({
                            "type": msg["role"],
                            "content": content[:500],
                            "timestamp": ts,
                            "channel_id": arch_cid,
                            "user_id": msg.get("user_id"),
                            "message_id": msg.get("message_id"),
                            "channel_name": data.get("channel_name"),
                            "is_dm": data.get("is_dm"),
                        })
                        if len(results) >= limit:
                            return results
            except Exception:
                continue
        return results

    async def search_history(
        self,
        query: str,
        limit: int = 10,
        channel_id: str | None = None,
        user_id: str | None = None,
        after: float | None = None,
        before: float | None = None,
        exclude_message: tuple[str, str] | None = None,
    ) -> list[dict]:
        """Search current and archived sessions for matching messages.

        Optional filters:
        - channel_id: restrict to a single channel
        - user_id: restrict to messages from a specific user
        - after: only messages with timestamp >= after (epoch seconds)
        - before: only messages with timestamp <= before (epoch seconds)
        - exclude_message: (channel id, Discord message id) of the invoking request
        """
        validate_search_query(query)
        if limit <= 0 or not query.strip():
            return []
        query_lower = query.lower()
        results: list[dict] = []
        seen_segments: set[str] = set()

        def _ts_ok(ts: float) -> bool:
            if after is not None and ts < after:
                return False
            if before is not None and ts > before:
                return False
            return True

        # Step 1: keyword search on current sessions
        sessions_iter: Iterable[Session] = self._sessions.values()
        if channel_id:
            s = self._sessions.get(channel_id)
            sessions_iter = [s] if s else []

        for session in sessions_iter:
            if not user_id and session.summary and query_lower in session.summary.lower():
                if _ts_ok(session.last_active):
                    results.append({
                        "type": "summary",
                        "content": session.summary[:500],
                        "timestamp": session.last_active,
                        "channel_id": session.channel_id,
                        "channel_name": session.channel_name,
                        "is_dm": session.is_dm,
                    })
                    if len(results) >= limit:
                        return results
            for seg in session.summary_segments:
                if not _segment_visible_to(seg, user_id):
                    continue
                seg_text = seg.get("summary", "")
                if seg_text and query_lower in seg_text.lower():
                    ts = seg.get("end_ts", session.last_active)
                    seg_id = summary_segment_doc_id(session.channel_id, seg)
                    if _ts_ok(ts) and seg_id not in seen_segments:
                        seen_segments.add(seg_id)
                        results.append({
                            "type": "summary",
                            "content": seg_text[:500],
                            "timestamp": ts,
                            "channel_id": session.channel_id,
                            "channel_name": session.channel_name,
                            "is_dm": session.is_dm,
                        })
                        if len(results) >= limit:
                            return results
            for msg in reversed(session.messages):
                if exclude_message == (session.channel_id, msg.message_id):
                    continue
                if user_id and msg.user_id != user_id:
                    continue
                if not _ts_ok(msg.timestamp):
                    continue
                if query_lower in msg.content.lower():
                    results.append({
                        "type": msg.role,
                        "content": msg.content[:500],
                        "timestamp": msg.timestamp,
                        "channel_id": session.channel_id,
                        "user_id": msg.user_id,
                        "message_id": msg.message_id,
                        "channel_name": session.channel_name,
                        "is_dm": session.is_dm,
                    })
                    if len(results) >= limit:
                        return results

        # Step 2: keyword search on archives (most recent first)
        archive_results = await asyncio.to_thread(
            self._search_archives, query_lower, limit - len(results),
            channel_id, user_id, after, before, seen_segments,
            exclude_message,
        )
        results.extend(archive_results)
        if len(results) >= limit:
            return results[:limit]

        async def _eligible_ranked(fetch, *, segments: bool = False) -> list[dict]:
            """Grow retrieval until eligible slots are filled or exhausted.

            Backend ranking and source priority stay unchanged. Scope, time,
            reset and duplicate candidates cannot consume the caller's budget.
            """
            candidate_limit = max(1, limit)
            existing = {(r.get("channel_id", ""), r.get("timestamp", 0)) for r in results}
            while True:
                candidates = await fetch(candidate_limit)
                selected = []
                seen = set(existing)
                for record in candidates:
                    cid = record.get("channel_id", "")
                    ts = record.get("timestamp", 0)
                    if exclude_message == (cid, record.get("message_id")):
                        continue
                    if ((channel_id and cid != channel_id) or not _ts_ok(ts)
                            or ts <= self._reset_epochs.get(cid, 0.0)
                            or (segments and record.get("doc_id") in seen_segments)):
                        continue
                    key = (cid, ts)
                    if key in seen:
                        continue
                    selected.append(record)
                    seen.add(key)
                    if len(selected) >= limit - len(results):
                        return selected
                if len(candidates) < candidate_limit:
                    return selected
                candidate_limit *= 2

        async def _append_channel_matches() -> None:
            # Full channel history from all users. An FTS execution failure is
            # not equivalent to an empty result set.
            if len(results) < limit and self._channel_logger:
                fts = self._fts_index
                channel_results = []
                if not user_id and fts and hasattr(fts, "search_channel_logs"):
                    channel_results = await _eligible_ranked(
                        lambda count: asyncio.to_thread(
                            fts.search_channel_logs, query, limit=count,
                            channel_id=channel_id,
                        ),
                    )
                if not channel_results and hasattr(self._channel_logger, "search"):
                    if user_id:
                        channel_results = await _eligible_ranked(
                            lambda count: asyncio.to_thread(
                                self._channel_logger.search, query, count, channel_id,
                                author_id=user_id,
                                accept=lambda record: (
                                    _ts_ok(record.get("ts", 0)) and
                                    record.get("ts", 0) > self._reset_epochs.get(
                                        record.get("channel_id", ""), 0.0)),
                            ),
                        )
                    else:
                        # Preserve compatibility with legacy search(query, limit)
                        # implementations; channel scope is filtered below.
                        channel_results = await _eligible_ranked(
                            lambda count: asyncio.to_thread(
                                self._channel_logger.search, query, count,
                            ),
                        )
                seen = {(r.get("channel_id", ""), r.get("timestamp", 0)) for r in results}
                for cr in channel_results:
                    ts = cr.get("timestamp", 0)
                    if not _ts_ok(ts):
                        continue
                    cr_cid = cr.get("channel_id", "")
                    if channel_id and cr_cid != channel_id:
                        continue
                    # Reset content stays purged from channel-log search too.
                    if ts <= self._reset_epochs.get(cr_cid, 0.0):
                        continue
                    key = (cr_cid, ts)
                    if key not in seen:
                        results.append(cr)
                        seen.add(key)
                        if len(results) >= limit:
                            break

        # Step 3: unscoped keyword matches get priority across all three sources
        # before semantic suggestions can consume the remaining result budget.
        if not channel_id:
            await _append_channel_matches()

        # Step 4: hybrid search (FTS5 + semantic) fills remaining slots.
        # Backend failures propagate to the caller rather than masquerading as
        # a keyword-only result set.
        if not user_id and len(results) < limit and self._vector_store:
            hybrid_results = await _eligible_ranked(
                lambda count: self._vector_store.search_hybrid(
                    query, self._embedder, limit=count,
                ), segments=True,
            )
            seen = {(r["channel_id"], r.get("timestamp", 0)) for r in results}
            for hr in hybrid_results:
                if hr.get("doc_id") in seen_segments:
                    continue
                if channel_id and hr.get("channel_id") != channel_id:
                    continue
                ts = hr.get("timestamp", 0)
                if not _ts_ok(ts):
                    continue
                # Reset content stays purged from the semantic index too.
                if ts <= self._reset_epochs.get(hr.get("channel_id", ""), 0.0):
                    continue
                key = (hr["channel_id"], ts)
                if key not in seen:
                    results.append(hr)
                    seen.add(key)
                    if len(results) >= limit:
                        break

        # Explicitly scoped searches keep their existing source priority.
        if channel_id:
            await _append_channel_matches()

        return results

    @_owned
    def scrub_secrets(self, channel_id: str, content: str) -> bool:
        """Remove a message containing secrets from history.

        Safe to call outside the per-channel lock — builds a new list
        and atomically replaces session.messages.
        """
        session = self._sessions.get(channel_id)
        if not session:
            return False
        original = session.messages
        filtered = [m for m in original if content not in m.content]
        removed = len(original) - len(filtered)
        if removed:
            session.messages = filtered
            self._dirty.add(channel_id)
            self._bump_mutation_revision(channel_id)
            log.warning(
                "Scrubbed %d message(s) containing secrets from channel %s",
                removed,
                channel_id,
            )
        return removed > 0

    async def _safe_reflect(
        self, session: Session,
        user_ids: list[str] | None = None,
    ) -> None:
        """Reflect on a completed session, catching all errors."""
        # Only scheduled by _archive_session inside "if self._reflector and ...".
        try:
            await self._reflector.reflect_on_session(  # type: ignore[union-attr]
                session, user_ids=user_ids or ([session.last_user_id]
                    if session.last_user_id else []),
            )
        except Exception as e:
            log.error("Session reflection failed: %s", e)

    async def _safe_reflect_compacted(
        self, messages: list[Message], summary: str,
        user_ids: list[str] | None = None,
    ) -> None:
        """Reflect on compacted messages, catching all errors."""
        # Only scheduled by the compaction path inside "if self._reflector and ...".
        try:
            await self._reflector.reflect_on_compacted(  # type: ignore[union-attr]
                messages, summary, user_ids=user_ids or [],
            )
        except Exception as e:
            log.error("Compaction reflection failed: %s", e)

    def save(self) -> None:
        """Publish revision-owned snapshots, retaining newer work for retry."""
        self._save_sessions(all_sessions=False)

    def save_all(self) -> None:
        """Persist every session (used during shutdown)."""
        self._save_sessions(all_sessions=True)

    def _save_sessions(self, *, all_sessions: bool, only_channel: str | None = None) -> None:
        # Serialize entire publications (including reset); mutations may proceed
        # during I/O, but cannot be acknowledged by an older snapshot.
        with self._publication_lock:
            with self._state_lock:
                channels = list(self._sessions if all_sessions else self._dirty)
                if only_channel is not None:
                    channels = [cid for cid in channels if cid == only_channel]
            for cid in channels:
                with self._state_lock:
                    if cid in self._ephemeral_channels:
                        self._dirty.discard(cid)
                        continue
                    if cid in self._pending_reset_epochs:
                        # Keep this channel dirty/fenced, not the entire bot.
                        log.warning("Session %s save suspended: reset durability unresolved", cid)
                        continue
                    session = self._sessions.get(cid)
                    if session is None:
                        self._dirty.discard(cid)
                        continue
                    revision = self.mutation_revision(cid)
                    data = self._session_data(session)
                    data["reset_epoch"] = self._reset_epochs.get(cid, 0.0)
                try:
                    _atomic_json(self.persist_dir / f"{cid}.json", data)
                except Exception as e:
                    with self._state_lock:
                        self._dirty.add(cid)
                    log.error("Failed to save session %s (kept dirty for retry): %s", cid, e)
                    continue
                with self._state_lock:
                    if (self._sessions.get(cid) is session
                            and revision == self.mutation_revision(cid)):
                        self._dirty.discard(cid)

    @staticmethod
    def _session_data(session: Session) -> dict:
        # 4.42.0 ignores extra session fields but constructs Message(**post).
        # Keep its exact record shape for both live sessions and archives.
        data = asdict(session)
        revisions = {}
        for post in data["posts"]:
            revision = post.pop("revision", 0)
            if revision:
                revisions[post["message_id"]] = revision
        if revisions:
            data["post_revisions"] = revisions
        return data

    @staticmethod
    def _session_from_dict(data: dict) -> Session:
        """Build a Session from persisted JSON, accepting v1 files (no
        schema_version / summary_segments) transparently."""
        messages = [Message(**m) for m in data.get("messages", [])]
        posts = [Post(**m) for m in data.get("posts", [])]
        revisions = data.get("post_revisions", {})
        for post in posts:
            post.revision = revisions.get(post.message_id, post.revision)
        return Session(
            channel_id=data["channel_id"],
            messages=messages,
            created_at=data.get("created_at", time.time()),
            last_active=data.get("last_active", time.time()),
            summary=data.get("summary", ""),
            last_user_id=data.get("last_user_id"),
            summary_segments=data.get("summary_segments", []),
            schema_version=SESSION_SCHEMA_VERSION,
            channel_name=data.get("channel_name"),
            is_dm=data.get("is_dm"),
            source=data.get("source"),
            posts=posts,
        )

    @_publication_owned
    def load(self) -> None:
        for path in self.persist_dir.glob("*.json"):
            if path.name == "reset_epochs.json":
                continue
            try:
                data = json.loads(path.read_text())
                epoch = self._reset_epochs.get(data["channel_id"], 0.0)
                if epoch and data.get("reset_epoch", data.get("created_at", 0.0)) < epoch:
                    continue  # only an explicit reset may suppress a live file
                self._sessions[data["channel_id"]] = self._session_from_dict(data)
                self._continuity_source[data["channel_id"]] = "loaded_live"
            except Exception as e:
                log.error("Failed to load session from %s: %s", path, e)
