import json
from unittest.mock import AsyncMock

import pytest
from aiohttp import _http_writer
from multidict import CIMultiDict

from src.tools.mcp import protocol as p
from src.tools.mcp.client import MCPServerConnection, _render_tool_result


def test_union_header_annotation_excludes_only_invalid_tool():
    schema = {"properties": {"value": {"type": ["string", "null"], "x-mcp-header": "value"}}}
    check = p.extract_header_params(schema)
    assert not check.ok
    assert "only applies" in check.reason
    assert p.extract_header_params({"properties": {"value": {
        "type": "string", "x-mcp-header": "value"}}}).ok


async def test_real_discovery_keeps_valid_tools_beside_union_header():
    conn = MCPServerConnection("fake", "http", url="https://unused.invalid/mcp")
    conn.connected = True
    conn.era = p.ERA_MODERN
    conn.negotiated_version = "2026-07-28"
    conn._request = AsyncMock(return_value={"tools": [
        {"name": "bad", "inputSchema": {"type": "object", "properties": {
            "value": {"type": ["string", "null"], "x-mcp-header": "value"}}}},
        {"name": "good", "inputSchema": {"type": "object", "properties": {}}},
    ]})
    discovery = await conn.discover_tools()
    assert discovery.tools[0].excluded
    assert not discovery.tools[1].excluded


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
def test_header_validation_rejects_terminal_newline_and_encodes_values(newline):
    assert not p.extract_header_params({"properties": {"value": {
        "type": "string", "x-mcp-header": "value" + newline}}}).ok
    encoded = p.encode_header_value("ordinary" + newline)
    assert encoded.startswith("=?base64?")
    # The real HTTP serializer accepts the encoded header without a socket.
    _http_writer._serialize_headers("GET / HTTP/1.1", CIMultiDict({"Mcp-Param-value": encoded}))


def test_structured_records_survive_text_summary():
    records = {"results": [{"id": "record-17", "value": "substantive"}]}
    text, error = _render_tool_result({"content": [{"type": "text", "text": "Found results"}],
                                       "structuredContent": records})
    assert not error
    assert "Found results" in text and "record-17" in text


@pytest.mark.parametrize("fenced", [False, True])
def test_structured_json_text_copy_is_not_duplicated(fenced):
    records = {"results": [{"id": "record-17"}]}
    copy = json.dumps(records)
    if fenced:
        copy = f"```json\n{copy}\n```"
    text, _ = _render_tool_result({"content": [{"type": "text", "text": copy}],
                                  "structuredContent": records})
    assert text == copy


def _python_sdk_result(value, *texts):
    """What FastMCP sends for a plain return value: its text, and the value wrapped."""
    text, _ = _render_tool_result({
        "content": [{"type": "text", "text": item} for item in texts],
        "structuredContent": {"result": value},
    })
    return text


@pytest.mark.parametrize("value, texts", [
    ("The quick brown fox.", ["The quick brown fox."]),
    ("two\nlines\n", ["two\nlines\n"]),
    (42, ["42"]), (3.5, ["3.5"]), (True, ["true"]), (None, ["null"]),
    ("2026-12-22T09:00:00", ['"2026-12-22T09:00:00"']),
    ({"a": 1}, ['{\n  "a": 1\n}']),
    ("[]", ["[]"]), ("5", ["5"]),  # the text is the value, letter for letter
    (["one", "two"], ["one", "two"]),
    ([{"id": 1}, {"id": 2}], ['{\n  "id": 1\n}', '{\n  "id": 2\n}']),
    ([1, 2, 3], ["1", "2", "3"]),
    ([1, 2, 3], ["[1, 2, 3]"]),
])
def test_a_wrapped_return_value_is_shown_once(value, texts):
    """#914: every plain result of a Python MCP server reached the model twice."""
    assert _python_sdk_result(value, *texts) == "\n".join(texts)


@pytest.mark.parametrize("value, texts", [
    ("the full text", ["a summary"]),
    (["one", "two"], ["one"]),
    (["one", "two"], ["two", "one"]),
    ([], []),  # "an empty list" is more than "no output"
    (None, []),
    (True, ["1"]),
    # The text alone would not show where one entry ends.
    (["one\ntwo", "three"], ["one\ntwo", "three"]),
    (["", "three"], ["", "three"]),
    # Nothing of it would be seen, or it would be read as another value.
    ("", [""]), (" ", [" "]),
    (["[]"], ["[]"]), (["1", "2"], ["1", "2"]),
    ({"active": True}, ['{"active": 1}']), ([{"on": False}], ['{"on": 0}']),
])
def test_a_wrapped_value_the_text_does_not_show_is_kept(value, texts):
    shown = _python_sdk_result(value, *texts)
    assert shown.endswith(json.dumps({"result": value}, indent=2))


def test_other_keys_beside_the_result_are_kept():
    structured = {"result": "text", "next_page": 2}
    text, _ = _render_tool_result({"content": [{"type": "text", "text": "text"}],
                                   "structuredContent": structured})
    assert '"next_page": 2' in text
