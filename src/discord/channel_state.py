"""Per-channel mutable state registry (RFC-001 Phase 2).

Owns the per-channel dictionaries that used to live as ~20 loose fields on
``OdinBot``, plus their housekeeping. Behavior is unchanged — methods are
verbatim moves of the inline logic they replace.

Facade note: five dicts (``channel_locks``, ``cancel_events``,
``pending_files``, ``recent_actions``, ``last_op_details``) plus
``background_tasks`` are also exposed on the bot under their historical
underscore names as ALIASES to these same objects, because external code
and tests read them there (RFC-001 Appendix B). The rest of the names here
are covered by the Appendix B negative contract: nothing outside the
discord package may reach into them.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from ..agents.reports import ReportEndpoint, ReportMailbox, ReportTarget
from ..odin_log import get_logger
from .auto_steer import (
    AUTO_STEER_CHARS_PER_TURN,
    AUTO_STEER_MEDIA_PER_TURN,
    AUTO_STEER_MESSAGES_PER_TURN,
    AUTO_STEER_RECENT_IDS,
)
from .live_updates import LiveUpdateHub
from .steer_notifications import SteerNotifier, finish_steer_notifications, notify_steer

if TYPE_CHECKING:
    import discord

    from .background_task import BackgroundTask

log = get_logger("discord")


STEER_MESSAGE_MAX_CHARS = 4000
STEER_MESSAGES_PER_TURN = 128
# Why recent chat turns stopped accepting agent reports, for a refused
# sender's audit reason. Diagnostic only: an evicted entry reads as unknown.
REPORT_CLOSURES_KEPT = 256

SteerStatus = Literal["queued", "no_turn", "denied", "stopping", "empty", "too_long", "limit"]


@dataclass(frozen=True)
class SteerAdmission:
    """One steering request's admission: its receipt text and outcome class."""

    status: SteerStatus
    message: str
    sequence: int | None = None

    @property
    def queued(self) -> bool:
        return self.status == "queued"


@dataclass
class _AutoClaim:
    """Who owns one auto-steered Discord message id right now.

    ``queued``: the inbox holds it (a cancelled waiter does not release it).
    ``fallback``: closed unconsumed; its waiting task runs it as its own turn
    and retires the claim to recent on completion (releases it if cancelled).
    ``consumed``: in the turn's transcript; held until every checkpoint write
    carrying it has finished, then retired to the bounded recent set.
    """

    inbox: ChatTurnInbox
    sequence: int
    state: str = "queued"
    waiter: bool = True
    inflight: int = 0


@dataclass(frozen=True)
class MessageTicket:
    """An auto-steered message's admission: the exact inbox and sequence.

    ``consumed`` reads that inbox synchronously. The queue drains a FIFO
    prefix and closure removes the pending suffix, so the high-water mark is
    exact; a replacement inbox (a resume) is never consulted.
    """

    inbox: ChatTurnInbox
    sequence: int
    request_id: str
    message_id: str

    @property
    def consumed(self) -> bool:
        return self.inbox.last_consumed_sequence >= self.sequence


class StopResult(str):
    """Text-compatible result with an explicit confirmed-stop signal."""

    confirmed: bool

    def __new__(cls, message: str, *, confirmed: bool = False):
        result = super().__new__(cls, message)
        result.confirmed = confirmed
        return result


@dataclass
class ChatTurnInbox:
    """Process-local steering primitives, shared by the registry and one turn.

    The turn alone consumes the queue; admission and consumption are synchronous
    event-loop operations. Optional item-owned notifier callables are detached
    only on consumption or closure, never installed on the unsteered path.
    """

    requester_id: str = ""
    #: The credential policy an API turn runs with (``src.web.chat.steer_authority``);
    #: ``None`` for Discord turns. Non-admin API steering must present the same.
    requester_authority: tuple | None = None
    inbox: asyncio.Queue = field(default_factory=asyncio.Queue, repr=False)
    event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    inbox_sequence: int = 0
    last_consumed_sequence: int = 0
    inbox_events: list[dict] = field(default_factory=list)
    accepting: bool = True
    #: Upward reports from agents this turn spawned: a separate queue that
    #: shares only the owner key. It never wakes, interrupts or changes the
    #: steering above (docs/agent-transcript-contract.md "Upward reports").
    reports: ReportMailbox = field(default_factory=ReportMailbox, repr=False)
    #: Auto-steer (``discord.auto_steer``): True only for a Discord chat turn
    #: a person started. Its charges against the per-turn limits survive a
    #: resume (recovered from the transcript); pending items charge only the
    #: inbox that admitted them.
    auto_steer_target: bool = False
    #: Whether this turn's checkpoints record absorbed follow-ups (durability
    #: on): their claims then stay until those writes finish.
    absorbs_durably: bool = False
    auto_items: int = 0
    auto_chars: int = 0
    auto_media: int = 0
    #: Workspace pins of consumed follow-ups, released when steering closes.
    pins: list = field(default_factory=list, repr=False)
    #: The turn's final generation is underway: other people's messages keep
    #: their own turn so they cannot cost the requester the answer.
    last_generation: bool = False


class ChannelStateRegistry:
    """Per-channel conversation state + bounded caches + housekeeping."""

    def __init__(
        self,
        *,
        processed_messages_max: int = 100,
        bot_msg_buffer_delay: float = 2.0,
        bot_msg_buffer_max: int = 20,
        recent_actions_max: int = 10,
        recent_actions_expiry: float = 3600.0,
        background_tasks_max: int = 20,
        cleanup_interval: float = 300.0,
    ) -> None:
        # Per-channel lock to prevent concurrent processing of the same message
        self.channel_locks: dict[str, asyncio.Lock] = {}
        # Per-channel cancellation for /stop command
        self.cancel_events: dict[str, asyncio.Event] = {}
        self._cancel_request_ids: dict[str, str] = {}
        self.active_requests: dict[str, str] = {}
        # The task that registered each active request. A session reset does
        # not end that turn, so cleanup keeps ownership while the task runs.
        self._active_request_tasks: dict[str, asyncio.Task] = {}
        # Request-owned like _stop_waiters, never a channel-only mailbox.
        self._steer_inboxes: dict[tuple[str, str], ChatTurnInbox] = {}
        self._steering_closed = False
        # Auto-steer claims by Discord message id: queued, consumed or held
        # by the fallback owner, then bounded recent dedup after handling.
        self._auto_claims: dict[str, _AutoClaim] = {}
        self._auto_recent: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._report_closures: collections.OrderedDict[tuple[str, str], str] = (
            collections.OrderedDict()
        )
        # Per-channel completion signal for an owned /stop. Created lazily by
        # request_stop so set_active_request remains event-loop agnostic.
        self.stop_results: dict[str, asyncio.Future[str]] = {}
        self._stop_waiters: dict[tuple[str, str], asyncio.Future[str]] = {}
        # Pending file attachments from skills — per-channel to avoid cross-channel leaks
        self.pending_files: dict[str, list[tuple[bytes, str]]] = {}
        # Track recently processed message IDs to prevent duplicate handling
        self.processed_messages: collections.OrderedDict[int, None] = collections.OrderedDict()
        self.processed_messages_max = processed_messages_max
        # Bot message buffer: accumulate rapid-fire bot messages before processing
        # Key: (channel_id, author_id) → original messages (including attachments)
        self.bot_msg_buffer: dict[tuple[str, str], list[discord.Message]] = {}
        self.bot_msg_tasks: dict[tuple[str, str], asyncio.Task] = {}
        # Installed with the gateway supervisor. A false result fences a
        # delivery that would start after its attachment began closing.
        self.track_delivery_task: Callable[..., bool] | None = None
        self.bot_msg_buffer_delay = bot_msg_buffer_delay  # seconds to wait for more
        self.bot_msg_buffer_max = bot_msg_buffer_max  # max messages per bot+channel
        # Recent tool executions for conversational context (system prompt)
        # Per-channel: {channel_id: [(timestamp, entry_text), ...]}
        self.recent_actions: dict[str, list[tuple[float, str]]] = {}
        # Per-channel tool input/result details from the most recent tool
        # loop — consumed by post-operation reflection.
        self.last_op_details: dict[str, list[dict]] = {}
        self.recent_actions_max = recent_actions_max
        self.recent_actions_expiry = recent_actions_expiry  # seconds
        # Background task tracking
        self.background_tasks: dict[str, BackgroundTask] = {}
        self.background_tasks_max = background_tasks_max
        # Opt-in Discord live updates: note admission, transport fence and the
        # note sends a retiring gateway attachment cleans up.
        self.live_updates = LiveUpdateHub()
        # Throttled housekeeping
        self.last_cleanup: float = 0.0
        self.cleanup_interval = cleanup_interval

    # -- request lifecycle --------------------------------------------------

    def lock_for(self, channel_id: str) -> asyncio.Lock:
        return self.channel_locks.setdefault(channel_id, asyncio.Lock())

    def cancel_event(self, channel_id: str) -> asyncio.Event:
        return self.cancel_events.setdefault(channel_id, asyncio.Event())

    def is_cancelled(self, channel_id: str) -> bool:
        ev = self.cancel_events.get(channel_id)
        return bool(ev and ev.is_set())

    def set_active_request(
        self,
        channel_id: str,
        request_id: str,
        cancel_event: asyncio.Event | None = None,
    ) -> asyncio.Event:
        """Bind a fresh cancellation event to the new request owner.

        An existing turn retains its own Event object; replacing the channel
        mapping must never clear that old object's already-delivered stop.
        """
        event = cancel_event or asyncio.Event()
        event.clear()
        previous = self.active_requests.get(channel_id)
        if previous is not None:
            self.close_reports(channel_id, previous, "replaced")
            self.close_steer_inbox(channel_id, previous)
        self.cancel_events[channel_id] = event
        self._cancel_request_ids[channel_id] = request_id
        self.active_requests[channel_id] = request_id
        try:
            owner = asyncio.current_task()
        except RuntimeError:  # no running loop (synchronous callers)
            owner = None
        if owner is None:
            self._active_request_tasks.pop(channel_id, None)
        else:
            self._active_request_tasks[channel_id] = owner
        # The public channel alias follows the new owner, but an old
        # request's waiter remains request-owned until that request durably
        # settles. Replacement must not publish a false terminal result.
        self.stop_results.pop(channel_id, None)
        return event

    def bind_steer_inbox(
        self, channel_id: str, request_id: str, inbox: ChatTurnInbox
    ) -> None:
        """Bind only to the still-current owner, never to its replacement."""
        key = (channel_id, request_id)
        if self._steering_closed or self.active_requests.get(channel_id) != request_id:
            inbox.accepting = False
            # A refused bind leaves no accepting report endpoint either.
            reason = "shutdown" if self._steering_closed else "replaced"
            inbox.reports.close(reason)
            self._remember_report_closure(key, reason)
            return
        existing = self._steer_inboxes.get(key)
        if existing is inbox:
            return
        if existing is not None:
            self.close_reports(channel_id, request_id, "replaced")
            self.close_steer_inbox(channel_id, request_id)
        # A validated (re)bind is a fresh report incarnation for the same
        # logical owner; surviving agents' reports route here from now on.
        inbox.reports.recipient = ReportTarget.for_turn(channel_id, request_id).recipient
        self._report_closures.pop(key, None)
        self._steer_inboxes[key] = inbox

    def close_reports(self, channel_id: str, request_id: str, reason: str) -> None:
        """Close only this owner's report queue, recording why (first reason wins)."""
        inbox = self._steer_inboxes.get((channel_id, request_id))
        if inbox is not None and inbox.reports.accepting:
            inbox.reports.close(reason)
            self._remember_report_closure((channel_id, request_id), reason)

    def _remember_report_closure(self, key: tuple[str, str], reason: str) -> None:
        self._report_closures[key] = reason
        self._report_closures.move_to_end(key)
        while len(self._report_closures) > REPORT_CLOSURES_KEPT:
            self._report_closures.popitem(last=False)

    def report_endpoint(self, channel_id: str, request_id: str) -> ReportEndpoint:
        """Resolve a chat turn's logical owner for one report admission.

        As with admit_steer, no await separates lookup from the caller's
        enqueue. A resumed turn re-binds the same (channel, request) key, so
        its surviving agents reach the new mailbox; a different request never.
        """
        key = (channel_id, request_id)
        inbox = self._steer_inboxes.get(key)
        if (
            inbox is None
            or not inbox.reports.accepting
            or self.active_requests.get(channel_id) != request_id
        ):
            reason = self._report_closures.get(key)
            if reason is None and self._steering_closed:
                reason = "shutdown"
            return ReportEndpoint("closed", reason=reason)
        if self._cancel_request_ids.get(channel_id) == request_id and self.is_cancelled(channel_id):
            return ReportEndpoint("stopping")
        return ReportEndpoint("open", inbox.reports)

    def close_steer_inbox(self, channel_id: str, request_id: str) -> None:
        """Close this owner only; queued directives cannot be consumed later.

        Notify pending items independently of terminal persistence and /stop.
        Popping the ownership key and items makes repeated/late cleanup a no-op.
        Pending agent reports are discarded too, even with no steering queued.
        """
        inbox = self._steer_inboxes.pop((channel_id, request_id), None)
        if inbox is not None:
            if inbox.reports.accepting:
                inbox.reports.close("finished")
                self._remember_report_closure((channel_id, request_id), "finished")
            inbox.accepting = False
            while not inbox.inbox.empty():
                item = inbox.inbox.get_nowait()
                inbox.inbox_events.append({
                    "event": "closed", "sequence": item["sequence"], "at": time.time(),
                })
                inbox.event.clear()
                if item.get("kind") == "message":
                    self._discard_auto_item(inbox, item)
                notify_steer(item, "closed")
            if inbox.pins:
                from .attachments import release_workspace_pins

                pins, inbox.pins = inbox.pins, []
                release_workspace_pins(pins)
            if self._auto_claims:
                # Consumed follow-ups no checkpoint write still carries.
                for message_id, claim in list(self._auto_claims.items()):
                    if claim.inbox is inbox and claim.state == "consumed" and not claim.inflight:
                        self._retire_claim(message_id)

    async def shutdown_steering(self) -> None:
        """Best-effort receipts before graceful restart disconnects Discord."""
        self._steering_closed = True
        for channel_id, request_id in list(self._steer_inboxes):
            self.close_reports(channel_id, request_id, "shutdown")
            self.close_steer_inbox(channel_id, request_id)
        await finish_steer_notifications()

    def request_steer(
        self,
        channel_id: str,
        message: str,
        *,
        user_id: str,
        is_admin: bool = False,
        notifier: SteerNotifier | None = None,
    ) -> str:
        """Discord ``/steer``'s text receipt for :meth:`admit_steer`."""
        return self.admit_steer(
            channel_id, message, user_id=user_id, is_admin=is_admin, notifier=notifier,
        ).message

    def admit_steer(
        self,
        channel_id: str,
        message: str,
        *,
        user_id: str,
        is_admin: bool = False,
        notifier: SteerNotifier | None = None,
        authority: tuple | None = None,
    ) -> SteerAdmission:
        """Atomically authorize and enqueue against the current request ID.

        As with request_stop, no await separates owner lookup from delivery.
        A late cleanup can only remove its own (channel_id, request_id) key.
        Steering never changes the turn's requester/tool-execution authority:
        an API caller's *authority* must also equal the turn's, so a narrower
        credential sharing the user ID cannot drive a broader turn.
        """
        request_id = self.active_requests.get(channel_id)
        inbox = self._steer_inboxes.get((channel_id, request_id)) if request_id else None
        if inbox is None or not inbox.accepting:
            return SteerAdmission(
                "no_turn", "No running chat turn accepting steering in this channel."
            )
        if not is_admin and (
            user_id != inbox.requester_id
            or (authority is not None and authority != inbox.requester_authority)
        ):
            return SteerAdmission(
                "denied", "Access denied. Only the turn's requester or an admin may steer it."
            )
        if self._cancel_request_ids.get(channel_id) == request_id and self.is_cancelled(channel_id):
            return SteerAdmission(
                "stopping", "The current task is stopping; steering was not queued."
            )
        if not message.strip():
            return SteerAdmission("empty", "Message cannot be empty.")
        if len(message) > STEER_MESSAGE_MAX_CHARS:
            return SteerAdmission(
                "too_long",
                f"Steering messages must be at most {STEER_MESSAGE_MAX_CHARS} characters.",
            )
        if inbox.inbox_sequence >= STEER_MESSAGES_PER_TURN:
            return SteerAdmission(
                "limit", "This turn's steering limit has been reached; message was not queued."
            )
        inbox.inbox_sequence += 1
        sequence = inbox.inbox_sequence
        item: dict = {"sequence": sequence, "text": message, "user_id": user_id}
        if notifier is not None:
            item["notifier"] = notifier
        inbox.inbox.put_nowait(item)
        inbox.inbox_events.append({"event": "queued", "sequence": sequence, "at": time.time()})
        inbox.event.set()
        log.info(
            "Queued steering %d for request %s in channel %s", sequence, request_id, channel_id
        )
        return SteerAdmission(
            "queued", f"Message queued (sequence {sequence}; not yet consumed).", sequence
        )

    # -- auto-steer (discord.auto_steer) --------------------------------------

    def auto_steer_claimed(self, message_id: str) -> bool:
        """A copy of this Discord message is pending in or absorbed by a turn."""
        return message_id in self._auto_claims or message_id in self._auto_recent

    def admit_message(
        self,
        channel_id: str,
        *,
        user_id: str,
        message_id: str,
        display_name: str,
        text: str,
        media_blocks: list[dict],
        content_digest: str,
        workspace_ids: list[str],
        record: Callable[[], None],
        everyone: bool = False,
        sender_may_steer: bool = False,
        has_attachments: bool = False,
    ) -> MessageTicket | Literal["duplicate"] | None:
        """Offer a person's follow-up to a running Discord chat turn.

        As with admit_steer, no await separates the owner lookup, the claim
        and the enqueue. ``None`` means the message takes today's path (its
        own turn after the lock); ``"duplicate"`` means a copy of this Discord
        message is already claimed, so this copy is dropped. Only a Discord
        chat turn a person started is a target, and it keeps its requester's
        identity and permissions. The requester's follow-ups are admitted;
        with ``everyone`` (the auto-steer "everyone" sub-setting) so is a
        text-only message from anyone who may /steer the turn on purpose
        (``sender_may_steer``: an admin). Another person's attachments, media
        or retained files never enter someone else's turn.
        """
        if self.auto_steer_claimed(message_id):
            return "duplicate"
        request_id = self.active_requests.get(channel_id)
        if request_id is None:
            return None
        inbox = self._steer_inboxes.get((channel_id, request_id))
        if inbox is None or not inbox.accepting or not inbox.auto_steer_target:
            return None
        requester = user_id == inbox.requester_id
        if not requester and not (
            everyone
            and sender_may_steer
            and not media_blocks
            and not has_attachments
            and not inbox.last_generation
        ):
            return None
        if message_id == request_id:
            # The intake cache may have evicted the running request itself.
            # Without a ledger its own redelivery would look like a follow-up.
            return "duplicate"
        if self._cancel_request_ids.get(channel_id) == request_id and self.is_cancelled(channel_id):
            return None
        chars, media = len(text), len(media_blocks)
        if (
            (not text.strip() and not media)
            or inbox.inbox_sequence >= STEER_MESSAGES_PER_TURN
            or inbox.auto_items >= AUTO_STEER_MESSAGES_PER_TURN
            or inbox.auto_chars + chars > AUTO_STEER_CHARS_PER_TURN
            or inbox.auto_media + media > AUTO_STEER_MEDIA_PER_TURN
        ):
            return None
        from .attachments import hold_workspace_pins

        inbox.inbox_sequence += 1
        sequence = inbox.inbox_sequence
        inbox.auto_items += 1
        inbox.auto_chars += chars
        inbox.auto_media += media
        item: dict = {
            "sequence": sequence,
            "kind": "message",
            "text": text,
            "user_id": user_id,
            "requester": requester,
            "display_name": display_name,
            "message_id": message_id,
            "media_blocks": list(media_blocks),
            "content_digest": content_digest,
            "chars": chars,
            "media": media,
            "record": record,
            # Held from enqueue: a waiter cancelled before consumption can no
            # longer let cleanup delete files the turn will read.
            "pins": hold_workspace_pins(channel_id, workspace_ids) if workspace_ids else [],
        }
        item["settle"] = lambda: self._settle_auto_item(inbox, item)
        self._auto_claims[message_id] = _AutoClaim(inbox, sequence)
        inbox.inbox.put_nowait(item)
        inbox.inbox_events.append({"event": "queued", "sequence": sequence, "at": time.time()})
        inbox.event.set()
        log.info(
            "Queued message %d for request %s in channel %s", sequence, request_id, channel_id
        )
        return MessageTicket(inbox, sequence, request_id, message_id)

    def release_auto_claim(self, ticket: MessageTicket, *, completed: bool = False) -> None:
        """The ticket's waiting intake task finished (its item was consumed,
        it ran as its own turn, or the task was cancelled)."""
        claim = self._claim_of(ticket.message_id, ticket.inbox, ticket.sequence)
        if claim is None:
            return
        if claim.state == "queued":
            claim.waiter = False  # the inbox still owns the queued item
        elif claim.state == "fallback":
            if completed:
                self._retire_claim(ticket.message_id)
            else:
                self._auto_claims.pop(ticket.message_id, None)

    @contextlib.asynccontextmanager
    async def auto_claim_held(self, ticket: MessageTicket | None) -> AsyncIterator[None]:
        """Mark the waiting task's whole life, the lock wait included;
        nothing at all without a ticket."""
        completed = False
        try:
            yield
            completed = True
        finally:
            if ticket is not None:
                self.release_auto_claim(ticket, completed=completed)

    def absorption_dispatched(self, message_ids: tuple[str, ...]) -> None:
        """A checkpoint write carrying these consumed follow-ups started."""
        for message_id in message_ids:
            claim = self._auto_claims.get(message_id)
            if claim is not None and claim.state == "consumed":
                claim.inflight += 1

    def absorption_settled(self, message_ids: tuple[str, ...]) -> None:
        """That write's worker finished (committed or failed): the ids are now
        durable or definitively not, so they retire to bounded dedup."""
        for message_id in message_ids:
            claim = self._auto_claims.get(message_id)
            if claim is not None and claim.state == "consumed":
                claim.inflight = max(0, claim.inflight - 1)
                if not claim.inflight:
                    self._retire_claim(message_id)

    def _claim_of(
        self, message_id: str, inbox: ChatTurnInbox, sequence: int
    ) -> _AutoClaim | None:
        claim = self._auto_claims.get(message_id)
        if claim is not None and claim.inbox is inbox and claim.sequence == sequence:
            return claim
        return None

    def _retire_claim(self, message_id: str) -> None:
        self._auto_claims.pop(message_id, None)
        self._auto_recent[message_id] = None
        self._auto_recent.move_to_end(message_id)
        while len(self._auto_recent) > AUTO_STEER_RECENT_IDS:
            self._auto_recent.popitem(last=False)

    def _settle_auto_item(self, inbox: ChatTurnInbox, item: dict) -> None:
        """Consumed: the pins move to the turn; the claim is held until the
        checkpoint recording it finishes (at once with no durable writes)."""
        message_id = item["message_id"]
        claim = self._claim_of(message_id, inbox, item["sequence"])
        if claim is not None:
            claim.state = "consumed"
            if not inbox.absorbs_durably:
                self._retire_claim(message_id)
        inbox.pins.extend(item.pop("pins", None) or ())

    def _discard_auto_item(self, inbox: ChatTurnInbox, item: dict) -> None:
        """Closed unconsumed: release its pins; its claim passes to the
        waiting intake task (the single fallback owner), or is released if
        that task is already gone."""
        pins = item.pop("pins", None)
        if pins:
            from .attachments import release_workspace_pins

            release_workspace_pins(pins)
        claim = self._claim_of(item["message_id"], inbox, item["sequence"])
        if claim is not None:
            if claim.waiter:
                claim.state = "fallback"
            else:
                self._auto_claims.pop(item["message_id"], None)

    def request_stop(
        self, channel_id: str
    ) -> tuple[str, asyncio.Future[str]] | None:
        """Atomically target the current request and set its cancel event.

        No await occurs inside this method, so a terminal cleanup cannot land
        between observing an active owner and setting a stale event that would
        poison the next request.
        """
        request_id = self.active_requests.get(channel_id)
        if request_id is None:
            return None
        event = self.cancel_events.get(channel_id)
        if event is None or self._cancel_request_ids.get(channel_id) != request_id:
            # Compatibility for owners registered without an explicit event;
            # never borrow an event bound to another request.
            event = asyncio.Event()
            self.cancel_events[channel_id] = event
            self._cancel_request_ids[channel_id] = request_id
        key = (channel_id, request_id)
        waiter = self._stop_waiters.get(key)
        if waiter is None:
            waiter = asyncio.get_running_loop().create_future()
            self._stop_waiters[key] = waiter
        self.stop_results[channel_id] = waiter
        event.set()
        return request_id, waiter

    def finish_stop(self, channel_id: str, request_id: str, result: str) -> None:
        """Publish this request's terminal /stop result to its slash waiter."""
        waiter = self._stop_waiters.pop((channel_id, request_id), None)
        if waiter is not None and not waiter.done():
            waiter.set_result(StopResult(result, confirmed=True))
        if self.stop_results.get(channel_id) is waiter:
            self.stop_results.pop(channel_id, None)

    def expire_stop_waiter(
        self,
        channel_id: str,
        request_id: str,
        waiter: asyncio.Future[str],
    ) -> None:
        """Drop a slash waiter after its bounded caller timeout."""
        key = (channel_id, request_id)
        if self._stop_waiters.get(key) is waiter:
            self._stop_waiters.pop(key, None)
        if self.stop_results.get(channel_id) is waiter:
            self.stop_results.pop(channel_id, None)

    def clear_active_request(
        self,
        channel_id: str,
        request_id: str,
        *,
        resolve_stop_waiter: bool = True,
    ) -> None:
        """Clear request ownership only when *request_id* still owns it.

        A failed durable cancellation passes ``resolve_stop_waiter=False`` so
        the slash command reaches its bounded, truthful timeout instead of a
        cleanup path publishing an acknowledgement without a terminal record.
        """
        self.close_steer_inbox(channel_id, request_id)
        if self.active_requests.get(channel_id) == request_id:
            waiter = self._stop_waiters.get((channel_id, request_id))
            if resolve_stop_waiter:
                self._stop_waiters.pop((channel_id, request_id), None)
                if waiter is not None and not waiter.done():
                    waiter.set_result(
                        StopResult("Task had already finished before /stop took effect.")
                    )
                if self.stop_results.get(channel_id) is waiter:
                    self.stop_results.pop(channel_id, None)
            self.active_requests.pop(channel_id, None)
            self._active_request_tasks.pop(channel_id, None)
            if self._cancel_request_ids.get(channel_id) == request_id:
                self._cancel_request_ids.pop(channel_id, None)
                ev = self.cancel_events.get(channel_id)
                if ev is not None:
                    ev.clear()

    # -- message dedup -------------------------------------------------------

    def seen_message(self, message_id: int) -> bool:
        """Record a message id; True if it was already processed (duplicate)."""
        if message_id in self.processed_messages:
            return True
        if self._auto_claims or self._auto_recent:
            # An auto-steered copy is pending, absorbed or waiting to run as
            # its own turn: even after the bounded cache above forgot it.
            if self.auto_steer_claimed(str(message_id)):
                return True
        self.processed_messages[message_id] = None
        # Keep bounded — remove oldest entries (OrderedDict preserves insertion order)
        while len(self.processed_messages) > self.processed_messages_max:
            self.processed_messages.popitem(last=False)
        return False

    # -- recent actions ------------------------------------------------------

    def track_action(
        self,
        tool_name: str,
        tool_input: dict,
        result_preview: str,
        elapsed_ms: int,
        channel_id: str | None = None,
        *,
        failed: bool = False,
    ) -> None:
        """Record a tool execution for conversational context injection.

        Formatting moved verbatim from ``OdinBot._track_recent_action``
        (RFC-002 P4). Actions are stored per-channel so that channel A's
        tool results don't leak into channel B's system prompt. Each entry
        carries a real timestamp for time-based expiry (1 hour).
        """
        if not channel_id:
            return  # No channel context — nothing to inject later

        from datetime import UTC, datetime

        from .tool_loop_helpers import _scrub_tool_input_for_storage

        ts = datetime.now(UTC).strftime("%H:%M UTC")
        safe_input = _scrub_tool_input_for_storage(tool_name, tool_input)
        inp_summary = ", ".join(f"{k}={v}" for k, v in safe_input.items() if isinstance(v, str))
        if len(inp_summary) > 100:
            inp_summary = inp_summary[:100] + "..."
        status = "ERROR" if failed or "error" in result_preview.lower()[:50] else "OK"
        entry = f"- [{ts}] `{tool_name}`({inp_summary}) → {status} ({elapsed_ms}ms)"

        self.track_recent_action(channel_id, entry)

    def track_recent_action(self, channel_id: str, entry: str) -> None:
        actions = self.recent_actions.setdefault(channel_id, [])
        actions.append((time.time(), entry))
        # Cap per-channel list
        if len(actions) > self.recent_actions_max:
            self.recent_actions[channel_id] = actions[-self.recent_actions_max :]

    def recent_entries(self, channel_id: str) -> list[str]:
        """Non-expired recent-action entries for a channel, oldest first."""
        now = time.time()
        return [
            entry
            for ts, entry in self.recent_actions.get(channel_id, [])
            if now - ts < self.recent_actions_expiry
        ]

    # -- housekeeping ---------------------------------------------------------

    def cleanup(self, *, active_channels: set[str]) -> None:
        """Remove stale per-channel entries — verbatim move of the channel-state
        portion of the old _cleanup_stale_caches."""
        now = time.time()
        # Clean up recent_actions: remove channels with all expired entries
        expired_channels = []
        for channel_id, actions in self.recent_actions.items():
            actions[:] = [
                (ts, entry) for ts, entry in actions if now - ts < self.recent_actions_expiry
            ]
            if not actions:
                expired_channels.append(channel_id)
        for channel_id in expired_channels:
            del self.recent_actions[channel_id]

        # Clean up channel_locks for channels no longer in active sessions.
        # A lock that is currently HELD must not be deleted: an in-flight
        # request in a channel whose session was just reset/purged still owns
        # its lock, and dropping it lets the next message setdefault() a fresh
        # lock, so two handlers run concurrently in the same channel.
        stale_locks = [
            cid
            for cid, lock in self.channel_locks.items()
            if cid not in active_channels and not lock.locked()
        ]
        for cid in stale_locks:
            del self.channel_locks[cid]

        # Clean up pending_files for channels no longer active
        stale_files = [cid for cid in self.pending_files if cid not in active_channels]
        for cid in stale_files:
            leaked = self.pending_files.pop(cid, [])
            if leaked:
                log.warning("Evicted %d stale pending file(s) for channel %s", len(leaked), cid)

        # Clean up stale cancel events and active request tracking. A turn
        # still running in a channel whose session was reset/purged keeps its
        # ownership (like its lock above), so /stop and steering still reach it.
        def turn_running(cid: str) -> bool:
            task = self._active_request_tasks.get(cid)
            return task is not None and not task.done()

        stale_cancel = [
            cid
            for cid, ev in self.cancel_events.items()
            if cid not in active_channels and not ev.is_set() and not turn_running(cid)
        ]
        for cid in stale_cancel:
            del self.cancel_events[cid]
            self._cancel_request_ids.pop(cid, None)
        stale_active = [
            cid
            for cid in self.active_requests
            if cid not in active_channels
            and not self.cancel_events.get(cid, asyncio.Event()).is_set()
            and not turn_running(cid)
        ]
        for cid in stale_active:
            request_id = self.active_requests.get(cid)
            if request_id is not None:
                self.clear_active_request(cid, request_id)

        # A terminal request normally removes its stop waiter through
        # clear_active_request. This is only a bounded orphan sweep for legacy
        # or partially initialized state with no active owner.
        for cid in list(self.stop_results):
            if cid not in self.active_requests and cid not in active_channels:
                waiter = self.stop_results.pop(cid)
                if not waiter.done():
                    waiter.set_result(StopResult("No active task in this channel."))
        for key, waiter in list(self._stop_waiters.items()):
            if key[0] not in self.active_requests and key[0] not in active_channels:
                self._stop_waiters.pop(key, None)
                if not waiter.done():
                    waiter.set_result(StopResult("No active task in this channel."))
