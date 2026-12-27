"""Every text type that carries metadata survives copy, deepcopy and pickle.

The context rescue deep-copies an oversized iteration. A ``str`` subclass whose
``__new__`` needs a keyword is rebuilt without it, so one search result in a
long turn used to end the turn with a TypeError instead of a rescue (#917).
"""

from __future__ import annotations

import ast
import copy
import pickle
from pathlib import Path

import pytest

from src.config.persistence import LiteralPassword
from src.discord.channel_state import StopResult
from src.llm.context_compressor import emergency_compress_for_window
from src.llm.types import ChatText
from src.tools.autonomous_loop import LoopIterationResult
from src.tools.command_shell import CommandOutput, CommandUnavailable
from src.tools.execution_outcome import ToolFailure, ToolSuccess
from src.tools.output_delivery import DeliveredOutput, RankedOutput
from src.tools.windows_host.calls import WindowsCall, WindowsRead

INSTANCES = [
    LiteralPassword("literal ${NOT_A_BINDING}"),
    RankedOutput("two hits", matches=("first body", "second body"), recovery_required=False),
    DeliveredOutput("bounded", evidence_digest="abc123"),
    ToolFailure("refused", uncertain_outcome=True),
    ToolSuccess("applied"),
    CommandOutput("partial", shell="/bin/bash", reason="signal", returncode=-9),
    CommandUnavailable("bulkhead full"),
    StopResult("stopped", confirmed=True),
    LoopIterationResult("failed", is_error=True, failure_class="LLMError"),
    ChatText("hi", model="m", input_tokens=3, output_tokens=2, reasoning_tokens=1,
             account_key="acct"),
    WindowsCall("Get-Date", (("run_once", None),), {"text": "Get-Date"}, watch=True),
    WindowsRead("the read's text", 100),
]


def test_every_text_type_in_the_tree_is_covered():
    source = Path(__file__).resolve().parents[1] / "src"
    declared = {
        node.name
        for path in source.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ClassDef)
        and [base.id for base in node.bases if isinstance(base, ast.Name)] == ["str"]
    }
    assert declared == {type(value).__name__ for value in INSTANCES}


@pytest.mark.parametrize("value", INSTANCES, ids=lambda value: type(value).__name__)
@pytest.mark.parametrize("duplicate", [
    copy.copy, copy.deepcopy, lambda value: pickle.loads(pickle.dumps(value)),
], ids=["copy", "deepcopy", "pickle"])
def test_a_copy_keeps_type_text_and_metadata(value, duplicate):
    result = duplicate(value)
    assert type(result) is type(value)
    assert result == value
    assert vars(result) == vars(value)


def _long_turn(extra_tool, extra_result):
    messages = [{"role": "user", "content": "check the logs and our runbook"}]
    for step in range(3):
        used = [("read_file", "one line of a log file\n" * 4000), (extra_tool, extra_result)]
        messages.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"{step}-{i}", "name": name, "input": {}}
            for i, (name, _) in enumerate(used)]})
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"{step}-{i}", "content": text}
            for i, (_, text) in enumerate(used)]})
    return messages


@pytest.mark.parametrize("tool, result", [
    ("list_schedules", "No scheduled tasks."),
    ("search_knowledge", RankedOutput("Found 1 result(s)", matches=("restart the scheduler",))),
    ("search_history", RankedOutput("Found 1 result(s)", matches=("we restarted it",))),
])
def test_a_long_turn_is_rescued_whatever_tool_it_used(tool, result):
    original = _long_turn(tool, result)
    messages, report = emergency_compress_for_window(original, target_chars=60_000)
    assert report["fits"] is True
    kept = [block for message in messages if isinstance(message["content"], list)
            for block in message["content"] if block.get("type") == "tool_result"]
    assert result in [block["content"] for block in kept]
    # The rescue works on a copy: the transcript it was given is unchanged.
    assert original == _long_turn(tool, result)
