"""WebSocket handler for live log/event streaming and web chat.

Endpoint: /api/ws
- Client sends: {"subscribe": "logs"} or {"subscribe": "events"}
- Server sends: {"type": "log", "line": "..."} or {"type": "event", ...}
- Client sends: {"type": "chat", "content": "..."}
- Server sends: {"type": "chat_response", "content": "...", "tool_calls": [...]}
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import json
import os
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp
from aiohttp import WSCloseCode, web

from ..error_presentation import format_user_facing_error, user_facing_llm_failure
from ..odin_log import get_logger
from .authentication import credential_equals, current_session_identity, resolve_credential
from .chat import (
    INVALID_MESSAGE_ID,
    MAX_CHAT_CONTENT_LEN,
    ChatMessageIdError,
    process_web_chat,
    valid_message_id,
)
from .uploads import (
    INVALID_ATTACHMENTS,
    WEB_UPLOADS,
    UploadError,
    UploadStore,
    valid_attachments,
)

if TYPE_CHECKING:
    from ..discord.client import OdinBot

log = get_logger("web.ws")

# WebSocket bearer credential carrier: browsers cannot set an Authorization
# header on a WebSocket, so the token rides a subprotocol as
# ``odin.bearer.<base64url(token, unpadded)>`` — header-borne, never logged
# by access journals, echoed back in the handshake per RFC 6455.
BEARER_SUBPROTOCOL_PREFIX = "odin.bearer."


def _bearer_subprotocol(request: web.Request) -> str | None:
    """The client-offered odin bearer subprotocol, verbatim (for echo)."""
    header = request.headers.get("Sec-WebSocket-Protocol", "")
    for offered in header.split(","):
        candidate = offered.strip()
        if candidate.startswith(BEARER_SUBPROTOCOL_PREFIX):
            return candidate
    return None


def _decode_bearer_subprotocol(offered: str | None) -> str:
    """Decode the token from the offered subprotocol; '' when absent/bad."""
    if not offered:
        return ""
    payload = offered[len(BEARER_SUBPROTOCOL_PREFIX) :]
    padding = "=" * (-len(payload) % 4)
    try:
        return base64.urlsafe_b64decode(payload + padding).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return ""


# How many lines to send from the end of the log when a client first subscribes
_LOG_TAIL_LINES = 50
_LOG_READ_BLOCK = 8192
# Poll interval for checking new log lines
_LOG_POLL_INTERVAL = 1.0


def _read_log_tail(path: Path) -> tuple[list[str], int, tuple[int, int]]:
    """Read only the last complete records, in bounded backwards blocks.

    Memory is proportional to the returned records plus one block, not the
    file. Discard an unfinished final record without accumulating its bytes.
    Return the position after the final newline so a later write can finish it.
    """
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        pos = stat.st_size
        complete_pos = 0
        chunks = []
        newlines = 0
        found_end = False
        while pos and newlines <= _LOG_TAIL_LINES:
            size = min(pos, _LOG_READ_BLOCK)
            pos -= size
            handle.seek(pos)
            block = handle.read(size)
            if not found_end:
                end = block.rfind(b"\n")
                if end < 0:
                    continue
                complete_pos = pos + end + 1
                block = block[:end + 1]
                found_end = True
            chunks.append(block)
            newlines += block.count(b"\n")
        data = b"".join(reversed(chunks))
        if pos:
            # The first block begins mid-record; never emit that fragment.
            data = data[data.find(b"\n") + 1:]
        lines = [line.rstrip("\r") for line in data.decode("utf-8").split("\n")[:-1]]
        lines = lines[-_LOG_TAIL_LINES:]
        return lines, complete_pos, (stat.st_dev, stat.st_ino)


def _read_log_updates(
    path: Path, last_pos: int, identity: tuple[int, int] | None,
) -> tuple[list[str], int, tuple[int, int]]:
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        current_identity = (stat.st_dev, stat.st_ino)
        if current_identity != identity or stat.st_size < last_pos:
            last_pos = 0
        handle.seek(last_pos)
        lines = []
        for raw in handle:
            if not raw.endswith(b"\n"):
                break  # Keep the cursor before an incomplete appended record.
            last_pos = handle.tell()
            line = raw.decode("utf-8").rstrip("\r\n")
            if line:
                lines.append(line)
        return lines, last_pos, current_identity


_WS_CHAT_RATE_LIMIT = 10
_WS_CHAT_RATE_WINDOW = 60.0


def _policy_fingerprint(identity) -> tuple:
    """Immutable policy/credential value, never an alias into a mutable store."""
    return tuple(
        tuple(value) if isinstance(value, list) else value
        for value in (
            getattr(identity, key, None)
            for key in (
                "user_id",
                "token",
                "tier",
                "allowed_tools",
                "allowed_hosts",
                "default_host",
            )
        )
    )


@dataclass(frozen=True)
class _CredentialPolicy:
    source: str
    user_id: str
    fingerprint: tuple
    generation: int
    legacy_digest: bytes = b""
    bearer: str = field(default="", repr=False)
    issued_identity: object = field(default=None, repr=False)


class WebSocketManager:
    """Manages WebSocket connections and broadcasts events."""

    def __init__(
        self,
        bot: OdinBot,
        *,
        api_token: str = "",
        session_manager=None,
        web_config=None,
    ) -> None:
        self._bot = bot
        self._api_token = api_token
        self._session_manager = session_manager
        # The app's staged chat uploads (#747), set by setup_websocket.
        self.upload_store: UploadStore | None = None
        self._web_config = web_config
        self._clients: set[web.WebSocketResponse] = set()
        self._log_subscribers: set[web.WebSocketResponse] = set()
        self._event_subscribers: set[web.WebSocketResponse] = set()
        # Chat turns outlive browser disconnects by design.  Keep explicit
        # ownership so their terminal exceptions are always consumed without
        # blocking the socket receive loop (which must remain free for pings).
        self._chat_tasks: set[asyncio.Task[None]] = set()
        self._session_close_tasks: set[asyncio.Task[int]] = set()
        # Background fan-outs started by queue_event (audit and tool-stream
        # events). Bounded: a stalled client drops live updates instead of
        # growing this without limit, and never stalls the event's producer.
        self._event_fanouts: set[asyncio.Task[None]] = set()
        self._dropped_events = 0
        # One deadline watcher per managed browser session.  Session expiry is
        # otherwise only discovered by later HTTP/WS traffic; an idle socket
        # could retain privileged subscriptions forever without this owner.
        self._session_expiry_tasks: dict[str, asyncio.Task[None]] = {}
        self._shutting_down = False
        # Publication of a credential-policy mutation cannot cross an in-flight
        # stream write. The same fence covers initial tails and event delivery.
        self._policy_lock = asyncio.Lock()
        self._policy_generations: dict[str, int] = {}
        self._chat_buckets: dict[tuple[str, str], tuple[float, int]] = {}

    def _current_web_config(self):
        """Return published Web config instead of setup-time auth state."""
        config = getattr(self._bot, "config", None)
        current = getattr(config, "web", None)
        return current if current is not None else self._web_config

    def _token_manager(self, ws: web.WebSocketResponse | None = None):
        """Return the current dynamic credential manager when available."""
        manager = getattr(self._bot, "api_token_manager", None)
        if manager is not None:
            return manager
        return getattr(ws, "_odin_token_manager", None) if ws is not None else None

    @staticmethod
    def _usable_credential(value: object) -> bool:
        """Match the Web bootstrap definition of a credential that can auth."""
        if not isinstance(value, str) or not value.strip():
            return False
        value = value.strip()
        return not (value.startswith("${") and value.endswith("}"))

    def _dynamic_auth_required(self, manager) -> bool:
        """Count only a validated dynamic store, never an unusable inventory."""
        if manager is None:
            return False
        if getattr(manager, "credential_store_auth_required", False) is True:
            return True
        inventory = getattr(manager, "credential_inventory", None)
        if inventory is not None:
            return bool(getattr(inventory, "has_usable_auth", False))
        entries = manager.list_tokens()
        return any(
            self._usable_credential(
                getattr(entry, "token", entry.get("token", "") if isinstance(entry, dict) else "")
            )
            for entry in entries
            if entry is not None
        )

    @staticmethod
    def _auth_snapshot(manager):
        if manager is None:
            return None
        method = getattr(type(manager), "auth_snapshot", None)
        return method(manager) if callable(method) else manager

    def _authentication_required(
        self,
        ws: web.WebSocketResponse | None = None,
        *,
        token_snapshot=None,
    ) -> bool:
        """Whether the current static or dynamic inventory requires auth."""
        config = self._current_web_config()
        legacy = getattr(config, "api_token", "") if config is not None else self._api_token
        if self._usable_credential(legacy):
            return True
        if any(
            self._usable_credential(getattr(token, "token", ""))
            for token in getattr(config, "api_tokens", ())
        ):
            return True
        dynamic = token_snapshot
        if dynamic is None:
            dynamic = self._auth_snapshot(self._token_manager(ws))
        return self._dynamic_auth_required(dynamic)

    @asynccontextmanager
    async def policy_change(self, user_id: str):
        async with self._policy_lock:
            yield
            self._policy_generations[user_id] = self._policy_generations.get(user_id, 0) + 1
            # Called only after successful persistence/publication. Remove
            # memberships before any asynchronous transport teardown.
            for ws in list(self._clients):
                identity = getattr(ws, "_odin_identity", None)
                if getattr(identity, "user_id", None) == user_id:
                    ws._odin_policy_revoked = True  # type: ignore[attr-defined]
                    self._log_subscribers.discard(ws)
                    self._event_subscribers.discard(ws)

    def _policy_authorized(self, ws: web.WebSocketResponse) -> bool:
        authorized = self._credential_authorized(ws)
        credential = getattr(ws, "_odin_credential_policy", None)
        if not authorized and isinstance(credential, _CredentialPolicy):
            # A transport which observed revoked authority is terminal. Restoring
            # the old static/legacy value must not revive its subscriptions/chat.
            ws._odin_policy_revoked = True  # type: ignore[attr-defined]
            # Dynamic identities already have an irreversible store-era fence.
            # Static/legacy sessions need destruction when this socket is the
            # first consumer to observe the changed configured credential.
            if (credential.source in {"static", "legacy"}
                    and getattr(ws, "_odin_session_managed", False)
                    and self._session_manager is not None):
                current_session_identity(
                    self._session_manager, ws._odin_session_id,  # type: ignore[attr-defined]
                    self._current_web_config(), self._auth_snapshot(self._token_manager(ws)),
                )
        return authorized

    def _credential_authorized(self, ws: web.WebSocketResponse) -> bool:
        manager = self._token_manager(ws)
        snapshot = self._auth_snapshot(manager)
        if getattr(ws, "_odin_policy_revoked", False) or not self._session_is_valid(
            ws, touch=False
        ):
            return False
        identity = getattr(ws, "_odin_identity", None)
        credential = getattr(ws, "_odin_credential_policy", None)
        if isinstance(credential, _CredentialPolicy):
            if (
                credential.source == "dynamic"
                and snapshot is not None
                and getattr(snapshot, "credential_store_auth_required", False) is True
            ):
                return False
            if self._policy_generations.get(credential.user_id, 0) != credential.generation:
                return False
            current = identity
            if credential.source == "dynamic":
                if snapshot is None:
                    return False
                if credential.issued_identity is not None:
                    return snapshot.identity_is_current(credential.issued_identity)
                current = (
                    snapshot.resolve(credential.bearer)
                    if credential.bearer
                    else snapshot.get(credential.user_id)
                )
            elif credential.source == "static":
                config = self._current_web_config()
                current = next(
                    (
                        i
                        for i in getattr(config, "api_tokens", ())
                        if i.user_id == credential.user_id
                        and _policy_fingerprint(i) == credential.fingerprint
                    ),
                    None,
                )
            elif credential.source == "legacy":
                config = self._current_web_config()
                token = getattr(config, "api_token", "") if config is not None else self._api_token
                return hmac.compare_digest(
                    credential.legacy_digest,
                    sha256(token.encode()).digest(),
                )
            elif credential.source == "session":
                current = self._session_manager.get_identity(ws._odin_session_id)  # type: ignore[attr-defined]
            elif credential.source == "development":
                return not self._authentication_required(ws, token_snapshot=snapshot)
            elif credential.source == "unknown":
                return False
            return current is not None and _policy_fingerprint(current) == credential.fingerprint
        # Compatibility for internally constructed transports; real handshakes
        # always bind the explicit immutable credential record above.
        source = getattr(ws, "_odin_policy_source", None)
        current = identity
        if source in {"dynamic", "static"} and identity is None:
            return False
        if source == "dynamic":
            current = snapshot.get(getattr(identity, "user_id", "")) if snapshot else None
        elif source == "static":
            config = self._current_web_config()
            current = next(
                (
                    i
                    for i in getattr(config, "api_tokens", ())
                    if i.user_id == getattr(identity, "user_id", "")
                ),
                None,
            )
        return _policy_fingerprint(current) == _policy_fingerprint(identity)

    def _stream_authorized(self, ws: web.WebSocketResponse) -> bool:
        if not self._policy_authorized(ws):
            return False
        identity = getattr(ws, "_odin_identity", None)
        if identity is None and not self._api_token and self._web_config is None:
            return True  # explicitly unauthenticated development composition
        return identity is not None and getattr(identity, "tier", None) == "admin"

    async def _send_chat(self, ws: web.WebSocketResponse, payload: dict) -> None:
        async with self._policy_lock:
            if not ws.closed and self._policy_authorized(ws):
                await ws.send_json(payload)

    async def _subscribe(self, ws: web.WebSocketResponse, stream: str) -> bool:
        async with self._policy_lock:
            if not self._stream_authorized(ws):
                await ws.send_json({"error": "admin access required", "channel": stream})
                return False
            subscribers = self._log_subscribers if stream == "logs" else self._event_subscribers
            subscribers.add(ws)
            await ws.send_json({"type": "subscribed", "channel": stream})
            return True

    async def _send_stream(self, ws: web.WebSocketResponse, stream: str, payload: dict) -> bool:
        async with self._policy_lock:
            subscribers = self._log_subscribers if stream == "logs" else self._event_subscribers
            if ws not in subscribers or not self._stream_authorized(ws):
                self._log_subscribers.discard(ws)
                self._event_subscribers.discard(ws)
                return False
            await ws.send_json(payload)
            return True

    @staticmethod
    def _consume_task(task: asyncio.Task) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("WebSocket background task failed")

    def schedule_close_by_session_id(self, session_id: str) -> None:
        """Enter the exact-session close contract from synchronous expiry.

        SessionManager invokes callbacks synchronously inside auth middleware;
        the manager owns and observes the bounded asynchronous socket close.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running event loop means no live aiohttp socket can exist.
            return
        expiry_task = self._session_expiry_tasks.pop(session_id, None)
        current = asyncio.current_task()
        if expiry_task is not None and expiry_task is not current:
            expiry_task.cancel()
        task = loop.create_task(
            self.close_by_session_id(session_id),
            name=f"ws-session-close-{session_id[:8]}",
        )
        self._session_close_tasks.add(task)
        task.add_done_callback(self._session_close_tasks.discard)
        task.add_done_callback(self._consume_task)

    def _session_is_valid(self, ws: web.WebSocketResponse, *, touch: bool) -> bool:
        if not getattr(ws, "_odin_session_managed", False):
            return True
        session_id = getattr(ws, "_odin_session_id", "")
        return bool(
            session_id
            and self._session_manager is not None
            and self._session_manager.validate(session_id, touch=touch)
        )

    def _ensure_session_expiry_watch(self, session_id: str) -> None:
        if not session_id or self._session_manager is None:
            return
        remaining = getattr(self._session_manager, "seconds_until_expiry", None)
        if remaining is None or session_id in self._session_expiry_tasks:
            return
        task = asyncio.create_task(
            self._watch_session_expiry(session_id),
            name=f"ws-session-expiry-{session_id[:8]}",
        )
        self._session_expiry_tasks[session_id] = task
        task.add_done_callback(self._consume_task)

    async def _watch_session_expiry(self, session_id: str) -> None:
        """Discover inactivity expiry without requiring another request.

        The session manager remains the sole lease authority and terminal
        teardown owner.  This task only sleeps to its current deadline and
        asks ``validate(touch=False)`` to perform the canonical removal.
        """
        current = asyncio.current_task()
        try:
            while not self._shutting_down:
                remaining = self._session_manager.seconds_until_expiry(session_id)
                if remaining is None:
                    return
                if remaining > 0:
                    await asyncio.sleep(remaining)
                if not self._session_manager.validate(session_id, touch=False):
                    return
        finally:
            if self._session_expiry_tasks.get(session_id) is current:
                self._session_expiry_tasks.pop(session_id, None)

    def _chat_rate_limited(self, ws: web.WebSocketResponse) -> bool:
        """Count every chat frame, including rejections while one is busy."""
        now = time.monotonic()
        self._chat_buckets = {key: bucket for key, bucket in self._chat_buckets.items()
                              if now - bucket[0] < _WS_CHAT_RATE_WINDOW}
        identity = getattr(ws, "_odin_identity", None)
        key = (getattr(identity, "user_id", "") or "development",
               getattr(ws, "_odin_client_ip", ""))
        window_start, count = self._chat_buckets.get(key, (now, 0))
        self._chat_buckets[key] = (window_start, count + 1)
        return count + 1 > _WS_CHAT_RATE_LIMIT

    async def _start_chat(self, ws: web.WebSocketResponse, data: dict) -> None:
        if self._chat_rate_limited(ws):
            await ws.send_json({"type": "chat_error", "error": "rate limit exceeded (10/min)"})
            return
        existing = getattr(ws, "_odin_chat_task", None)
        if existing is not None and not existing.done():
            # Rejection is handled inline by the receive loop: do not create an
            # unbounded task/concurrent-write path while one turn is running.
            await ws.send_json(
                {
                    "type": "chat_error",
                    "error": "a chat turn is already in progress",
                }
            )
            return
        task = asyncio.create_task(self._handle_chat(ws, data), name="ws-chat-turn")
        ws._odin_chat_task = task  # type: ignore[attr-defined]  # sanctioned dynamic attr
        self._chat_tasks.add(task)
        task.add_done_callback(self._chat_tasks.discard)
        task.add_done_callback(self._consume_task)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def _resolve_identity(self, token: str, request=None, *, token_snapshot=None):
        """Resolve an ApiTokenIdentity from a raw token string."""
        if self._session_manager:
            if self._session_manager.validate(token):
                identity = current_session_identity(
                    self._session_manager, token, self._current_web_config(), token_snapshot
                )
                if identity is not None:
                    return identity
        tm = token_snapshot
        if tm is None:
            manager = request.app.get("token_manager") if request else None
            tm = self._auth_snapshot(manager or self._token_manager())
        config = self._current_web_config()
        return resolve_credential(config, tm, token)[0]

    async def handle(self, request: web.Request) -> web.WebSocketResponse:
        """Handle a WebSocket connection at /api/ws.

        Authentication rides the ``Sec-WebSocket-Protocol`` header (the one
        place browser WebSocket clients can carry a credential), never the
        URL: query strings land verbatim in access journals — and journals
        ride backups — so a ``?token=`` is REJECTED outright rather than
        merely ignored (audit 3.1)."""
        identity = getattr(request, "_api_identity", None)
        offered_protocol = _bearer_subprotocol(request)
        if request.query.getall("token", []):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.close(
                code=4001,
                message=b"token in URL is not accepted; use the bearer subprotocol",
            )
            return ws
        # aiohttp's auth middleware has already resolved a header bearer into
        # ``request._api_identity``.  Do not discard that carrier here merely
        # because no WebSocket subprotocol was offered: non-browser clients
        # legitimately use Authorization, and the value below is also the
        # provenance we must re-check after ``prepare`` suspends.
        header = request.headers.get("Authorization", "")
        token = (
            header[len("Bearer ") :]
            if header.startswith("Bearer ")
            else _decode_bearer_subprotocol(offered_protocol)
        )
        tm = request.app.get("token_manager") or self._token_manager()
        token_snapshot = getattr(request, "_token_auth_snapshot", None)
        if token_snapshot is None:
            token_snapshot = self._auth_snapshot(tm)
        store_requires_recovery = bool(
            token_snapshot
            and getattr(token_snapshot, "credential_store_auth_required", False) is True
        )
        static_identity = None
        if store_requires_recovery:
            current_config = self._current_web_config()
            if token and current_config is not None:
                static_identity = current_config.resolve_api_identity(token)
            if static_identity is None and getattr(request, "_session_managed", False):
                static_identity = getattr(request, "_api_identity", None)
        if store_requires_recovery and static_identity is None:
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.close(code=4001, message=b"API credential store requires recovery")
            return ws
        auth_required = getattr(request, "_auth_required", None)
        if not isinstance(auth_required, bool):
            auth_required = self._authentication_required(token_snapshot=token_snapshot)
        if auth_required:
            valid = False
            if token:
                resolved = static_identity
                if not store_requires_recovery:
                    resolved = self._resolve_identity(
                        token, request, token_snapshot=token_snapshot
                    )
                if resolved is not None:
                    identity = resolved
                    valid = True
                elif self._current_web_config() is None and self._usable_credential(
                    self._api_token
                ):
                    valid = credential_equals(token, self._api_token)
            elif getattr(request, "_session_managed", False) and self._session_manager is not None:
                session_id = getattr(request, "_session_id", "")
                valid = bool(session_id and self._session_manager.validate(session_id))
                if valid:
                    identity = self._session_manager.get_identity(session_id)
            if not valid:
                ws = web.WebSocketResponse()
                await ws.prepare(request)
                await ws.close(code=4001, message=b"unauthorized")
                return ws
        # A client that OFFERED subprotocols requires the server to select
        # one, or the browser fails the handshake.
        ws = web.WebSocketResponse(
            heartbeat=30.0,
            protocols=(offered_protocol,) if offered_protocol else (),
        )
        ws._odin_session_id = getattr(request, "_session_id", None) or "ws-anon"  # type: ignore[attr-defined]  # sanctioned dynamic attr
        from ..health.server import _client_ip
        trusted = tuple(getattr(self._current_web_config(), "trusted_proxies", ()))
        ws._odin_client_ip = _client_ip(request, trusted)  # type: ignore[attr-defined]
        ws._odin_session_managed = bool(getattr(request, "_session_managed", False))  # type: ignore[attr-defined]  # sanctioned dynamic attr
        if (not ws._odin_session_managed and token and self._session_manager is not None  # type: ignore[attr-defined]
                and hasattr(self._session_manager, "contains")
                and self._session_manager.contains(token)):
            ws._odin_session_id = token  # type: ignore[attr-defined]
            ws._odin_session_managed = True  # type: ignore[attr-defined]
        source = "unknown"
        config = self._current_web_config()
        legacy = getattr(config, "api_token", "") if config is not None else self._api_token
        if not self._usable_credential(legacy):
            legacy = ""
        presented = token
        session_identity = None
        if ws._odin_session_managed:  # type: ignore[attr-defined]
            # Middleware historically refreshes sessions by user ID. That is
            # not provenance: a static and dynamic credential can share an ID.
            session_identity = self._session_manager.get_identity(ws._odin_session_id)  # type: ignore[attr-defined]
            presented = getattr(session_identity, "token", "")
            identity = session_identity
        if ws._odin_session_managed:  # type: ignore[attr-defined]
            source = self._session_manager.get_auth_source(ws._odin_session_id) or "unknown"  # type: ignore[attr-defined]
        elif config is not None:
            identity, source = resolve_credential(config, token_snapshot, presented)
        elif legacy and credential_equals(presented, legacy):
            source = "legacy"
        if source == "unknown":
            if (
                legacy
                and not presented
                and (getattr(identity, "user_id", None) == "api-admin" or identity is None)
            ):
                source = "legacy"
            elif identity is None and not self._authentication_required(
                token_snapshot=token_snapshot
            ):
                source = "development"
            elif (
                identity is None
                and not legacy
                and not any(
                    self._usable_credential(getattr(token, "token", ""))
                    for token in getattr(config, "api_tokens", ())
                )
                and not self._dynamic_auth_required(token_snapshot)
            ):
                source = "development"
        uid = getattr(identity, "user_id", "")
        ws._odin_identity = deepcopy(identity)  # type: ignore[attr-defined]
        ws._odin_token_manager = tm  # type: ignore[attr-defined]
        ws._odin_credential_policy = _CredentialPolicy(  # type: ignore[attr-defined]
            source,
            uid,
            _policy_fingerprint(identity),
            self._policy_generations.get(uid, 0),
            sha256(legacy.encode()).digest() if source == "legacy" else b"",
            presented if source == "dynamic" and not ws._odin_session_managed else "",  # type: ignore[attr-defined]
            identity if source == "dynamic" and ws._odin_session_managed else None,  # type: ignore[attr-defined]
        )
        # Do not hold the publication fence across a network handshake. Bind
        # provenance before suspension, then check and register under that fence.
        await ws.prepare(request)
        async with self._policy_lock:
            authorized = not self._shutting_down and self._policy_authorized(ws)
            if authorized:
                self._clients.add(ws)
        if not authorized:
            await ws.send_json({"error": "authorization changed; reconnect"})
            await ws.close(code=4002, message=b"authorization changed")
            return ws
        if ws._odin_session_managed:  # type: ignore[attr-defined]
            self._ensure_session_expiry_watch(ws._odin_session_id)  # type: ignore[attr-defined]
        log.info("WebSocket client connected (%d total)", len(self._clients))

        log_task: asyncio.Task | None = None

        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except json.JSONDecodeError:
                        await ws.send_json({"error": "invalid JSON"})
                        continue

                    is_ping = data.get("type") == "ping"
                    # Revalidate the exact browser session before accepting
                    # every command. Pings detect expiry but never refresh it;
                    # substantive traffic retains normal inactivity semantics.
                    if not self._session_is_valid(
                        ws, touch=not is_ping
                    ) or not self._policy_authorized(ws):
                        # A policy route starts transport teardown after it
                        # has fenced publication.  Until that asynchronous
                        # close runs, reject each newly received frame rather
                        # than silently ending the receive loop: callers get
                        # the same command-shaped denial they would receive
                        # from the normal authorization gates, without a
                        # window in which the command can execute.
                        credential = getattr(ws, "_odin_credential_policy", None)
                        if (
                            isinstance(credential, _CredentialPolicy)
                            and credential.source == "development"
                        ):
                            # Bootstrap sockets have no credential to retain
                            # authority once live auth is published.  Unlike a
                            # revoked credential, there is no authenticated
                            # client session to keep alive during teardown.
                            break
                        if data.get("type") == "ping":
                            # Keepalive is deliberately side-effect free. It
                            # remains useful to an already-connected browser
                            # while the policy route owns the pending close.
                            await ws.send_json({"type": "pong", "ts": data.get("ts")})
                        elif data.get("type") == "chat":
                            await ws.send_json(
                                {
                                    "type": "chat_error",
                                    "error": "authorization changed; reconnect",
                                }
                            )
                        elif data.get("subscribe") in {"logs", "events"}:
                            await ws.send_json(
                                {
                                    "error": "admin access required",
                                    "channel": data["subscribe"],
                                }
                            )
                        else:
                            await ws.send_json({"error": "authorization changed; reconnect"})
                        continue

                    sub = data.get("subscribe")
                    unsub = data.get("unsubscribe")

                    if sub == "logs":
                        if not await self._subscribe(ws, sub):
                            continue
                        # Start tailing the log file for this client
                        if log_task is None or log_task.done():
                            log_task = asyncio.create_task(self._tail_logs(ws))
                    elif sub == "events":
                        await self._subscribe(ws, sub)
                    elif unsub == "logs":
                        self._log_subscribers.discard(ws)
                        await ws.send_json({"type": "unsubscribed", "channel": "logs"})
                    elif unsub == "events":
                        self._event_subscribers.discard(ws)
                        await ws.send_json({"type": "unsubscribed", "channel": "events"})
                    elif data.get("type") == "ping":
                        await ws.send_json(
                            {
                                "type": "pong",
                                "ts": data.get("ts"),
                            }
                        )
                    elif data.get("type") == "chat":
                        await self._start_chat(ws, data)
                    else:
                        await ws.send_json({"error": "unknown command"})

                elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                    break
        finally:
            if log_task and not log_task.done():
                log_task.cancel()
                try:
                    await log_task
                except asyncio.CancelledError:
                    pass
            self._clients.discard(ws)
            self._log_subscribers.discard(ws)
            self._event_subscribers.discard(ws)
            log.info("WebSocket client disconnected (%d remaining)", len(self._clients))

        return ws

    async def _handle_chat(self, ws: web.WebSocketResponse, data: dict) -> None:
        from ..tools.output_authorization import websocket_output_scope

        with websocket_output_scope(self, ws):
            await self._handle_chat_scoped(ws, data)

    async def _handle_chat_scoped(self, ws: web.WebSocketResponse, data: dict) -> None:
        """Handle an incoming chat message from a WebSocket client."""
        async with self._policy_lock:
            if not self._policy_authorized(ws):
                if not ws.closed:
                    await ws.send_json(
                        {
                            "type": "chat_error",
                            "error": "authorization changed; reconnect",
                        }
                    )
                return
        content = (data.get("content") or "").strip()
        attachments = data.get("attachments")
        if attachments is not None and not valid_attachments(attachments):
            await ws.send_json({"type": "chat_error", "error": INVALID_ATTACHMENTS})
            return
        if not content and not attachments:
            await ws.send_json({"type": "chat_error", "error": "content is required"})
            return
        if len(content) > MAX_CHAT_CONTENT_LEN:
            await ws.send_json(
                {
                    "type": "chat_error",
                    "error": f"content exceeds {MAX_CHAT_CONTENT_LEN} chars",
                }
            )
            return
        # Optional: the page's id for its question (see process_web_chat).
        message_id = data.get("message_id")
        if message_id is not None and not valid_message_id(message_id):
            await ws.send_json({"type": "chat_error", "error": INVALID_MESSAGE_ID})
            return

        identity = getattr(ws, "_odin_identity", None)
        user_id = identity.user_id if identity else "web-user"
        channel_id = user_id
        username = identity.username if identity else "WebUser"
        tier = identity.tier if identity else None
        allowed_tools = identity.allowed_tools if identity and identity.allowed_tools else None
        token_hosts = (
            identity.allowed_hosts
            if identity and isinstance(getattr(identity, "allowed_hosts", None), list)
            else None
        )
        token_default_host = getattr(identity, "default_host", "") if identity else ""

        log.info("WebSocket chat from %s (tier=%s): %s", username, tier or "default", content[:80])
        try:
            # No outer wall — parity with REST /api/chat. The real bounds
            # are the tool loop's own guards (iteration caps, LLM request
            # timeout, per-tool timeouts). The old 300s wait_for cancelled
            # healthy long turns mid-flight (the last of the arbitrary-wall
            # family). Honest caveat: a browser disconnect does NOT cancel
            # this await — the turn runs to completion under those guards
            # and its result lands in session history.
            result = await process_web_chat(
                self._bot,
                content,
                channel_id,
                user_id=user_id,
                username=username,
                allowed_tools=allowed_tools,
                tier=tier,
                token_allowed_hosts=token_hosts,
                token_default_host=token_default_host,
                computer_binding=(
                    getattr(ws, "_odin_session_id", ""),
                    lambda: not ws.closed and self._policy_authorized(ws),
                )
                if getattr(ws, "_odin_session_managed", False) and tier == "admin"
                else None,
                **({"message_id": message_id} if message_id is not None else {}),
                **({"attachments": attachments, "upload_store": self.upload_store}
                   if attachments else {}),
            )
            resp = {
                "type": "chat_response",
                "content": result["response"],
                "tools_used": result["tools_used"],
                "is_error": result["is_error"],
            }
            files = result.get("files", [])
            if files:
                resp["files"] = files
            if result.get("audio_receipts"):
                resp["audio_receipts"] = result["audio_receipts"]
            # The stored ids of the question and the reply, each while stored.
            for key in ("question_id", "reply_id"):
                if result.get(key):
                    resp[key] = result[key]
            await self._send_chat(ws, resp)
        except (ChatMessageIdError, UploadError) as e:
            await self._send_chat(ws, {"type": "chat_error", "error": str(e)})
        except Exception as e:
            # A naturally raised TimeoutError lands here and is formatted
            # like any other failure. Never send raw str(e): exception
            # text carries HTTP bodies (HTML pages), control bytes, and
            # secrets — the shared formatter bounds and scrubs it.
            log.error("WebSocket chat error: %s", format_user_facing_error(e), exc_info=True)
            await self._send_chat(
                ws,
                {
                    "type": "chat_error",
                    # Neutral, model-agnostic text; the detail is logged above.
                    "error": user_facing_llm_failure(e),
                },
            )

    MAX_PENDING_EVENT_FANOUTS = 1000

    async def queue_event(self, event: dict) -> None:
        """Hand an event to live subscribers without waiting on their sockets.

        broadcast_event awaits each subscriber's send under the policy fence,
        and aiohttp waits for a full socket buffer to drain, so a stalled
        client (a sleeping laptop, a backgrounded phone tab) stalled every
        audited tool call that awaited this event. The same fan-out now runs
        in its own task; the authorization fences inside it are unchanged.
        """
        self._queue_chat_status(event)
        if not self._event_subscribers or self._shutting_down:
            return
        if len(self._event_fanouts) >= self.MAX_PENDING_EVENT_FANOUTS:
            self._dropped_events += 1
            if self._dropped_events == 1 or self._dropped_events % 1000 == 0:
                log.warning(
                    "Live event backlog full; %d event(s) not sent to WebUI subscribers",
                    self._dropped_events,
                )
            return
        task = asyncio.create_task(self.broadcast_event(event), name="ws-event-fanout")
        self._event_fanouts.add(task)
        task.add_done_callback(self._event_fanouts.discard)

    def queue_chat_post(self, owner_id: str, payload: dict) -> None:
        """Push a later chat post (a loop's or background task's) to the
        owner's open pages, each behind the chat policy fence, without the
        poster ever waiting on a socket. Pages filter by ``channel_id``.
        """
        self.queue_owner_message(owner_id, payload)

    def _queue_chat_status(self, event: dict) -> None:
        """A running web turn's own tool call starting or ending, for the
        owner's open pages: the tool's name, its call id and the time only,
        never inputs, results or model text. Agents' calls are not the
        turn's own calls and are left out.
        """
        if self._shutting_down or event.get("type") not in ("tool_start", "tool_end"):
            return
        from .chat import web_turn

        channel_id = str(event.get("channel_id") or "")
        turn = web_turn(channel_id)
        if turn is None:
            return
        # Producers carry the turn and call ids in metadata (lifecycle events),
        # at the top level (a computer tool's canonical execution) or, for a
        # timed-out call's terminal record, the turn only in its context.
        raw_metadata, raw_context = event.get("metadata"), event.get("turn")
        metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
        context = raw_context if isinstance(raw_context, dict) else {}
        turn_id = metadata.get("turn_id") or event.get("turn_id") or context.get("turn_id")
        call_id = metadata.get("call_id") or event.get("call_id")
        if str(turn_id or "") != turn.request_id or not call_id:
            return
        self.queue_owner_message(turn.owner_id, {
            "type": "chat_status",
            "channel_id": channel_id,
            "question_id": turn.question_id,
            "call_id": str(call_id),
            "tool": str(event.get("tool_name") or event.get("action") or ""),
            "phase": "start" if event["type"] == "tool_start" else "end",
        })

    def queue_owner_message(self, owner_id: str, payload: dict) -> None:
        """Push one chat message (a later post, a turn's status or a control
        receipt) to the owner's open pages, behind the chat policy fence."""
        if self._shutting_down:
            return
        for ws in list(self._clients):
            identity = getattr(ws, "_odin_identity", None)
            # A tokenless development chat runs as "web-user" (no identity).
            if getattr(identity, "user_id", "web-user") != owner_id:
                continue
            if identity is None and payload.get("type") == "chat_post" and payload.get("files"):
                continue
            if len(self._event_fanouts) >= self.MAX_PENDING_EVENT_FANOUTS:
                self._dropped_events += 1
                return
            task = asyncio.create_task(self._deliver_chat_post(ws, payload), name="ws-chat-post")
            self._event_fanouts.add(task)
            task.add_done_callback(self._event_fanouts.discard)

    async def _deliver_chat_post(self, ws: web.WebSocketResponse, payload: dict) -> None:
        try:
            await self._send_chat(ws, payload)
        except (ConnectionError, RuntimeError):
            pass  # a closed page reads the post from the stored chat later

    async def broadcast_event(self, event: dict) -> None:
        """Broadcast an event to all subscribed WebSocket clients."""
        if not self._event_subscribers:
            return
        payload = {"type": "event", "payload": event}
        dead: list[web.WebSocketResponse] = []
        for ws in list(self._event_subscribers):
            try:
                await self._send_stream(ws, "events", payload)
            except (ConnectionError, RuntimeError):
                dead.append(ws)
        for ws in dead:
            self._event_subscribers.discard(ws)
            self._clients.discard(ws)

    async def close_all(self) -> int:
        """Close every connected client — the app.on_shutdown hook.

        ``AppRunner.cleanup()`` runs this after the listener stops accepting
        (so a browser cannot reconnect behind the snapshot) and before
        remaining handlers are cancelled. Closes run CONCURRENTLY with a 1s
        per-client bound: ``ws.close()`` alone waits up to its own 10s
        peer-handshake timeout, so serial unbounded closes would reinvent
        the shutdown hang once per client. Subscriber sets are cleared in
        guaranteed cleanup even when individual closes fail.
        """
        self._shutting_down = True
        fanouts = list(self._event_fanouts)
        for task in fanouts:
            task.cancel()
        if fanouts:
            await asyncio.gather(*fanouts, return_exceptions=True)
        expiry_tasks = list(self._session_expiry_tasks.values())
        for task in expiry_tasks:
            task.cancel()
        if expiry_tasks:
            await asyncio.gather(*expiry_tasks, return_exceptions=True)
        self._session_expiry_tasks.clear()
        snapshot = list(self._clients)

        async def _close_one(ws: web.WebSocketResponse) -> None:
            try:
                await asyncio.wait_for(
                    ws.close(code=WSCloseCode.GOING_AWAY, message=b"server shutdown"),
                    timeout=1.0,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("WebSocket close failed (non-fatal): %s", type(exc).__name__)

        try:
            if snapshot:
                await asyncio.gather(*(_close_one(ws) for ws in snapshot))
        finally:
            self._clients.clear()
            self._log_subscribers.clear()
            self._event_subscribers.clear()
        chat_tasks = list(self._chat_tasks)
        for task in chat_tasks:
            task.cancel()
        if chat_tasks:
            await asyncio.gather(*chat_tasks, return_exceptions=True)
        close_tasks = list(self._session_close_tasks)
        if close_tasks:
            await asyncio.gather(*close_tasks, return_exceptions=True)
        if snapshot:
            log.info("Closed %d WebSocket client(s) at shutdown", len(snapshot))
        return len(snapshot)

    async def close_by_session_id(self, session_id: str) -> int:
        """Close only sockets authenticated by one exact browser session."""
        to_close = [
            ws for ws in list(self._clients) if getattr(ws, "_odin_session_id", None) == session_id
        ]
        for ws in to_close:
            try:
                await asyncio.wait_for(
                    ws.close(code=4002, message=b"session ended"),
                    timeout=1.0,
                )
            except Exception:
                pass
            self._clients.discard(ws)
            self._log_subscribers.discard(ws)
            self._event_subscribers.discard(ws)
        if to_close:
            log.info(
                "Closed %d WebSocket connection(s) for ended session",
                len(to_close),
            )
        return len(to_close)

    async def close_by_user_id(self, user_id: str) -> int:
        """Close all WebSocket connections for a given user_id."""
        to_close = []
        for ws in list(self._clients):
            identity = getattr(ws, "_odin_identity", None)
            if identity and getattr(identity, "user_id", None) == user_id:
                to_close.append(ws)
        for ws in to_close:
            self._log_subscribers.discard(ws)
            self._event_subscribers.discard(ws)
            try:
                await ws.close(code=4002, message=b"token revoked")
            except Exception:
                pass
            self._clients.discard(ws)
            self._log_subscribers.discard(ws)
            self._event_subscribers.discard(ws)
        if to_close:
            log.info(
                "Closed %d WebSocket connection(s) for revoked user_id=%s",
                len(to_close),
                user_id,
            )
        return len(to_close)

    async def _tail_logs(self, ws: web.WebSocketResponse) -> None:
        """Tail the audit log file and stream new lines to a client."""
        log_path = Path("./data/audit.jsonl")
        last_pos = 0
        identity = None

        # Send tail of existing log
        try:
            tail, last_pos, identity = await asyncio.to_thread(_read_log_tail, log_path)
            for line in tail:
                if ws.closed:
                    return
                if not await self._send_stream(ws, "logs", {"type": "log", "line": line}):
                    return
        except OSError:
            pass

        # Poll for new lines
        while not ws.closed and ws in self._log_subscribers:
            try:
                await asyncio.sleep(_LOG_POLL_INTERVAL)
                try:
                    lines, last_pos, identity = await asyncio.to_thread(
                        _read_log_updates, log_path, last_pos, identity,
                    )
                except FileNotFoundError:
                    continue
                for line in lines:
                    if line and not ws.closed:
                        if not await self._send_stream(ws, "logs", {"type": "log", "line": line}):
                            return
            except asyncio.CancelledError:
                break
            except (OSError, ConnectionError, RuntimeError):
                break


def setup_websocket(
    app: web.Application,
    bot: OdinBot,
    *,
    api_token: str = "",
    web_config=None,
) -> WebSocketManager:
    """Register the WebSocket endpoint and return the manager."""
    session_manager = app.get("session_manager")
    manager = WebSocketManager(
        bot,
        api_token=api_token,
        session_manager=session_manager,
        web_config=web_config,
    )
    manager.upload_store = app.get(WEB_UPLOADS)
    app.router.add_get("/api/ws", manager.handle)
    if session_manager is not None:
        register_destroy = getattr(session_manager, "set_destroy_callback", None)
        if register_destroy is not None:
            register_destroy(manager.schedule_close_by_session_id)

    # The manager owns its shutdown: aiohttp runs on_shutdown between
    # stopping the listener and cancelling remaining handlers, which is the
    # only race-free point to close live sockets (closing before cleanup
    # lets a browser reconnect behind the snapshot). Without this, an open
    # WebSocket held AppRunner.cleanup() until systemd's stop timeout
    # SIGKILLed every shutdown with a WebUI tab open (found 2026-07-16).
    async def _close_websockets_on_shutdown(_app: web.Application) -> None:
        await manager.close_all()

    app.on_shutdown.append(_close_websockets_on_shutdown)
    log.info("WebSocket endpoint registered at /api/ws")
    return manager
