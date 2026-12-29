"""Native OpenAI image generation over the Codex ChatGPT OAuth backend.

Rides the SAME CodexAuthPool / current account Odin uses for chat (no separate
auth, subscription-quota-backed — the endpoint is private and quota-bearing,
NOT the public Images API). Isolated wire implementation with its own HTTP
transport, SSE parser, and circuit breaker so image failures never poison chat.

Hard rules enforced here:
- A 200 pins the account unless the stream explicitly refuses the request
  before image generation starts. Never replay ambiguous or partial work.
- partial_image frames are discarded; exactly one terminal full image is
  required. Base64 length, decoded byte size, and PNG validity are all bounded.
- No token, account id, SSE body, base64 fragment, or raw payload is ever put
  in a log, exception message, or the returned result.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass

import aiohttp

from ...llm.circuit_breaker import CircuitBreaker, CircuitOpenError
from ...llm.codex_refusal import classify_refusal
from ...llm.codex_throttle import ThrottleRoute, current_route
from ...llm.errors import CodexThrottleError
from ...llm.openai_codex import (
    ODIN_ORIGINATOR,
    ODIN_USER_AGENT,
    _parse_structured_error,
    _read_error_body_bounded,
)
from ...odin_log import get_logger
from .base import (
    ImageBackend,
    ImageBackendUnavailableError,
    ImageQuotaError,
    ImageRequestError,
    ImageResult,
    ImageTransportError,
    png_dimensions,
)

log = get_logger("image.openai")

CODEX_IMAGE_URL = "https://chatgpt.com/backend-api/codex/responses"
_INSTRUCTIONS = "You are an image generation assistant. Produce exactly the requested image."


@dataclass(frozen=True)
class _Throttle:
    delay: float
    replay: bool = True


async def _http_refusal(resp: aiohttp.ClientResponse) -> float | None:
    # Even if the body is missing, unreadable or truncated, the 429 is known.
    payload = None
    try:
        body, overflowed = await _read_error_body_bounded(resp.content)
        if not overflowed:
            payload = _parse_structured_error(body.decode("utf-8", errors="replace"))
    except (TimeoutError, aiohttp.ClientError, RecursionError):
        pass
    return classify_refusal(payload, resp.headers, http_429=True)


class OpenAIImageBackend(ImageBackend):
    name = "openai"

    def __init__(self, *, get_auth: Callable, get_config: Callable) -> None:
        # get_auth resolves the LIVE shared CodexAuthPool at CALL time (may
        # return None). A live Codex login/reload REPLACES the pool, so we must
        # never snapshot it here or the backend runs on stale/absent credentials.
        self._get_auth = get_auth
        self.get_config = get_config
        self.breaker = CircuitBreaker("codex_image")
        self._session: aiohttp.ClientSession | None = None
        self._in_flight = 0

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    @staticmethod
    def _headers(token: str, account_id: str | None) -> dict:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "originator": ODIN_ORIGINATOR,
            "User-Agent": ODIN_USER_AGENT,
        }
        if account_id:
            headers["ChatGPT-Account-Id"] = account_id
        return headers

    @staticmethod
    def _body(icfg, prompt: str) -> dict:
        from ...config.schema import retired_codex_model_error

        retired = retired_codex_model_error(icfg.openai.outer_model)
        if retired:
            raise ValueError(retired)
        # `size` is deliberately omitted: this route ignores it and always
        # returns a backend-selected square, so sending it would imply a
        # contract that does not exist.
        return {
            "model": icfg.openai.outer_model,
            "instructions": _INSTRUCTIONS,
            "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
            "tools": [{"type": "image_generation", "model": icfg.openai.image_model}],
            "tool_choice": {"type": "image_generation"},
            "stream": True,
            "store": False,
        }

    def is_configured(self) -> bool:
        pool = self._get_auth()
        return pool is not None and pool.is_configured()

    async def generate(
        self, *, prompt: str, size: str | None = None, **_ignored
    ) -> ImageResult:
        cfg = self.get_config()
        icfg = cfg.image
        if not icfg.openai.enabled:
            raise ImageBackendUnavailableError("Native OpenAI image backend is disabled")
        pool = self._get_auth()
        if pool is None or not pool.is_configured():
            raise ImageBackendUnavailableError("No Codex credentials for native image generation")

        # Defense in depth: native chooses its own dimensions, so it cannot honor
        # any specific size. Refuse stale direct calls rather than pretending.
        if size is not None:
            raise ImageRequestError(
                "the OpenAI backend chooses its own dimensions and cannot honor a "
                f"requested size ({size})"
            )

        # An open image breaker is a pre-generation transport failure.
        try:
            self.breaker.check()
            route = current_route.get() or ThrottleRoute(
                cfg.llm_recovery.generation_deadline_seconds
            )
            route.transport = self.breaker
            return await self._generate(icfg, prompt, pool, route)
        except CircuitOpenError as e:
            raise ImageTransportError(
                "image endpoint breaker open", pre_generation=True,
                reason="pre_response_transport",
            ) from e
        finally:
            # A cancelled wait or exhausted throttle isn't a failed health probe.
            self.breaker.abandon()

    async def _generate(self, icfg, prompt: str, pool, route: ThrottleRoute) -> ImageResult:
        body = self._body(icfg, prompt)
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(
            total=icfg.openai.request_timeout_seconds,
            sock_connect=icfg.openai.connect_timeout_seconds,
            sock_read=icfg.openai.stream_stall_timeout_seconds,
        )

        # Only ordinary failover consumes an attempt. Throttles have their own
        # per-request deadline and can retry even on a single login.
        attempts = max(1, getattr(pool, "account_count", 1))
        refusal = None
        open_requests = 0
        retry = False
        while True:
            try:
                if refusal is None:
                    token, account_id, idx = await route.after_rotation(
                        pool, get_pool=self._get_auth,
                    )
                else:
                    token, account_id, idx = await route.reroute(
                        pool, idx, refusal.delay, open_requests,
                        get_pool=self._get_auth, replay=refusal.replay,
                    )
                # The route checks this getter again after every await. Keep
                # the returned lease paired with its owner for failure marking.
                pool = self._get_auth()
            except CodexThrottleError:
                if refusal is not None and not refusal.replay:
                    raise ImageRequestError("image generation failed upstream") from None
                if route.cancel_event is not None and route.cancel_event.is_set():
                    raise ImageQuotaError(
                        "image generation temporarily throttled; stopped before retry",
                        reason="throttle",
                    ) from None
                raise ImageQuotaError(
                    "image generation temporarily throttled; try again later", reason="throttle"
                ) from None
            except CircuitOpenError:
                raise
            except RuntimeError:
                raise ImageQuotaError(
                    "no healthy Codex account for image generation", reason="pool_exhausted"
                ) from None

            # Account acquisition and throttle waits both yield to /stop and reloads.
            if retry:
                if route.cancel_event is not None and route.cancel_event.is_set():
                    raise ImageRequestError("image generation stopped before retry")
                if not self.get_config().image.openai.enabled:
                    raise ImageBackendUnavailableError("Native OpenAI image backend is disabled")
            retry = True
            self._in_flight += 1
            try:
                result = await self._post(
                    session, self._headers(token, account_id), body, timeout, icfg, pool, idx,
                )
                if isinstance(result, ImageResult):
                    return result
                # Do not hold a response or count a sleeping request as open.
                refusal = result
                open_requests = self._in_flight
            except (ImageQuotaError, ImageTransportError) as err:
                attempts -= 1
                if not err.pre_generation or not attempts:
                    raise
                refusal = None
            finally:
                self._in_flight -= 1

    async def _post(
        self, session, headers, body, timeout, icfg, pool, idx,
    ) -> ImageResult | _Throttle:
        committed = False
        refusal = None
        try:
            async with session.post(
                CODEX_IMAGE_URL, headers=headers, json=body, timeout=timeout,
            ) as resp:
                if resp.status == 200:
                    committed = True
                    result = await self._read_stream(resp, icfg)
                    if isinstance(result, ImageResult):
                        self.breaker.record_success()
                        return result
                    refusal = result
                elif resp.status == 429:
                    delay = await _http_refusal(resp)
                    if delay is not None:
                        refusal = _Throttle(delay)
                    elif hasattr(pool, "mark_limited"):
                        await pool.mark_limited(idx)
                    else:
                        pool.mark_rate_limited()
                    if refusal is None:
                        raise ImageQuotaError("usage limit reached (HTTP 429)", reason="quota")
                elif resp.status == 401:
                    if hasattr(pool, "mark_auth_failed"):
                        await pool.mark_auth_failed(idx)
                    else:
                        await pool.mark_current_auth_failed()
                    raise ImageQuotaError(
                        "account authentication failed (HTTP 401)", reason="account_unavailable"
                    )
                elif resp.status in (500, 502, 503, 504):
                    self.breaker.record_failure()
                    raise ImageTransportError(
                        f"image endpoint HTTP {resp.status}", reason="pre_response_transport"
                    )
                else:
                    # A bad prompt must not disable image generation for everyone.
                    raise ImageRequestError(f"image request rejected (HTTP {resp.status})")
            assert refusal is not None
            return refusal
        except (TimeoutError, aiohttp.ClientError) as e:
            if refusal is not None:
                return refusal  # response cleanup cannot undo an explicit refusal
            if committed:
                # Cleanup after a successful generation is never replayable.
                raise ImageTransportError(
                    f"image response cleanup error: {type(e).__name__}", pre_generation=False,
                ) from e
            self.breaker.record_failure()
            raise ImageTransportError(
                f"image request transport error: {type(e).__name__}",
                reason="pre_response_transport",
            ) from e

    async def _read_stream(self, resp: aiohttp.ClientResponse, icfg) -> ImageResult | _Throttle:
        """Parse the SSE stream and return the single terminal image.

        Reads raw chunks and splits lines manually — aiohttp's default readline
        caps a line at ~512KB and the base64 image lines exceed that.
        """
        max_bytes = icfg.openai.max_image_bytes
        max_b64 = max_bytes * 4 // 3 + 8
        # A single legitimate line is one base64 image plus a little JSON/SSE
        # framing; anything past that with no newline is an unterminated frame
        # and must be rejected BEFORE it is fully buffered into memory.
        max_line = max_b64 + 65536
        final_b64: str | None = None
        started = False
        buf = b""
        try:
            async for chunk in resp.content.iter_chunked(65536):
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.strip()
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        buf = b""
                        break
                    try:
                        ev = json.loads(data)
                    except (ValueError, TypeError, RecursionError):
                        # Preserve successful streams with noise, but don't
                        # replay if the lost frame might have been a preview.
                        started = True
                        continue
                    if not isinstance(ev, dict):
                        started = True
                        continue
                    t = ev.get("type", "")
                    # A refusal can arrive in the same envelope as output. Even
                    # a discarded preview or a started tool call pins the POST.
                    item = ev.get("item") or {}
                    response = ev.get("response") or {}
                    if not isinstance(item, dict):
                        started = True
                        item = {}
                    output = (response.get("output") or []) if isinstance(response, dict) else None
                    if not isinstance(output, list) or not all(isinstance(o, dict) for o in output):
                        started = True
                        output = []
                    if (str(t).startswith("response.image_generation_call.")
                            or item.get("type") == "image_generation_call"
                            or any(out.get("type") == "image_generation_call" for out in output)):
                        started = True
                    if t == "response.image_generation_call.partial_image":
                        continue  # discard partial previews in v1
                    if t in (
                        "response.image_generation_call.completed",
                        "response.image_generation_call.done",
                    ):
                        for key in ("b64_json", "result", "image_b64"):
                            v = ev.get(key)
                            if isinstance(v, str) and len(v) > 100:
                                final_b64 = v
                    if t in ("response.output_item.done", "response.completed"):
                        if item.get("type") == "image_generation_call" and isinstance(
                            item.get("result"), str
                        ):
                            final_b64 = item["result"]
                        for out in output:
                            if out.get("type") == "image_generation_call" and isinstance(
                                out.get("result"), str
                            ):
                                final_b64 = out["result"]
                    if t in ("response.failed", "error", "response.error"):
                        delay = classify_refusal(ev, resp.headers)
                        if delay is not None:
                            return _Throttle(delay, replay=not started)
                        raise ImageRequestError("image generation failed upstream")
                    if final_b64 is not None and len(final_b64) > max_b64:
                        raise ImageRequestError("generated image exceeds the configured size cap")
                # Complete lines are drained above; a leftover past one max line
                # is an unterminated frame — reject before buffering more.
                if len(buf) > max_line:
                    raise ImageRequestError("unterminated oversized SSE frame")
        except (TimeoutError, aiohttp.ClientError) as e:
            # Mid-stream break AFTER a 200 — post-generation, no failover.
            self.breaker.record_failure()
            raise ImageTransportError(
                f"image stream error: {type(e).__name__}", pre_generation=False
            ) from e

        if not final_b64:
            raise ImageRequestError("no image returned in the response")
        try:
            data = base64.b64decode(final_b64, validate=True)
        except (ValueError, TypeError) as e:
            raise ImageRequestError("malformed image data") from e
        if len(data) > max_bytes:
            raise ImageRequestError("generated image exceeds the configured size cap")
        dims = png_dimensions(data)
        if not dims:
            raise ImageRequestError("image output is not a valid PNG")
        return ImageResult(
            data=data,
            mime="image/png",
            width=dims[0],
            height=dims[1],
            backend="openai",
            image_model=icfg.openai.image_model,
        )
