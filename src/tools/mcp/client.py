"""Per-server MCP connection: era detection, negotiation, discovery, calls.

Era detection (plan §2, spec-sanctioned):

- stdio: probe ``server/discover`` with our preferred modern version.
  ``DiscoverResult`` ⇒ modern-era evidence, then deterministic version
  selection. A recognized modern error ⇒ modern (select from its advertised
  list). ANY other error or a bounded timeout ⇒ legacy ``initialize``
  fallback. The fallback is never keyed to one error code.
- HTTP: the same probe as a POST; classification inspects both HTTP status
  and JSON-RPC body. Only a 400 with an empty/unrecognized body (or a plain
  method-not-found for the probe) falls back to legacy; 401/403/429/5xx and
  network failures establish NO era — the connect fails retryable.

Version rules: exact allowlists only, never an unknown counteroffer. A
modern-era server advertising no mutually supported modern revision is
modern-incompatible (honest connect error) — never grounds for sending
modern metadata under a legacy version, never grounds for ``initialize``.

Outcome rules: a ``tools/call`` ends ok / failed / uncertain
(:mod:`.outcomes`); an uncertain call is NEVER automatically replayed.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import itertools
import json
import math
import re
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from ...odin_log import get_logger
from ..media_result import BinaryAttachment
from . import protocol as proto
from .errors import (
    MCPConnectError,
    MCPError,
    MCPPreWriteError,
    MCPProtocolError,
    MCPStdioEOFError,
    MCPTimeoutError,
)
from .outcomes import (
    OUTCOME_FAILED,
    OUTCOME_OK,
    OUTCOME_UNCERTAIN,
    MCPToolOutcome,
)
from .transport_http import (
    RESULT_HTTP_ERROR,
    RESULT_JSON,
    RESULT_STREAM_ENDED,
    HttpTransport,
    PostOutcome,
)
from .transport_stdio import StdioTransport

log = get_logger("mcp.client")

_PROBE_TIMEOUT = 15.0
_INIT_TIMEOUT = 15.0
# From the launch of a stdio server to its handshake: it may be downloaded first (#913).
STDIO_START_TIMEOUT = 60.0
_LIST_TIMEOUT = 30.0
_DEFAULT_CALL_TIMEOUT = 120.0
_MAX_SERVER_REPLY_TASKS = 32
_SERVER_REPLY_DRAIN_TIMEOUT = 5.0
_COMPLETED_REQUEST_IDS_LIMIT = 256

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _seconds_until(deadline: float) -> float:
    return round(max(0.0, deadline - asyncio.get_running_loop().time()), 1)


def _clean_text(text: str, cap: int) -> str:
    """Server-provided text (errors, descriptions, instructions), cleaned.

    Control characters are dropped and invalid Unicode (a lone UTF-16
    surrogate) is escaped, so a failure message can always be delivered."""
    cleaned = _CONTROL_CHARS_RE.sub("", str(text))
    return cleaned.encode("utf-8", "backslashreplace").decode("utf-8")[:cap]


async def _finish_cancellation(send: Callable[[], Any]) -> None:
    """Complete a bounded cancellation signal despite repeated cancellation."""
    task = asyncio.create_task(send())
    while not task.done():
        current = asyncio.current_task()
        if current is not None:
            while current.cancelling():
                current.uncancel()
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            pass
    await task


@dataclass(frozen=True)
class ToolRecord:
    """One discovered tool, validated. Excluded tools stay visible to
    status/UI with their reason but are never published."""

    name: str
    description: str
    input_schema: dict
    output_schema: dict | None = None
    header_params: tuple[proto.HeaderParam, ...] = ()
    excluded: bool = False
    exclusion_reason: str = ""


@dataclass
class DiscoveryResult:
    tools: list[ToolRecord] = field(default_factory=list)
    ttl_ms: int | None = None


class MCPServerConnection:
    """One configured MCP server: transport + era + negotiated state."""

    def __init__(
        self,
        name: str,
        transport: str,
        *,
        command: str = "",
        args: list[str] | None = None,
        url: str = "",
        headers: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        cwd: str = "",
        timeout: float = _DEFAULT_CALL_TIMEOUT,
        on_tools_list_changed: Callable[[], None] | None = None,
        on_connection_lost: Callable[[str], None] | None = None,
    ) -> None:
        self.name = name
        self.transport_kind = transport
        self.command = command
        self.args = list(args or [])
        self.url = url
        self.headers = dict(headers or {})
        self.env = dict(env or {})
        self.cwd = cwd
        self.timeout = timeout
        self._on_tools_list_changed = on_tools_list_changed
        self._on_connection_lost = on_connection_lost

        self.era: str | None = None
        self.negotiated_version: str | None = None
        self.server_info: dict[str, Any] = {}
        self.instructions: str = ""  # UI-only; never prompt-injected
        self.connected = False

        self._stdio: StdioTransport | None = None
        self._http: HttpTransport | None = None
        self._ids = itertools.count(1)
        self._pending: dict[Any, asyncio.Future[dict]] = {}
        self._completed_request_ids: set[Any] = set()
        self._completed_request_id_order: deque[Any] = deque()
        self._lost_reason: str | None = None
        self._disconnect_task: asyncio.Task[None] | None = None
        self._server_reply_tasks: set[asyncio.Task[None]] = set()
        self._accept_server_requests = False

    # ------------------------------------------------------------------
    # Connect
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        if self.connected:
            return
        if self._disconnect_task is not None:
            if not self._disconnect_task.done():
                raise MCPConnectError(f"{self.name}: disconnect is still in progress")
            self._disconnect_task = None
        self.era = None
        self.negotiated_version = None
        self._lost_reason = None
        self._accept_server_requests = True
        try:
            if self.transport_kind == "stdio":
                await self._connect_stdio()
            elif self.transport_kind == "http":
                await self._connect_http()
            else:
                raise MCPConnectError(
                    f"{self.name}: unsupported transport {self.transport_kind!r}"
                )
        except BaseException:
            self._accept_server_requests = False
            raise
        # Publication is the handshake commit boundary. A stdio replacement
        # may close after its initialize reply/notification but before this
        # assignment; never overwrite that observed loss with connected=True.
        if self.transport_kind == "stdio":
            transport = self._stdio
            if (
                transport is None
                or not transport.available
                or self._lost_reason is not None
            ):
                reason = self._lost_reason or "server process exited during handshake"
                raise MCPConnectError(f"{self.name}: {reason}")
        self.connected = True

    async def disconnect(self) -> None:
        """Teardown to completion even when the caller is cancelled."""
        task = self._disconnect_task
        if task is None:
            task = asyncio.create_task(self._disconnect_inner(), name=f"mcp-disconnect-{self.name}")
            self._disconnect_task = task
        cancelled = False
        while not task.done():
            current = asyncio.current_task()
            if current is not None:
                while current.cancelling():
                    current.uncancel()
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        await task
        if cancelled:
            raise asyncio.CancelledError

    async def _disconnect_inner(self) -> None:
        self.connected = False
        self._accept_server_requests = False
        self._fail_pending(MCPConnectError(f"{self.name}: disconnected"))
        await self._drain_server_reply_tasks()
        stdio, self._stdio = self._stdio, None
        http, self._http = self._http, None
        try:
            if stdio is not None:
                await stdio.shutdown()
            if http is not None and self.era == proto.ERA_LEGACY and http.session_id:
                await http.delete_session(protocol_version=self.negotiated_version)
        finally:
            if http is not None:
                await http.close()
            self.era = None
            self.negotiated_version = None

    # -------------------------- stdio ---------------------------------

    def _new_stdio_transport(self) -> StdioTransport:
        """One construction site for every stdio transport this connection
        spawns — the initial probe process and the compatibility respawn
        must be built identically (env allowlist, cwd, pumps, callbacks)."""
        transport: StdioTransport

        def on_closed(reason: str) -> None:
            self._on_stdio_transport_closed(transport, reason)

        transport = StdioTransport(
            self.name,
            self.command,
            self.args,
            env=self.env,
            cwd=self.cwd or None,
            on_message=self._on_stdio_message,
            on_closed=on_closed,
            negotiated_version=lambda: self.negotiated_version,
        )
        return transport

    async def _connect_stdio(self) -> None:
        deadline = asyncio.get_running_loop().time() + STDIO_START_TIMEOUT
        transport = self._new_stdio_transport()
        self._stdio = transport
        try:
            await transport.start()
            try:
                reply = await self._probe_stdio_era(deadline)
            except MCPStdioEOFError:
                # A strict legacy server closed stdout and exited on the
                # unknown probe (die-on-unknown-method class — Uncraftbar's
                # field report). Ambiguous, NOT era evidence: retire the
                # first process completely, then grant exactly one
                # fresh-process legacy attempt. Era is established only if
                # that initialize returns a valid supported result.
                await self._respawn_probe_casualty_for_legacy(transport, deadline)
                return
            if reply is None:
                return
            if "result" in reply:
                self._adopt_modern(reply["result"])
                return
            err = proto.rpc_error(reply)
            if proto.is_recognized_modern_error(err):
                assert err is not None
                selection = proto.select_modern_version(proto.supported_versions_from_error(err))
                if selection.version is None:
                    raise MCPConnectError(f"{self.name}: {selection.reason}")
                self.era = proto.ERA_MODERN
                self.negotiated_version = selection.version
                return
            # Any other error: legacy fallback.
            await self._initialize_legacy_stdio(deadline)
        except BaseException:
            # Reap the ACTIVE transport: after a compatibility respawn the
            # local ``transport`` is the phase-one corpse — cleaning up only
            # that would leak the replacement child.
            active, self._stdio = self._stdio, None
            if active is not None:
                await active.shutdown()
            raise

    async def _respawn_probe_casualty_for_legacy(
        self, dead: StdioTransport, deadline: float
    ) -> None:
        """The one-shot compatibility respawn for servers that die on the
        era probe. Fully retires the first process group (bounded), starts
        exactly one fresh identical transport, and runs the legacy
        initialize on it. Any failure raises ONE bounded error naming both
        phases (exit status only — never command, environment, or stderr);
        cancellation propagates unchanged."""
        # A phase-one server request may have created an asynchronous -32601
        # reply. Cancel it before shutdown can block on a task waiting to
        # write to the dying process; each reply is also bound to the
        # transport that originated its request.
        await self._cancel_server_reply_tasks()
        await dead.shutdown()
        exit_status = dead.returncode
        # Retire phase one's loss before phase two starts. A later closure
        # from the replacement may then set a fresh, truthful error without
        # being overwritten after its handshake.
        self._lost_reason = None
        fresh = self._new_stdio_transport()
        self._stdio = fresh
        try:
            await fresh.start()
            await self._initialize_legacy_stdio(deadline)
            # The replacement can return a valid initialize response and then
            # immediately close stdout. Give the reader a short, bounded
            # publication fence: it returns instantly on closure and never
            # changes the negotiated era of healthy servers.
            await fresh.wait_closed(timeout=0.05)
            if not fresh.available or self._lost_reason is not None:
                reason = self._lost_reason or "server process exited during handshake"
                raise MCPConnectError(f"{self.name}: {reason}")
        except Exception as e:
            # Reap before reading phase two's status. EOF and process exit are
            # separate events, so sampling earlier loses delayed return codes.
            shutdown = getattr(fresh, "shutdown", None)
            if shutdown is not None:
                await shutdown()
            fresh_exit_status = getattr(fresh, "returncode", None)
            detail = _clean_text(str(e), 200) if isinstance(e, MCPError) else e.__class__.__name__
            first_suffix = (
                f" (first process exit status {exit_status})" if exit_status is not None else ""
            )
            second_suffix = (
                f" (fresh process exit status {fresh_exit_status})"
                if fresh_exit_status is not None
                else ""
            )
            raise MCPConnectError(
                f"{self.name}: server/discover ended by unexpected stdio EOF{first_suffix}; "
                f"fresh legacy initialization failed{second_suffix}: {detail}"
            ) from e

    async def _probe_stdio_era(self, deadline: float) -> dict | None:
        """The server's answer to the era probe, or None when it took the legacy handshake.

        A server that stays silent ignores the probe, or is still starting. It
        gets ``initialize`` as well, and until the deadline either answer counts:
        a modern one to the probe, which wins as it does for a server that starts
        faster, or a legacy handshake. A refusal of one leaves the other open.
        """
        request = proto.build_request(
            next(self._ids),
            "server/discover",
            {},
            era=proto.ERA_MODERN,
            version=proto.MODERN_VERSIONS[0],
        )
        probe = asyncio.create_task(
            self._stdio_roundtrip(request["id"], request, _seconds_until(deadline)))
        tasks: list[asyncio.Task] = [probe]
        try:
            await asyncio.wait(tasks, timeout=_PROBE_TIMEOUT)
            if probe.done():
                return probe.result()
            legacy = asyncio.create_task(self._initialize_legacy_stdio(deadline))
            tasks.append(legacy)
            while not all(task.done() for task in tasks):
                await asyncio.wait(
                    [task for task in tasks if not task.done()],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if probe.done() and probe.exception() is None:
                    reply = probe.result()
                    if "result" in reply or proto.is_recognized_modern_error(
                        proto.rpc_error(reply)
                    ):
                        return reply
                if legacy.done() and legacy.exception() is None:
                    return None
            legacy.result()  # raises why the handshake failed
            return None
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _initialize_legacy_stdio(self, deadline: float) -> None:
        req_id = next(self._ids)
        request = proto.build_request(
            req_id,
            "initialize",
            {
                "protocolVersion": proto.LEGACY_VERSIONS_STDIO[0],
                "capabilities": {},
                "clientInfo": dict(proto.CLIENT_INFO),
            },
            era=proto.ERA_LEGACY,
            version=proto.LEGACY_VERSIONS_STDIO[0],
        )
        reply = await self._stdio_roundtrip(req_id, request, _seconds_until(deadline))
        err = proto.rpc_error(reply)
        if err is not None:
            raise MCPConnectError(
                f"{self.name}: initialize failed: {_clean_text(str(err.get('message', err)), 200)}"
            )
        result = reply.get("result")
        if not isinstance(result, dict):
            raise MCPConnectError(f"{self.name}: initialize returned no result")
        counteroffer = result.get("protocolVersion")
        version = proto.select_legacy_version(str(counteroffer), transport="stdio")
        if version is None:
            raise MCPConnectError(
                f"{self.name}: server negotiated unsupported protocol version {counteroffer!r}"
            )
        self.era = proto.ERA_LEGACY
        self.negotiated_version = version
        self._adopt_server_identity(result)
        assert self._stdio is not None
        await self._stdio.send(proto.build_notification("notifications/initialized"))

    async def _stdio_roundtrip(self, req_id: Any, request: dict, timeout: float) -> dict:
        assert self._stdio is not None
        future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future

        async def exchange() -> dict:
            assert self._stdio is not None
            await self._stdio.send(request)
            return await future

        try:
            try:
                return await asyncio.wait_for(exchange(), timeout=timeout)
            except TimeoutError:
                raise MCPTimeoutError(
                    f"{self.name}: no reply to {request.get('method')} within {timeout}s"
                ) from None
        finally:
            self._pending.pop(req_id, None)

    def _remember_completed_request_id(self, req_id: Any) -> None:
        """Remember successful response IDs briefly to recognize later duplicates."""
        if req_id in self._completed_request_ids:
            return
        self._completed_request_ids.add(req_id)
        self._completed_request_id_order.append(req_id)
        while len(self._completed_request_id_order) > _COMPLETED_REQUEST_IDS_LIMIT:
            expired = self._completed_request_id_order.popleft()
            self._completed_request_ids.discard(expired)

    def _on_stdio_message(self, msg: dict) -> None:
        kind = proto.message_kind(msg)
        if kind == proto.KIND_RESPONSE:
            req_id = msg.get("id")
            future = self._pending.get(req_id)
            if future is not None:
                if not future.done():
                    self._remember_completed_request_id(req_id)
                    future.set_result(msg)
                elif not future.cancelled():
                    log.warning(
                        "MCP %s: dropping duplicate response for request id=%r",
                        self.name,
                        msg.get("id"),
                    )
                else:
                    log.debug("MCP %s: dropping late/unknown response id=%r", self.name, req_id)
            else:
                if req_id in self._completed_request_ids:
                    log.warning(
                        "MCP %s: dropping duplicate response for request id=%r",
                        self.name,
                        req_id,
                    )
                else:
                    # Late response after timeout/cancellation and unknown IDs stay quiet.
                    log.debug("MCP %s: dropping late/unknown response id=%r", self.name, req_id)
        elif kind == proto.KIND_NOTIFICATION:
            self._handle_notification(msg)
        elif kind == proto.KIND_REQUEST:
            # Capture the originating transport now. A delayed phase-one
            # reply must never follow self._stdio to a respawned process.
            self._handle_server_request(msg, channel="stdio", stdio_transport=self._stdio)

    # --------------------------- HTTP ----------------------------------

    async def _connect_http(self) -> None:
        transport = HttpTransport(
            self.name,
            self.url,
            headers=self.headers,
            stall_timeout=max(self.timeout, 30.0),
        )
        self._http = transport
        try:
            await transport.start()
            probe_id = next(self._ids)
            probe = proto.build_request(
                probe_id,
                "server/discover",
                {},
                era=proto.ERA_MODERN,
                version=proto.MODERN_VERSIONS[0],
            )
            outcome, response = await self._post_handshake(
                probe,
                probe_id,
                protocol_version=proto.MODERN_VERSIONS[0],
                mcp_method="server/discover",
                include_session=False,
                timeout=_PROBE_TIMEOUT,
            )
            if self._classify_http_probe(outcome, response):
                return  # modern adopted
            await self._initialize_legacy_http()
        except TimeoutError:
            self._http = None
            await transport.close()
            raise MCPConnectError(f"{self.name}: probe timed out") from None
        except BaseException:
            self._http = None
            await transport.close()
            raise

    async def _post_handshake(
        self,
        request: dict,
        req_id: Any,
        *,
        protocol_version: str | None,
        mcp_method: str | None = None,
        include_session: bool = True,
        capture_session: bool = False,
        timeout: float,
    ) -> tuple[PostOutcome, dict | None]:
        """POST a handshake-era request (era probe / legacy initialize) and
        return the outcome plus its direct response, collected from EITHER
        reply shape — a JSON body or an SSE stream (a Streamable HTTP server
        may answer any request in the stream shape; DeepWiki does). Only the
        exact-id response counts, error responses included; other stream
        messages are debug-logged — no notification/server-request handlers
        run before the handshake settles. Duplicate matching responses are a
        protocol failure, never last-one-wins.
        """
        assert self._http is not None
        streamed: list[dict] = []

        def on_message(msg: dict) -> None:
            if proto.message_kind(msg) == proto.KIND_RESPONSE and msg.get("id") == req_id:
                streamed.append(msg)
            else:
                log.debug("MCP %s: ignoring pre-handshake stream message", self.name)

        outcome = await asyncio.wait_for(
            self._http.post(
                request,
                protocol_version=protocol_version,
                mcp_method=mcp_method,
                include_session=include_session,
                capture_session=capture_session,
                on_message=on_message,
            ),
            timeout=timeout,
        )
        matches = [
            msg
            for msg in outcome.messages
            if proto.message_kind(msg) == proto.KIND_RESPONSE and msg.get("id") == req_id
        ]
        matches.extend(streamed)
        if len(matches) > 1:
            raise MCPProtocolError(f"{self.name}: duplicate responses for handshake request")
        return outcome, (matches[0] if matches else None)

    def _classify_http_probe(self, outcome: PostOutcome, response: dict | None) -> bool:
        """True ⇒ modern era adopted. False ⇒ legacy fallback. Raises for
        non-era-evidence failures (auth/capacity/transport). ``response`` is
        the probe's direct response, collected from either reply shape —
        SSE framing itself is never era evidence, only the response is."""
        if outcome.kind in (RESULT_JSON, RESULT_STREAM_ENDED) and response is not None:
            if "result" in response:
                self._adopt_modern(response["result"])
                return True
            err = proto.rpc_error(response)
            if proto.is_recognized_modern_error(err):
                assert err is not None
                selection = proto.select_modern_version(proto.supported_versions_from_error(err))
                if selection.version is None:
                    raise MCPConnectError(f"{self.name}: {selection.reason}")
                self.era = proto.ERA_MODERN
                self.negotiated_version = selection.version
                return True
            if err is not None and err.get("code") == proto.ERROR_METHOD_NOT_FOUND:
                return False
            raise MCPConnectError(f"{self.name}: probe returned an error that is not era evidence")
        if outcome.kind == RESULT_HTTP_ERROR:
            err = proto.rpc_error(response) if response is not None else None
            # An older server refuses any request before initialize, each
            # library with a 4xx of its own (mcp-go 404, rmcp 415 or 422), so
            # the specification has the client try initialize on every 4xx. A
            # login or rate-limit answer says nothing about the server's age.
            if not 400 <= outcome.status < 500 or outcome.status in (401, 403, 407, 429):
                raise MCPConnectError(
                    f"{self.name}: probe failed with HTTP {outcome.status} — "
                    "not era evidence (check authentication/endpoint)"
                )
            if proto.is_recognized_modern_error(err):
                assert err is not None
                selection = proto.select_modern_version(proto.supported_versions_from_error(err))
                if selection.version is None:
                    raise MCPConnectError(f"{self.name}: {selection.reason}")
                self.era = proto.ERA_MODERN
                self.negotiated_version = selection.version
                return True
            return False  # a 4xx with an empty or unrecognized body is legacy evidence
        # A 202, or a reply (JSON body or stream) carrying no matching
        # response, is out-of-contract for a request-probe.
        raise MCPConnectError(f"{self.name}: probe produced no usable reply")

    async def _initialize_legacy_http(self) -> None:
        assert self._http is not None
        best = proto.LEGACY_VERSIONS_HTTP[0]
        req_id = next(self._ids)
        request = proto.build_request(
            req_id,
            "initialize",
            {
                "protocolVersion": best,
                "capabilities": {},
                "clientInfo": dict(proto.CLIENT_INFO),
            },
            era=proto.ERA_LEGACY,
            version=best,
        )
        outcome, response = await self._post_handshake(
            request,
            req_id,
            protocol_version=None,  # header only AFTER negotiation
            include_session=False,
            capture_session=True,
            timeout=_INIT_TIMEOUT,
        )
        err = proto.rpc_error(response) if response else None
        if response is None or err is not None:
            missing = "no response"
            if outcome.kind == RESULT_HTTP_ERROR:
                missing = f"HTTP {outcome.status} (check authentication/endpoint)"
            detail = _clean_text(str((err or {}).get("message", missing)), 200)
            raise MCPConnectError(f"{self.name}: initialize failed: {detail}")
        result = response.get("result")
        if not isinstance(result, dict):
            raise MCPConnectError(f"{self.name}: initialize returned no result")
        counteroffer = result.get("protocolVersion")
        version = proto.select_legacy_version(str(counteroffer), transport="http")
        if version is None:
            raise MCPConnectError(
                f"{self.name}: server negotiated unsupported protocol version {counteroffer!r}"
            )
        self.era = proto.ERA_LEGACY
        self.negotiated_version = version
        self._adopt_server_identity(result)
        note = proto.build_notification("notifications/initialized")
        await self._http.post(
            note,
            protocol_version=version,
            negotiated_version=version,
        )

    @staticmethod
    def _match_response(messages: list[dict], req_id: Any) -> dict | None:
        for msg in messages:
            if proto.message_kind(msg) == proto.KIND_RESPONSE and msg.get("id") == req_id:
                return msg
        return None

    # ------------------------------------------------------------------
    # Shared identity adoption
    # ------------------------------------------------------------------

    def _adopt_modern(self, discover_result: Any) -> None:
        if not isinstance(discover_result, dict):
            raise MCPConnectError(f"{self.name}: malformed DiscoverResult")
        result_type = proto.check_result_type(discover_result, era=proto.ERA_MODERN)
        if not result_type.ok:
            raise MCPConnectError(f"{self.name}: server/discover: {result_type.reason}")
        selection = proto.select_modern_version(discover_result.get("supportedVersions"))
        if selection.version is None:
            raise MCPConnectError(f"{self.name}: {selection.reason}")
        self.era = proto.ERA_MODERN
        self.negotiated_version = selection.version
        meta = discover_result.get("_meta")
        if isinstance(meta, dict):
            info = meta.get(proto.META_SERVER_INFO)
            if isinstance(info, dict):
                self.server_info = info
        instructions = discover_result.get("instructions")
        if isinstance(instructions, str):
            self.instructions = _clean_text(instructions, proto.MAX_INSTRUCTIONS_CHARS)

    def _adopt_server_identity(self, init_result: dict) -> None:
        info = init_result.get("serverInfo")
        if isinstance(info, dict):
            self.server_info = info
        instructions = init_result.get("instructions")
        if isinstance(instructions, str):
            self.instructions = _clean_text(instructions, proto.MAX_INSTRUCTIONS_CHARS)

    # ------------------------------------------------------------------
    # Notifications / server-initiated requests
    # ------------------------------------------------------------------

    def _handle_notification(self, msg: dict) -> None:
        method = msg.get("method", "")
        if method == "notifications/tools/list_changed":
            if self._on_tools_list_changed is not None:
                try:
                    self._on_tools_list_changed()
                except Exception:
                    log.exception("MCP %s: list_changed handler failed", self.name)
        else:
            log.debug("MCP %s: notification %s", self.name, method)

    def _handle_server_request(
        self,
        msg: dict,
        *,
        channel: str,
        stdio_transport: StdioTransport | None = None,
    ) -> None:
        """Legacy servers may initiate requests (sampling/roots/elicitation).
        We support none of those capabilities: answer -32601 on the correct
        channel instead of silently dropping (a dropped request hangs the
        server). Modern servers cannot initiate requests — log and ignore."""
        if not self._accept_server_requests:
            log.debug("MCP %s: dropping server request during disconnect", self.name)
            return
        if self.era == proto.ERA_MODERN:
            log.warning(
                "MCP %s: modern server sent a request (%s) — ignored",
                self.name,
                msg.get("method"),
            )
            return
        reply = proto.build_error_response(
            msg.get("id"),
            proto.ERROR_METHOD_NOT_FOUND,
            f"client does not support {msg.get('method', 'this method')}",
        )
        if len(self._server_reply_tasks) >= _MAX_SERVER_REPLY_TASKS:
            log.warning(
                "MCP %s: dropping server request reply; %d replies already active",
                self.name,
                _MAX_SERVER_REPLY_TASKS,
            )
            return
        task = asyncio.get_running_loop().create_task(
            self._send_reply(reply, channel, stdio_transport=stdio_transport),
            name=f"mcp-server-reply-{self.name}",
        )
        self._server_reply_tasks.add(task)
        task.add_done_callback(self._server_reply_tasks.discard)

    async def _cancel_server_reply_tasks(self) -> None:
        """Cancel and reap replies owned by a transport being retired."""
        while self._server_reply_tasks:
            tasks = tuple(self._server_reply_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._server_reply_tasks.difference_update(tasks)

    async def _drain_server_reply_tasks(self) -> None:
        tasks = tuple(self._server_reply_tasks)
        if not tasks:
            return
        done, pending = await asyncio.wait(tasks, timeout=_SERVER_REPLY_DRAIN_TIMEOUT)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            try:
                task.result()
            except (asyncio.CancelledError, Exception):
                pass

    async def _send_reply(
        self,
        reply: dict,
        channel: str,
        *,
        stdio_transport: StdioTransport | None = None,
    ) -> None:
        try:
            if channel == "stdio":
                if stdio_transport is not None:
                    await stdio_transport.send(reply)
            elif channel == "http" and self._http is not None:
                await self._http.post(
                    reply,
                    protocol_version=self.negotiated_version,
                    negotiated_version=self.negotiated_version,
                )
        except Exception:
            log.debug("MCP %s: failed to deliver -32601 reply", self.name, exc_info=True)

    def _on_stdio_transport_closed(self, transport: StdioTransport, reason: str) -> None:
        # A retired probe process may finish its pump after the fresh process
        # has been installed. Its callback has no authority over the current
        # transport's pending calls or publication state.
        if transport is not self._stdio:
            return
        self._on_transport_closed(reason, stdio_transport=transport)

    def _on_transport_closed(
        self,
        reason: str,
        *,
        stdio_transport: StdioTransport | None = None,
    ) -> None:
        was_connected = self.connected
        self.connected = False
        self._lost_reason = reason
        # Typed classification for pending waiters: only a clean stdout EOF
        # (the originating transport's flag, set before this callback fires)
        # raises the subtype the era probe may treat as die-on-unknown-method.
        eof = bool(
            stdio_transport is not None
            and getattr(stdio_transport, "closed_by_eof", False)
        )
        exc_type = MCPStdioEOFError if eof else MCPConnectError
        self._fail_pending(exc_type(f"{self.name}: {reason}"))
        if was_connected and self._on_connection_lost is not None:
            try:
                self._on_connection_lost(reason)
            except Exception:
                log.exception("MCP %s: connection-lost handler failed", self.name)

    def _fail_pending(self, exc: Exception) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    async def discover_tools(self) -> DiscoveryResult:
        """Discover atomically, recovering a rejected legacy HTTP session once.

        Discovery is retry-safe; tool calls are deliberately not. A session
        rejection restarts the full paginated listing after a lifecycle-only
        re-initialization, so no partial snapshot can escape.
        """
        try:
            return await self._discover_tools_once()
        except _SessionLostError:
            if self.transport_kind != "http" or self.era != proto.ERA_LEGACY:
                raise
            await self._recover_legacy_http_session()
            try:
                return await self._discover_tools_once()
            except _SessionLostError as exc:
                self._on_transport_closed("server session repeatedly rejected during discovery")
                raise MCPProtocolError(
                    f"{self.name}: legacy HTTP session was rejected again during discovery"
                ) from exc

    async def _recover_legacy_http_session(self) -> None:
        assert self._http is not None
        self._http.session_id = None
        await self._initialize_legacy_http()

    async def _discover_tools_once(self) -> DiscoveryResult:
        """One complete paginated listing; partial listings never return."""
        if not self.connected or self.era is None or self.negotiated_version is None:
            raise MCPConnectError(f"{self.name}: not connected")
        records: list[ToolRecord] = []
        seen_names: set[str] = set()
        seen_cursors: set[str] = set()
        schema_bytes_total = 0
        ttl_ms: int | None = None
        cursor: str | None = None
        for page in range(proto.MAX_LIST_PAGES + 1):
            if page == proto.MAX_LIST_PAGES:
                raise MCPProtocolError(
                    f"{self.name}: tools/list exceeded {proto.MAX_LIST_PAGES} pages"
                )
            params: dict[str, Any] = {}
            if cursor is not None:
                params["cursor"] = cursor
            result = await self._request("tools/list", params, timeout=_LIST_TIMEOUT, mcp_name=None)
            raw_tools = result.get("tools")
            if not isinstance(raw_tools, list):
                raise MCPProtocolError(f"{self.name}: tools/list returned no tool array")
            if ttl_ms is None and isinstance(result.get("ttlMs"), int):
                ttl_ms = result["ttlMs"]
            for raw in raw_tools:
                record = self._validate_tool(raw)
                if record.name in seen_names:
                    raise MCPProtocolError(
                        f"{self.name}: duplicate tool name {record.name!r} in listing"
                    )
                seen_names.add(record.name)
                if not record.excluded:
                    schema_bytes_total += len(json.dumps(record.input_schema).encode("utf-8"))
                    if schema_bytes_total > proto.MAX_SCHEMA_BYTES_PER_SERVER:
                        raise MCPProtocolError(
                            f"{self.name}: combined tool schemas exceed "
                            f"{proto.MAX_SCHEMA_BYTES_PER_SERVER} bytes"
                        )
                records.append(record)
                if len(records) > proto.MAX_DISCOVERED_TOOLS:
                    raise MCPProtocolError(
                        f"{self.name}: more than {proto.MAX_DISCOVERED_TOOLS} tools discovered"
                    )
            next_cursor = result.get("nextCursor")
            if next_cursor is None or next_cursor == "":
                break
            if not isinstance(next_cursor, str):
                raise MCPProtocolError(f"{self.name}: malformed nextCursor")
            if next_cursor in seen_cursors:
                raise MCPProtocolError(f"{self.name}: duplicate pagination cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return DiscoveryResult(tools=records, ttl_ms=ttl_ms)

    def _validate_tool(self, raw: Any) -> ToolRecord:
        if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"]:
            raise MCPProtocolError(f"{self.name}: tool entry without a name")
        name = raw["name"]
        if len(name) > proto.MAX_AUDIT_IDENTIFIER_CHARS:
            raise MCPProtocolError(
                f"{self.name}: tool name exceeds {proto.MAX_AUDIT_IDENTIFIER_CHARS} characters"
            )
        description = _clean_text(str(raw.get("description", "")), proto.MAX_DESCRIPTION_CHARS)
        schema = raw.get("inputSchema")
        check = proto.validate_tool_schema(schema)
        if not check.ok or not isinstance(schema, dict):
            return ToolRecord(
                name=name,
                description=description,
                input_schema={},
                excluded=True,
                exclusion_reason=check.reason,
            )
        output_schema = raw.get("outputSchema")
        if not isinstance(output_schema, dict):
            output_schema = None
        header_params: tuple[proto.HeaderParam, ...] = ()
        if self.transport_kind == "http" and self.era == proto.ERA_MODERN:
            hp = proto.extract_header_params(schema)
            if not hp.ok:
                # Spec: an invalid x-mcp-header annotation invalidates the
                # tool — exclude it, keep the rest of the listing usable.
                return ToolRecord(
                    name=name,
                    description=description,
                    input_schema=schema,
                    output_schema=output_schema,
                    excluded=True,
                    exclusion_reason=hp.reason,
                )
            header_params = hp.params
        return ToolRecord(
            name=name,
            description=description,
            input_schema=schema,
            output_schema=output_schema,
            header_params=header_params,
        )

    # ------------------------------------------------------------------
    # Requests (era-shaped) and tool calls
    # ------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        params: dict,
        *,
        timeout: float,
        mcp_name: str | None,
        param_headers: dict[str, str] | None = None,
    ) -> dict:
        """One request/response on the negotiated era. Returns the RESULT
        object; raises typed errors otherwise. Retry-safe callers only
        (discovery/listing) — tools/call goes through :meth:`call_tool`."""
        assert self.era is not None and self.negotiated_version is not None
        req_id = next(self._ids)
        request = proto.build_request(
            req_id, method, params, era=self.era, version=self.negotiated_version
        )
        if self.transport_kind == "stdio":
            reply = await self._stdio_roundtrip(req_id, request, timeout)
        else:
            reply = await self._http_roundtrip(
                req_id,
                request,
                timeout,
                mcp_method=method,
                mcp_name=mcp_name,
                param_headers=param_headers,
            )
        err = proto.rpc_error(reply)
        if err is not None:
            raise MCPProtocolError(
                f"{self.name}: {method} failed: {_clean_text(str(err.get('message', err)), 200)}",
                rpc_code=err.get("code"),
            )
        result = reply.get("result")
        if not isinstance(result, dict):
            raise MCPProtocolError(f"{self.name}: {method} returned no result object")
        rt = proto.check_result_type(result, era=self.era)
        if not rt.ok:
            raise MCPProtocolError(f"{self.name}: {method}: {rt.reason}")
        return result

    async def _http_roundtrip(
        self,
        req_id: Any,
        request: dict,
        timeout: float,
        *,
        mcp_method: str,
        mcp_name: str | None,
        param_headers: dict[str, str] | None = None,
    ) -> dict:
        if self._http is None or not self._http.started:
            raise MCPPreWriteError(f"{self.name}: HTTP transport is not available")
        assert self.negotiated_version is not None
        collected: dict[str, dict | None] = {"response": None}

        def on_message(msg: dict) -> None:
            kind = proto.message_kind(msg)
            if kind == proto.KIND_RESPONSE and msg.get("id") == req_id:
                if collected["response"] is None:
                    collected["response"] = msg
                else:
                    log.warning(
                        "MCP %s: dropping duplicate response for request id=%r",
                        self.name,
                        req_id,
                    )
            elif kind == proto.KIND_NOTIFICATION:
                self._handle_notification(msg)
            elif kind == proto.KIND_REQUEST:
                self._handle_server_request(msg, channel="http")

        modern = self.era == proto.ERA_MODERN
        outcome = await asyncio.wait_for(
            self._http.post(
                request,
                protocol_version=self.negotiated_version,
                mcp_method=mcp_method if modern else None,
                mcp_name=mcp_name if modern else None,
                param_headers=param_headers if modern else None,
                negotiated_version=self.negotiated_version,
                on_message=on_message,
            ),
            timeout=timeout,
        )
        if outcome.kind == RESULT_JSON:
            response = self._match_response(outcome.messages, req_id)
            duplicates = sum(
                1
                for msg in outcome.messages
                if proto.message_kind(msg) == proto.KIND_RESPONSE and msg.get("id") == req_id
            ) - (1 if response is not None else 0)
            for _ in range(duplicates):
                log.warning(
                    "MCP %s: dropping duplicate response for request id=%r",
                    self.name,
                    req_id,
                )
            for msg in outcome.messages:
                if proto.message_kind(msg) == proto.KIND_RESPONSE and msg.get("id") == req_id:
                    continue
                on_message(msg)
            if response is not None:
                return response
        if collected["response"] is not None:
            return collected["response"]
        if outcome.kind == RESULT_HTTP_ERROR:
            matched = self._match_response(outcome.messages, req_id)
            duplicates = sum(
                1
                for msg in outcome.messages
                if proto.message_kind(msg) == proto.KIND_RESPONSE and msg.get("id") == req_id
            ) - (1 if matched is not None else 0)
            for _ in range(duplicates):
                log.warning(
                    "MCP %s: dropping duplicate response for request id=%r",
                    self.name,
                    req_id,
                )
            err = proto.rpc_error(matched) if matched is not None else None
            if outcome.status == 404 and self._http.session_id:
                raise _SessionLostError(self.name)
            detail = (
                _clean_text(str(err.get("message", "")), 200) if err else f"HTTP {outcome.status}"
            )
            raise MCPProtocolError(
                f"{self.name}: {mcp_method} rejected: {detail}",
                rpc_code=err.get("code") if err else None,
            )
        raise MCPProtocolError(f"{self.name}: no response for {mcp_method}")

    async def call_tool(
        self,
        tool: ToolRecord,
        arguments: dict,
        *,
        timeout: float | None = None,
        generation: int = 0,
    ) -> MCPToolOutcome:
        """Invoke one tool. Returns a typed outcome; never raises for
        call-path failures. NEVER automatically replays: after the request
        has been written, any ambiguity is ``uncertain``; an explicit
        session rejection is a definite failure — and still not reissued."""
        budget = timeout if timeout is not None else self.timeout
        version = self.negotiated_version or ""

        def outcome(
            status: str, text: str, detail: str = "", *,
            image_blocks: tuple[dict, ...] = (),
            attachments: tuple[BinaryAttachment, ...] = (),
        ) -> MCPToolOutcome:
            return MCPToolOutcome(
                status=status,
                text=text,
                server=self.name,
                tool=tool.name,
                negotiated_version=version,
                generation=generation,
                detail=detail,
                image_blocks=image_blocks,
                attachments=attachments,
            )

        if not self.connected or self.era is None:
            return outcome(OUTCOME_FAILED, f"MCP server '{self.name}' is not connected")
        if tool.excluded:
            return outcome(
                OUTCOME_FAILED,
                f"MCP tool '{tool.name}' is excluded: {tool.exclusion_reason}",
            )
        param_headers: dict[str, str] = {}
        for hp in tool.header_params:
            value = proto.header_param_value(arguments, hp)
            if value is not None:
                param_headers[hp.name] = value
        params = {"name": tool.name, "arguments": arguments}
        try:
            if self.transport_kind == "stdio":
                result = await self._call_stdio(params, budget)
            else:
                result = await self._call_http(
                    params, budget, tool_name=tool.name, param_headers=param_headers
                )
        except _SessionLostError:
            # Explicit session rejection: the server refused the request at
            # session validation — definite failure, never silently
            # reissued. Reconnect (a lifecycle operation) is the
            # supervisor's job, triggered via the lost-connection path.
            self._on_transport_closed("server session expired")
            return outcome(
                OUTCOME_FAILED,
                f"MCP server '{self.name}' rejected the session; the call was "
                "not executed. The server is reconnecting — retry explicitly "
                "if still needed.",
            )
        except (_DefiniteCallError, MCPPreWriteError) as e:
            return outcome(OUTCOME_FAILED, str(e))
        except TimeoutError:
            await self._cancel_in_flight()
            return outcome(
                OUTCOME_UNCERTAIN,
                f"MCP tool '{tool.name}' on '{self.name}' timed out after "
                f"{budget:.0f}s; whether it executed is UNKNOWN. It was not "
                "retried automatically.",
                detail="timeout",
            )
        except MCPTimeoutError:
            return outcome(
                OUTCOME_UNCERTAIN,
                f"MCP tool '{tool.name}' on '{self.name}' timed out after "
                f"{budget:.0f}s; whether it executed is UNKNOWN. It was not "
                "retried automatically.",
                detail="timeout",
            )
        except (MCPConnectError, MCPProtocolError) as e:
            return outcome(
                OUTCOME_UNCERTAIN,
                f"MCP tool '{tool.name}' on '{self.name}' failed after the "
                f"request may have been sent ({_clean_text(str(e), 200)}); whether it "
                "executed is UNKNOWN. It was not retried automatically.",
                detail="transport-loss",
            )
        rt = proto.check_result_type(result, era=self.era)
        if rt.input_required:
            return outcome(
                OUTCOME_FAILED,
                f"MCP tool '{tool.name}' requested additional input (MRTR), "
                "which this client does not support.",
            )
        if not rt.ok:
            return outcome(OUTCOME_FAILED, f"protocol violation: {rt.reason}")
        images: list[dict] = []
        attachments: list[BinaryAttachment] = []
        text, is_error = _render_tool_result(result, images=images, attachments=attachments)
        return outcome(
            OUTCOME_FAILED if is_error else OUTCOME_OK,
            text or ("tool reported an error" if is_error else "(no output)"),
            image_blocks=tuple(images), attachments=tuple(attachments),
        )

    async def _call_stdio(self, params: dict, budget: float) -> dict:
        assert self.era is not None and self.negotiated_version is not None
        req_id = next(self._ids)
        request = proto.build_request(
            req_id, "tools/call", params, era=self.era, version=self.negotiated_version
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget
        future: asyncio.Future[dict] = loop.create_future()
        self._pending[req_id] = future
        written = False
        try:
            if self._stdio is None:
                raise MCPPreWriteError(f"{self.name}: stdio transport is not available")
            await self._stdio.send(request, timeout=budget)
            written = True
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise MCPTimeoutError(
                    f"{self.name}: tools/call exhausted its {budget}s request budget"
                )
            try:
                reply = await asyncio.wait_for(future, timeout=remaining)
            except TimeoutError:
                raise MCPTimeoutError(
                    f"{self.name}: no reply to tools/call within {budget}s"
                ) from None
        except MCPTimeoutError:
            if written:
                await self._send_cancelled(req_id)
            raise
        except asyncio.CancelledError:
            if written:
                await _finish_cancellation(lambda: self._send_cancelled(req_id))
            raise
        except MCPProtocolError as exc:
            raise _DefiniteCallError(_clean_text(str(exc), 300)) from exc
        finally:
            self._pending.pop(req_id, None)
        err = proto.rpc_error(reply)
        if err is not None:
            raise _DefiniteCallError(f"MCP error: {_clean_text(str(err.get('message', err)), 300)}")
        result = reply.get("result")
        if not isinstance(result, dict):
            raise _DefiniteCallError(f"{self.name}: tools/call returned no result")
        return result

    async def _call_http(
        self,
        params: dict,
        budget: float,
        *,
        tool_name: str,
        param_headers: dict[str, str],
    ) -> dict:
        assert self.era is not None and self.negotiated_version is not None
        modern = self.era == proto.ERA_MODERN
        current_headers = dict(param_headers)
        for attempt in range(2):
            req_id = next(self._ids)
            request = proto.build_request(
                req_id, "tools/call", params, era=self.era, version=self.negotiated_version
            )
            try:
                reply = await self._http_roundtrip(
                    req_id,
                    request,
                    budget,
                    mcp_method="tools/call",
                    mcp_name=proto.encode_header_value(tool_name) if modern else None,
                    param_headers=current_headers,
                )
            except TimeoutError:
                if not modern:
                    await self._send_cancelled(req_id)
                raise MCPTimeoutError(
                    f"MCP tool '{tool_name}' on '{self.name}' timed out after "
                    f"{budget:.0f}s; whether it executed is UNKNOWN. It was "
                    "not retried automatically."
                ) from None
            except asyncio.CancelledError:
                if not modern:
                    await _finish_cancellation(lambda: self._send_cancelled(req_id))
                raise
            except MCPProtocolError as exc:
                header_mismatch = exc.rpc_code == proto.ERROR_HEADER_MISMATCH
                if modern and header_mismatch and attempt == 0:
                    try:
                        current_headers = await self._refresh_call_headers(
                            tool_name, params.get("arguments") or {}
                        )
                    except (MCPError, TimeoutError) as refresh_error:
                        raise _DefiniteCallError(
                            f"{self.name}: header metadata refresh failed: "
                            f"{_clean_text(str(refresh_error), 240)}"
                        ) from refresh_error
                    continue
                if exc.rpc_code is not None:
                    raise _DefiniteCallError(_clean_text(str(exc), 300)) from exc
                raise
            err = proto.rpc_error(reply)
            if err is not None:
                if modern and err.get("code") == proto.ERROR_HEADER_MISMATCH and attempt == 0:
                    try:
                        current_headers = await self._refresh_call_headers(
                            tool_name, params.get("arguments") or {}
                        )
                    except (MCPError, TimeoutError) as refresh_error:
                        raise _DefiniteCallError(
                            f"{self.name}: header metadata refresh failed: "
                            f"{_clean_text(str(refresh_error), 240)}"
                        ) from refresh_error
                    continue
                raise _DefiniteCallError(
                    f"MCP error: {_clean_text(str(err.get('message', err)), 300)}"
                )
            result = reply.get("result")
            if not isinstance(result, dict):
                raise _DefiniteCallError(f"{self.name}: tools/call returned no result")
            return result
        raise _DefiniteCallError(f"{self.name}: header mismatch recovery exhausted")

    async def _refresh_call_headers(self, tool_name: str, arguments: dict) -> dict[str, str]:
        """Re-list and derive mirrored headers from the current annotation set."""
        discovery = await self.discover_tools()
        refreshed = next((tool for tool in discovery.tools if tool.name == tool_name), None)
        if refreshed is None:
            raise _DefiniteCallError(
                f"MCP tool '{tool_name}' disappeared while refreshing header metadata"
            )
        if refreshed.excluded:
            raise _DefiniteCallError(
                f"MCP tool '{tool_name}' became invalid: {refreshed.exclusion_reason}"
            )
        headers: dict[str, str] = {}
        for param in refreshed.header_params:
            value = proto.header_param_value(arguments, param)
            if value is not None:
                headers[param.name] = value
        return headers

    async def _send_cancelled(self, req_id: Any) -> None:
        """notifications/cancelled — required for stdio (both eras) and for
        LEGACY Streamable HTTP; never sent for initialize."""
        note = proto.build_notification(
            "notifications/cancelled", {"requestId": req_id, "reason": "timeout"}
        )
        try:
            if self.transport_kind == "stdio" and self._stdio is not None:
                await self._stdio.send(note, timeout=1.0)
            elif self._http is not None and self.era == proto.ERA_LEGACY:
                await asyncio.wait_for(
                    self._http.post(
                        note,
                        protocol_version=self.negotiated_version,
                        negotiated_version=self.negotiated_version,
                    ),
                    timeout=1.0,
                )
        except Exception:
            log.debug("MCP %s: failed to send cancellation", self.name, exc_info=True)

    async def _cancel_in_flight(self) -> None:
        # stdio path sends notifications/cancelled at the call site (it
        # knows the request id); nothing further to do here.
        return

    # ------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        stderr_tail = self._stdio.stderr_tail() if self._stdio is not None else ""
        return {
            "name": self.name,
            "transport": self.transport_kind,
            "connected": self.connected,
            "era": self.era,
            "negotiated_version": self.negotiated_version,
            "server_info": dict(self.server_info),
            "instructions": self.instructions,
            "last_error": self._lost_reason or "",
            "stderr_tail": stderr_tail,
        }


class _DefiniteCallError(Exception):
    """Internal: a tools/call failure that is definitely NOT executed-and-
    lost (JSON-RPC error, validation rejection, isError result)."""


class _SessionLostError(MCPProtocolError):
    """Internal: HTTP 404 on a session-bearing request — the server
    rejected the session; the request was not executed."""


MAX_BINARY_PARTS = 64
MAX_VISION_IMAGES = 16


def _image_media_type(data: bytes) -> str | None:
    # Same supported raster signatures as analyze_image. Do not trust an MCP
    # server's MIME claim or send SVG/arbitrary bytes to a vision adapter.
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


_RESOURCE_LINK_FIELDS = ("uri", "name", "title", "mimeType", "size", "description")


def _resource_link_line(item: dict) -> str:
    """One line naming a ``resource_link`` result by its server-provided fields.

    Only fields of the expected type are shown (strings, and an integer
    ``size``). Strings are JSON-quoted with line breaks escaped, so no value,
    the description included, can split the line or pass for a result text of
    its own; text that is not valid Unicode (a lone surrogate the JSON decoder
    accepted) is escaped, so the line can always be delivered. The URI is
    reported, never fetched or opened.
    """
    parts = []
    for key in _RESOURCE_LINK_FIELDS:
        value = item.get(key)
        if key == "size":
            if type(value) is int:
                parts.append(f"size={value}")
        elif isinstance(value, str) and value:
            quoted = json.dumps(value, ensure_ascii=False)
            for separator in ("\x85", "\u2028", "\u2029"):
                quoted = quoted.replace(separator, separator.encode("unicode_escape").decode())
            quoted = quoted.encode("utf-8", "backslashreplace").decode("utf-8")
            parts.append(f"{key}={quoted}")
    return f"[resource_link: {' '.join(parts)}]" if parts else "[resource_link]"


_NOT_JSON = object()


def _read_json(text: str) -> Any:
    candidate = text.strip()
    if not candidate:
        return _NOT_JSON
    # Some servers wrap their compatibility JSON copy in a fence.
    if candidate.startswith(("```json\n", "```\n")) and candidate.endswith("```"):
        candidate = candidate.split("\n", 1)[1][:-3].strip()
    try:
        return json.loads(candidate)
    except (TypeError, ValueError, RecursionError):
        return _NOT_JSON


def _same_json(left: Any, right: Any) -> bool:
    """Compare decoded JSON, stopping at the first difference without recursion."""
    # Keep a lazy iterator per open container, not a work list of all its children.
    stack: list[Iterator[tuple[Any, Any]]] = [iter(((left, right),))]
    while stack:
        pair = next(stack[-1], None)
        if pair is None:
            stack.pop()
            continue
        left, right = pair
        if type(left) is not type(right):
            return False  # In Python, True == 1 == 1.0.
        if isinstance(left, dict):
            if len(left) != len(right):
                return False
            stack.append(zip(left.values(), map(right.get, left, itertools.repeat(_NOT_JSON))))
        elif isinstance(left, list):
            if len(left) != len(right):
                return False
            stack.append(zip(left, right))
        elif isinstance(left, float):
            # Preserve the old JSON comparison for signed zero and accepted NaNs.
            if math.isnan(left) and math.isnan(right):
                continue
            if left != right:
                return False
            if left == 0.0 and math.copysign(1, left) != math.copysign(1, right):
                return False
        elif left != right:
            return False
    return True


def _structured_text_matches(
    structured: Any, texts: list[str], item_positions: set[int],
) -> tuple[bool, bool]:
    """Return (whole value shown in text, wrapped list entries shown in text).

    MCP recommends a text JSON copy for old clients. The Python SDK also wraps
    plain return values as ``{"result": value}``, with one text item per list
    entry. A whole copy takes precedence over entry matches, even if it comes
    later. Reuse each parse for all of that line's candidates.
    """
    wrapped = isinstance(structured, dict) and len(structured) == 1 and "result" in structured
    value = structured["result"] if wrapped else _NOT_JSON
    entries = value if isinstance(value, list) and 0 < len(value) == len(item_positions) else None
    entry_index = 0
    for index, text in enumerate(texts):
        is_item = index in item_positions
        if is_item and isinstance(value, str) and text == value and text.strip():
            return True, False
        parsed = _read_json(text)
        if parsed is not _NOT_JSON and (
            _same_json(parsed, structured) or (is_item and wrapped and _same_json(parsed, value))
        ):
            return True, False
        if is_item and entries is not None:
            entry = entries[entry_index]
            if not (
                text == entry if isinstance(entry, str)
                else parsed is not _NOT_JSON and _same_json(parsed, entry)
            ):
                entries = None  # still look for a whole copy in the remaining lines
            entry_index += 1
    return False, entries is not None


def _render_tool_result(
    result: dict, *, images: list[dict] | None = None,
    attachments: list[BinaryAttachment] | None = None,
) -> tuple[str, bool]:
    """Render text in content order; extract bounded media out-of-band.

    Production callers supply both collectors. Never stringify binary data,
    fetch a resource URI, or confuse a local delivery failure with whether the
    already-settled MCP operation succeeded. The wire cap covers the complete
    JSON body/event, not just each individual content item.
    """
    is_error = bool(result.get("isError", False))
    texts: list[str] = []
    item_positions: set[int] = set()  # exclude other rendered lines, even if their text is equal
    binary_count = 0

    def binary(item: dict, key: str, kind: str, index: int) -> None:
        nonlocal binary_count
        binary_count += 1
        label = f"MCP content item {index} ({kind})"
        if binary_count > MAX_BINARY_PARTS:
            if binary_count == MAX_BINARY_PARTS + 1:
                texts.append(f"[Binary part limit {MAX_BINARY_PARTS} exceeded; "
                             "remaining binary parts are not retained or sent to vision.]")
            return
        encoded = item.get(key)
        if not isinstance(encoded, str) or len(encoded) > proto.WIRE_RESULT_CEILING:
            texts.append(f"[{label}: missing/oversized base64 data; no bytes available.]")
            return
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            texts.append(f"[{label}: invalid base64 data; no bytes available.]")
            return
        mime = item.get("mimeType", "application/octet-stream")
        if not isinstance(mime, str) or not re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime, re.ASCII):
            mime = "application/octet-stream"
        mime = mime.lower()[:127]
        if attachments is not None:
            attachments.append(BinaryAttachment(index, kind, mime, data))
        else:
            texts.append(f"[{label}: binary delivery unavailable; bytes not retained.]")
        if kind == "image":
            actual = _image_media_type(data)
            if actual and images is not None and len(images) < MAX_VISION_IMAGES:
                images.append({"type": "image", "source": {
                    "type": "base64", "media_type": actual,
                    "data": base64.b64encode(data).decode("ascii"),
                }})
                texts.append(f"[{label}: vision image {len(images)} ({actual}).]")
            else:
                texts.append(f"[{label}: not sent to vision "
                             "(unsupported raster format, image limit, or no vision sink); "
                             "see binary retrieval status.]")

    content = result.get("content")
    if isinstance(content, list):
        for index, item in enumerate(content, 1):
            if isinstance(item, dict):
                kind = item.get("type")
                if kind == "text":
                    item_positions.add(len(texts))
                    texts.append(str(item.get("text", "")))
                elif kind == "image":
                    texts.append(f"[image: {item.get('mimeType', 'unknown')}]")
                    binary(item, "data", "image", index)
                elif kind == "audio":
                    texts.append(f"[audio: {item.get('mimeType', 'unknown')}]")
                    binary(item, "data", "audio", index)
                elif kind == "resource":
                    resource = item.get("resource")
                    uri = (
                        resource.get("uri")
                        if isinstance(resource, dict)
                        else item.get("uri", "unknown")
                    )
                    texts.append(f"[resource: {uri}]")
                    if isinstance(resource, dict):
                        if isinstance(resource.get("text"), str):
                            texts.append(resource["text"])
                        if "blob" in resource:
                            binary(resource, "blob", "resource", index)
                elif kind == "resource_link":
                    # A link is the result: name it, never fetch it.
                    texts.append(_resource_link_line(item))
                else:
                    texts.append(f"[{kind or 'unknown'} content]")
            elif isinstance(item, str):
                texts.append(item)
    structured = result.get("structuredContent")
    if structured is not None:
        whole_match, entries_match = _structured_text_matches(structured, texts, item_positions)
        if not whole_match:
            try:
                rendered = json.dumps(structured, indent=2, ensure_ascii=not entries_match)
            except (TypeError, ValueError, RecursionError):
                texts.append("[unrenderable structured content]")
            else:
                if entries_match:
                    # Keep the list boundaries in JSON and preserve all non-text lines.
                    texts = [line for i, line in enumerate(texts) if i not in item_positions]
                texts.append(rendered)
    text = "\n".join(t for t in texts if t) or "(no output)"
    # Text that is not valid Unicode (a lone UTF-16 surrogate the JSON decoder
    # accepted, e.g. a JavaScript server cutting a string mid-emoji) is
    # escaped like the resource_link line, so the result can be delivered.
    text = text.encode("utf-8", "backslashreplace").decode("utf-8")
    return text, is_error
