"""A lone UTF-16 surrogate in a tool result is delivered, not a crash (#872).

A JavaScript string cut mid-emoji ('abc😀'.slice(0, 4)) reaches Python as an
unpaired surrogate. MCP results escape it since #807; every other tool's result
went through output delivery, whose UTF-8 encoding raised before any handler
could settle the call.
"""
from __future__ import annotations

import hashlib

import pytest

from src.tools.execution_outcome import ToolFailure
from src.tools.executor import ToolExecutor
from src.tools.output_delivery import RankedOutput, deliver, evidence_digest, valid_unicode

LONE = "abc\ud83d tail"


def test_valid_text_is_returned_as_the_same_object():
    failure = ToolFailure("Error: plain failure")
    assert valid_unicode(failure) is failure
    ranked = RankedOutput("summary", matches=("one", "two"))
    assert valid_unicode(ranked) is ranked
    marker = {"__image_block__": True}
    assert valid_unicode(marker) is marker  # non-text results pass through untouched


def test_lone_surrogates_are_escaped_like_mcp_results():
    assert valid_unicode(LONE) == "abc\\ud83d tail"
    ranked = valid_unicode(RankedOutput("s\udc80", matches=("m\ud800",), recovery_required=False))
    assert isinstance(ranked, RankedOutput)
    assert str(ranked) == "s\\udc80" and ranked.matches == ("m\\ud800",)
    assert ranked.recovery_required is False


def test_digest_of_valid_text_is_unchanged_and_lone_surrogates_hash():
    text = "plain ✓ text"
    assert evidence_digest(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert len(evidence_digest(LONE)) == 64


def test_deliver_returns_encodable_text():
    out = deliver(LONE, budget=12000)
    assert out == "abc\\ud83d tail"
    out.encode("utf-8")


@pytest.mark.parametrize("handler_result", [LONE, ToolFailure("Error: half " + "\ud83d")])
async def test_executor_settles_a_result_holding_a_lone_surrogate(tmp_path, handler_result):
    ex = ToolExecutor(memory_path=str(tmp_path / "memory.json"))

    async def fake_eval(inp):
        return handler_result

    ex._handle_browser_evaluate = fake_eval
    result = await ex.execute(
        "browser_evaluate", {"url": "https://example.com", "expression": "1"}, user_id="u1")
    result.output.encode("utf-8")
    assert "\\ud83d" in result.output
    assert result.ok is not isinstance(handler_result, ToolFailure)
