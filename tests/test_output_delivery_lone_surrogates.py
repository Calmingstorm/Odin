"""A lone UTF-16 surrogate in a tool result is delivered, not a crash (#872).

A JavaScript string cut mid-emoji ('abc😀'.slice(0, 4)) reaches Python as an
unpaired surrogate. MCP results escape it since #807; every other tool's result
went through output delivery, whose UTF-8 encoding raised before any handler
could settle the call.
"""
from __future__ import annotations

import hashlib
import json
import tracemalloc

import pytest

from src.tools.execution_outcome import ToolFailure
from src.tools.executor import ToolExecutor
from src.tools.output_delivery import RankedOutput, deliver, evidence_digest, valid_unicode
from src.tools.output_retention import OutputStore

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


@pytest.mark.parametrize("recovery_required", [True, False])
def test_inline_ranked_summary_does_not_also_pay_for_matches(recovery_required):
    match = "m" * 6000 + "\ud83d"
    ranked = RankedOutput("Header: " + match, matches=(match,), recovery_required=recovery_required)
    out = deliver(ranked)
    assert out.encode("utf-8") == b"Header: " + b"m" * 6000 + b"\\ud83d"


def test_inline_escaped_display_uses_characters_even_with_tiny_store(tmp_path):
    store = OutputStore(tmp_path / "tiny.sqlite3", per_result_bytes=1)
    text = "😀" * 1018 + "\ud83d"
    assert deliver(text, store=store, budget=1024, owner="u") == "😀" * 1018 + "\\ud83d"
    assert not store.path.exists()


def test_ranked_quota_counts_escaped_matches_and_separator_not_summary(tmp_path):
    matches = ("z" * 1000 + "\ud83d", "é")
    ranked = RankedOutput("Z" * 99 + "\ud83d", matches=matches)
    expected = "z" * 1000 + "\\ud83d\n\né"
    store = OutputStore(tmp_path / "ranked.sqlite3", per_result_bytes=len(expected.encode()))
    out = deliver(ranked, store=store, owner="u", channel="c")
    summary, cursor = out.split("\nfull matches: get_tool_output cursor=")
    assert summary == "Z" * 99 + "\\ud83d"
    snapshot, offset = store.read(cursor, owner="u", channel="c", authorize=lambda *_: True)
    assert offset == 0 and snapshot.text == expected
    assert snapshot.boundaries == (1008, 1009)

    store.per_result_bytes -= 1
    refused = deliver(ranked, store=store, owner="u", channel="c")
    page = json.loads(refused)
    assert "Per-result" in page["error"] and page["cursor"] is None
    source = "\n\n".join(matches).encode("utf-8", "surrogatepass")
    assert refused.evidence_digest == hashlib.sha256(b"unretainable-source\0" + source).hexdigest()


def test_escaped_summary_over_display_budget_pages_only_the_matches(tmp_path):
    store = OutputStore(tmp_path / "ranked.sqlite3")
    ranked = RankedOutput("s" * 1023 + "\ud83d", matches=("one\ud83d", "two"))
    page = json.loads(deliver(ranked, store=store, budget=1024, owner="u"))
    assert page["head"] == "one\\ud83d\n\ntwo"
    assert page["matches"]["showing"] == 2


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


async def test_failed_list_delete_escapes_error_metadata(tmp_path):
    ex = ToolExecutor(memory_path=str(tmp_path / "memory.json"))
    result = await ex.execute("manage_list", {"action": "delete", "list_name": "test\ud83d"},
                              user_id="u1")
    assert not result.ok
    assert "test\\ud83d" in result.output and "test\\ud83d" in result.error
    json.dumps(result.as_dict(), ensure_ascii=False).encode("utf-8")


# The check must not copy large valid results: oversized output is refused
# before any full-size allocation (the store's bounded pre-rejection), and the
# scan for a lone surrogate keeps that property.
MIB = 1024 * 1024


def _peak(run):
    tracemalloc.start()
    try:
        result = run()
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_large_valid_text_is_scanned_without_a_copy(tmp_path):
    store = OutputStore(tmp_path / "out.sqlite3")
    text = "line of plain output\n" * (16 * MIB // 21)
    out, peak = _peak(lambda: deliver(text, store=store, owner="u", channel="c", tool="t"))
    assert '"retention":"failed"' in out
    assert peak < 2 * MIB, peak
    ranked = RankedOutput("summary", matches=("m" * (16 * MIB),))
    assert valid_unicode(ranked) is ranked
    _, peak = _peak(lambda: valid_unicode(ranked, limit=4 * MIB))
    assert peak < 2 * MIB, peak


def test_oversized_malformed_text_gets_the_bounded_refusal(tmp_path):
    store = OutputStore(tmp_path / "out.sqlite3")
    text = "x" * (16 * MIB) + "\ud83d tail"
    out, peak = _peak(lambda: deliver(text, store=store, owner="u", channel="c", tool="t"))
    out.encode("utf-8")
    assert json.loads(out)["tail"]["text"].endswith("\ud83d tail")
    assert peak < 4 * MIB, peak


@pytest.mark.parametrize("quota", ["Per-result", "Global"])
def test_multibyte_malformed_log_exceeds_byte_quota_not_character_count(tmp_path, quota):
    store = OutputStore(tmp_path / "out.sqlite3")
    if quota == "Global":
        store.global_bytes = 4 * MIB
        store.per_result_bytes = 8 * MIB
    line = "Reply: More text here. \U0001f600\n"
    text = line * 155000 + "\ud83d"
    assert len(text) < min(store.per_result_bytes, store.global_bytes) < len(line.encode()) * 155000
    out, peak = _peak(lambda: deliver(text, store=store, owner="u", channel="c", tool="t"))
    page = json.loads(out)
    assert page["retention"] == "failed" and page["cursor"] is None
    assert quota in page["error"]
    assert page["tail"]["text"].endswith(line + "\ud83d")
    assert peak < 4 * MIB, peak
    expected = hashlib.sha256(b"unretainable-source\0")
    for _ in range(155):
        expected.update(line.encode() * 1000)
    expected.update("\ud83d".encode("utf-8", "surrogatepass"))
    assert out.evidence_digest == expected.hexdigest()
    assert not store.path.exists()


async def test_executor_does_not_copy_a_large_valid_result(tmp_path):
    ex = ToolExecutor(memory_path=str(tmp_path / "memory.json"))
    big = "a" * (16 * MIB)

    async def fake_eval(inp):
        return big

    ex._handle_browser_evaluate = fake_eval
    await ex.execute("browser_evaluate", {"url": "https://example.com", "expression": "1"},
                     user_id="u1")  # warm caches outside the measurement
    tracemalloc.start()
    try:
        result = await ex.execute(
            "browser_evaluate", {"url": "https://example.com", "expression": "1"}, user_id="u1")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert result.output
    assert peak < 4 * MIB, peak
