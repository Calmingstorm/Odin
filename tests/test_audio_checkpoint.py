"""Private active-turn audio checkpoint and scoped resume pins."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import src.audio.checkpoint as checkpoint
from src.audio import AudioEvidence
from src.audio.prepare import Prepared
from src.discord.response_guards import StuckLoopTracker
from src.discord.turn_resume import TurnResumeManager
from src.tools.output_authorization import request_tool_scope
from src.turn_state import TurnStateStore, TurnStatus
from src.turn_state.codec import compute_content_digest, restore_field_values, snapshot_chat_turn
from src.turn_state.store import TurnKey
from tests.test_turn_checkpoint_codec import _full_turn

PCM = b"synthetic-private-audio"
CLIP = "clip_" + "a" * 64
DIGEST = hashlib.sha256(PCM).hexdigest()
NOTE = "the listener's private notes"


def audio(*, clip=CLIP, owner="u1", observation="", delivered=False):
    return AudioEvidence(
        Prepared(data=PCM, media_type="audio/wav", start_s=1.0, end_s=2.5,
                 total_s=4.0, conversion="trim"),
        "[Prepared range 1.0–2.5s]", question="What changed?", voice=True, owner=owner,
        fingerprint="b" * 64, clip=clip, sha256=DIGEST, delivered=delivered,
        observation=observation,
    )


def user(item):
    return {"role": "user", "content": [{"type": "audio", "audio": item, "text": item.receipt}]}


def tool_pair(*items):
    return [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "c", "name": "analyze_audio",
                                           "input": {"url": "https://example.com/private.wav"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c",
                                      "content": "ordinary receipt", "audio_blocks": items}]},
    ]


def snapshot(messages, *, start=0, credential=""):
    return json.loads(json.dumps(checkpoint.snapshot_messages(
        messages, owner="u1", start=start, credential=credential,
    )))


async def restore(messages, *, start=0, credential="", allowed=lambda _tool: True):
    await checkpoint.restore_messages(
        messages, start=start, owner="u1", channel="c1", credential=credential, allowed=allowed,
    )


@pytest.fixture
def backends(monkeypatch):
    read = Mock(return_value=(PCM, "clip.wav", "audio/wav"))
    authorize = Mock()
    prep = AsyncMock(side_effect=lambda *_a, **_kw: audio())
    monkeypatch.setattr(checkpoint.store, "read_clip", read)
    monkeypatch.setattr(checkpoint.store, "authorize_clip", authorize)
    monkeypatch.setattr(checkpoint, "evidence", prep)
    return read, authorize, prep


def test_codec_private_sidecar_no_bytes_or_trajectory_observation():
    turn = _full_turn()
    upload = audio(observation=NOTE, delivered=True)
    turn.messages = [user(upload), user(upload), *tool_pair(upload)]
    turn._boundary_request_start = 1
    turn._trajectory.history = [user(upload)]
    turn.pending_image_blocks = []
    no_blob = Mock(side_effect=AssertionError("audio may not be put in blob storage"))
    payload = snapshot_chat_turn(turn, store_blob=no_blob, generation_seq=3)
    serialized = json.dumps(payload)
    assert serialized.count(NOTE) == 2
    assert PCM.decode() not in serialized and '"prepared"' not in serialized
    assert "https://example.com/private.wav" not in serialized
    assert NOTE not in json.dumps(payload["fields"]["_trajectory"])
    fields = restore_field_values(
        json.loads(serialized), load_blob=no_blob, stuck_tracker_cls=StuckLoopTracker,
    )
    assert NOTE not in json.dumps(fields["messages"])
    assert checkpoint.FIELD not in json.dumps(fields["messages"])
    assert "Audio gap" in fields["messages"][1]["content"][0]["text"]
    assert fields["messages"][-1]["content"][0]["tool_use_id"] == "c"
    assert "Audio gap" in fields["messages"][-1]["content"][0]["content"]
    no_blob.assert_not_called()


def test_malformed_private_sidecar_cannot_request_a_blob_read():
    turn = _full_turn()
    turn.messages = [user(audio())]
    turn.pending_image_blocks = []
    payload = snapshot_chat_turn(turn, store_blob=Mock(), generation_seq=3)
    payload["fields"]["messages"][0]["content"][0][checkpoint.FIELD] = {
        "type": "image", "source": {"type": "blob_ref", "ref": "must-not-load"},
    }
    no_blob = Mock(side_effect=AssertionError("sidecars do not authorize blob reads"))
    fields = restore_field_values(payload, load_blob=no_blob, stuck_tracker_cls=StuckLoopTracker)
    assert "Audio gap" in fields["messages"][0]["content"][0]["text"]
    no_blob.assert_not_called()


async def test_pending_upload_resumes_with_exact_selection_and_scope(backends):
    read, authorize, prep = backends
    original = audio()
    messages = snapshot([user(original)], credential="scope")
    await restore(messages, credential="scope")
    assert messages[0]["content"][0]["type"] == "audio"
    got = messages[0]["content"][0]["audio"]
    assert got == original and got.prepared.data == PCM and not got.delivered
    read.assert_called_once_with(CLIP, user_id="u1", channel_id="c1", credential="scope")
    prep.assert_awaited_once_with(
        PCM, filename="clip.wav", media_type="audio/wav", voice=True, question="What changed?",
        start_s=1.0, end_s=2.5, expected_sha256=DIGEST, clip=CLIP, owner="u1", extract_audio=False,
    )
    authorize.assert_not_called()


@pytest.mark.parametrize("delivered", [True, False])
async def test_listener_text_only_restored_with_live_clip_authority(backends, delivered):
    read, authorize, prep = backends
    note = "a" * 48000
    messages = snapshot(tool_pair(audio(observation=note, delivered=delivered)))
    permitted = Mock(return_value=True)
    await restore(messages, allowed=permitted)
    block = messages[-1]["content"][0]
    assert block["tool_use_id"] == "c" and block["content"] == "ordinary receipt"
    (got,) = block["audio_blocks"]
    assert got.observation == note and got.prepared.data == b"" and got.delivered is delivered
    assert note not in json.dumps(messages)
    assert all(call.args == ("analyze_audio",) for call in permitted.call_args_list)
    authorize.assert_called_once_with(
        CLIP, user_id="u1", channel_id="c1", credential="", expected_sha256=DIGEST,
    )
    read.assert_not_called()
    prep.assert_not_awaited()


@pytest.mark.parametrize("case", ["native", "in_flight", "no_clip", "scope", "policy", "past",
                                  "owner", "invalid", "unpaired", "external_notes"])
async def test_no_bytes_read_on_missing_or_unusable_evidence(backends, case):
    read, authorize, prep = backends
    item = audio()
    source = [user(item)]
    credential = ""
    permit = True
    start = 0
    if case == "native":
        item.delivered = True
    elif case == "in_flight":
        item.in_flight = True
    elif case == "no_clip":
        item["clip"] = ""
    elif case == "scope":
        credential = "other"
    elif case == "policy":
        permit = False
    elif case == "past":
        start = 1
    elif case == "owner":
        item.owner = "u2"
    elif case == "invalid":
        item["start_s"] = True
    elif case == "unpaired":
        source = tool_pair(item)[1:]
    else:
        item["clip"] = ""
        item.observation = NOTE
        source = tool_pair(item)
    messages = snapshot(source)
    await restore(messages, credential=credential, start=start, allowed=lambda _tool: permit)
    assert "Audio gap" in json.dumps(messages)
    if case == "native":
        assert "heard earlier; audio no longer attached" in json.dumps(messages)
    assert NOTE not in json.dumps(messages)
    assert checkpoint.FIELD not in json.dumps(messages)
    read.assert_not_called()
    authorize.assert_not_called()
    prep.assert_not_awaited()


@pytest.mark.parametrize(
    "failure", ["missing", "clip_revoked", "mismatch", "prepare", "policy_flip"],
)
async def test_mixed_tool_results_keep_pairing_and_label_gap(backends, failure):
    read, authorize, prep = backends
    item = audio(observation=NOTE, delivered=True) if failure == "clip_revoked" else audio()
    messages = snapshot(tool_pair(item, audio(clip="")))
    permitted = Mock(return_value=True)
    if failure == "missing":
        read.side_effect = ValueError("expired or missing")
    elif failure == "clip_revoked":
        authorize.side_effect = ValueError("expired or missing")
    elif failure == "mismatch":
        prep.side_effect = lambda *_a, **_kw: AudioEvidence(
            item.prepared, item.receipt, owner="u1", fingerprint="c" * 64, clip=CLIP,
            sha256=DIGEST,
        )
    elif failure == "prepare":
        prep.side_effect = ValueError("hash mismatch")
    else:
        permitted.side_effect = [True, False, True]
    await restore(messages, allowed=permitted)
    block = messages[-1]["content"][0]
    assert block["content"].startswith("ordinary receipt\n")
    assert block["content"].count("Audio gap") == 2
    assert "audio_blocks" not in block and block["tool_use_id"] == "c"
    if failure in {"clip_revoked", "policy_flip"}:
        prep.assert_not_awaited()


def test_interrupted_audio_tool_repaired_without_reexecution_instruction():
    messages = tool_pair(audio())[:1]
    TurnResumeManager._repair_unmatched_tool_use(messages, [], generation_seq=2)
    repaired = messages[-1]["content"][0]
    assert repaired["type"] == "tool_result" and repaired["tool_use_id"] == "c"
    assert "Audio gap" in repaired["content"] and "Do not rerun" in repaired["content"]


@pytest.mark.parametrize("deny", [None, "provider", "user", "channel", "tool", "tool_scope"])
@pytest.mark.usefixtures("audio_worker_available")
async def test_real_resume_reauthorizes_before_reading_scoped_original(tmp_path, monkeypatch, deny):
    monkeypatch.setattr(checkpoint.store, "_store", None)
    checkpoint.store.configure_audio_store(tmp_path)
    clip = checkpoint.store.store_clip(
        PCM, filename="clip.wav", media_type="audio/wav", user_id="u1", channel_id="c1",
        credential="", message_id="m1", index=0,
    )
    item = audio(clip=clip)
    prep = AsyncMock(side_effect=lambda *_a, **_kw: audio(clip=clip))
    monkeypatch.setattr(checkpoint, "evidence", prep)
    read = Mock(wraps=checkpoint.store.read_clip)
    monkeypatch.setattr(checkpoint.store, "read_clip", read)

    turn = _full_turn()
    turn.messages = tool_pair(item)
    turn.pending_image_blocks = []
    with_store = TurnStateStore(tmp_path / "turn-state" / "turns.sqlite3")
    key = TurnKey("discord", "c1", "m1")
    original = SimpleNamespace(
        content="analyze the clip", author=SimpleNamespace(id="u1"),
        channel=SimpleNamespace(id="c1"),
    )
    lease, _ = with_store.admit_turn_sync(
        key, guild_id=None, user_id="u1", content_digest=compute_content_digest(original.content),
        code_version=None, prompt_policy_hash=None, tool_catalog_hash=None, session_snapshot=None,
    )
    assert lease is not None
    with_store.suspend_sync(lease, snapshot_chat_turn(
        turn, store_blob=with_store.store_blob_sync, generation_seq=3,
    ))
    config = SimpleNamespace(
        discord=SimpleNamespace(
            allowed_users=["other"] if deny == "user" else [],
            channels={"other": object()} if deny == "channel" else {},
        ),
        tools=SimpleNamespace(enabled=deny != "tool"),
    )
    manager = TurnResumeManager(
        store=with_store,
        tool_loop=SimpleNamespace(
            _stuck_loop_tracker_cls=StuckLoopTracker,
            _prompt_builder=SimpleNamespace(has_learned_provenance=lambda _: True),
        ),
        llm_gateway=SimpleNamespace(active_client=SimpleNamespace(
            provider_name="compat" if deny == "provider" else "codex",
        )),
        channel_state=SimpleNamespace(cancel_events={}), sessions=None, delivery=None,
        permissions=SimpleNamespace(filter_tools=lambda _uid, tools: tools),
        tool_catalog=SimpleNamespace(merged_definitions=lambda: [{"name": "analyze_audio"}]),
        get_config=lambda: config, fetch_message=AsyncMock(return_value=original),
    )
    row = with_store.load_resumable_sync(key)
    assert row is not None and with_store.turn_status_sync(key) == TurnStatus.SUSPENDED
    scope = request_tool_scope.set(set() if deny == "tool_scope" else None)
    try:
        rebuilt, _, reason = await manager._validate_and_rebuild(key, row)
    finally:
        request_tool_scope.reset(scope)
        with_store.close()
    assert reason is None and rebuilt is not None
    block = rebuilt.messages[-1]["content"][0]
    assert block["type"] == "tool_result" and block["tool_use_id"] == "c"
    if deny is None:
        assert block["audio_blocks"][0].prepared.data == PCM
        read.assert_called_once_with(clip, user_id="u1", channel_id="c1", credential="")
        prep.assert_awaited_once()
    else:
        assert "Audio gap" in block["content"] and "audio_blocks" not in block
        read.assert_not_called()
        prep.assert_not_awaited()
