"""Drive synthetic audio from Discord admission through real request assembly."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.audio import store
from src.audio.prepare import Prepared
from src.llm.openai_codex import CodexChatClient
from tests.characterization.test_intake_gating import FakeClientUser
from tests.fakes import FakeAttachment, FakeMessage, make_bot, text_response, tool_call_response

ASTRA = "gpt-6.3-astra"
SOL = "gpt-6.2-sol"
PAYLOAD = b"synthetic fixture"
pytestmark = pytest.mark.usefixtures("audio_worker_available")


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(store, "_store", None)
    monkeypatch.setattr(store, "_live_retention", None)
    decoder = AsyncMock(return_value=Prepared(PAYLOAD, "audio/ogg", 0.0, 2.0, 2.0, "unchanged"))
    monkeypatch.setattr("src.audio.prepare.prepare", decoder)
    return decoder


@pytest.mark.parametrize("model", [ASTRA, SOL])
@pytest.mark.parametrize("voice", [False, True])
async def test_one_reply_and_explicit_relisten_only(model, voice, fixture):
    auth = SimpleNamespace(get_account_id=lambda: "fake", is_configured=lambda: True)
    client = CodexChatClient(auth=auth, model=model)
    bot = make_bot(fake_llm=client, config_overrides={
        "openai_codex": {"enabled": True},
        "llm_provider": {"model": model}, "attachments": {"temp_directory": "workspaces"},
    })
    bot._connection.user = FakeClientUser()
    bot.llm_gateway.wire_callbacks()
    wires = []
    listens = []

    async def listener(body):
        if "input_audio" not in json.dumps(body):
            # The ordinary post-tool completion judge receives text only.
            assert "seven, not eleven" not in json.dumps(body)
            return "COMPLETE"
        listens.append(json.loads(json.dumps(body)))
        label = json.loads(body["input"][0]["content"][0]["text"])
        return json.dumps({label["id"]: "Synthetic words: seven, not eleven"})

    async def main(body, **kwargs):
        wires.append(json.loads(json.dumps(body)))
        if len(wires) == 2:
            return tool_call_response(("analyze_audio", {"clip": clip, "question": "Check again"}))
        return text_response("Noted.")

    client._stream_request = listener
    client._stream_tool_request = main
    message = FakeMessage("" if voice else "Describe this.", attachments=[
        FakeAttachment("recording.ogg", PAYLOAD, "audio/ogg; codecs=opus")])
    message.flags = SimpleNamespace(voice=voice)
    await bot.on_message(message)
    assert message.all_delivered_texts() == ["Noted."]
    assert len(wires) == 1 and wires[0]["model"] == model
    assert fixture.await_count == 1
    first = json.dumps(wires[0]["input"])
    assert first.count("[Attachment saved:") == 1 and "-recording.ogg`" in first
    assert ("addressed voice note" in first) == voice
    assert ("data:audio/ogg" in first) == (model == ASTRA)
    assert ("seven, not eleven" in first) == (model == SOL)
    assert len(listens) == int(model == SOL)
    clip = "clip_" + first.split("clip=clip_")[1][:64]
    followup = FakeMessage("Check again.", channel=message.channel, author=message.author)
    await bot.on_message(followup)
    assert followup.all_delivered_texts() == ["Noted."]
    assert "data:audio" not in json.dumps(wires[1])
    assert "seven, not eleven" not in json.dumps(wires[1])
    assert len(wires) == 3 and fixture.await_count == 2
    result = next(row for row in wires[2]["input"] if row["type"] == "function_call_output")
    assert result["call_id"] == "call-1"
    assert ("data:audio/ogg" in json.dumps(result)) == (model == ASTRA)
    assert ("seven, not eleven" in json.dumps(result)) == (model == SOL)
    assert len(listens) == 2 * int(model == SOL)
    assert client.model == model


@pytest.mark.parametrize("model", [ASTRA, SOL])
async def test_three_tool_iterations_keep_current_audio_but_not_next_turn(model, fixture):
    auth = SimpleNamespace(get_account_id=lambda: "fake", is_configured=lambda: True)
    client = CodexChatClient(auth=auth, model=model)
    bot = make_bot(fake_llm=client, config_overrides={
        "openai_codex": {"enabled": True},
        "llm_provider": {"model": model}, "attachments": {"temp_directory": "workspaces"},
    })
    bot._connection.user = FakeClientUser()
    bot.llm_gateway.wire_callbacks()
    requests, listens = [], []

    async def listen(body):
        if not getattr(body, "listening", False):
            assert "audio_url" not in json.dumps(body)
            return "COMPLETE"
        listens.append(body["model"])
        label = json.loads(body["input"][0]["content"][0]["text"])
        return json.dumps({label["id"]: "fixture transcript"})

    async def main(body, **kwargs):
        requests.append(json.loads(json.dumps(body["input"])))
        if len(requests) == 1:
            clip = "clip_" + json.dumps(requests[0]).split("clip=clip_")[1][:64]
            return tool_call_response(("analyze_audio", {"clip": clip, "question": "Compare."}))
        if len(requests) == 2:
            return tool_call_response(("list_tasks", {}), id_prefix="later")
        return text_response("Done.")

    client._stream_request = listen
    client._stream_tool_request = main
    message = FakeMessage("Compare.", attachments=[
        FakeAttachment("recording.ogg", PAYLOAD, "audio/ogg")])
    await bot.on_message(message)
    assert message.all_delivered_texts() == ["Done."]
    assert len(requests) == 3 and fixture.await_count == 2
    first, second, third = requests
    assert first == second[:len(first)] and second == third[:len(second)]
    data_url = "data:audio/ogg;base64," + base64.b64encode(PAYLOAD).decode()
    expected = data_url if model == ASTRA else "fixture transcript"
    assert [json.dumps(r).count(expected) for r in requests] == [1, 2, 2]
    assert expected in json.dumps(next(r["output"] for r in second
                                       if r.get("type") == "function_call_output"))
    assert listens == ([ASTRA, ASTRA] if model == SOL else [])
    if model == SOL:
        assert "audio_url" not in json.dumps(requests)
    rows = bot.sessions.get_history(str(message.channel.id))
    assert all(isinstance(row["content"], str) for row in rows)
    assert "clip=clip_" in rows[0]["content"] and expected not in json.dumps(rows)
    await bot.on_message(FakeMessage("Thanks.", channel=message.channel, author=message.author))
    assert len(requests) == 4 and expected not in json.dumps(requests[-1])
    assert "clip=clip_" in json.dumps(requests[-1]) and fixture.await_count == 2
