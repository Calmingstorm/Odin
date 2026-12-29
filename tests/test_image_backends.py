"""Focused native image-generation backend and selector tests.

No network is used. The auth pool and HTTP session are faked, and a tiny PNG
exercises decoded-image validation.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json

import aiohttp
import pytest
from PIL import Image

from src.config.schema import Config
from src.llm.circuit_breaker import CircuitOpenError
from src.llm.codex_auth import CodexAuth, CodexAuthPool
from src.tools.image.base import (
    ImageBackendUnavailableError,
    ImageQuotaError,
    ImageRequestError,
    ImageResult,
    ImageTransportError,
    png_dimensions,
)
from src.tools.image.openai_backend import OpenAIImageBackend
from src.tools.image.selector import ImageBackendSelector, image_tool_available

_png_buffer = io.BytesIO()
Image.new("RGBA", (1, 1), (255, 0, 0, 255)).save(_png_buffer, format="PNG")
PNG_1X1 = _png_buffer.getvalue()
PNG_1X1_B64 = base64.b64encode(PNG_1X1).decode()
_QUOTA = b'{"error":{"type":"usage_limit_reached"}}'


def _sse(*events: dict) -> bytes:
    body = b"".join(b"data: " + json.dumps(event).encode() + b"\n" for event in events)
    return body + b"data: [DONE]\n"


def _final_image_event(value: str = PNG_1X1_B64) -> dict:
    return {
        "type": "response.output_item.done",
        "item": {"type": "image_generation_call", "result": value},
    }


class _FakeResponse:
    def __init__(self, status: int, chunks: tuple[bytes, ...] = (), body: bytes = b"", *,
                 headers=None):
        self.status = status
        self.headers = headers or {}
        self._chunks = chunks
        self._body = io.BytesIO(body)
        self.content = self
        self.released = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.released = True
        return False

    async def iter_chunked(self, _size):
        for chunk in self._chunks:
            yield chunk

    async def read(self, size=-1):
        return self._body.read(size)


class _RaiseContext:
    def __init__(self, error: Exception):
        self.error = error

    async def __aenter__(self):
        raise self.error

    async def __aexit__(self, *_args):
        return False


class _FakeSession:
    def __init__(self, responses: list):
        self.responses = list(responses)
        self.posts = 0
        self.closed = False
        self.calls: list[dict] = []

    def post(self, _url, **kwargs):
        self.posts += 1
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            return _RaiseContext(response)
        return response

    async def close(self):
        self.closed = True


class _FakePool:
    def __init__(self, count: int = 3, acquire_error: Exception | None = None):
        self.count = count
        self.index = 0
        self.acquire_error = acquire_error
        self.limited: list[int] = []
        self.auth_failed: list[int] = []

    def is_configured(self):
        return self.count > 0

    @property
    def account_count(self):
        return self.count

    async def acquire(self):
        if self.acquire_error is not None:
            raise self.acquire_error
        index = self.index % self.count
        self.index += 1
        return ("token", "account", index)

    async def mark_limited(self, index):
        self.limited.append(index)

    async def mark_auth_failed(self, index):
        self.auth_failed.append(index)
        return True


def _backend(pool, responses, **overrides):
    config = Config(discord={"token": "fixture"})
    config.openai_codex.enabled = True
    for key, value in overrides.items():
        setattr(config.image.openai, key, value)
    backend = OpenAIImageBackend(get_auth=lambda: pool, get_config=lambda: config)
    backend._session = _FakeSession(responses)
    return backend, config


def test_png_dimensions_validates_magic_and_dimensions():
    assert png_dimensions(PNG_1X1) == (1, 1)
    assert png_dimensions(b"not a png") is None
    assert png_dimensions(PNG_1X1[:24]) is None
    assert png_dimensions(PNG_1X1[:-12]) is None  # missing IEND
    assert png_dimensions(PNG_1X1[:16] + b"\0\0\0\0" + PNG_1X1[20:]) is None


async def test_native_backend_returns_image_and_preserves_wire_defaults():
    backend, config = _backend(
        _FakePool(), [_FakeResponse(200, (_sse(_final_image_event()),))]
    )
    result = await backend.generate(prompt="a copper observatory")
    assert (result.backend, result.mime, result.width, result.height) == (
        "openai", "image/png", 1, 1,
    )
    call = backend._session.calls[0]
    assert call["json"] == {
        "model": config.image.openai.outer_model,
        "instructions": (
            "You are an image generation assistant. Produce exactly the requested image."
        ),
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": "a copper observatory"},
        ]}],
        "tools": [{"type": "image_generation", "model": config.image.openai.image_model}],
        "tool_choice": {"type": "image_generation"},
        "stream": True,
        "store": False,
    }
    assert "size" not in call["json"]["tools"][0]


@pytest.mark.parametrize("size", ["1024x1024", "1536x1024"])
async def test_native_backend_rejects_explicit_size_defense_in_depth(size):
    backend, _ = _backend(_FakePool(), [])
    with pytest.raises(ImageRequestError):
        await backend.generate(prompt="p", size=size)
    assert backend._session.posts == 0


async def test_native_backend_rotates_accounts_only_before_generation():
    pool = _FakePool(count=2)
    backend, _ = _backend(
        pool,
        [_FakeResponse(429, body=_QUOTA), _FakeResponse(200, (_sse(_final_image_event()),))],
    )
    assert (await backend.generate(prompt="p")).backend == "openai"
    assert pool.limited == [0]
    assert backend._session.posts == 2


def _real_pool(tmp_path, *names):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps([
        {"account_id": name, "access_token": f"test-{name}", "refresh_token": f"refresh-{name}",
         "expires_at": 9_999_999_999}
        for name in names
    ]))
    return CodexAuthPool(str(path))


def _accounts(backend):
    return [call["headers"]["ChatGPT-Account-Id"] for call in backend._session.calls]


def _ok():
    return _FakeResponse(200, (_sse(_final_image_event()),))


async def test_image_throttles_borrow_accounts_only_for_this_request(tmp_path):
    pool = _real_pool(tmp_path, "a", "b", "c")
    await pool.set_active(1)
    backend, _ = _backend(pool, [
        _FakeResponse(429, headers={"Retry-After": "900"}),
        _FakeResponse(200, (_sse({"type": "error", "code": "slow_down"}),)),
        _ok(), _ok(),
    ])
    assert (await backend.generate(prompt="first")).data == PNG_1X1
    assert (await backend.generate(prompt="next")).data == PNG_1X1
    assert _accounts(backend) == ["b", "c", "a", "b"]
    assert pool._current_index == pool._manual_active_index == 1
    assert not any(account.is_rate_limited() for account in pool._accounts)


@pytest.mark.parametrize("status", [401, 429])
async def test_image_real_limit_on_borrowed_login_skips_original_throttle(tmp_path, status):
    pool = _real_pool(tmp_path, "a", "b", "c")
    await pool.set_active(0)
    backend, _ = _backend(pool, [
        _FakeResponse(429, headers={"Retry-After": "900"}),
        _FakeResponse(status, body=_QUOTA), _ok(),
    ])
    await backend.generate(prompt="p")
    assert _accounts(backend) == ["a", "b", "c"]
    assert pool._current_index == pool._manual_active_index == 0
    assert [a.is_rate_limited() for a in pool._accounts] == [False, True, False]


@pytest.mark.parametrize("event,expected", [
    ({"type": "response.failed", "response": {"error": {
        "code": "rate_limit_exceeded", "headers": {"retry-after": "11.5"},
    }}}, 11.5),
    ({"type": "response.error", "error": {
        "type": "slow_down", "message": "please try again in 3.5s",
    }}, 3.5),
    ({"type": "error", "code": "slow_down", "retry_after": 0}, 0),
])
async def test_image_agent_retries_explicit_sse_refusal_on_same_login(
    tmp_path, monkeypatch, event, expected,
):
    from src.llm import codex_throttle as throttle

    stream = _sse({"type": "response.created"}, event)
    refusal = _FakeResponse(200, (stream[:39], stream[39:]))
    pool = _real_pool(tmp_path, "a", "b")
    backend, _ = _backend(pool, [refusal, _ok()])
    waits = []

    async def wait(seconds):
        assert refusal.released and not backend._in_flight
        waits.append(seconds)

    monkeypatch.setattr(throttle, "sleep", wait)
    monkeypatch.setattr(throttle, "uniform", lambda *_: 1.0)
    with throttle.throttle_scope(throttle.ThrottleRoute(30, wait_first=True)):
        assert (await backend.generate(prompt="p")).data == PNG_1X1
    assert waits == pytest.approx([expected + 1], abs=0.1)
    assert _accounts(backend) == ["a", "a"]
    assert not pool._accounts[0].is_rate_limited()


@pytest.mark.parametrize("progress", [
    {"type": "response.image_generation_call.partial_image"},
    {"type": "response.image_generation_call.generating"},
    {"type": "response.output_item.added", "item": {"type": "image_generation_call"}},
    _final_image_event(),
    None,  # first evidence of generation in the terminal error envelope itself
])
async def test_image_never_replays_late_throttle(tmp_path, progress):
    pool = _real_pool(tmp_path, "a", "b")
    response = {"error": {"code": "slow_down", "message": "private payload"}}
    if progress is None:
        response["output"] = [_final_image_event()["item"]]
    stream = _sse(progress or {}, {"type": "response.failed", "response": response})
    backend, _ = _backend(pool, [_FakeResponse(200, (stream,)), _ok()])
    with pytest.raises(ImageRequestError, match="^image generation failed upstream$") as err:
        await backend.generate(prompt="p")
    assert not err.value.pre_generation
    assert _accounts(backend) == ["a"]
    assert backend.breaker._failure_count == 0


async def test_image_non_throttle_sse_error_stays_pinned():
    stream = _sse({"type": "error", "error": {"type": "usage_limit_reached"}})
    pool = _FakePool()
    backend, _ = _backend(pool, [_FakeResponse(200, (stream,)), _ok()])
    with pytest.raises(ImageRequestError, match="generation failed upstream"):
        await backend.generate(prompt="p")
    assert not pool.limited and backend._session.posts == 1


@pytest.mark.parametrize("ambiguous", [
    b"not-json", b"[]", b'{"item":"invalid"}', b'{"response":{"output":[42]}}',
])
async def test_image_corrupt_stream_before_throttle_is_not_replayed(tmp_path, ambiguous):
    stream = b"data: " + ambiguous + b"\n" + _sse({"type": "error", "code": "slow_down"})
    backend, _ = _backend(_real_pool(tmp_path, "a", "b"), [_FakeResponse(200, (stream,)), _ok()])
    with pytest.raises(ImageRequestError, match="generation failed upstream"):
        await backend.generate(prompt="p")
    assert _accounts(backend) == ["a"]


async def test_image_stop_signal_ends_wait_without_resending(tmp_path):
    from src.llm.codex_throttle import ThrottleRoute, throttle_scope

    stopped = asyncio.Event()
    stopped.set()
    pool = _real_pool(tmp_path, "a")
    backend, _ = _backend(pool, [_FakeResponse(429), _ok()])
    with throttle_scope(ThrottleRoute(30, cancel_event=stopped)):
        with pytest.raises(ImageQuotaError, match="temporarily throttled"):
            await backend.generate(prompt="p")
    assert _accounts(backend) == ["a"] and not pool._accounts[0].is_rate_limited()


@pytest.mark.parametrize("change", ["stop-during-acquire", "disable-during-wait"])
async def test_image_rechecks_before_throttle_retry(tmp_path, monkeypatch, change):
    from src.llm import codex_throttle as throttle

    pool = _real_pool(tmp_path, "a", "b")
    backend, config = _backend(pool, [_FakeResponse(429, headers={"Retry-After": "1"}), _ok()])
    if change == "stop-during-acquire":
        stopped = asyncio.Event()
        acquire = pool.acquire_ready_for_request

        async def stop(excluded, preferred=None):
            creds = await acquire(excluded, preferred)
            stopped.set()
            return creds

        monkeypatch.setattr(pool, "acquire_ready_for_request", stop)
        route = throttle.ThrottleRoute(30, cancel_event=stopped)
        error, message = ImageRequestError, "stopped before retry"
    else:
        async def disable(seconds):
            updated = config.model_copy(deep=True)
            updated.image.openai.enabled = False
            backend.get_config = lambda: updated

        monkeypatch.setattr(throttle, "sleep", disable)
        route = throttle.ThrottleRoute(30, wait_first=True)
        error, message = ImageBackendUnavailableError, "disabled"

    with throttle.throttle_scope(route), pytest.raises(error, match=message):
        await backend.generate(prompt="p")
    assert _accounts(backend) == ["a"]


async def test_image_single_login_waits_and_rebinds_lease_after_reload(tmp_path, monkeypatch):
    from src.llm import codex_throttle as throttle

    old = _real_pool(tmp_path, "old")
    live = old
    refusal = _FakeResponse(429, body=b"gateway", headers={"Retry-After": "7"})
    backend, _ = _backend(old, [refusal, _FakeResponse(429, body=_QUOTA)])
    backend._get_auth = lambda: live
    waits = []

    async def reload(seconds):
        nonlocal live
        assert refusal.released and not backend._in_flight
        waits.append(seconds)
        live = _real_pool(tmp_path, "new")

    monkeypatch.setattr(throttle, "sleep", reload)
    monkeypatch.setattr(throttle, "uniform", lambda *_: 1.0)
    with pytest.raises(ImageQuotaError, match="usage limit reached") as err:
        await backend.generate(prompt="p")
    assert err.value.reason == "quota"
    assert waits == pytest.approx([8.0], abs=0.1)
    assert _accounts(backend) == ["old", "new"]
    assert live._accounts[0].is_rate_limited() and not old._accounts[0].is_rate_limited()


async def test_image_rebinds_during_initial_acquisition(tmp_path, monkeypatch):
    old = _real_pool(tmp_path, "old")
    live = old
    backend, _ = _backend(old, [_ok()])
    backend._get_auth = lambda: live
    acquire = old.acquire

    async def reload():
        nonlocal live
        creds = await acquire()
        live = _real_pool(tmp_path, "new")
        return creds

    monkeypatch.setattr(old, "acquire", reload)
    await backend.generate(prompt="p")
    assert _accounts(backend) == ["new"]


@pytest.mark.parametrize("status,reason", [(401, "account_unavailable"), (429, "quota")])
async def test_image_bare_auth_throttle_does_not_spend_failover_attempt(
    tmp_path, monkeypatch, status, reason,
):
    auth = CodexAuth(str(tmp_path / "bare.json"))
    auth._credentials = {"account_id": "a", "access_token": "test-a", "expires_at": 9_999_999_999}
    backend, _ = _backend(auth, [_FakeResponse(429), _FakeResponse(status, body=_QUOTA)])

    async def wait(seconds):
        assert seconds > 0 and not auth.is_rate_limited()

    monkeypatch.setattr("src.llm.codex_throttle.sleep", wait)
    with pytest.raises(ImageQuotaError) as err:
        await backend.generate(prompt="p")
    assert err.value.reason == reason
    assert _accounts(backend) == ["a", "a"]
    assert auth.is_rate_limited() == (status == 429)


async def test_breaker_opened_by_another_request_during_wait(tmp_path, monkeypatch):
    backend, _ = _backend(_real_pool(tmp_path, "a"), [_FakeResponse(429)])

    async def reopen(delay):
        backend.breaker.failure_threshold = 1
        backend.breaker.record_failure()

    monkeypatch.setattr("src.llm.codex_throttle.sleep", reopen)
    with pytest.raises(ImageTransportError, match="breaker open"):
        await backend.generate(prompt="p")


async def test_image_throttle_exhaustion_is_safe_and_releases_breaker_probe(tmp_path):
    pool = _real_pool(tmp_path, "a")
    refusal = _FakeResponse(429, body=b'{"error":{"message":"private payload"}}',
                            headers={"Retry-After": "45"})
    backend, cfg = _backend(pool, [refusal, _ok()])
    cfg.llm_recovery.generation_deadline_seconds = 10.0
    backend.breaker.failure_threshold = 1
    backend.breaker.recovery_timeout = 0
    backend.breaker.record_failure()
    with pytest.raises(ImageQuotaError, match="temporarily throttled") as err:
        await backend.generate(prompt="p")
    assert err.value.reason == "throttle" and err.value.pre_generation
    assert "private" not in str(err.value)
    assert not pool._accounts[0].is_rate_limited()
    assert refusal.released and backend.breaker._failure_count == 1
    assert (await backend.generate(prompt="again")).data == PNG_1X1


async def test_image_cancel_wait_after_release_counts_only_live_posts(tmp_path, monkeypatch):
    from src.llm import codex_throttle as throttle

    opened = asyncio.Event()
    blocked = asyncio.Event()

    class _SlowResponse(_FakeResponse):
        async def __aenter__(self):
            opened.set()
            await blocked.wait()
            return self

    pool = _real_pool(tmp_path, "a")
    refusal = _FakeResponse(429)
    first = _SlowResponse(200, (_sse(_final_image_event()),))
    backend, _ = _backend(pool, [first, refusal])
    warnings = []
    sleeping = asyncio.Event()

    async def wait(seconds):
        sleeping.set()
        await blocked.wait()

    monkeypatch.setattr(throttle, "sleep", wait)
    monkeypatch.setattr(throttle.log, "warning", lambda fmt, *args: warnings.append(fmt % args))
    running = asyncio.create_task(backend.generate(prompt="first"))
    try:
        await asyncio.wait_for(opened.wait(), 2)
        waiting = asyncio.create_task(backend.generate(prompt="second"))
        try:
            await asyncio.wait_for(sleeping.wait(), 2)
            assert refusal.released and backend._in_flight == 1
            assert len(warnings) == 1 and "2 open requests" in warnings[0]
        finally:
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
    finally:
        blocked.set()
        await running
    assert backend._in_flight == 0 and backend._session.posts == 2
    assert not pool._accounts[0].is_rate_limited()


async def test_image_429_unreadable_body_still_honors_full_quota_window():
    class _BrokenBody(_FakeResponse):
        async def read(self, size):
            raise aiohttp.ClientPayloadError("private")

    headers = {"x-codex-primary-used-percent": "100", "x-codex-primary-window-minutes": "300"}
    pool = _FakePool(count=2)
    backend, _ = _backend(pool, [_BrokenBody(429, headers=headers), _ok()])
    await backend.generate(prompt="p")
    assert pool.limited == [0] and not backend.breaker._failure_count


@pytest.mark.parametrize("status", [200, 429])
async def test_image_response_cleanup_never_undoes_success_or_refusal(tmp_path, status):
    class _BrokenCleanup(_FakeResponse):
        async def __aexit__(self, *_args):
            raise aiohttp.ClientError("private")

    pool = _real_pool(tmp_path, "a", "b")
    response = _BrokenCleanup(status, (_sse(_final_image_event()),), body=b"x" * 65537)
    backend, _ = _backend(pool, [response, _ok()])
    if status == 429:
        assert (await backend.generate(prompt="p")).data == PNG_1X1
        assert _accounts(backend) == ["a", "b"]
    else:
        with pytest.raises(ImageTransportError, match="cleanup error") as err:
            await backend.generate(prompt="p")
        assert not err.value.pre_generation and backend._session.posts == 1
    assert not backend.breaker._failure_count


async def test_native_backend_does_not_retry_after_accepted_response():
    class _BreakingResponse(_FakeResponse):
        async def iter_chunked(self, _size):
            raise aiohttp.ClientError("mid-stream reset")
            yield b""  # pragma: no cover

    backend, _ = _backend(
        _FakePool(count=2),
        [_BreakingResponse(200), _FakeResponse(200, (_sse(_final_image_event()),))],
    )
    with pytest.raises(ImageTransportError) as error:
        await backend.generate(prompt="p")
    assert error.value.pre_generation is False
    assert backend._session.posts == 1


@pytest.mark.parametrize(
    "event",
    [
        _final_image_event("not-valid-base64"),
        _final_image_event(base64.b64encode(b"not a png").decode()),
        _final_image_event(base64.b64encode(PNG_1X1[:24]).decode()),
        {"type": "response.completed"},
    ],
)
async def test_native_backend_rejects_malformed_output(event):
    backend, _ = _backend(_FakePool(), [_FakeResponse(200, (_sse(event),))])
    with pytest.raises(ImageRequestError):
        await backend.generate(prompt="p")


async def test_terminal_response_truncated_png_is_rejected_without_account_retry():
    payload = base64.b64encode(PNG_1X1[:24]).decode()
    event = {"type": "response.completed", "response": {
        "output": [{"type": "image_generation_call", "result": payload}]}}
    backend, _ = _backend(_FakePool(count=2), [_FakeResponse(200, (_sse(event),))])
    with pytest.raises(ImageRequestError, match="not a valid PNG"):
        await backend.generate(prompt="p")
    assert backend._session.posts == 1


async def test_native_backend_configuration_and_close():
    backend, _ = _backend(_FakePool(count=0), [])
    assert not backend.is_configured()
    with pytest.raises(ImageBackendUnavailableError):
        await backend.generate(prompt="p")
    await backend.close()
    assert backend._session.closed


async def test_native_backend_reopens_closed_transport_without_network(monkeypatch):
    backend, config = _backend(_FakePool(), [])
    await backend.close()
    session = _FakeSession([_ok()])
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: session)
    await backend.generate(prompt="p")
    assert session.posts == 1
    # Stale live config must still fail before the next POST.
    stale = config.image.openai.model_copy(update={"outer_model": "gpt-5.5"})
    with pytest.raises(ValueError, match="is retired"):
        backend._body(config.image.model_copy(update={"openai": stale}), "p")


@pytest.mark.parametrize("limit,payload,match", [
    (1, _sse(_final_image_event()), "size cap"),
    (len(PNG_1X1) - 1, _sse(_final_image_event()), "size cap"),
    (1, b"data: " + b"x" * 65550, "unterminated"),
])
async def test_image_stream_size_limits_never_replay(limit, payload, match):
    backend, _ = _backend(_FakePool(), [_FakeResponse(200, (payload,)), _ok()],
                          max_image_bytes=limit)
    with pytest.raises(ImageRequestError, match=match):
        await backend.generate(prompt="p")
    assert backend._session.posts == 1


async def test_native_backend_disabled_and_open_breaker_are_unavailable():
    backend, config = _backend(_FakePool(), [], enabled=False)
    with pytest.raises(ImageBackendUnavailableError):
        await backend.generate(prompt="p")
    config.image.openai.enabled = True
    backend.breaker.check = lambda: (_ for _ in ()).throw(CircuitOpenError("image", 1))
    with pytest.raises(ImageTransportError) as error:
        await backend.generate(prompt="p")
    assert error.value.pre_generation is True
    assert error.value.reason == "pre_response_transport"


async def test_native_backend_rotates_auth_failure_then_succeeds():
    pool = _FakePool(count=2)
    backend, _ = _backend(
        pool,
        [_FakeResponse(401), _FakeResponse(200, (_sse(_final_image_event()),))],
    )
    assert (await backend.generate(prompt="p")).backend == "openai"
    assert pool.auth_failed == [0]


async def test_native_backend_classifies_server_and_request_failures():
    backend, _ = _backend(_FakePool(count=1), [_FakeResponse(503)])
    with pytest.raises(ImageTransportError) as transport:
        await backend.generate(prompt="p")
    assert transport.value.reason == "pre_response_transport"

    backend, _ = _backend(_FakePool(count=2), [_FakeResponse(400)])
    with pytest.raises(ImageRequestError, match="HTTP 400"):
        await backend.generate(prompt="p")
    assert backend._session.posts == 1


async def test_native_backend_rotates_pre_response_transport_failure():
    backend, _ = _backend(
        _FakePool(count=2),
        [aiohttp.ClientError("connect"), _FakeResponse(200, (_sse(_final_image_event()),))],
    )
    assert (await backend.generate(prompt="p")).backend == "openai"
    assert backend._session.posts == 2


async def test_native_backend_parses_terminal_sse_envelopes_and_noise():
    completed = {
        "type": "response.image_generation_call.completed",
        "result": "a" * 104,  # superseded by authoritative response.completed below
    }
    response_completed = {
        "type": "response.completed",
        "response": {
            "output": [{"type": "image_generation_call", "result": PNG_1X1_B64}]
        },
    }
    stream = (
        b"event: ignored\n"
        b"data: not-json\n"
        + _sse(
            {"type": "response.image_generation_call.partial_image"},
            completed,
            response_completed,
        )
    )
    backend, _ = _backend(_FakePool(), [_FakeResponse(200, (stream,))])
    assert (await backend.generate(prompt="p")).data == PNG_1X1


async def test_native_backend_pool_exhaustion_is_pre_generation_quota_error():
    pool = _FakePool(acquire_error=RuntimeError("no credentials"))
    backend, _ = _backend(pool, [])
    with pytest.raises(ImageQuotaError) as error:
        await backend.generate(prompt="p")
    assert error.value.pre_generation is True
    assert backend._session.posts == 0


def _config(*, provider="codex", codex=False, image_enabled=True):
    config = Config(discord={"token": "fixture"})
    config.llm_provider.active_provider = provider
    config.openai_codex.enabled = codex
    config.image.openai.enabled = image_enabled
    return config


@pytest.mark.parametrize(
    "config,expected",
    [
        (_config(provider="codex", codex=True, image_enabled=True), True),
        (_config(provider="kimi", codex=True, image_enabled=True), True),
        (_config(provider="codex", codex=False, image_enabled=True), False),
        (_config(provider="codex", codex=True, image_enabled=False), False),
    ],
)
def test_native_visibility_gate(config, expected):
    assert not image_tool_available(config)
    assert image_tool_available(config, logged_in=True) is expected


class _RecordingBackend:
    def is_configured(self):
        return True

    def __init__(self, error=None):
        self.error = error
        self.calls: list[dict] = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return ImageResult(PNG_1X1, "image/png", 1, 1, "openai", "image-model")


async def test_selector_delegates_prompt_only_and_keeps_audit_shape():
    backend = _RecordingBackend()
    selector = ImageBackendSelector(
        get_config=lambda: _config(codex=True), openai_backend=backend,
    )
    result = await selector.generate(prompt="p")
    assert backend.calls == [{"prompt": "p"}]
    assert (result.route, result.fallback_reason) == ("auto_native", None)


async def test_selector_has_no_fallback_and_propagates_native_failure():
    backend = _RecordingBackend(ImageQuotaError("limit", reason="quota"))
    selector = ImageBackendSelector(
        get_config=lambda: _config(codex=True), openai_backend=backend,
    )
    with pytest.raises(ImageQuotaError, match="limit"):
        await selector.generate(prompt="p")
    assert backend.calls == [{"prompt": "p"}]


@pytest.mark.parametrize(
    "config",
    [
        _config(provider="codex", codex=False),
        _config(provider="codex", codex=True, image_enabled=False),
    ],
)
async def test_selector_rejects_unavailable_native_configuration(config):
    backend = _RecordingBackend()
    selector = ImageBackendSelector(get_config=lambda: config, openai_backend=backend)
    with pytest.raises(ImageBackendUnavailableError):
        await selector.generate(prompt="p")
    assert backend.calls == []
