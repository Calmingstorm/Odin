"""#893: the times the model reads about past work all say which zone they are in.

search_history and Recent Actions printed the host's local time and search_audit
UTC, none of them saying so. The host here is set to a zone that is neither UTC
nor the configured one, as a container or a cloud server often is.
"""

from __future__ import annotations

import os
import re
import time

import pytest

from src.discord.channel_state import ChannelStateRegistry
from src.discord.native_tools.knowledge import KnowledgeTools

MOMENT = 1_792_400_000  # 2026-10-19 08:53:20 UTC


@pytest.fixture(autouse=True)
def host_in_tokyo():
    before = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Tokyo"
    time.tzset()
    yield
    if before is None:
        del os.environ["TZ"]
    else:
        os.environ["TZ"] = before
    time.tzset()


class _Sessions:
    async def search_history(self, query, limit, **_kwargs):
        return [{"timestamp": MOMENT, "type": "user", "channel_id": "42",
                 "channel_name": "ops", "content": "restart the ingest worker " + "x" * 300}]


class _Audit:
    def __init__(self, *entries):
        self.entries = entries

    async def iter_entries_newest_first(self):
        for entry in self.entries:
            yield entry


def _tools(*entries):
    return KnowledgeTools(sessions=_Sessions(), get_knowledge_store=lambda: None,
                          embedder=None, audit=_Audit(*entries))


async def test_search_history():
    result = await _tools()._handle_search_history({"query": "ingest"})
    assert "\n[2026-10-19 08:53 UTC] [ops (id: 42)] (user): restart" in result
    # The full matches are read page by page, without the header line.
    assert result.matches[0].startswith("[2026-10-19 08:53 UTC] [ops (id: 42)]")


async def test_search_audit():
    stamp = "2026-10-19T08:53:20.123456+00:00"
    result = await _tools(
        {"timestamp": stamp, "tool_name": "run_command", "user_name": "sam", "approved": True,
         "result_summary": "ok", "execution_time_ms": 90},
        {"timestamp": stamp, "type": "web_action", "method": "PUT", "path": "/api/config",
         "status": 200},
    )._handle_search_audit({})
    assert "[2026-10-19T08:53:20 UTC] **run_command** by sam" in result
    assert "[2026-10-19T08:53:20 UTC] **web_action** PUT /api/config" in result


async def test_a_record_without_a_time():
    result = await _tools({"tool_name": "run_command", "user_name": "sam"})._handle_search_audit({})
    assert "[?] **event** run_command by sam" in result


def test_recent_actions():
    state = ChannelStateRegistry()
    state.track_action("run_command", {"command": "uptime"}, "ok", 90, "42")
    entry = state.recent_entries("42")[0]
    shown = re.match(r"- \[(\d\d:\d\d) UTC\] `run_command`\(command=uptime\) → OK \(90ms\)", entry)
    minute = time.gmtime(time.time() - 60), time.gmtime()
    assert shown and shown.group(1) in {time.strftime("%H:%M", t) for t in minute}
