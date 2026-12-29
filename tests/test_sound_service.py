"""Ordering sound and keeping the clips: what is sent, what is refused before an order, and that
a clip which was ordered is never lost or ordered twice."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.tools.execution_outcome import OrderEvidence, order_evidence
from src.tools.sound import (
    ClipLibrary,
    Order,
    SoundError,
    SoundStudio,
    file_name,
    library,
    service,
    sweep_clips,
)
from src.tools.sound.files import read_wav
from src.tools.sound.library import Clip
from src.tools.sound.voices import Voice, find_voices
from tests.fakes.sound import FakeSound


def config(*, codex: bool = True) -> SimpleNamespace:
    return SimpleNamespace(openai_codex=SimpleNamespace(enabled=codex))


@pytest.fixture
def openai() -> FakeSound:
    return FakeSound()


@pytest.fixture
def studio(openai, tmp_path, monkeypatch) -> SoundStudio:
    monkeypatch.setattr(service, "_POLL_SECONDS", 0.0)
    (tmp_path / "work").mkdir()
    return SoundStudio(backend=openai, library=ClipLibrary(tmp_path / "data"),
                       get_config=lambda: config(), get_workspace=lambda: str(tmp_path / "work"))


def order(**fields) -> Order:
    return Order.read({"description": "Soft rain", "seconds": 2, **fields})


async def test_a_music_order_and_what_is_kept(studio, openai, tmp_path):
    clip = await studio.make(Order.read({
        "description": " Warm marimba groove, relaxed ", "seconds": 2.04, "genres": ["folk", ""],
        "instruments": "marimba", "keywords": list("abcdefg"), "language": "English",
        "sections": [{"description": "intro\r\nsoft", "start": 0, "end": 1, "label": "[In]\n"},
                     {"description": "rest", "start": 1, "end": 2, "label": None}],
        "seed": 7, "guidance": 2.5}))
    assert openai.asked == [("generate_audio", {
        "seconds": 2.0,
        "caption": {"description": "Warm marimba groove, relaxed", "genres": ["folk"],
                    "instruments": ["marimba"], "keywords": list("abcde"), "language": "English"},
        "sections": [{"description": "intro\nsoft", "start": 0.0, "end": 1.0, "label": "In"},
                     {"description": "rest", "start": 1.0, "end": 2.0}],
        "seed": 7, "sampling": {"audio_guidance": 2.5}}, None)]
    path = Path(clip.path)
    assert path == tmp_path / "work" / "sound" / f"warm-marimba-groove-relaxed-{clip.id}.wav"
    assert read_wav(path.read_bytes()).seconds == clip.seconds == 2.0
    assert clip.gain > 10 and not clip.speech and clip.account == "one"
    assert await studio.clips() == [clip]


def test_fields_a_model_fills_with_nothing_are_not_given():
    blank = Order.read({
        "description": "x", "seconds": "3", "script": " ", "voice": None, "continue_clip": "",
        "post": None, "sections": [], "genres": [""], "instruments": [], "keywords": None,
        "language": "", "seed": 0, "guidance": 0})
    assert blank == Order("x", 3.0)
    assert blank.arguments() == {"seconds": 3.0, "caption": {"description": "x"}}
    assert Order.read({"description": "x", "seconds": 3, "sections": "none"}) == Order("x", 3.0)


@pytest.mark.parametrize(("fields", "reason"), [
    ({"description": " "}, "description"),
    ({"seconds": None}, "seconds"), ({"seconds": True}, "seconds"), ({"seconds": 0.04}, "seconds"),
    ({"seconds": 180.1}, "seconds"), ({"seconds": "nan"}, "seconds"),
    ({"sections": [{"description": "x", "start": 2, "end": 1}]}, "section"),
    ({"sections": [{"description": "x"}]}, "section"),
])
def test_an_order_that_cannot_be_read_says_what_is_missing(fields, reason):
    with pytest.raises(SoundError, match=reason):
        order(**fields)


async def test_speech_needs_a_voice_and_a_voice_needs_words(studio, openai):
    with pytest.raises(SoundError, match="Speech needs a voice.*Nothing was ordered"):
        await studio.make(order(script="Hello."))
    with pytest.raises(SoundError, match="words to speak"):
        await studio.make(order(voice="voice_vc_old"))
    assert openai.asked == []


async def test_speech_is_ordered_with_times_so_it_can_be_continued(studio, openai):
    clip = await studio.make(order(script="Hello\r\nthere.", voice="voice_vc_old"))
    function, arguments, login = openai.asked[0]
    assert (function, login) == ("extend_audio", None)
    assert arguments["voice_id"] == "voice_vc_old"
    assert arguments["transcript"] == [{"text": "Hello\nthere.", "start": 0.0, "end": 2.0}]
    assert clip.speech and clip.voice == "voice_vc_old"


async def test_a_clip_is_continued_by_its_own_login_and_keeps_its_sound(studio, openai):
    openai.logins = ("two", "one")  # the login that serves chat now
    first = await studio.make(order())
    openai.logins = ("one", "two")
    second = await studio.make(order(description="It fades", seconds=1, continue_clip=first.id))
    third = await studio.make(order(description="End", seconds=1.5, continue_clip=second.id))
    assert [(name, login) for name, _, login in openai.asked[1:]] == [
        ("get_audio_result", "two"), ("extend_audio", "two")] * 2
    assert openai.asked[-2][1] == {"task_id": second.tasks[-1]}
    state = openai.asked[-1][1]["source_state"]
    assert state["file_id"] == f"{second.tasks[-1]}.dat"
    assert state["download_url"].startswith("https://x/")
    assert state["mime_type"] == "application/octet-stream"
    assert "voice_id" not in openai.asked[-1][1]
    assert (first.seconds, second.seconds, third.seconds) == (2.0, 3.0, 4.5)
    assert third.tasks == (*second.tasks, third.tasks[-1]) and len(third.tasks) == 3
    parts = [read_wav(Path(clip.path).read_bytes()).pcm for clip in (first, second, third)]
    assert parts[1].startswith(parts[0]) and parts[2].startswith(parts[1])
    assert len(openai.fetched) == 3  # the earlier parts came from our own copy


async def test_a_changed_copy_is_fetched_again_before_it_is_continued(studio, openai):
    first = await studio.make(order())
    second = await studio.make(order(continue_clip=first.id))
    good = Path(second.path).read_bytes()
    Path(second.path).write_bytes(b"edited by hand")
    third = await studio.make(order(continue_clip=second.id))
    assert third.seconds == 6.0
    assert Path(third.path).read_bytes()[44:].startswith(good[44:])
    assert Path(second.path).read_bytes() == b"edited by hand"  # never written over here
    # Asking for the clip itself brings it back.
    assert await studio.clip(second.id) == second and Path(second.path).read_bytes() == good


@pytest.mark.parametrize(("fields", "reason"), [
    ({"continue_clip": "snd_none"}, "no clip 'snd_none'"),
    ({"seconds": 180}, "at most 178.0 can be added"),
    ({}, "give the words of the new part"),
    ({"script": "More.", "voice": "voice_vc_young"}, "keeps the voice it has"),
])
async def test_what_cannot_be_continued_is_refused_before_an_order(studio, openai, fields, reason):
    clip = await studio.make(order(script="Hello.", voice="voice_vc_old"))
    asked = len(openai.asked)
    with pytest.raises(SoundError, match=reason):
        await studio.make(order(**{"continue_clip": clip.id, **fields}))
    assert len(openai.asked) == asked


async def test_the_clips_own_voice_may_be_named_and_speech_may_join_music(studio, openai):
    spoken = await studio.make(order(script="Hello.", voice="voice_vc_old"))
    more = await studio.make(order(script="More.", voice="voice_vc_old", continue_clip=spoken.id))
    assert more.voice == "voice_vc_old" and "voice_id" not in openai.orders()[-1]
    music = await studio.make(order())
    joined = await studio.make(order(script="Now words.", continue_clip=music.id))
    assert joined.speech and not joined.voice


async def test_a_clip_can_be_continued_to_exactly_three_minutes(studio):
    clip = await studio.make(order(seconds=179.7))
    assert (await studio.make(order(seconds=0.3, continue_clip=clip.id))).seconds == 180.0


async def test_a_slow_clip_is_waited_for(studio, openai):
    openai.slow = 3
    clip = await studio.make(order())
    assert clip.ready and [name for name, _, _ in openai.asked] == [
        "generate_audio", *["get_audio_result"] * 3]


async def test_a_clip_that_takes_too_long_is_kept_and_fetched_later(studio, openai, monkeypatch):
    openai.slow = 3
    monkeypatch.setattr(service, "_WAIT_SECONDS", -1.0)
    clip = await studio.make(order())
    assert not clip.ready and [item.id for item in await studio.clips()] == [clip.id]
    with pytest.raises(SoundError, match="still being made. Nothing was ordered"):
        await studio.make(order(continue_clip=clip.id))
    openai.slow = 0
    assert (await studio.clip(clip.id)).seconds == 2.0
    assert len(openai.orders()) == 1


async def test_an_expired_link_is_renewed_once(studio, openai):
    openai.fail["fetch"] = [SoundError("The audio could not be fetched (HTTP 403).")]
    assert (await studio.make(order())).ready
    assert len(set(openai.fetched)) == 2 and len(openai.orders()) == 1


async def test_a_clip_that_cannot_be_fetched_is_not_lost(studio, openai):
    openai.fail["fetch"] = [SoundError("The audio could not be fetched (HTTP 500).")] * 2
    lost = r"HTTP 500.*Clip snd_\w+ could not be fetched. It is ordered: try audio_library"
    with pytest.raises(SoundError, match=lost) as caught:
        await studio.make(order())
    [clip] = await studio.clips()
    assert clip.id in str(caught.value) and not clip.ready
    assert (await studio.clip(clip.id)).ready and len(openai.orders()) == 1


async def test_an_order_that_fails_later_can_be_ordered_again(studio, openai):
    """The service took the order and then says no: get_clip must not forbid a new one."""
    refusal = SoundError("OpenAI Sound refused: unavailable.", category="internal")
    openai.slow, openai.fail["get_audio_result"] = 1, [refusal] * 3
    with pytest.raises(SoundError, match="could not be fetched. It is ordered: try .* before"):
        await studio.make(order())
    [clip] = await studio.clips()
    with pytest.raises(SoundError) as caught:
        await studio.clip(clip.id)
    assert str(caught.value) == (
        f"OpenAI Sound refused: unavailable. Clip {clip.id} could not be fetched.")
    with pytest.raises(SoundError, match="could not be fetched. Nothing was ordered.$"):
        await studio.make(order(continue_clip=clip.id))
    assert (await studio.make(order())).ready and len(openai.orders()) == 2


@pytest.mark.parametrize("spoil", [Path.unlink, lambda path: path.write_bytes(b"edited")],
                         ids=["deleted", "edited"])
async def test_what_is_at_the_clips_path_is_not_taken_for_the_clip(
    studio, openai, monkeypatch, spoil,
):
    clip = await studio.make(order())
    original = Path(clip.path).read_bytes()
    spoil(Path(clip.path))
    openai.slow = 1
    with monkeypatch.context() as patch:
        patch.setattr(service, "_WAIT_SECONDS", -1.0)
        assert not (await studio.clip(clip.id)).ready
    assert (await studio.clip(clip.id)).ready and Path(clip.path).read_bytes() == original
    assert len(openai.orders()) == 1


async def test_a_clip_the_service_no_longer_has(studio, openai):
    clip = await studio.make(order())
    openai.audio.clear()
    assert await studio.clip(clip.id) == clip  # our copy is enough
    with pytest.raises(SoundError, match="not found. Nothing was ordered.$"):
        await studio.make(order(continue_clip=clip.id))
    Path(clip.path).write_bytes(b"edited")
    with pytest.raises(SoundError, match=f"not found. Clip {clip.id} could not be fetched.$"):
        await studio.clip(clip.id)
    assert len(openai.orders()) == 1


async def test_a_full_disk_names_the_clip(studio, openai, monkeypatch):
    def full(*_args):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(service, "write_wav", full)
        unsaved = r"snd_\w+ could not be saved here \(No.* It is ordered"
        with pytest.raises(SoundError, match=unsaved):
            await studio.make(order())
    [clip] = await studio.clips()
    assert (await studio.clip(clip.id)).ready


async def test_an_answer_that_is_no_audio_names_the_clip(studio, openai, monkeypatch):
    monkeypatch.setattr("tests.fakes.sound.wav", lambda *_: b"<html>")
    with pytest.raises(SoundError, match=r"cannot be read \(not a WAV file\).*snd_"):
        await studio.make(order())


async def test_a_lost_connection_is_told_and_the_order_is_not_repeated(studio, openai):
    openai.fail["generate_audio"] = [SoundError("The connection to OpenAI Sound was lost.",
                                                sent=True)]
    with pytest.raises(SoundError, match="may have been made, but it cannot be fetched") as lost:
        await studio.make(order())
    assert lost.value.sent and len(openai.orders()) == 1 and await studio.clips() == []


async def test_without_a_working_list_nothing_is_ordered(studio, openai, tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "clips.sqlite3").write_bytes(b"this is no database " * 100)
    for fields in ({}, {"script": "Hello.", "voice": "voice_vc_old"},
                   {"continue_clip": "snd_abcdef"}):
        with pytest.raises(SoundError, match="list cannot be used .*, so nothing was done"):
            await studio.make(order(**fields))
    assert openai.asked == []


async def test_a_clip_never_takes_the_place_of_another(studio, openai, monkeypatch):
    first = await studio.make(order())
    monkeypatch.setattr(service, "new_id", lambda: first.id)
    with pytest.raises(SoundError, match="so nothing was done"):
        await studio.make(order(description="Something else"))
    assert await studio.clip(first.id) == first and len(openai.orders()) == 1


async def test_a_list_that_breaks_after_the_order_does_not_cost_the_clip(
    studio, openai, monkeypatch,
):
    def broken(*_args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(studio._library, "save", broken)
    monkeypatch.setattr(studio._library, "own_voices", broken)
    clip = await studio.make(order())
    assert clip.ready and Path(clip.path).is_file() and len(openai.orders()) == 1
    assert await studio.save_voice("A calm man.", "Good evening.") == "voice_own_1"


@pytest.mark.parametrize("waits, seconds", [(2, 0.0), (0, 2.0)], ids=["still being made", "done"])
async def test_a_clip_ordered_while_the_list_was_busy_is_in_it_afterwards(
    studio, openai, monkeypatch, waits, seconds,
):
    first = await studio.make(order())
    monkeypatch.setattr(library, "_BUSY_SECONDS", 0.01)
    monkeypatch.setattr(service, "_WAIT_SECONDS", -1.0)
    with closing(sqlite3.connect(studio._library.directory / "clips.sqlite3")) as other:
        # Something else begins to write the list when the order is on its way.
        openai.slow, openai.before = waits, lambda _function: (
            other.in_transaction or other.execute("BEGIN IMMEDIATE"))
        clip = await studio.make(order(description="Bell"))
        assert clip.seconds == seconds
        openai.before = lambda _function: None
        with pytest.raises(SoundError, match="list cannot be used .* so nothing was done"):
            await studio.make(order())
    assert [listed.id for listed in await studio.clips()] == [clip.id, first.id]
    openai.slow = 0
    assert (await studio.clip(clip.id)).seconds == 2.0 and len(openai.orders()) == 2
    # The next program run reads it from the file.
    assert ClipLibrary(studio._library.directory).get(clip.id).ready


@pytest.mark.parametrize("shutdown", [False, True], ids=["a little later", "at the shutdown"])
async def test_what_was_ordered_is_written_down_also_when_nobody_asks_for_it(
    studio, openai, monkeypatch, shutdown,
):
    first = await studio.make(order())
    monkeypatch.setattr(library, "_BUSY_SECONDS", 0.01)
    monkeypatch.setattr(service, "_CATCH_UP_SECONDS", 60.0 if shutdown else 0.01)
    with closing(sqlite3.connect(studio._library.directory / "clips.sqlite3")) as other:
        openai.before = lambda _function: (
            other.in_transaction or other.execute("BEGIN IMMEDIATE"))
        voice = await studio.save_voice("A calm man.", "Good evening.")
    if shutdown:
        await studio.close()
        assert openai.closed
    else:
        await asyncio.wait_for(studio._catching_up, 10)
    assert ClipLibrary(studio._library.directory).voice_owner(voice) == first.account


@pytest.mark.parametrize("voice", [False, True], ids=["clip", "voice"])
@pytest.mark.parametrize("busy", [False, True], ids=["writable", "locked"])
async def test_shutdown_waits_for_a_queued_receipt(studio, openai, monkeypatch, voice, busy):
    """Cancel after acceptance but before the write has even entered the library."""
    await studio.clips()
    directory = studio._library.directory
    monkeypatch.setattr(library, "_BUSY_SECONDS", 0.01)
    loop = asyncio.get_running_loop()
    enqueue = loop.run_in_executor
    queued, release = asyncio.Event(), threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool, closing(
        sqlite3.connect(directory / "clips.sqlite3")
    ) as other:
        blocker = enqueue(pool, release.wait, 10)

        def queue_write(executor, write, *args):
            job = enqueue(pool, write, *args)
            queued.set()
            return job

        def accepted(_function):
            if busy:
                other.execute("BEGIN IMMEDIATE")
            monkeypatch.setattr(loop, "run_in_executor", queue_write)

        openai.before = accepted
        making = asyncio.create_task(studio.save_voice("A calm man.", "Hello.") if voice
                                     else studio.make(order()))
        try:
            await asyncio.wait_for(queued.wait(), 5)
            assert len(openai.audio) + len(openai.saved["one"]) == 1
            making.cancel()
            await asyncio.sleep(0)
            assert not making.done()
        finally:
            release.set()
            await blocker
            monkeypatch.setattr(loop, "run_in_executor", enqueue)
        with pytest.raises(asyncio.CancelledError):
            await making
        if busy:
            assert studio._catching_up is not None
    await studio.close()
    reopened = ClipLibrary(directory)
    if voice:
        assert reopened.voice_owner("voice_own_1") == "one"
    else:
        [clip] = reopened.clips()
        assert clip.tasks == tuple(openai.audio) and clip.account == "one"


async def _stopped(studio, openai):
    openai.fail["generate_audio"] = [asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await studio.make(order())


async def _lost(studio, openai):
    openai.fail["create_voice"] = [SoundError("lost", sent=True)]
    with pytest.raises(SoundError):
        await studio.save_voice("A calm man.", "Good evening.")


async def _by_an_agent(studio, openai):
    await asyncio.create_task(studio.make(order()))


@pytest.mark.parametrize("ordering", [_stopped, _lost, _by_an_agent])
async def test_a_run_knows_that_it_ordered_and_looking_is_no_order(studio, openai, ordering):
    run = OrderEvidence()
    token = order_evidence.set(run)
    try:
        openai.fail["generate_audio"] = [SoundError("OpenAI Sound refused: no.")]
        with pytest.raises(SoundError):
            await studio.make(order())
        await studio.voices(), await studio.try_voice("voice_vc_old"), await studio.clips()
        assert run.orders == 0
        await ordering(studio, openai)
        assert run.orders == 1
        # Once the run is started over, whatever is left of it leaves the ordering to the new one.
        run.repeated, asked = True, len(openai.asked)
        for make in (studio.make(order()), studio.save_voice("A calm man.", "Good evening.")):
            with pytest.raises(SoundError, match="is being repeated, so nothing was ordered here"):
                await make
        assert len(openai.asked) == asked
    finally:
        order_evidence.reset(token)


async def test_an_unknown_voice_gets_a_hint_and_other_refusals_stay_as_they_are(studio, openai):
    refusal = SoundError("OpenAI Sound refused: unavailable.", category="not_found")
    openai.fail["extend_audio"] = [refusal]
    with pytest.raises(SoundError, match="Check the voice ID"):
        await studio.make(order(script="Hello.", voice="voice_vc_none"))
    openai.fail["generate_audio"] = [refusal]
    with pytest.raises(SoundError, match=r"unavailable\.$"):
        await studio.make(order())


async def test_no_login_or_no_place_to_save_means_no_order(openai, tmp_path):
    no_login, needs_one = FakeSound(logins=()), "needs a ChatGPT login"
    for service_, settings, workspace, reason in (
        (openai, config(codex=False), tmp_path, needs_one),
        (no_login, config(), tmp_path, needs_one),
        (openai, config(), tmp_path / "missing", "no place to save"),
    ):
        studio = SoundStudio(
            backend=service_, library=ClipLibrary(tmp_path / "data"),
            get_config=lambda settings=settings: settings,
            get_workspace=lambda workspace=workspace: str(workspace))
        with pytest.raises(SoundError, match=reason):
            await studio.make(order())
        if reason == needs_one:  # a saved schedule may still ask for the list
            with pytest.raises(SoundError, match=reason):
                await studio.clips()
    assert openai.asked == no_login.asked == [] and not (tmp_path / "data").exists()


async def test_several_orders_at_once_do_not_mix(studio, openai):
    clips = await asyncio.gather(*(studio.make(order(seconds=n)) for n in (1, 2, 3)))
    assert [clip.seconds for clip in clips] == [1.0, 2.0, 3.0]
    assert len({clip.path for clip in clips}) == len(await studio.clips()) == 3


@pytest.mark.parametrize(("description", "name"), [
    ("A tiny DOOR bell, twice!", "a-tiny-door-bell-twice"),
    ("one two three four five six seven", "one-two-three-four-five-six"),
    ("Überraschend schöner Klang", "uberraschend-schoner-klang"),
    ("../../etc/passwd", "etc-passwd"), ("雨の音", "audio"), ("x" * 60, "audio"),
])
def test_file_names_are_plain(description, name):
    assert file_name(description) == name


# --- voices ---------------------------------------------------------------


async def test_saved_voices_of_every_login_are_listed_and_used_with_their_own(studio, openai):
    openai.saved["two"] = {f"voice_own_{n}": f"Voice number {n}" for n in range(23)}
    voices = await studio.voices()
    assert [voice.id for voice in voices[:2]] == ["voice_vc_old", "voice_vc_young"]
    assert voices[1].description == "A woman of twenty, bright tone."
    assert len(voices) == 25 and all(voice.saved for voice in voices[2:])
    await studio.make(order(script="Hello.", voice="voice_own_22"))
    assert openai.asked[-1][2] == "two"


async def test_the_ready_made_list_is_read_once_and_one_dead_login_hides_nothing(studio, openai):
    openai.saved["two"] = {"voice_own_1": "Mine"}
    await studio.voices()
    openai.fail["list_voices"] = [SoundError("limit")]  # login one's own list
    assert [voice.id for voice in await studio.voices()] == [
        "voice_vc_old", "voice_vc_young", "voice_own_1"]
    sources = [arguments["source"] for _, arguments, _ in openai.asked]
    assert sources.count("voicecaster") == 1


_NO_SAMPLE = "A saved voice has no sample. Order a short line with it to hear it."
_INVALID_PREVIEW = "OpenAI Sound refused: McpServerError: get_voice received invalid arguments."


async def test_a_local_save_needs_no_lookup_or_sample_path(studio, openai, tmp_path):
    voice = await studio.save_voice("A robot", "Beep.")
    openai.asked.clear()
    with pytest.raises(SoundError) as caught:
        await studio.try_voice(voice)
    assert str(caught.value) == _NO_SAMPLE
    assert not openai.asked and not (tmp_path / "work/sound").exists()
    openai.logins = ()
    with pytest.raises(SoundError, match="needs a ChatGPT login"):
        await studio.try_voice(voice)


async def test_a_saved_voice_reports_its_removed_login_even_if_another_remains(studio, openai):
    voice = await studio.save_voice("A robot", "Beep.")
    openai.logins = ("two",)
    openai.asked.clear()
    with pytest.raises(SoundError) as caught:
        await studio.try_voice(voice)
    assert str(caught.value) == "The ChatGPT login that made this is no longer connected to Odin."
    assert not openai.asked


async def test_an_unlisted_save_on_another_login_never_requests_a_preview(studio, openai):
    openai.saved["two"] = {f"voice_{n}": "A robot" for n in range(25)}
    openai.fail["list_voices"] = [SoundError("catalog unavailable"), SoundError("one down")]
    with pytest.raises(SoundError) as caught:
        await studio.try_voice("voice_14")
    assert str(caught.value) == _NO_SAMPLE
    assert [(name, login) for name, _, login in openai.asked] == [
        ("list_voices", None), ("list_voices", "one"),
        ("list_voices", "two"), ("list_voices", "two")]
    openai.asked.clear()
    with pytest.raises(SoundError, match="saved voice"):
        await studio.try_voice("voice_14")
    assert not openai.asked
    await studio.make(order(script="Hello.", voice="voice_14"))
    assert openai.asked[-1][2] == "two"


async def test_ready_made_preview_still_works_without_any_lists(studio, openai):
    openai.fail["list_voices"] = [SoundError("limit")] * 3
    assert (await studio.try_voice("voice_vc_old")).seconds == 1.5
    assert openai.asked[-1] == (
        "get_voice", {"voice_id": "voice_vc_old", "include_preview": True}, None)
    openai.fail.clear()
    await studio.voices()
    openai.asked.clear()
    assert (await studio.try_voice("voice_vc_old")).seconds == 1.5
    assert [name for name, _, _ in openai.asked] == ["get_voice"]


async def test_saved_preview_refusal_when_personal_list_is_unavailable(studio, openai):
    openai.fail["list_voices"] = [SoundError("limit")] * 3
    openai.fail["get_voice"] = [SoundError(_INVALID_PREVIEW)]
    openai._get_voice = lambda login, args: service.Reply(login, [], {"description": "A robot"})
    with pytest.raises(SoundError) as caught:
        await studio.try_voice("voice_unlisted")
    assert str(caught.value) == _NO_SAMPLE
    assert [args for name, args, _ in openai.asked if name == "get_voice"] == [
        {"voice_id": "voice_unlisted", "include_preview": True}, {"voice_id": "voice_unlisted"}]


@pytest.mark.parametrize("reason", ["No login.", "Limit reached.", "Voice catalog lookup failed.",
                                    _INVALID_PREVIEW])
async def test_other_preview_refusals_keep_their_own_words(studio, openai, reason):
    refusal = SoundError(reason)
    openai.fail["get_voice"] = [refusal, SoundError("Unknown voice.")]
    with pytest.raises(SoundError) as caught:
        await studio.try_voice("voice_unknown")
    assert caught.value is refusal
    assert len(openai.fail["get_voice"]) == (0 if reason == _INVALID_PREVIEW else 1)


async def test_a_voice_sample_is_a_file_and_not_one_of_the_clips(studio, openai):
    sample = await studio.try_voice("voice_vc_old")
    assert sample.seconds == 1.5 and Path(sample.path).name == f"voice-sample-{sample.id}.wav"
    assert await studio.clips() == []
    with pytest.raises(SoundError, match="no clip"):
        await studio.make(order(continue_clip=sample.id))
    openai._get_voice = lambda login, _arguments: service.Reply(login, [], {})
    with pytest.raises(SoundError, match="no sample"):
        await studio.try_voice("voice_vc_old")


async def test_saving_a_voice_remembers_its_login(studio, openai):
    openai.logins = ("two", "one")
    voice = await studio.save_voice("A tired robot", "One, two, three.\r\nFour.")
    openai.logins = ("one", "two")
    assert openai.asked == [("create_voice", {"description": "A tired robot",
                                              "script_hint": "One, two, three.\nFour."}, None)]
    await studio.make(order(script="Beep.", voice=voice))
    assert openai.asked[-1][2] == "two"


async def test_a_voice_that_may_have_been_saved_is_not_ordered_again_blindly(studio, openai):
    openai.fail["create_voice"] = [SoundError("Lost.", sent=True)]
    with pytest.raises(SoundError, match="may have been saved: look"):
        await studio.save_voice("A tired robot", "One, two, three.")
    openai._create_voice = lambda login, _arguments: service.Reply(login, [], {})
    with pytest.raises(SoundError, match="gave no voice ID"):
        await studio.save_voice("A tired robot", "One, two, three.")


VOICES = [
    Voice("bass", "A calm retired dealer in his late sixties with a low baritone."),
    Voice("girl", "A nineteen-year-old woman, quick and bright."),
    Voice("host", "Atlanta midnight radio host. Feminine, 40s. Low, velvety."),
    Voice("bot", "An android with a gentle voice, mid pitch."),
    Voice("bot2", "An android with a gentle voice, mid pitch."),
    Voice("man", "A forty-six-year-old man speaking Scottish English."),
    Voice("mine", "My own", saved=True),
]


@pytest.mark.parametrize(("search", "first", "never"), [
    ("calm older man", "bass", {"girl", "host"}),
    ("young woman", "girl", {"bass", "man"}),
    ("female announcer", "host", {"bass", "man"}),
    ("robot", "bot", {"bot2", "man"}),
    ("Scottish", "man", {"bass", "girl"}),
    ("woman in her forties", "host", {"bass", "man"}),
    ("someone aged 19", "girl", {"mine"}),
])
def test_a_search_finds_the_right_voice_first(search, first, never):
    found = [voice.id for voice in find_voices(VOICES, search)]
    assert found[0] == first and not never & set(found)


def test_only_saved_by_itself_filters_on_ownership_not_description():
    first, second = Voice("a", "Warm", True), Voice("b", "Warm", True)
    ready = Voice("c", "Saved by the bell")
    voices = [ready, first, first, second]
    assert find_voices(voices, " SaVeD ") == [first, second]
    assert find_voices(voices, "saved bell") == [ready]
    assert find_voices([ready], "saved") == []


def test_no_search_lists_everything_once_and_nonsense_finds_nothing():
    assert [voice.id for voice in find_voices(VOICES, "")] == [
        "mine", "bass", "girl", "host", "bot", "man"]
    assert find_voices(VOICES, "xylophonist") == []


# --- the clip list --------------------------------------------------------


def clip_at(path: Path, created: float, **fields) -> Clip:
    path.write_bytes(b"x")
    return Clip(library.new_id(), created, None, ("ag_1",), "x", str(path), digest="d", **fields)


def test_old_clips_and_their_files_go_and_the_rest_stays(tmp_path):
    clips, now = ClipLibrary(tmp_path / "data"), time.time()
    old = clip_at(tmp_path / "old.wav", now - 31 * 86400)
    sample = replace(clip_at(tmp_path / "sample.wav", now - 31 * 86400), tasks=())
    new = clip_at(tmp_path / "new.wav", now - 29 * 86400, speech=True, voice="v", gain=2.5)
    for clip in (old, sample, new):
        clips.save(clip)
    (tmp_path / "foreign.wav").write_bytes(b"x")
    assert sweep_clips(tmp_path / "data") == 2
    assert clips.clips() == [new] and clips.get(old.id) is None
    assert sorted(item.name for item in tmp_path.glob("*.wav")) == ["foreign.wav", "new.wav"]


def test_a_file_that_cannot_be_deleted_keeps_its_row(tmp_path, monkeypatch):
    clips = ClipLibrary(tmp_path / "data")
    old = clip_at(tmp_path / "old.wav", 0.0)
    clips.save(old)

    def refuse(*_args, **_kwargs):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refuse)
        sweep_clips(tmp_path / "data")
    assert clips.get(old.id) == old
    sweep_clips(tmp_path / "data")
    assert clips.get(old.id) is None


def test_the_cleanup_creates_nothing_where_no_clip_was_made(tmp_path):
    assert sweep_clips(tmp_path / "data") == 0
    assert not (tmp_path / "data").exists()


def test_the_list_is_for_odin_only(tmp_path):
    clips = ClipLibrary(tmp_path / "data")
    clips.own_voices("one", ["voice_a"])
    assert clips.voice_owner("voice_a") == "one" and clips.voice_owner("voice_b") is None
    assert os.stat(tmp_path / "data").st_mode & 0o777 == 0o700
    assert os.stat(tmp_path / "data" / "clips.sqlite3").st_mode & 0o777 == 0o600
    with sqlite3.connect(tmp_path / "data" / "clips.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM clips").fetchone() == (0,)


def test_a_clip_never_shows_its_login_or_task_in_a_log():
    clip = Clip("snd_abc", 0.0, "acct_key", ("ag_secret",), "x", "/x.wav")
    assert "acct_key" not in repr(clip) and "ag_secret" not in repr(clip)
