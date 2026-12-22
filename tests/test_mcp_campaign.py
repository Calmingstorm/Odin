import json
import sys
from unittest.mock import AsyncMock

import pytest
from aiohttp import _http_writer
from multidict import CIMultiDict

from src.tools.mcp import client as mcp_client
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
    ([], ["[]"]),
    ([1, 2, 3], ["[1, 2, 3]"]),
    ([1, 2], ["1", "```\n[1, 2]\n```"]),  # a whole copy can follow an individual entry
    ([[]], ["[[]]"]),
    ({"a": [1, {"b": True}], "z": None}, ['{"z": null, "a": [1, {"b": true}]}']),
])
def test_a_wrapped_return_value_is_shown_once(value, texts):
    """#914: every plain result of a Python MCP server reached the model twice."""
    assert _python_sdk_result(value, *texts) == "\n".join(texts)


@pytest.mark.parametrize("value, texts", [
    (["one", "two"], ["one", "two"]),
    ([{"id": 1}, {"id": 2}], ['{\n  "id": 1\n}', '{\n  "id": 2\n}']),
    ([1, 2, 3], ["1", "2", "3"]),
    (["one\ntwo", "three"], ["one\ntwo", "three"]),
    (["a\rb", "c"], ["a\rb", "c"]),
    (["", "three"], ["", "three"]),
    (["[]"], ["[]"]), (['1', '2'], ['1', '2']),
    ([[]], ["[]"]),
    ([["north", "south"]], ['["north", "south"]']),
    (["Москва", "Казань"], ["Москва", "Казань"]),
    ([" ", False, None, {"x": [1.0]}], [" ", "false", "null", '```json\n{"x":[1.0]}\n```']),
])
def test_a_wrapped_list_with_one_matching_text_per_entry_keeps_only_json(value, texts):
    assert _python_sdk_result(value, *texts) == json.dumps(
        {"result": value}, indent=2, ensure_ascii=False,
    )


@pytest.mark.parametrize("value, texts", [
    ("the full text", ["a summary"]),
    ("the full text", ["the full text "]),
    (["one", "two"], ["one"]),
    (["one", "two"], ["two", "one"]),
    (["one", "two"], ["one", "two", "summary"]),
    (["one", "two"], ['"one"', "two"]),  # a string entry must match verbatim
    (["Москва"], ["summary"]),  # keep the existing JSON format when there is no match
    ([], []),  # "an empty list" is more than "no output"
    (None, []),
    (True, ["1"]),
    ("", [""]), (" ", [" "]),
    ({"active": True}, ['{"active": 1}']), ([{"on": False}], ['{"on": 0}']),
    ({"nested": [{"n": 1}]}, ['{"nested":[{"n":1.0}]}']),
    ([{"nested": [{"n": 1.0}]}], ['{"nested":[{"n":1}]}']),
    ({"a": [1]}, ['{"b":[1]}']),
])
def test_a_wrapped_value_the_text_does_not_show_is_kept(value, texts):
    assert _python_sdk_result(value, *texts) == "\n".join([
        *(text for text in texts if text), json.dumps({"result": value}, indent=2),
    ])


def test_list_entry_suppression_keeps_all_other_lines_in_place():
    structured = {"result": ["Москва", "Казань"]}
    text, error = _render_tool_result({
        "isError": True,
        "content": [
            "Москва",  # A bare string and a resource body are not SDK text entries.
            {"type": "text", "text": "Москва"},
            {"type": "image", "mimeType": "image/png"},
            {"type": "text", "text": "Казань"},
            {"type": "resource", "resource": {"uri": "urn:example", "text": "Казань"}},
        ],
        "structuredContent": structured,
    })
    assert error
    assert text == "\n".join([
        "Москва",
        "[image: image/png]",
        "[MCP content item 3 (image): missing/oversized base64 data; no bytes available.]",
        "[resource: urn:example]",
        "Казань",
        json.dumps(structured, indent=2, ensure_ascii=False),
    ])


@pytest.mark.parametrize("via_resource", [False, True])
def test_whole_wrapper_json_match_still_checks_non_text_items(via_resource):
    structured = {"result": ["item"]}
    copy = '```json\n{"result":["item"]}\n```'
    item = {"type": "resource", "resource": {"uri": "urn:example", "text": copy}}
    text, _ = _render_tool_result({
        "content": [{"type": "text", "text": "item"}, item if via_resource else copy],
        "structuredContent": structured,
    })
    prefix = "item\n[resource: urn:example]\n" if via_resource else "item\n"
    assert text == prefix + copy


def test_matching_many_list_rows_parses_each_once_and_serializes_only_for_output(monkeypatch):
    rows = [{"id": i, "name": f"item-{i}", "count": 10 * i} for i in range(120)]
    texts = [json.dumps(row) for row in rows]
    expected = json.dumps({"result": rows}, indent=2, ensure_ascii=False)
    loads, dumps = json.loads, json.dumps
    parse_count = dump_count = 0

    def count_loads(*args, **kwargs):
        nonlocal parse_count
        parse_count += 1
        return loads(*args, **kwargs)

    def count_dumps(*args, **kwargs):
        nonlocal dump_count
        dump_count += 1
        return dumps(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(mcp_client.json, "loads", count_loads)
        patch.setattr(mcp_client.json, "dumps", count_dumps)
        shown = _python_sdk_result(rows, *texts)
    assert (parse_count, dump_count) == (len(rows), 1)
    assert shown == expected


def test_json_comparison_does_not_recurse_through_decoded_values(monkeypatch):
    depth = sys.getrecursionlimit() + 10
    value, parsed = 1, 1
    for _ in range(depth):
        value, parsed = [value], [parsed]
    text = "[" * depth + "1" + "]" * depth
    # Isolate the comparison from the stdlib decoder's own nesting limit.
    monkeypatch.setattr(mcp_client, "_read_json", lambda _: parsed)
    assert _python_sdk_result(value, text) == text


def test_too_deep_compatibility_text_does_not_hide_structured_content():
    depth = sys.getrecursionlimit() + 10
    text = "[" * depth + "1" + "]" * depth
    assert _python_sdk_result(1, text) == text + '\n{\n  "result": 1\n}'


def test_other_keys_beside_the_result_are_kept():
    structured = {"result": "text", "next_page": 2}
    text, _ = _render_tool_result({"content": [{"type": "text", "text": "text"}],
                                   "structuredContent": structured})
    assert '"next_page": 2' in text
