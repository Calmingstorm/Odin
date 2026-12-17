"""search_audit groups each tool call's records before filtering and the limit."""
from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from src.audit.call_search import SearchFilters, call_key, search_calls
from src.audit.logger import AuditLogger, _cap_tool_input
from src.discord.native_tools.knowledge import KnowledgeTools

T0 = datetime(2026, 10, 20, 14, 0, tzinfo=UTC)


def _ts(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def _call(n: int, at: float, *, turn: str = "t1", tool: str = "run_command", error=None,
          approved: bool = True, duration_ms: int = 140, host: str = "localhost",
          user_name: str = "Claudia#4015", summary: str = "ok", status: str | None = None,
          kind: str | None = None) -> list[dict]:
    """Start event, canonical record and end event of one chat tool call."""
    ident = {"turn": {"turn_id": turn, "source": "discord", "channel_id": "c1"},
             "channel_id": "c1", "tool_name": tool}
    start = {"timestamp": _ts(at - duration_ms / 1000), "type": "tool_start", "action": tool,
             "actor": "u1", "user_id": "u1", "detail": "", "audit_observer": True,
             "metadata": {"iteration": n, "call_id": f"call_{n}", "turn_id": turn}, **ident}
    call = {"timestamp": _ts(at), "user_id": "u1", "user_name": user_name,
            "tool_input": {"host": host, "command": "<shell command: 10 bytes>"},
            "approved": approved, "result_summary": summary, "execution_time_ms": duration_ms,
            "error": error, "call_id": f"call_{n}", "iteration": n, "turn_id": turn, **ident}
    if status:
        call["status"] = status
    if kind:
        call["type"] = kind
    end = {"timestamp": _ts(at + 0.005), "type": "tool_end", "action": tool, "actor": "u1",
           "user_id": "u1", "detail": f"result text of call {n}", "audit_observer": True,
           "metadata": {"iteration": n, "call_id": f"call_{n}", "turn_id": turn}, **ident}
    return [start, call, end]


def _logger(tmp_path, *generations: list[dict]) -> AuditLogger:
    """generations[0] is the active file; later ones are older rotations."""
    path = tmp_path / "audit.jsonl"
    for index, records in enumerate(generations):
        target = path if index == 0 else path.with_name(f"audit.jsonl.{index}")
        target.write_text("".join(json.dumps(r) + "\n" for r in records))
    return AuditLogger(str(path))


async def _search(logger: AuditLogger, limit: int = 20, **filters):
    return await search_calls(logger.iter_entries_newest_first(), SearchFilters(**filters), limit)


async def test_web_and_schedule_events_do_not_consume_the_call_limit(tmp_path):
    logger = _logger(tmp_path, _call(1, 10) + _call(2, 20))
    await logger.log_event(event_type="schedule_execution", action="check", actor="scheduler",
                           detail="Schedule 7: disk check", metadata={"schedule_id": "7"})
    await logger.log_web_action(method="PUT", path="/api/config", status=200, username="fixture")
    groups = await _search(logger, limit=2)
    assert [g.canonical.get("call_id") for g in groups] == ["call_2", "call_1"]
    tools = SimpleNamespace(audit=logger)
    text = await KnowledgeTools._handle_search_audit(tools, {"limit": 2})
    assert "**Audit log (2 calls):**" in text and text.count("**run_command**") == 2
    assert "**Audit events (2):**" in text
    assert "PUT /api/config" in text and "HTTP 200" in text and "succeeded" in text
    assert "schedule_execution" in text and "Schedule 7: disk check" in text
    assert "no outcome recorded" in text and "started" not in text
    started = await KnowledgeTools._handle_search_audit(tools, {"status": "started"})
    assert "No audit log entries" in started
    assert len(await logger.search()) == 8  # Raw log still includes every event.


async def test_event_outcomes_filter_and_render_without_call_inference(tmp_path):
    logger = _logger(tmp_path, [])
    await logger.log_web_action(method="POST", path="/api/x", status=503, username="fixture")
    await logger.log_web_action(method="PUT", path="/api/y", status=200, username="fixture")
    await logger.log_event(event_type="scheduled_tool", action="fixture_check", actor="scheduler",
                           metadata={"status": "cancelled"})
    tools = SimpleNamespace(audit=logger)
    for status, wanted, other in [("error", "HTTP 503", "HTTP 200"),
                                  ("success", "HTTP 200", "HTTP 503"),
                                  ("503", "HTTP 503", "HTTP 200"),
                                  ("cancelled", "fixture_check", "HTTP")]:
        text = await KnowledgeTools._handle_search_audit(tools, {"status": status})
        assert wanted in text and other not in text
        assert "Audit events (1)" in text and "no terminal record" not in text
        assert {"error": "failed", "success": "succeeded"}.get(status, status) in text
    limited = await KnowledgeTools._handle_search_audit(tools, {"limit": 1})
    assert "fixture_check" in limited and "HTTP" not in limited


async def test_clipped_patch_host_is_searchable_without_rewriting_signed_history(tmp_path):
    path = tmp_path / "audit.jsonl"
    logger = AuditLogger(str(path), hmac_key="test-only", tool_input_cap=240)
    common = dict(user_id="u", user_name="fixture", channel_id="c", tool_name="apply_patch",
                  approved=True, execution_time_ms=2)
    # An old preview has no structured host. Do not mine its free text for identity.
    legacy = {"kind": "audit_preview", "audit_clipped": True, "preview": '{"host": "demo"'}
    await logger.log_execution(**common, tool_input=legacy, result_summary="legacy")
    original = path.read_bytes()
    logger = AuditLogger(str(path), hmac_key="test-only", tool_input_cap=240)
    for n in (1, 240):
        await logger.log_execution(**common, result_summary=f"patch {n}", tool_input={
            "patch_text": "line\n" * n, "host": "demo", "password": "never-retain",
        })
    matches = await _search(logger, tool_name="apply_patch", host="demo")
    assert [g.call["result_summary"] for g in matches] == ["patch 240", "patch 1"]
    clipped = matches[0].call["tool_input"]
    assert clipped["audit_clipped"] and clipped["host"] == "demo"
    assert len(json.dumps(clipped)) <= 240
    assert not await _search(logger, host="other")
    assert len(await logger.search(host="demo")) == 2
    assert (await _search(logger))[-1].call["tool_input"] == legacy
    assert path.read_bytes().startswith(original) and b"never-retain" not in path.read_bytes()
    assert (await logger.verify_integrity())["valid"]


def test_clipped_input_retains_only_exact_identifiers_that_fit():
    data = {"body": "東京" * 900, "host": "demo", "tool_name": "nested_tool"}
    for cap in (5, 23, 45, 72, 125, 160, 4000):
        clipped = _cap_tool_input(data, cap)
        assert len(json.dumps(clipped)) <= cap
        if cap >= 45:
            assert clipped["host"] == "demo"
        if cap >= 72:
            assert clipped["tool_name"] == "nested_tool"
    for invalid in ("x" * 500, {"nested": "demo"}, ["demo"]):
        clipped = _cap_tool_input(dict(data, host=invalid), 140)
        assert "host" not in clipped and clipped["tool_name"] == "nested_tool"


async def test_one_result_per_call_and_no_phantom_denials(tmp_path):
    logger = _logger(tmp_path, _call(1, 10) + _call(2, 20))

    groups = await _search(logger)

    assert len(groups) == 2
    assert [g.call["call_id"] for g in groups] == ["call_2", "call_1"]
    assert all(g.start is not None and g.end is not None for g in groups)
    assert all(g.outcome() == "succeeded" for g in groups)


async def test_handler_renders_approval_and_outcome_separately(tmp_path):
    logger = _logger(tmp_path, _call(1, 10, error="exit 7", summary="partial-output"))
    tools = KnowledgeTools.__new__(KnowledgeTools)
    tools.audit = logger

    text = await tools._handle_search_audit({})

    assert "**Audit log (1 call):**" in text
    assert "by Claudia#4015 (approved, 140ms, failed)" in text
    assert "ERROR: exit 7" in text
    assert "denied" not in text and "by ?" not in text


async def test_keyword_found_only_in_result_text_returns_the_call(tmp_path):
    logger = _logger(tmp_path, _call(1, 10) + _call(2, 20))

    groups = await _search(logger, keyword="result text of call 1")

    assert [g.call["call_id"] for g in groups] == ["call_1"]
    assert groups[0].matched_in == ["result text"]


@pytest.mark.parametrize("keyword", ["café", "CAFÉ", "東京", "backup", "u00e9"])
async def test_keyword_matches_non_ascii_text_as_written_on_every_surface(tmp_path, keyword):
    # #779: records are compared as ASCII-escaped JSON, where "café" is "café".
    # "u00e9" matched through that escape before the fix and still does.
    logger = _logger(tmp_path, _call(1, 10, summary="Backup completed: café 東京") + _call(2, 20))

    groups = await _search(logger, keyword=keyword)
    raw = await logger.search(keyword=keyword)
    logs = await logger.search_logs(keyword=keyword)

    assert [g.call["call_id"] for g in groups] == ["call_1"]
    assert [entry.get("call_id") for entry in raw] == ["call_1"]
    assert [entry.get("call_id") for entry in logs] == ["call_1"]


async def test_non_ascii_keyword_found_only_in_a_lifecycle_record_names_it(tmp_path):
    records = _call(1, 10) + _call(2, 20)
    records[2]["detail"] = "Résumé écrit: café 東京"  # call 1's end event only
    logger = _logger(tmp_path, records)

    groups = await _search(logger, keyword="CAFÉ")

    assert [g.call["call_id"] for g in groups] == ["call_1"]
    assert groups[0].matched_in == ["result text"]


async def test_keyword_whose_lowercase_is_ascii_still_matches_as_written(tmp_path):
    # The Kelvin sign lowercases to an ASCII "k": decide by the keyword as typed.
    kelvin_hz = chr(0x212A) + "Hz"
    logger = _logger(tmp_path, _call(1, 10, summary=f"Clock at 9 {kelvin_hz}") + _call(2, 20))

    groups = await _search(logger, keyword=kelvin_hz)
    raw = await logger.search(keyword=kelvin_hz)

    assert [g.call["call_id"] for g in groups] == ["call_1"]
    assert [entry.get("call_id") for entry in raw] == ["call_1"]


def test_only_records_with_non_ascii_text_get_the_second_pass(monkeypatch):
    # Measured on a 600 MB audit log: the second serialization of every record made a
    # non-ASCII full scan about 60% slower. Plain-ASCII records cannot match there.
    from types import SimpleNamespace

    import src.audit.keyword as keyword_module

    real_dumps = json.dumps
    passes = []

    def counting_dumps(obj, **kwargs):
        passes.append(kwargs.get("ensure_ascii", True))
        return real_dumps(obj, **kwargs)

    monkeypatch.setattr(keyword_module, "json", SimpleNamespace(dumps=counting_dumps))
    record_contains = keyword_module.record_contains

    assert not record_contains({"summary": "plain ascii text"}, "café")
    assert passes == [True]
    passes.clear()
    assert record_contains({"summary": "Backup: café"}, "CAFÉ")
    assert passes == [True, False]
    passes.clear()
    # A literal backslash-u in ASCII text costs a second pass but never a false match.
    assert not record_contains({"path": "C:\\users"}, "café")
    assert passes == [True, False]
    passes.clear()
    assert record_contains({"summary": "plain ascii text"}, "ASCII")
    assert passes == [True]


@pytest.mark.parametrize("keyword", ["crème", "大阪"])
async def test_absent_non_ascii_keyword_still_matches_nothing(tmp_path, keyword):
    logger = _logger(tmp_path, _call(1, 10, summary="Backup completed: café 東京"))

    assert await _search(logger, keyword=keyword) == []
    assert await logger.search(keyword=keyword) == []
    assert await logger.search_logs(keyword=keyword) == []


async def test_handler_says_where_a_keyword_matched_outside_the_call_record(tmp_path):
    logger = _logger(tmp_path, _call(1, 10) + _call(2, 20))
    tools = KnowledgeTools.__new__(KnowledgeTools)
    tools.audit = logger

    text = await tools._handle_search_audit({"keyword": "result text of call 1"})

    assert "**Audit log (1 call):**" in text
    assert "\n  matched in: result text" in text


async def test_filters_may_be_satisfied_by_different_records_of_a_call(tmp_path):
    logger = _logger(tmp_path, _call(1, 10) + _call(2, 20))

    old = await logger.search(keyword="result text of call 2", user="Claudia",
                              include_agent_events=False)
    groups = await _search(logger, keyword="result text of call 2", user="Claudia")

    assert old == []
    assert [g.call["call_id"] for g in groups] == ["call_2"]


async def test_limit_counts_calls_and_keeps_each_call_whole(tmp_path):
    logger = _logger(tmp_path, _call(1, 10) + _call(2, 20) + _call(3, 30))

    groups = await _search(logger, limit=1)

    assert len(groups) == 1
    only = groups[0]
    assert only.call["call_id"] == "call_3"
    assert only.start is not None and only.end is not None


async def test_reused_call_ids_in_other_turns_stay_separate(tmp_path):
    logger = _logger(tmp_path, _call(1, 10, turn="t1") + _call(1, 20, turn="t2"))

    groups = await _search(logger)

    assert len(groups) == 2
    assert {g.call["turn_id"] for g in groups} == {"t1", "t2"}


async def test_companions_across_a_rotation_are_grouped(tmp_path):
    start, call, end = _call(1, 10)
    logger = _logger(tmp_path, [call, end], [start])

    groups = await _search(logger)

    assert len(groups) == 1
    assert groups[0].start == start


async def test_long_call_finds_its_start_far_back(tmp_path):
    records = _call(1, 1000, duration_ms=900_000)
    filler = [r for n in range(2, 6) for r in _call(n, 300 + n)]
    logger = _logger(tmp_path, [records[0], *filler, records[1], records[2]])

    groups = await _search(logger, tool_name="run_command", limit=10)

    long_call = next(g for g in groups if g.call and g.call["call_id"] == "call_1")
    assert long_call.start is not None


async def test_orphan_lifecycle_events_render_truthfully(tmp_path):
    started = _call(1, 10)[0]
    finished = _call(2, 20)[2]
    logger = _logger(tmp_path, [started, finished])
    tools = KnowledgeTools.__new__(KnowledgeTools)
    tools.audit = logger

    text = await tools._handle_search_audit({})

    assert "(finished, no call record)" in text
    assert "(started, no terminal record)" in text
    assert "denied" not in text


async def test_canonical_tool_end_records_are_the_call(tmp_path):
    start, call, _end = _call(1, 10, tool="computer_act", kind="tool_end")
    logger = _logger(tmp_path, [start, call])

    groups = await _search(logger)

    assert len(groups) == 1
    assert groups[0].call is not None and groups[0].call["type"] == "tool_end"


@pytest.mark.parametrize(
    "status,expected",
    [("error", ["call_2"]), ("failed", ["call_2"]), ("success", ["call_3", "call_1"]),
     ("succeeded", ["call_3", "call_1"]), ("denied", ["call_4"]), ("started", ["call_5"])],
)
async def test_status_aliases_match_outcomes(tmp_path, status, expected):
    records = (
        _call(1, 10) + _call(2, 20, error="boom") + _call(3, 30)
        + _call(4, 40, approved=False) + [_call(5, 50)[0]]
    )
    logger = _logger(tmp_path, records)

    groups = await _search(logger, status=status)

    assert [g.canonical.get("call_id") or g.canonical["metadata"]["call_id"]
            for g in groups] == expected


async def test_agent_records_keep_their_stored_status(tmp_path):
    agent_call = {"timestamp": _ts(10), "tool_name": "run_command", "approved": True,
                  "status": "failed", "agent_id": "a1", "call_id": "c9", "user_id": "u1"}
    lifecycle = {"timestamp": _ts(9), "type": "loop_tool_start", "agent_id": "a1",
                 "tool_name": "run_command"}
    logger = _logger(tmp_path, [lifecycle, agent_call])

    groups = await _search(logger, status="failed")

    assert len(groups) == 1 and groups[0].call == agent_call
    assert call_key(agent_call) == ("agent", "a1", None, "c9", "run_command", "", "u1")


def _key_of(entry: dict):
    return call_key(entry) or json.dumps(entry, sort_keys=True)


@pytest.mark.parametrize(
    "filters",
    [
        {}, {"tool_name": "read_file"}, {"user": "claudia"}, {"user": "u1"},
        {"host": "server-2"}, {"keyword": "call 3"}, {"keyword": "partial"},
        {"date": "2026-10-20T14:00"}, {"has_error": True}, {"min_duration_ms": 500},
        {"status": "failed"}, {"tool_name": "run_command", "keyword": "result"},
    ],
)
async def test_every_call_the_old_search_matched_is_still_represented(tmp_path, filters):
    records = []
    for n, (tool, host, error) in enumerate(
        itertools.product(["run_command", "read_file"], ["localhost", "server-2"], [None, "x"]),
        start=1,
    ):
        records += _call(n, n * 7, tool=tool, host=host, error=error,
                         summary="partial-output" if error else "ok",
                         duration_ms=100 * n)
    logger = _logger(tmp_path, records)

    old = await logger.search(include_agent_events=False, limit=50, **filters)
    new = await _search(logger, limit=50, **filters)

    represented = {_key_of(entry) for group in new for entry in group.members}
    assert {_key_of(entry) for entry in old} <= represented


async def test_a_late_terminal_record_stays_with_its_call(tmp_path):
    # The canonical write stalled, so the end is minutes newer than the call.
    start, call, end = _call(5, 1)
    end = {**end, "timestamp": _ts(181)}
    logger = _logger(tmp_path, [start, call, end])

    for limit in (1, 20):
        groups = await _search(logger, limit=limit)
        assert len(groups) == 1
        assert (groups[0].start, groups[0].call, groups[0].end) == (start, call, end)


async def test_the_limit_waits_until_a_ranked_call_is_complete(tmp_path):
    # A long call: its start is far behind its canonical and end in the file.
    slow_start, slow_call, slow_end = _call(1, 1000, duration_ms=900_000)
    others = [record for n in range(2, 300) for record in _call(n, 100 + n)]
    logger = _logger(tmp_path, [slow_start, *others, slow_call, slow_end])

    groups = await _search(logger, limit=1)

    assert len(groups) == 1
    assert (groups[0].start, groups[0].call, groups[0].end) == (slow_start, slow_call, slow_end)


async def test_a_call_whose_start_was_never_written_is_judged_at_the_end(tmp_path):
    _start, call, end = _call(1, 10)
    newer = _call(2, 20)
    logger = _logger(tmp_path, [call, end, *newer])

    groups = await _search(logger, limit=20)

    assert [group.call for group in groups] == [newer[1], call]
    assert groups[1].start is None and groups[1].end == end


async def test_exact_stored_statuses_are_kept(tmp_path):
    logger = _logger(tmp_path, _call(1, 10, status="interrupted_effect_free"))

    assert (await _search(logger))[0].outcome() == "interrupted_effect_free"
    assert await _search(logger, status="success") == []
    assert await _search(logger, status="succeeded") == []
    assert len(await _search(logger, status="interrupted_effect_free")) == 1


async def test_an_uncertain_outcome_is_unknown_not_a_failure(tmp_path):
    logger = _logger(tmp_path, _call(1, 10, error="outcome_unknown"))

    assert (await _search(logger))[0].outcome() == "outcome_unknown"
    assert len(await _search(logger, status="outcome_unknown")) == 1
    assert len(await _search(logger, status="unknown")) == 1
    assert await _search(logger, status="failed") == []


async def test_agent_calls_group_their_real_lifecycle_records(tmp_path):
    from tests.test_agent_audit_parity import harness, invoke

    runner, proxy, agent = harness(tmp_path)
    await invoke(runner, proxy, agent)

    groups = await _search(runner._audit)
    assert len(groups) == 1
    group = groups[0]
    assert group.call is not None and group.call["status"] == "succeeded"
    assert group.start["type"] == "loop_tool_start" and group.end["type"] == "loop_tool"
    assert group.outcome() == "succeeded"
    # Evidence only the lifecycle records hold still finds the call.
    lifecycle_only = await _search(runner._audit, keyword="tool_input_keys")
    assert len(lifecycle_only) == 1
    assert lifecycle_only[0].matched_in == ["result text"]  # only the terminal record has it


async def test_an_agent_call_in_progress_renders_as_started(tmp_path):
    from tests.test_agent_audit_parity import harness, invoke

    runner, proxy, agent = harness(tmp_path)
    await invoke(runner, proxy, agent)
    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    start = next(record for record in records if record.get("type") == "loop_tool_start")
    orphan_dir = tmp_path / "orphan"
    orphan_dir.mkdir()
    logger = _logger(orphan_dir, [start])

    groups = await _search(logger)

    assert len(groups) == 1 and groups[0].call is None and groups[0].outcome() == "started"
    text = await KnowledgeTools._handle_search_audit(SimpleNamespace(audit=logger), {})
    assert "(started, no terminal record)" in text


@pytest.mark.parametrize("limit", [1, 2, 7])
async def test_keeping_only_the_best_matches_changes_no_result(tmp_path, limit):
    # A high-ranked call without a start keeps the scan going to the end.
    _start, orphan_call, orphan_end = _call(1, 5000)
    complete = [record for n in range(2, 400) for record in _call(n, 100 + n)]
    logger = _logger(tmp_path, [*complete, orphan_call, orphan_end])

    limited = await _search(logger, limit=limit)
    everything = await _search(logger, limit=10_000)

    assert [g.canonical for g in limited] == [g.canonical for g in everything[:limit]]
    assert limited[0].call == orphan_call
