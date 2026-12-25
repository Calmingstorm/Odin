"""OpenAI Sound's wire client against a real local HTTP server: who is asked, how often, what is
read from the answer, and what never gets into a message. No real login, no real service."""

from __future__ import annotations

import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.llm.account_key import opaque_account_key
from src.tools.sound import openai_backend as wire
from src.tools.sound.openai_backend import OpenAISoundBackend, RemoteFile, SoundError

TASK = "ag_" + "0123456789abcdef" * 2
LINK = "https://files.oaiusercontent.com/raw/one?sig=SIGNATURE"


class Pool:
    """The shared login pool, as far as this client uses it."""

    def __init__(self, count: int = 2, *, broken: tuple[int, ...] = (),
                 nameless: tuple[int, ...] = ()) -> None:
        self.count, self.broken, self.nameless = count, broken, nameless

    def is_configured(self) -> bool:
        return self.count > 0

    async def acquire(self):
        if 0 in self.broken:
            raise RuntimeError("login someone@example.invalid is signed out")
        return await self.token_for(0) + (0,)

    async def token_for(self, index: int):
        if index in self.broken:
            raise RuntimeError("signed out")
        return f"token-{index}", None if index in self.nameless else f"account-{index}"

    def describe_accounts(self) -> list[dict]:
        return [{"index": index, "key": None if index in self.nameless
                 else opaque_account_key(f"account-{index}"),
                 "is_current": index == 0, "configured": True} for index in range(self.count)]


def link(name: str, media_type: str, url: str = LINK) -> dict:
    return {"type": "resource_link", "name": name, "mimeType": media_type,
            "uri": f"sediment://file_{name}", "_meta": {"openai/downloadUrl": url}}


def made(**extra) -> dict:
    return {"content": [
        {"type": "text", "text": f"Done. Task ID: {TASK}"},
        link("clip.wav", "audio/wav"), link("clip.dat", "application/octet-stream")], **extra}


def refused(message: str, category: str, status: int | None = 400, **more) -> dict:
    return {"isError": True, "content": [], "_meta": {"openai/sheep_error": {
        "message": message, "category": category, "upstream_status": status, **more}}}


def stream(result: dict, call_id: int) -> bytes:
    note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
    answer = {"jsonrpc": "2.0", "id": call_id, "result": result}
    return b"".join(b"event: message\r\ndata: " + json.dumps(item).encode() + b"\r\n\r\n"
                    for item in (note, answer))


@pytest.fixture
async def service(monkeypatch):
    """Answers with ``service.answers`` in order and keeps every request."""
    app = web.Application(client_max_size=1 << 22)
    app.answers, app.seen = [], []

    async def handle(request: web.Request) -> web.StreamResponse:
        body = await request.json() if request.can_read_body else None
        app.seen.append((request.headers.copy(), body))
        answer = app.answers.pop(0)
        if callable(answer):
            return await answer(request)
        if isinstance(answer, web.Response):
            return answer
        return web.Response(body=stream(answer, body["id"]), headers={
            "Content-Type": "text/event-stream", "Set-Cookie": "session=first"})

    app.router.add_route("*", "/{path:.*}", handle)
    server = TestServer(app)
    await server.start_server()
    monkeypatch.setattr(wire, "SOUND_URL", str(server.make_url("/mcp")))
    app.url = str(server.make_url("/file"))
    yield app
    await server.close()


@pytest.fixture
async def backend():
    backends = []

    def make(pool) -> OpenAISoundBackend:
        backends.append(OpenAISoundBackend(get_auth=lambda: pool))
        return backends[-1]

    yield make
    for item in backends:
        await item.close()


async def test_one_order_names_the_function_and_reads_the_streamed_answer(service, backend):
    service.answers = [made()]
    reply = await backend(Pool()).call("generate_audio", {"seconds": 2.0})
    headers, body = service.seen[0]
    assert body["method"] == "tools/call"
    assert body["params"] == {"name": "sound.generate_audio", "arguments": {"seconds": 2.0}}
    assert headers["Authorization"] == "Bearer token-0"
    assert headers["ChatGPT-Account-Id"] == "account-0"
    assert reply.account == opaque_account_key("account-0")
    assert reply.task == TASK
    assert reply.wav == RemoteFile("clip.wav", "file_clip.wav", LINK)
    assert reply.continuation.file_id == "file_clip.dat"
    for hidden in (TASK, "SIGNATURE", "file_clip"):
        assert hidden not in repr(reply)


async def test_a_function_outside_the_list_is_never_sent(service, backend):
    with pytest.raises(ValueError):
        await backend(Pool()).call("list_generations", {})
    assert not service.seen


async def test_a_plain_json_answer_and_a_very_long_line_are_read(service, backend):
    sample = {"content": [{"type": "audio", "data": "A" * 300_000}]}
    service.answers = [web.json_response({"id": 1, "result": {"content": []}}), sample]
    client = backend(Pool())
    assert (await client.call("get_voice", {})).content == []
    assert len((await client.call("get_voice", {})).content[0]["data"]) == 300_000


async def test_the_service_gets_no_cookie_back(service, backend):
    service.answers = [made(), made()]
    client = backend(Pool())
    for _ in range(2):
        await client.call("get_audio_result", {"task_id": TASK})
    assert all("Cookie" not in headers for headers, _body in service.seen)


@pytest.mark.parametrize("first", [
    web.Response(status=429), web.Response(status=401), web.Response(status=403),
    refused("Too many requests", "resource_exhausted", 429),
], ids=["429", "401", "403", "limit in the answer"])
async def test_a_login_that_is_turned_away_hands_over_to_the_next(service, backend, first):
    service.answers = [first, made()]
    reply = await backend(Pool()).call("generate_audio", {})
    assert [headers["Authorization"] for headers, _ in service.seen] == [
        "Bearer token-0", "Bearer token-1"]
    assert reply.account == opaque_account_key("account-1")


async def test_all_logins_turned_away_is_reported_after_one_try_each(service, backend):
    service.answers = [web.Response(status=429), web.Response(status=429)]
    with pytest.raises(SoundError, match="limit of OpenAI Sound is reached") as caught:
        await backend(Pool()).call("generate_audio", {})
    assert not caught.value.sent and len(service.seen) == 2


@pytest.mark.parametrize("answer", [
    refused("That is not allowed", "content_policy"), web.Response(status=500),
], ids=["refused", "500"])
async def test_a_refused_order_goes_to_no_other_login(service, backend, answer):
    service.answers = [answer]
    with pytest.raises(SoundError):
        await backend(Pool()).call("generate_audio", {})
    assert len(service.seen) == 1


async def _hang_up(request):
    request.transport.close()
    return web.Response()


async def _bad_gateway(_request):
    return web.Response(status=502)


async def _gateway_waited_too_long(_request):
    return web.Response(status=408)


async def _accepted_without_a_receipt(_request):
    return web.Response(status=202)


async def _no_answer(_request):
    return web.Response(body=b": ping\n\n", content_type="text/event-stream")


@pytest.mark.parametrize("answer, words", [
    (_hang_up, "was lost"), (_bad_gateway, "HTTP 502"), (_gateway_waited_too_long, "HTTP 408"),
    (_accepted_without_a_receipt, "HTTP 202"), (_no_answer, "no answer")])
@pytest.mark.parametrize("function, sent", [("extend_audio", True), ("get_audio_result", False)])
async def test_only_an_order_without_an_answer_may_have_been_carried_out(
    service, backend, answer, words, function, sent,
):
    service.answers = [answer]
    with pytest.raises(SoundError, match=words) as caught:
        await backend(Pool()).call(function, {})
    assert caught.value.sent is sent and len(service.seen) == 1


def _rpc_error(code: int):
    return lambda _request: _answer(web.json_response(
        {"id": 1, "error": {"code": code, "message": "Upstream timeout."}}))


async def _answer(response):
    return response


@pytest.mark.parametrize("answer, made_nothing", [
    # A gateway or a worker that gave up: the order may have gone through before that.
    (refused("Upstream timeout.", "internal", 504), False),
    (refused("Upstream timeout.", "resource_exhausted", 503), False),
    (refused("Upstream timeout.", "not_found", 499), False),
    (refused("Upstream timeout.", "deadline_exceeded", None), False),
    (refused("Upstream timeout.", "unknown", None, retryable=False), False),
    (refused("Upstream timeout.", "unknown", None, code="invalid_response"), False),
    (_rpc_error(-32603), False), (_rpc_error(-32000), False),
    # Refusals like the service has sent them, and calls that were never run.
    (refused("Upstream timeout.", "unknown", None, code="invalid_transcript"), True),
    (refused("Upstream timeout.", "failed_precondition", 200), True),
    (refused("Upstream timeout.", "not_found", 404), True),
    ({"isError": True, "content": [{"type": "text", "text": "Upstream timeout."}],
      "structuredContent": {"error_code": "INVALID_ARGUMENT"}}, True),
    (_rpc_error(-32602), True),
])
async def test_only_a_plain_refusal_means_that_nothing_was_made(
    service, backend, answer, made_nothing,
):
    said = "refused" if made_nothing else "reported a problem"
    for function in ("create_voice", "get_audio_result"):
        service.answers = [answer]
        with pytest.raises(SoundError) as caught:
            await backend(Pool()).call(function, {})
        assert str(caught.value) == f"OpenAI Sound {said}: Upstream timeout."
        assert caught.value.sent is (function == "create_voice" and not made_nothing)
    assert len(service.seen) == 2  # no other login is asked


async def test_a_login_that_cannot_be_named_again_is_not_used(service, backend):
    """Its clips could be asked for with another login later, or continued by it."""
    service.answers = [made()]
    reply = await backend(Pool(2, nameless=(0,))).call("generate_audio", {})
    assert reply.account == opaque_account_key("account-1")
    with pytest.raises(SoundError, match="cannot tell its ChatGPT logins apart"):
        await backend(Pool(2, nameless=(0, 1))).call("generate_audio", {})
    assert [headers["Authorization"] for headers, _ in service.seen] == ["Bearer token-1"]


async def test_a_service_that_is_not_there_was_never_sent_an_order(
    monkeypatch, backend, unused_tcp_port,
):
    monkeypatch.setattr(wire, "SOUND_URL", f"http://127.0.0.1:{unused_tcp_port}/mcp")
    with pytest.raises(SoundError, match="could not be reached") as caught:
        await backend(Pool()).call("generate_audio", {})
    assert not caught.value.sent


async def test_an_owned_clip_is_asked_for_with_its_own_login_only(service, backend):
    service.answers = [made(), web.Response(status=429)]
    client, owner = backend(Pool(3)), opaque_account_key("account-2")
    await client.call("get_audio_result", {"task_id": TASK}, account=owner)
    with pytest.raises(SoundError, match="limit"):
        await client.call("get_audio_result", {"task_id": TASK}, account=owner)
    assert [headers["Authorization"] for headers, _ in service.seen] == ["Bearer token-2"] * 2
    with pytest.raises(SoundError, match="no longer connected"):
        await client.call("get_audio_result", {"task_id": TASK}, account="acct_gone")


async def test_without_a_working_login_the_pools_own_words_stay_inside(backend):
    with pytest.raises(SoundError, match="there is none"):
        await backend(None).call("list_voices", {})
    with pytest.raises(SoundError, match="No ChatGPT login is working") as caught:
        await backend(Pool(1, broken=(0,))).call("list_voices", {})
    assert "example.invalid" not in str(caught.value)
    client = backend(Pool(2))
    assert client.is_configured() and not backend(None).is_configured()
    assert client.accounts() == [opaque_account_key(f"account-{index}") for index in (0, 1)]


async def test_a_refusal_shows_the_services_words_without_ids_and_links(service, backend):
    service.answers = [refused(
        f"This prompt was blocked. See https://chatgpt.com/x?t=SECRET Task ID: {TASK} and "
        "file-abcdefgh1234 sediment://file_00000000abcd", "content_policy")]
    with pytest.raises(SoundError) as caught:
        await backend(Pool()).call("generate_audio", {})
    assert not caught.value.sent and caught.value.category == "content_policy"
    assert str(caught.value) == "OpenAI Sound refused: This prompt was blocked. See and."


async def test_a_refusal_never_names_the_login(service, backend, caplog):
    service.answers = [refused(
        "Account 123e4567-e89b-12d3-a456-426614174000 (jane.doe+x@mail.example.com, "
        "user-AbCdEf123456, account-223e4567-e89b-12d3-a456-426614174000) can't use "
        "user-friendly names in file-abcdefghijklmnopqrstuvwx: 181 > maximum 180.",
        "permission_denied")]
    with pytest.raises(SoundError) as caught:
        await backend(Pool()).call("generate_audio", {})
    assert str(caught.value) == (
        "OpenAI Sound refused: Account (, , ) can't use user-friendly names in : 181 > "
        "maximum 180.")
    assert "example.com" not in caplog.text and "4266" not in caplog.text


async def test_a_protocol_error_is_a_refusal(service, backend):
    async def no_such_tool(request):
        body = await request.json()
        error = {"code": -32602, "message": "No tool"}
        return web.json_response({"id": body["id"], "error": error})

    service.answers = [no_such_tool]
    with pytest.raises(SoundError, match="refused: No tool"):
        await backend(Pool()).call("generate_audio", {})


async def test_an_oversized_answer_is_stopped(service, backend, monkeypatch):
    monkeypatch.setattr(wire, "_MAX_REPLY", 1000)
    service.answers = [{"content": [{"type": "text", "text": "x" * 5000}]}]
    with pytest.raises(SoundError, match="too large"):
        await backend(Pool()).call("list_voices", {})


@pytest.mark.parametrize("url", [
    "http://files.oaiusercontent.com/a", "https://evil-oaiusercontent.com/a",
    "https://files.oaiusercontent.com.evil.example/a", "https://127.0.0.1/a",
    "https://files.oaiusercontent.com@evil.example/a", "https://[broken/a", "file:///etc/hostname",
])
async def test_audio_is_fetched_from_the_services_file_host_only(backend, url):
    with pytest.raises(SoundError, match="unexpected place"):
        await backend(Pool()).fetch(RemoteFile("a", "file_a", url))


async def test_a_fetch_carries_no_login_and_follows_no_redirect(service, backend, monkeypatch):
    monkeypatch.setattr(wire, "_service_link", lambda url: True)
    monkeypatch.setattr(wire, "_MAX_AUDIO", 1000)
    service.answers = [
        web.Response(body=b"RIFF"), web.Response(status=302, headers={"Location": "/elsewhere"}),
        web.Response(status=403), web.Response(body=b"x" * 2000)]
    client, file = backend(Pool()), RemoteFile("a", "file_a", service.url + "?sig=SIGNATURE")
    assert await client.fetch(file) == b"RIFF"
    for reason in ("HTTP 302", "HTTP 403", "too large"):
        with pytest.raises(SoundError, match=reason) as caught:
            await client.fetch(file)
        assert "SIGNATURE" not in str(caught.value)
    assert len(service.seen) == 4
    assert all("Authorization" not in headers for headers, _ in service.seen)
