"""The Codex stream reader's line ceiling (8 MiB) and its multi-line event bounds.

Every Codex event arrives as one SSE ``data:`` line, and response.created and
response.completed repeat the request's instructions and whole tool catalog, so
the longest line grows with the published MCP catalog. These tests read real
lines through aiohttp: a local HTTP server read by the session the client itself
builds, and aiohttp's own StreamReader fed in fragments.
"""

from __future__ import annotations

import asyncio
import json
from unittest import mock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.llm import openai_codex, strict_tool_adapter
from src.llm.openai_codex import _READ_BUFSIZE, _SSE_DONE, _SSEDataDecoder, _WireLines
from src.tools.registry import get_tool_definitions
from tests.test_model_agnostic_failures import _Auth, _client_with, _delta, _end, _stream

MIB = 1024 * 1024
LINE_CEILING = 2 * _READ_BUFSIZE  # aiohttp's bound on one line, in bytes, newline included


def _is_line_limit(exc: BaseException | None) -> bool:
    """aiohttp's refusal of an over-long line: LineTooLong, or ValueError("Chunk too big")
    on older supported releases."""
    return isinstance(exc, aiohttp.http_exceptions.LineTooLong) or (
        isinstance(exc, ValueError) and "Chunk too big" in str(exc)
    )


def _event_line(nbytes: int, event_type: str = "response.created") -> tuple[bytes, int]:
    """One SSE data line of exactly *nbytes* bytes, newline included, and its pad length."""
    head = f'data: {{"type":"{event_type}","response":{{"tools":[],"pad":"'
    tail = '"}}\n'
    pad = nbytes - len(head) - len(tail)
    line = (head + "x" * pad + tail).encode()
    assert len(line) == nbytes
    return line, pad


async def _decode(content) -> tuple[list[dict], BaseException | None, int]:
    """Read *content* exactly as the client's two stream readers do."""
    wire, sse, events = _WireLines(content), _SSEDataDecoder(), []
    async for raw_line in wire:
        event = sse.feed(raw_line)
        if event is not None and event is not _SSE_DONE:
            events.append(event)
    return events, wire.lost, sse.finish()


async def _read_over_http(session: aiohttp.ClientSession, lines: list[bytes]):
    async def stream(request):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for line in lines:
            await response.write(line)
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_get("/stream", stream)
    server = TestServer(app)
    await server.start_server()
    try:
        async with session.get(server.make_url("/stream")) as response:
            return await _decode(response.content)
    finally:
        await server.close()


def _reader(data: bytes, fragment: int = 1 << 16) -> aiohttp.StreamReader:
    """aiohttp's StreamReader at the production limit, fed *data* in fragments."""
    reader = aiohttp.StreamReader(
        mock.Mock(_reading_paused=False), _READ_BUFSIZE, loop=asyncio.get_running_loop()
    )
    for start in range(0, len(data), fragment):
        reader.feed_data(data[start:start + fragment])
    reader.feed_eof()
    return reader


# ---------------------------------------------------------------------------
# One line, through the client's own session over real HTTP
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("nbytes", [3 * MIB, 5 * MIB, 7 * MIB + MIB // 2])
async def test_the_client_session_reads_an_event_between_2_and_8_mib(nbytes):
    line, pad = _event_line(nbytes)
    session = await openai_codex.CodexChatClient(auth=_Auth(), model="gpt-test")._get_session()
    try:
        events, lost, malformed = await _read_over_http(session, [line, b"\n", b"data: [DONE]\n"])
    finally:
        await session.close()
    assert lost is None and malformed == 0
    assert [event["type"] for event in events] == ["response.created"]
    assert len(events[0]["response"]["pad"]) == pad


async def test_the_old_2_mib_ceiling_lost_such_an_event():
    """The regression this ceiling fixes: the same kind of event through the old buffer."""
    line, _ = _event_line(3 * MIB)
    async with aiohttp.ClientSession(read_bufsize=1 << 20, auto_decompress=False) as session:
        events, lost, _ = await _read_over_http(session, [line, b"\n"])
    assert events == []
    assert isinstance(lost, aiohttp.ClientPayloadError)
    assert _is_line_limit(lost.__cause__)


async def test_exactly_8_mib_is_read_and_one_byte_more_is_a_lost_stream():
    assert LINE_CEILING == 8 * MIB
    at_ceiling, pad = _event_line(LINE_CEILING)
    past_ceiling, _ = _event_line(LINE_CEILING + 1)
    after = b'data: {"type":"response.completed","response":{}}\n'
    session = await openai_codex.CodexChatClient(auth=_Auth(), model="gpt-test")._get_session()
    try:
        events, lost, _ = await _read_over_http(session, [at_ceiling, b"\n", after])
        assert lost is None
        assert [event["type"] for event in events] == ["response.created", "response.completed"]
        assert len(events[0]["response"]["pad"]) == pad
        events, lost, malformed = await _read_over_http(session, [past_ceiling, b"\n", after])
    finally:
        await session.close()
    # A line past the ceiling ends the stream as a transport failure: nothing
    # after it is read, so no later event can settle the response.
    assert events == [] and malformed == 0
    assert isinstance(lost, aiohttp.ClientPayloadError)
    assert _is_line_limit(lost.__cause__)


# ---------------------------------------------------------------------------
# One line, through aiohttp's StreamReader fed in fragments
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("fragment", [4093, 1 << 16, 1 << 20])
async def test_a_large_line_arriving_in_fragments_is_one_event(fragment):
    line, pad = _event_line(6 * MIB)
    events, lost, malformed = await _decode(_reader(line + b"\ndata: [DONE]\n", fragment))
    assert lost is None and malformed == 0
    assert len(events) == 1 and len(events[0]["response"]["pad"]) == pad


@pytest.mark.parametrize("extra, read", [(0, True), (1, False)])
async def test_the_fragmented_ceiling_matches_the_whole_line_ceiling(extra, read):
    line, _ = _event_line(LINE_CEILING + extra)
    events, lost, _ = await _decode(_reader(line + b"\n"))
    assert (len(events) == 1) is read
    assert (lost is None) is read


async def test_an_older_aiohttp_line_limit_error_is_also_a_lost_stream():
    """Older aiohttp raises ValueError("Chunk too big") rather than LineTooLong."""

    class OlderReader:
        def __aiter__(self):
            async def lines():
                yield b'data: {"type":"response.created","response":{}}\n'
                raise ValueError("Chunk too big")

            return lines()

    events, lost, _ = await _decode(OlderReader())
    assert [event["type"] for event in events] == ["response.created"]
    assert isinstance(lost, aiohttp.ClientPayloadError)
    assert isinstance(lost.__cause__, ValueError)


@pytest.mark.parametrize("error, decided", [
    (aiohttp.http_exceptions.LineTooLong("x" * 8), False),
    (ValueError("Chunk too big"), False),
    (aiohttp.ClientPayloadError("lost"), True),
    (ConnectionResetError("reset"), True),
])
async def test_only_a_refused_line_leaves_the_event_being_collected_undecided(error, decided):
    """A refused line may be the rest of the current event; an ordinary loss is not."""

    class Reader:
        def __aiter__(self):
            async def lines():
                yield b'data: {"type":"response.completed",\n'
                yield b'data: "response":{}}\n'
                raise error

            return lines()

    events, lost, malformed = await _decode(Reader())
    assert lost is not None
    if decided:
        assert [event["type"] for event in events] == ["response.completed"]
        assert malformed == 0
    else:
        assert events == []
        assert malformed == 1, "the unfinished event is counted, never decided"


# ---------------------------------------------------------------------------
# One event collected across several data lines
# ---------------------------------------------------------------------------
def _multi_line_event(middle: list[str]) -> list[bytes]:
    lines = [b'data: {"type":"response.completed","response":{"output":[\n']
    lines += [f"data: {item},\n".encode() for item in middle]
    return lines + [b'data: "end"]}}\n', b"\n"]


CHUNK = '"' + "x" * (512 * 1024) + '"'


def test_a_multi_line_event_past_the_old_1_mi_bound_is_decoded():
    sse = _SSEDataDecoder()
    events = [e for e in map(sse.feed, _multi_line_event([CHUNK] * 3)) if e is not None]
    assert len(events) == 1 and len(events[0]["response"]["output"]) == 4
    assert sse.finish() == 0


def test_a_multi_line_event_past_8_mi_characters_is_dropped_once():
    sse = _SSEDataDecoder()
    lines = _multi_line_event([CHUNK] * 17) + [b'data: {"type":"response.created"}\n']
    events = [e for e in map(sse.feed, lines) if e is not None]
    assert events == [{"type": "response.created"}], "the next event is still read"
    assert sse._pending is None
    assert sse.finish() == 1, "counted malformed exactly once"


@pytest.mark.parametrize("total_lines, decoded", [(16_384, True), (16_385, False)])
def test_a_multi_line_event_is_bounded_by_its_line_count(total_lines, decoded):
    sse = _SSEDataDecoder()
    middle = ["1"] * (total_lines - 2)  # first line + middle + last line
    lines = _multi_line_event(middle) + [b'data: {"type":"response.created"}\n']
    events = [e for e in map(sse.feed, lines) if e is not None]
    if decoded:
        assert [event["type"] for event in events] == ["response.completed", "response.created"]
        assert len(events[0]["response"]["output"]) == total_lines - 1
        assert sse.finish() == 0
    else:
        assert events == [{"type": "response.created"}]
        assert sse.finish() == 1


# ---------------------------------------------------------------------------
# A 512-tool MCP catalog through the tool-calling reader
# ---------------------------------------------------------------------------
_CLOSED = {
    "type": "object",
    "properties": {
        f"argument_{i}": {
            "type": "string",
            "description": "What this argument selects, in a sentence or so of plain text.",
        }
        for i in range(12)
    },
    "required": ["argument_0"],
    "additionalProperties": False,
}
_OPEN = {key: value for key, value in _CLOSED.items() if key != "additionalProperties"}
CALLED = "mcp_YAMC_0_tool_007"  # odd index: a closed schema, sent as compiled


def _mcp_tools(count: int) -> list[dict]:
    return [
        {
            "name": f"mcp_YAMC_{i // 256}_tool_{i:03d}",
            "description": "[MCP:YAMC] " + "Does one thing to the game client. " * 8,
            "input_schema": _CLOSED if i % 2 else _OPEN,
        }
        for i in range(count)
    ]


def _catalog_stream(tools: list[dict], *, instructions: int, completed_pad: int = 0) -> bytes:
    """The events the backend sends for one call, echoing the request's catalog."""
    echo = [dict(tool, strict=tool.get("strict", False))
            for tool in strict_tool_adapter.compile_catalog(tools).wire_tools]
    # Strict wire shape: every property present, unused ones null (stripped on acceptance).
    args = json.dumps({"argument_0": "spawn", **{f"argument_{i}": None for i in range(1, 12)}})
    call = {"type": "function_call", "id": "fc_A", "call_id": "c1", "name": CALLED,
            "arguments": args, "status": "completed"}
    frames = [
        {"type": "response.created", "response": {
            "status": "in_progress", "instructions": "i" * instructions, "tools": echo}},
        {"type": "response.output_item.added", "output_index": 0,
         "item": dict(call, arguments="", status="in_progress")},
        {"type": "response.function_call_arguments.delta", "output_index": 0,
         "item_id": "fc_A", "delta": args},
        {"type": "response.function_call_arguments.done", "output_index": 0,
         "item_id": "fc_A", "arguments": args},
        {"type": "response.output_item.done", "output_index": 0, "item": call},
        {"type": "response.completed", "response": {
            "status": "completed", "output": [call],
            "instructions": "i" * (instructions + completed_pad), "tools": echo}},
    ]
    return b"".join(f"data: {json.dumps(f)}\n\n".encode() for f in frames) + b"data: [DONE]\n\n"


def _response(data: bytes):
    return type("R", (), {"status": 200, "headers": {}, "content": _reader(data)})()


async def test_a_512_tool_catalog_echo_is_resolved_and_its_call_released(monkeypatch):
    tools = list(get_tool_definitions()) + _mcp_tools(512)
    data = _catalog_stream(tools, instructions=2 * MIB)
    created = data.split(b"\n", 1)[0]
    assert 2 * MIB < len(created) < LINE_CEILING, "past the old ceiling, inside the new one"
    adapters = []
    compile_catalog = strict_tool_adapter.compile_catalog
    monkeypatch.setattr(strict_tool_adapter, "compile_catalog",
                        lambda t: adapters.append(compile_catalog(t)) or adapters[-1])
    client, counts = _client_with(monkeypatch, [_response(data)])
    result = await client.chat_with_tools([{"role": "user", "content": "go"}], "sys", tools)
    assert counts == {"posts": 1, "breaker_failures": 0}
    assert [(call.name, call.input) for call in result.tool_calls] == [
        (CALLED, {"argument_0": "spawn"})
    ]
    assert result.stop_reason == "tool_use"
    report = adapters[-1].report
    assert len(report) == len(tools)
    assert {item["resolution"] for item in report.values()} <= {"true", "false"}


def _with_split_completion(data: bytes, continuation: bytes | None) -> bytes:
    """Split the response.completed event over two data lines at its first comma (the two
    lines already form valid JSON) and add *continuation* before the event's blank line."""
    frames = data.split(b"\n\n")
    index = next(i for i, frame in enumerate(frames) if frame.startswith(
        b'data: {"type": "response.completed"'))
    head, rest = frames[index].split(b",", 1)
    frames[index] = head + b",\ndata:" + rest + (b"\n" + continuation if continuation else b"")
    return b"\n\n".join(frames)


@pytest.mark.parametrize("continued", [False, True])
async def test_an_oversized_continuation_never_completes_a_buffered_event(monkeypatch, continued):
    """#837 review: a refused line inside a multi-line completion must not let the lines
    before it settle the response and release its call."""
    tools = list(get_tool_definitions()) + _mcp_tools(10)
    data = _catalog_stream(tools, instructions=3 * MIB // 2)
    oversized = b"data: " + b"x" * (LINE_CEILING - len(b"data: \n") + 1)
    assert len(oversized + b"\n") == LINE_CEILING + 1
    split = _with_split_completion(data, oversized if continued else None)
    assert max(map(len, split.split(b"\n")[:-6])) < 2 * MIB, "the prefix reads under any ceiling"
    client, counts = _client_with(
        monkeypatch, [_response(split), _stream(_delta("second"), _end())]
    )
    result = await client.chat_with_tools([{"role": "user", "content": "go"}], "sys", tools)
    if continued:
        assert result.tool_calls == [] and result.text == "second"
        assert counts == {"posts": 2, "breaker_failures": 1}
    else:  # the same split event, complete: accepted, and its call released
        assert [call.name for call in result.tool_calls] == [CALLED]
        assert counts == {"posts": 1, "breaker_failures": 0}


async def test_an_oversized_completion_never_releases_the_streamed_call(monkeypatch):
    tools = list(get_tool_definitions()) + _mcp_tools(512)
    data = _catalog_stream(tools, instructions=MIB, completed_pad=LINE_CEILING)
    client, counts = _client_with(
        monkeypatch, [_response(data), _stream(_delta("second"), _end())]
    )
    result = await client.chat_with_tools([{"role": "user", "content": "go"}], "sys", tools)
    assert result.tool_calls == []
    assert result.text == "second"
    assert counts == {"posts": 2, "breaker_failures": 1}
