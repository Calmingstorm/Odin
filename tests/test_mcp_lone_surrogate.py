"""#807: an MCP text item that carries a lone UTF-16 surrogate (valid JSON,
e.g. a JavaScript server cutting a string mid-emoji) is still delivered: the
broken unit is escaped, as resource_link lines already are."""

from __future__ import annotations

import json

from src.tools.mcp.client import _render_tool_result
from src.tools.output_delivery import deliver


def test_lone_surrogate_text_item_is_escaped_and_deliverable():
    cut = json.loads(json.dumps("abc\ud83d"))  # what JSON.stringify('abc😀'.slice(0,4)) yields
    text, is_error = _render_tool_result({"content": [{"type": "text", "text": cut + " tail"}]})
    assert is_error is False
    assert text == "abc\\ud83d tail"
    assert deliver(text, tool="mcp_demo_tool") == text


def test_complete_emoji_and_plain_text_are_unchanged():
    text, _ = _render_tool_result({"content": [{"type": "text", "text": "ok 😀 done"}]})
    assert text == "ok 😀 done"


def test_resource_text_with_a_lone_surrogate_is_deliverable():
    item = {"type": "resource", "resource": {"uri": "file:///r", "text": "x\udfff"}}
    text, _ = _render_tool_result({"content": [item]})
    deliver(text, tool="mcp_demo_tool")  # used to raise UnicodeEncodeError
    assert "\\udfff" in text


def test_a_server_error_message_with_a_lone_surrogate_is_deliverable():
    from src.tools.mcp.client import _clean_text

    cleaned = _clean_text("cut\ud83d", 300)
    assert cleaned == "cut\\ud83d"
    deliver(f"MCP error: {cleaned}", tool="mcp_demo_tool")  # used to raise
