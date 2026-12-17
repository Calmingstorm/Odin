"""#829: cross-item consistency in the Codex tool-call stream.

A provider item id names one output position for the whole stream (including an id
learned after an id-less opening item), a call's position holds nothing else, a batch
with no final output list does not run while one of its calls is unfinished, and an
explicit null response status is not an omitted one. Each rejected stream settles
nothing, so no call runs and transport recovery may retry the generation.
"""
from __future__ import annotations

import pytest

from src.llm.openai_codex import CodexStreamError, _completed_payload_allows_empty_final
from tests.test_codex_reliability import FakeResp, _client, _sse

ARGS = '{"host":null,"command":"echo ok"}'


def opened(index, call_id, item_id=None):
    item = {"type": "function_call", "call_id": call_id, "name": "run_command"}
    if item_id is not None:
        item["id"] = item_id
    return {"type": "response.output_item.added", "output_index": index, "item": item}


def finished(index, **fields):
    return {"type": "response.function_call_arguments.done", "output_index": index,
            "arguments": ARGS, **fields}


def done_item(index, call_id, item_id=None):
    item = {"type": "function_call", "call_id": call_id, "name": "run_command",
            "arguments": ARGS}
    if item_id is not None:
        item["id"] = item_id
    return {"type": "response.output_item.done", "output_index": index, "item": item}


def final(*calls):
    return {"type": "response.completed", "response": {"status": "completed", "output": [
        {"type": "function_call", "id": item_id, "call_id": call_id, "name": "run_command",
         "arguments": ARGS} for call_id, item_id in calls
    ]}}


async def read(events):
    return await _client()._read_tool_stream(FakeResp(200, sse_lines=_sse(events)))


async def test_a_well_formed_two_call_batch_still_runs():
    result = await read([
        opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
        opened(1, "b", "fc_b"), finished(1), done_item(1, "b", "fc_b"),
        final(("a", "fc_a"), ("b", "fc_b")),
    ])
    assert [call.id for call in result.tool_calls] == ["a", "b"]


async def test_one_provider_item_id_at_two_positions_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a", "fc_same"), finished(0),
            opened(1, "b", "fc_same"), finished(1),
            {"type": "response.completed", "response": {}},
        ])
    assert caught.value.error_code == "malformed_stream"


async def test_an_item_id_learned_after_an_id_less_opening_is_enforced():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a"),
            {"type": "response.function_call_arguments.delta", "output_index": 0,
             "item_id": "fc_a", "delta": ARGS},
            finished(0, item_id="fc_a"),
            done_item(0, "a", "fc_other"),
            {"type": "response.completed", "response": {}},
        ])
    assert caught.value.error_code == "malformed_stream"


async def test_no_final_list_and_an_unfinished_call_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
            opened(1, "b", "fc_b"),
            {"type": "response.function_call_arguments.delta", "output_index": 1,
             "delta": '{"host":'},
            {"type": "response.completed", "response": {"output": []}},
        ])
    assert caught.value.error_code == "rejected_completion"


async def test_a_message_at_a_calls_position_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
            {"type": "response.output_item.done", "output_index": 0,
             "item": {"type": "message", "id": "msg_1", "content": []}},
            {"type": "response.completed", "response": {}},
        ])
    assert caught.value.error_code == "malformed_stream"


async def test_a_final_list_that_swaps_provider_item_ids_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
            opened(1, "b", "fc_b"), finished(1), done_item(1, "b", "fc_b"),
            final(("a", "fc_b"), ("b", "fc_a")),
        ])
    assert caught.value.error_code == "rejected_completion"


async def test_a_message_done_before_a_call_opens_at_its_position_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            {"type": "response.output_item.done", "output_index": 0,
             "item": {"type": "message", "id": "msg_1", "content": []}},
            opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
            {"type": "response.completed", "response": {}},
        ])
    assert caught.value.error_code == "malformed_stream"


async def test_a_snapshot_only_call_where_a_message_streamed_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            {"type": "response.output_item.added", "output_index": 0,
             "item": {"type": "message", "id": "msg_1", "content": []}},
            {"type": "response.output_item.done", "output_index": 0,
             "item": {"type": "message", "id": "msg_1", "content": []}},
            final(("a", "fc_a")),
        ])
    assert caught.value.error_code == "rejected_completion"


async def test_text_at_a_calls_position_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a", "fc_a"),
            {"type": "response.output_text.delta", "output_index": 0, "delta": "hi"},
            finished(0), done_item(0, "a", "fc_a"),
            {"type": "response.completed", "response": {}},
        ])
    assert caught.value.error_code == "malformed_stream"


async def test_a_message_and_calls_at_their_own_positions_still_run():
    result = await read([
        {"type": "response.output_item.added", "output_index": 0,
         "item": {"type": "message", "id": "msg_1", "content": []}},
        {"type": "response.output_text.delta", "output_index": 0, "delta": "Running it."},
        {"type": "response.output_item.done", "output_index": 0,
         "item": {"type": "message", "id": "msg_1", "content": []}},
        opened(1, "a", "fc_a"), finished(1), done_item(1, "a", "fc_a"),
        {"type": "response.completed", "response": {"status": "completed", "output": [
            {"type": "message", "id": "msg_1", "content": []},
            {"type": "function_call", "id": "fc_a", "call_id": "a", "name": "run_command",
             "arguments": ARGS},
        ]}},
    ])
    assert [call.id for call in result.tool_calls] == ["a"] and result.text == "Running it."


async def test_a_final_list_that_renames_a_streamed_item_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
                    final(("a", "fc_new"))])
    assert caught.value.error_code == "rejected_completion"


async def test_a_final_list_that_renames_an_id_learned_after_opening_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a"),
            {"type": "response.function_call_arguments.delta", "output_index": 0,
             "item_id": "fc_a", "delta": ARGS},
            finished(0), final(("a", "fc_new")),
        ])
    assert caught.value.error_code == "rejected_completion"


async def test_a_final_list_giving_one_id_to_a_call_and_a_message_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
            {"type": "response.completed", "response": {"status": "completed", "output": [
                {"type": "function_call", "id": "fc_a", "call_id": "a", "name": "run_command",
                 "arguments": ARGS},
                {"type": "message", "id": "fc_a", "content": []},
            ]}},
        ])
    assert caught.value.error_code == "rejected_completion"


@pytest.mark.parametrize("frame", [
    {"type": "response.output_text.delta", "output_index": 0, "item_id": "fc_b", "delta": "x"},
    {"type": "response.content_part.added", "output_index": 0, "item_id": "fc_b",
     "part": {"type": "output_text", "text": ""}},
])
async def test_a_frame_using_another_items_provider_id_runs_nothing(frame):
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(1, "b", "fc_b"), finished(1), done_item(1, "b", "fc_b"),
            frame, {"type": "response.completed", "response": {}},
        ])
    assert caught.value.error_code == "malformed_stream"


async def test_reasoning_at_a_calls_position_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
            {"type": "response.reasoning_summary_text.delta", "output_index": 0, "delta": "x"},
            {"type": "response.completed", "response": {}},
        ])
    assert caught.value.error_code == "malformed_stream"


async def test_reasoning_message_and_call_at_their_own_positions_still_run():
    result = await read([
        {"type": "response.output_item.added", "output_index": 0,
         "item": {"type": "reasoning", "id": "rs_1"}},
        {"type": "response.reasoning_summary_text.delta", "output_index": 0,
         "item_id": "rs_1", "delta": "thinking"},
        {"type": "response.output_item.done", "output_index": 0,
         "item": {"type": "reasoning", "id": "rs_1"}},
        opened(1, "a", "fc_a"), finished(1, item_id="fc_a"), done_item(1, "a", "fc_a"),
        {"type": "response.completed", "response": {"status": "completed", "output": [
            {"type": "reasoning", "id": "rs_1"},
            {"type": "function_call", "id": "fc_a", "call_id": "a", "name": "run_command",
             "arguments": ARGS},
        ]}},
    ])
    assert [call.id for call in result.tool_calls] == ["a"]


@pytest.mark.parametrize("frame", [
    {"type": "response.output_text.delta", "item_id": "fc_a", "delta": "x"},
    {"type": "response.content_part.added", "item_id": "fc_a",
     "part": {"type": "output_text", "text": ""}},
    {"type": "response.reasoning_summary_text.delta", "item_id": "fc_a", "delta": "x"},
    {"type": "response.refusal.delta", "item_id": "fc_a", "delta": ""},
])
@pytest.mark.parametrize("before_call", [True, False])
async def test_an_unindexed_frame_naming_a_calls_id_runs_nothing(frame, before_call):
    call = [opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a")]
    events = [frame, *call] if before_call else [*call, frame]
    with pytest.raises(CodexStreamError) as caught:
        await read([*events, {"type": "response.completed", "response": {}}])
    assert caught.value.error_code == "malformed_stream"


async def test_a_snapshot_call_reusing_an_unindexed_messages_id_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            {"type": "response.output_item.done",
             "item": {"type": "message", "id": "fc_a", "content": []}},
            final(("a", "fc_a")),
        ])
    assert caught.value.error_code == "rejected_completion"


async def test_a_final_list_may_leave_out_a_streamed_message():
    # Streamed calls must be listed; items the stream already delivered need not be.
    result = await read([
        opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
        {"type": "response.output_item.added", "output_index": 1,
         "item": {"type": "message", "id": "msg_1", "content": []}},
        {"type": "response.output_text.delta", "output_index": 1, "delta": "Done."},
        {"type": "response.output_item.done", "output_index": 1,
         "item": {"type": "message", "id": "msg_1", "content": []}},
        final(("a", "fc_a")),
    ])
    assert [call.id for call in result.tool_calls] == ["a"] and result.text == "Done."


async def test_a_final_list_may_leave_out_a_calls_id():
    result = await read([
        opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
        {"type": "response.completed", "response": {"status": "completed", "output": [
            {"type": "function_call", "call_id": "a", "name": "run_command",
             "arguments": ARGS},
        ]}},
    ])
    assert [call.id for call in result.tool_calls] == ["a"]


async def test_a_message_naming_a_calls_id_only_at_top_level_runs_nothing():
    with pytest.raises(CodexStreamError):
        await read([
            {"type": "response.output_item.done", "item_id": "fc_a",
             "item": {"type": "message", "content": []}},
            final(("a", "fc_a")),
        ])


async def test_a_frame_naming_two_different_items_runs_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
            {"type": "response.output_item.done", "output_index": 1, "item_id": "fc_a",
             "item": {"type": "message", "id": "msg_1", "content": []}},
            {"type": "response.completed", "response": {}},
        ])
    assert caught.value.error_code == "malformed_stream"


@pytest.mark.parametrize("frame", [
    {"type": "response.function_call_arguments.delta", "output_index": 0,
     "item": {"id": "fc_b"}, "delta": ARGS},
    {"type": "response.function_call_arguments.done", "output_index": 0,
     "item": {"id": "fc_b"}, "arguments": ARGS},
])
async def test_an_argument_frame_naming_another_item_by_its_nested_id_runs_nothing(frame):
    events = [opened(0, "a", "fc_a"), frame]
    if frame["type"].endswith("delta"):
        events.append(finished(0))
    with pytest.raises(CodexStreamError) as caught:
        await read([*events, {"type": "response.completed", "response": {}}])
    assert caught.value.error_code == "malformed_stream"


async def test_a_nested_id_learned_on_arguments_done_is_checked_against_the_list():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a"),
            {"type": "response.function_call_arguments.done", "output_index": 0,
             "item": {"id": "fc_b"}, "arguments": ARGS},
            final(("a", "fc_a")),
        ])
    assert caught.value.error_code == "rejected_completion"


async def test_a_calls_arguments_naming_the_next_calls_id_run_nothing():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a", "fc_a"),
            {"type": "response.function_call_arguments.done", "output_index": 0,
             "item": {"id": "fc_b"}, "arguments": ARGS},
            opened(1, "b", "fc_b"), finished(1), done_item(1, "b", "fc_b"),
            {"type": "response.completed", "response": {}},
        ])
    assert caught.value.error_code == "malformed_stream"


async def test_a_text_frame_carrying_a_call_item_still_claims_its_position():
    with pytest.raises(CodexStreamError) as caught:
        await read([
            opened(0, "a", "fc_a"), finished(0), done_item(0, "a", "fc_a"),
            {"type": "response.output_text.delta", "output_index": 0, "delta": "x",
             "item": {"type": "function_call", "id": "fc_a"}},
            {"type": "response.completed", "response": {}},
        ])
    assert caught.value.error_code == "malformed_stream"


def test_an_explicit_null_response_status_is_not_a_settled_empty_final():
    assert _completed_payload_allows_empty_final({"output": []}) is True
    assert _completed_payload_allows_empty_final({"status": "completed", "output": []}) is True
    assert _completed_payload_allows_empty_final({"status": None, "output": []}) is False
