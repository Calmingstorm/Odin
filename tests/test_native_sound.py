"""generate_audio and audio_library as Odin sees them: what is posted, in which size, what the
result says, and that nothing is ordered twice when the posting goes wrong."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import discord
from src.discord.housekeeping import Housekeeping
from src.discord.native_tools import sound as layer
from src.scheduler.scheduler import NonRetryableScheduleError, Scheduler
from src.tools.execution_outcome import OrderEvidence, ToolFailure, order_evidence
from src.tools.recovery import UNSAFE_TO_RETRY
from src.tools.risk_classifier import RiskLevel, classify_tool
from src.tools.sound import SoundError, service
from src.web.chat import _WebChannel
from tests.characterization.test_scheduled_events import schedule
from tests.fakes import FakeChannel, FakeLLM, make_bot, text_response, tool_call_response
from tests.fakes.sound import FakeSound

ON = {"openai_codex": {"enabled": True}}
NAMES = {"generate_audio", "audio_library"}


class Channel:
    """A Discord channel that keeps the files; ``refuse`` holds HTTP statuses to answer first."""

    def __init__(self, limit: int | None = None, refuse: tuple[int, ...] = ()) -> None:
        self.guild = SimpleNamespace(filesize_limit=limit) if limit else None
        self.files: list[tuple[str, bytes]] = []
        self.refuse = list(refuse)

    async def send(self, content=None, *, file):
        if self.refuse:
            status = self.refuse.pop(0)
            raise discord.HTTPException(SimpleNamespace(status=status, reason="no"), "too big")
        self.files.append((file.filename, file.fp.read()))


async def call(bot, tool: str, fields: dict, channel=None, user: str = "5"):
    message = SimpleNamespace(channel=channel, author=SimpleNamespace(id=user))
    result, _effects = await bot.native_tools.dispatch(
        tool, fields, message=message, user_id=user, skill_file_delivery="send")
    return result


@pytest.fixture
def bot(tmp_path, monkeypatch):
    """The real bot with its real wiring; only OpenAI's side is a stand-in."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(service, "_POLL_SECONDS", 0.0)
    (tmp_path / "work").mkdir(mode=0o700)
    bot = make_bot(config_overrides={
        **ON, "tools": {"local_working_dir": str(tmp_path / "work"),
                        "hosts": {"home": {"address": "127.0.0.1", "ssh_user": "odin"}}}},
        fake_llm=FakeLLM([]))
    bot.sound_tools.studio._backend = FakeSound()
    return bot


@pytest.fixture
def openai(bot) -> FakeSound:
    return bot.sound_tools.studio._backend


@pytest.fixture
def use(bot):
    async def use(tool: str, channel=None, **fields):
        if tool == "generate_audio":
            fields = {"description": "Soft rain", "seconds": 2, **fields}
        return await call(bot, tool, fields, channel)

    return use


async def test_a_clip_is_posted_and_the_result_says_where_it_is(use, openai):
    channel = Channel()
    result = await use("generate_audio", channel, post=None)
    [(name, data)] = channel.files
    assert name == "soft-rain.wav" and data[:4] == b"RIFF"
    [first, saved] = result.output.splitlines()
    clip = first.split()[1].rstrip(":")
    assert first == f"Made {clip}: 2.0 seconds, posted as soft-rain.wav."
    path = Path(saved.split(": home:")[1])
    assert saved.startswith("Saved until 20") and path.read_bytes() == data
    assert result.ok and result.audit_metadata == {
        "backend": "openai", "speech": False, "seconds": 2.0, "parts": 1,
        "delivery_status": "posted", "format": "wav"}
    longer = await use("generate_audio", channel, continue_clip=clip, seconds=1.5)
    assert f"3.5 seconds, {clip} and 1.5 new seconds, posted as" in longer.output
    told = result.output.replace(str(path), "") + json.dumps(longer.audit_metadata)
    assert not any(hidden in told for hidden in ("ag_", "https:", "one"))


async def test_a_part_for_a_mix_is_saved_and_not_posted(use):
    channel = Channel()
    result = await use("generate_audio", channel, post=False)
    assert "2.0 seconds, not posted.\nSaved until" in result.output
    assert result.audit_metadata["delivery_status"] == "saved" and channel.files == []


async def test_a_wav_over_the_chats_limit_is_posted_as_mp3(use, monkeypatch):
    encode = AsyncMock(return_value=b"ID3 small")
    monkeypatch.setattr(layer, "wav_to_mp3", encode)
    channel = Channel(limit=5000)
    result = await use("generate_audio", channel)
    assert channel.files == [("soft-rain.mp3", b"ID3 small")]
    assert encode.await_args.kwargs == {"max_bytes": 5000}
    assert "posted as soft-rain.mp3" in result.output and result.audit_metadata["format"] == "mp3"
    # Discord's own answer counts where its limit is lower than the one it named.
    channel = Channel(limit=10**6, refuse=(413,))
    await use("generate_audio", channel)
    assert [name for name, _ in channel.files] == ["soft-rain.mp3"]


async def test_a_web_chat_has_its_own_limit_and_a_direct_message_discords_basic_one(
    use, monkeypatch,
):
    monkeypatch.setattr(layer, "DEFAULT_FILE_SIZE_LIMIT_BYTES", 5000)
    monkeypatch.setattr(layer, "wav_to_mp3", AsyncMock(return_value=b"ID3"))
    direct, web = Channel(), _WebChannel("chat")
    await use("generate_audio", direct)
    await use("generate_audio", web)
    assert layer.WEB_FILE_BYTES == 25 * 1024 ** 2
    assert [name for name, _ in direct.files] == ["soft-rain.mp3"]
    assert [item["filename"] for item in web.captured_files] == ["soft-rain.wav"]
    monkeypatch.setattr(layer, "WEB_FILE_BYTES", 5000)
    await use("generate_audio", web)
    assert web.captured_files[-1]["filename"] == "soft-rain.mp3"


async def test_an_edited_copy_is_never_posted_as_the_clip(use, openai, monkeypatch):
    made = await use("generate_audio", post=False)
    path = Path(made.output.split(": home:")[1])
    path.write_bytes(b"RIFF somebody else's audio")
    openai.slow, channel = 1, Channel()
    clip = made.output.split()[1].rstrip(":")
    with monkeypatch.context() as patch:
        patch.setattr(service, "_WAIT_SECONDS", -1.0)
        later = await use("audio_library", channel, action="get_clip", clip=clip, post=True)
    assert "still being made" in later.output and channel.files == []
    again = await use("audio_library", channel, action="get_clip", clip=clip, post=True)
    [(_, data)] = channel.files
    assert again.ok and data == path.read_bytes() and b"somebody" not in data
    assert len(openai.orders()) == 1


@pytest.mark.parametrize("tool, function, fields", [
    ("generate_audio", "generate_audio", {}),
    ("audio_library", "create_voice",
     {"action": "save_voice", "description": "A calm man.", "script": "Good evening."}),
])
async def test_an_order_without_an_answer_has_an_unknown_outcome(
    use, openai, tool, function, fields,
):
    openai.fail[function] = [SoundError("The connection was lost.", sent=True),
                             SoundError("OpenAI Sound refused: no.")]
    lost, refused = await use(tool, Channel(), **fields), await use(tool, Channel(), **fields)
    assert isinstance(lost, ToolFailure) and lost.uncertain_outcome and "may have been" in lost
    assert isinstance(refused, ToolFailure) and not refused.uncertain_outcome


@pytest.mark.parametrize("channel", [Channel(limit=5000), Channel(refuse=(500,))],
                         ids=["no MP3 possible", "Discord is down"])
async def test_a_clip_that_cannot_be_posted_is_named_and_not_ordered_again(
    use, openai, monkeypatch, channel,
):
    monkeypatch.setattr(layer, "wav_to_mp3", AsyncMock(return_value=None))
    result = await use("generate_audio", channel)
    assert not result.ok and result.error == "audio_delivery_failed"
    assert ". The clip exists, don't order it again.\nSaved until" in result.output
    assert result.audit_metadata["delivery_status"] == "upload_failed"
    clip = result.output.split()[1].rstrip(":")
    channel.refuse, channel.guild = [], None
    again = await use("audio_library", channel, action="get_clip", clip=clip, post=True)
    assert again.ok and len(channel.files) == 1 and len(openai.orders()) == 1


async def test_a_web_chat_that_has_answered_is_refused_before_an_order(use, openai):
    web = _WebChannel("chat")
    web.detach(lambda _text: None)
    refused = await use("generate_audio", web)
    assert isinstance(refused, ToolFailure) and "no longer receive files" in refused
    assert openai.asked == []
    assert (await use("generate_audio", web, post=False)).ok


async def test_problems_are_failures_in_plain_words(use, openai):
    openai.fail["generate_audio"] = [SoundError("OpenAI Sound refused: no.")]
    for fields, words in (({}, "refused: no."), ({"seconds": 0}, "seconds from 0.1 to 180"),
                          ({"script": "Hi"}, "Speech needs a voice")):
        result = await use("generate_audio", Channel(), **fields)
        assert isinstance(result, ToolFailure) and words in result


async def test_a_clip_that_is_not_done_yet_is_told_and_fetched_later(use, openai, monkeypatch):
    monkeypatch.setattr(service, "_WAIT_SECONDS", -1.0)
    openai.slow, channel = 2, Channel()
    result = await use("generate_audio", channel)
    assert result.ok and "still being made" in result.output
    assert "Don't order it again" in result.output
    clip = result.output.split()[1]
    assert "not fetched yet, use get_clip" in await use("audio_library", action="clips")
    openai.slow = 0
    result = await use("audio_library", channel, action="get_clip", clip=clip)
    assert f"Clip {clip}, 2.0 seconds, not posted." in result.output and channel.files == []


async def test_voices_are_found_tried_and_used(use, openai):
    listed = await use("audio_library", action="voices", search="calm older man", clip="", after="")
    assert listed == ("Voices 1 to 1 of 1 for 'calm older man', best first:\n"
                      "voice_vc_old: A calm man in his seventies, bass.")
    channel = Channel()
    tried = await use("audio_library", channel, action="try_voice", voice="voice_vc_old", post=True)
    assert "Sample of voice_vc_old, 1.5 seconds, posted as voice-sample.wav." in tried.output
    spoken = await use("generate_audio", channel, script="Hello.", voice="voice_vc_old")
    assert spoken.audit_metadata["speech"] and openai.orders()[-1]["voice_id"] == "voice_vc_old"
    saved = await use("audio_library", action="save_voice", description="A robot", script="Beep.")
    assert saved == "Saved the voice voice_own_1. Use it as voice in generate_audio."
    assert "voice_own_1 (saved): A robot" in await use("audio_library", action="voices")
    assert "No voice matches 'xylophonist'" in await use(
        "audio_library", action="voices", search="xylophonist")


async def test_long_lists_come_in_pages(use, openai, monkeypatch):
    monkeypatch.setattr(layer, "_VOICES_SHOWN", 1)
    monkeypatch.setattr(layer, "_CLIPS_SHOWN", 2)
    first = await use("audio_library", action="voices")
    assert first.startswith("Voices 1 to 1 of 2:") and first.endswith("More: after=1.")
    assert "voice_vc_young" in await use("audio_library", action="voices", after="1")
    assert "No more voice" in await use("audio_library", action="voices", after="9")
    assert await use("audio_library", action="clips") == "No clips were made yet."
    for words in ("Rain one", "Bell " + "x" * 200, "Rain two"):
        await use("generate_audio", description=words, post=False)
    listed = (await use("audio_library", action="clips")).splitlines()
    assert listed[0] == "Clips 1 to 2 of 3, newest first:" and listed[-1] == "More: after=2."
    assert listed[1].endswith("2.0 s: Rain two") and len(listed[2]) < 230
    found = await use("audio_library", action="clips", search="RAIN")
    assert "of 2, newest first" in found and "Bell" not in found
    assert await use("audio_library", action="clips", search="drum") == "No earlier clip found."


@pytest.mark.parametrize(("fields", "words"), [
    ({"action": "try_voice"}, "needs the voice ID"), ({"action": "get_clip"}, "needs the clip ID"),
    ({"action": "save_voice", "description": "x"}, "needs a description of the voice and a script"),
    ({"action": "delete"}, "Unknown action"), ({}, "Unknown action"),
    ({"action": "get_clip", "clip": "snd_none"}, "no clip 'snd_none'"),
])
async def test_a_library_call_that_misses_something_says_what(use, openai, fields, words):
    result = await use("audio_library", Channel(), **fields)
    assert isinstance(result, ToolFailure) and words in result and openai.asked == []


async def test_the_host_is_named_only_to_those_who_may_use_it(bot, use):
    bot.tool_executor._host_access = SimpleNamespace(
        is_host_allowed=lambda user, _host: user == "6")
    assert "home:" not in (await use("generate_audio", post=False)).output
    fields = {"description": "x", "seconds": 1, "post": False}
    assert ": home:/" in (await call(bot, "generate_audio", fields, user="6")).output


# --- where the tools are entered ------------------------------------------


def offered(bot) -> set[str]:
    return NAMES & {tool["name"] for tool in bot.tool_catalog.merged_definitions()}


async def test_the_tools_come_and_go_with_the_chatgpt_login(tmp_path, monkeypatch):
    """Whichever provider the chat model comes from, and without a restart."""
    monkeypatch.chdir(tmp_path)
    bot = make_bot(config_overrides={**ON, "llm_provider": {"active_provider": "kimi"}})
    settings, logins = bot.config.openai_codex, tmp_path / "data" / "codex_auth.json"
    assert offered(bot) == set()  # switched on, as in a new install, but nobody logged in
    logins.write_text(json.dumps([{"access_token": "a", "refresh_token": "r"}]))
    await bot.llm_gateway.reload_codex()
    assert offered(bot) == NAMES
    settings.enabled = False
    assert offered(bot) == set()
    settings.enabled = True
    assert offered(bot) == NAMES
    logins.write_text("[]")
    await bot.llm_gateway.codex_client.auth.reload_async()
    assert offered(bot) == set()


@pytest.mark.parametrize("off", sorted(NAMES))
async def test_each_tool_is_switched_off_on_the_tools_page_like_any_other(bot, use, openai, off):
    assert offered(bot) == NAMES
    bot.config.tools.disabled_tools = [off]
    bot.tool_catalog.invalidate()
    assert offered(bot) == NAMES - {off}
    refused = await use(off, action="voices", post=False)
    assert "disabled by configuration" in refused.output and openai.asked == []


def test_an_order_is_not_repeated_by_the_executor_and_costs_like_an_image():
    assert NAMES <= UNSAFE_TO_RETRY
    assert {classify_tool(name, {}).level for name in NAMES} == {RiskLevel.MEDIUM}


RAIN = {"tool_name": "generate_audio",
        "tool_input": {"description": "Rain", "seconds": 1, "post": False}}
VOICE = {"tool_name": "audio_library", "tool_input": {
    "action": "save_voice", "description": "A calm man.", "script": "Good evening."}}
FAILS = {"tool_name": "no_such_tool", "tool_input": {}}


@pytest.fixture
def run(bot):
    """One scheduled run; ``chat`` False makes every post fail."""
    async def run(chat: bool = True, **fields):
        channel = FakeChannel(id=777)
        if not chat:
            channel.send = AsyncMock(side_effect=discord.HTTPException(
                SimpleNamespace(status=500, reason="down"), "down"))
        bot.get_channel = lambda _id: channel
        await bot.scheduled_events._on_scheduled_task(schedule(**{"max_retries": 2, **fields}))

    return run


@pytest.mark.parametrize("fields", [
    {"steps": [RAIN], "chat": False},
    {"steps": [RAIN, FAILS]},
    {"steps": [VOICE, FAILS]},
    {"steps": [{**RAIN, "tool_input": {**RAIN["tool_input"], "post": True},
                "on_failure": "continue"}], "chat": False},
    {"action": "check", **RAIN, "chat": False},
], ids=["the report cannot be posted", "a later step fails", "a voice was saved",
        "posting the clip fails too", "a single scheduled call"])
async def test_a_scheduled_run_that_ordered_is_not_started_over(run, openai, fields):
    with pytest.raises(NonRetryableScheduleError):
        await run(**{"action": "workflow", **fields})
    assert len(openai.orders()) + len(openai.saved["one"]) == 1
    assert order_evidence.get() is None  # the next run starts without a record


async def _agents_done(bot):
    agents = bot.agent_manager._agents.values()
    await asyncio.wait_for(asyncio.gather(*(agent._task for agent in agents)), 10)


@pytest.fixture
def agent_step(bot):
    """A step whose agent makes these calls. Nobody waits for it longer than a moment."""
    def agent_step(*calls: dict) -> dict:
        bot.llm_gateway.codex_client.responses = [
            *(tool_call_response((step["tool_name"], step["tool_input"])) for step in calls),
            text_response("Done.")]
        return {"tool_name": "spawn_agent", "tool_input": {"label": "sound", "goal": "Make it."},
                "timeout": 0.3}

    return agent_step


async def test_a_run_whose_agent_is_still_ordering_is_not_started_over(
    bot, run, openai, agent_step,
):
    openai.hold["create_voice"] = answered = asyncio.Event()
    with pytest.raises(NonRetryableScheduleError, match="already ordered something"):
        await run(action="workflow", steps=[agent_step(VOICE)])
    answered.set()
    await _agents_done(bot)
    assert len(openai.saved["one"]) == 1


@pytest.mark.parametrize("max_retries, saved", [(2, 0), (0, 1)])
async def test_an_agent_left_from_a_run_that_is_repeated_orders_nothing(
    bot, run, openai, agent_step, max_retries, saved,
):
    """The retry orders. Without a retry the agent finishes what it was asked for."""
    openai.hold["list_voices"] = answered = asyncio.Event()
    looks = {"tool_name": "audio_library", "tool_input": {"action": "voices"}}
    with pytest.raises(RuntimeError) as caught:
        await run(action="workflow", steps=[agent_step(looks, VOICE)], max_retries=max_retries)
    assert not isinstance(caught.value, NonRetryableScheduleError)
    answered.set()
    await _agents_done(bot)
    assert len(openai.saved["one"]) == saved
    told = str(bot.llm_gateway.codex_client.calls[-1]["messages"])
    assert ("is being repeated, so nothing was ordered here" in told) is (saved == 0)
    if max_retries:
        await run(action="workflow", steps=[VOICE], max_retries=max_retries, retry_count=1)
        assert len(openai.saved["one"]) == 1


@pytest.fixture
def scheduler(bot, tmp_path, monkeypatch):
    """The real one with its file. Called a second time it is Odin's next start."""
    monkeypatch.setattr(Scheduler, "_compute_retry_at",
                        lambda _self, _schedule: datetime.now(UTC).isoformat())

    def start() -> Scheduler:
        scheduler = Scheduler(str(tmp_path / "schedules.json"))
        scheduler._callback = bot.scheduled_events._on_scheduled_task
        return scheduler

    return start


@pytest.fixture
def report(bot):
    """What scheduled runs post. While ``may_end`` is clear, a run waits in its report."""
    report = SimpleNamespace(begun=asyncio.Event(), may_end=asyncio.Event())
    report.may_end.set()
    channel = FakeChannel(id=777)

    async def send(*_args, **_kwargs):
        report.begun.set()
        await report.may_end.wait()

    channel.send = send
    bot.get_channel = lambda _id: channel
    return report


NEW_TIME = "2099-01-01T08:00:00"


@pytest.mark.parametrize("edit, next_run", [
    ({"max_retries": 0}, None), ({"channel_id": "778"}, None),
    ({"run_at": f"{NEW_TIME}+00:00"}, NEW_TIME),
])
async def test_an_edit_while_a_run_orders_does_not_start_it_again(
    openai, scheduler, report, edit, next_run,
):
    timer = scheduler()
    row = await timer.add("Voice", "workflow", "777", steps=[VOICE], max_retries=1,
                          run_at=(datetime.now(UTC) - timedelta(seconds=2)).isoformat())
    report.may_end.clear()
    run = asyncio.create_task(timer._tick())
    await asyncio.wait_for(report.begun.wait(), 10)
    await timer.update(row["id"], **edit)
    report.may_end.set()
    await run
    await timer._tick()
    assert len(openai.saved["one"]) == 1
    [kept] = timer.list_all()
    assert (kept.get("next_run") or "")[:19] == (next_run or "")


@pytest.mark.parametrize("timing", [
    {"cron": "0 8 * * *"}, {"trigger": {"source": "generic", "event": "voice"}}])
async def test_a_retry_that_ordered_does_not_start_again_with_odin(
    openai, scheduler, report, timing,
):
    timer = scheduler()
    row = await timer.add("Voice", "workflow", "777", steps=[VOICE], max_retries=1, **timing)
    openai.fail["create_voice"] = [SoundError("The limit of OpenAI Sound is reached.")]
    await timer.run_now(row["id"])
    assert timer.list_all()[0]["retry_at"] and not openai.saved["one"]
    report.begun.clear()
    report.may_end.clear()
    await timer._tick(wait=False)
    await asyncio.wait_for(report.begun.wait(), 10)
    await timer.stop()
    report.may_end.set()
    timer = scheduler()
    [kept] = timer.list_all()
    await timer._tick()
    assert len(openai.saved["one"]) == 1
    assert kept.get("next_run") == row.get("next_run")  # the next regular run is still to come


async def test_an_order_that_was_refused_leaves_the_retry(openai, scheduler, report):
    timer = scheduler()
    await timer.add("Voice", "workflow", "777", steps=[VOICE], max_retries=1,
                    run_at=(datetime.now(UTC) - timedelta(seconds=2)).isoformat())
    openai.fail["create_voice"] = [SoundError("The limit of OpenAI Sound is reached.")]
    await timer._tick()
    assert not openai.saved["one"]
    await timer._tick()
    assert len(openai.saved["one"]) == 1 and timer.list_all() == []


async def test_no_order_goes_out_before_its_run_is_marked_as_used_up(bot, openai):
    marked = asyncio.Event()
    run = OrderEvidence(use_up=marked.wait)
    token = order_evidence.set(run)
    try:
        both = [asyncio.create_task(call(bot, *RAIN.values())) for _ in range(2)]
        async with asyncio.timeout(10):
            while run.orders < 2:
                await asyncio.sleep(0.01)
        assert openai.orders() == []
        marked.set()
        await asyncio.gather(*both)
        assert len(openai.orders()) == 2
        run.use_up = AsyncMock(side_effect=OSError("no space left"))
        with pytest.raises(OSError):
            await call(bot, *RAIN.values())
        assert len(openai.orders()) == run.orders == 2
    finally:
        order_evidence.reset(token)


async def test_a_scheduled_run_that_ordered_nothing_keeps_its_retries(run, openai):
    openai.fail["generate_audio"] = [SoundError("The limit of OpenAI Sound is reached.")]
    with pytest.raises(RuntimeError) as caught:
        await run(action="workflow", steps=[RAIN])
    assert not isinstance(caught.value, NonRetryableScheduleError)
    await run(action="workflow", steps=[RAIN])  # a run that works raises nothing


async def test_the_timer_cleans_up_and_survives_a_broken_list(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broken = tmp_path / "data" / "sound" / "clips.sqlite3"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not a database, but long enough to be read as one" * 40)
    ticks = AsyncMock(side_effect=[None, None, asyncio.CancelledError()])
    monkeypatch.setattr(asyncio, "sleep", ticks)
    with pytest.raises(asyncio.CancelledError):
        await Housekeeping._run_timer(SimpleNamespace(maybe_cleanup=lambda: None), 1)
    assert ticks.await_count == 3


async def test_shutdown_closes_the_connection(bot, openai):
    from src.discord.wiring import shutdown_services

    await shutdown_services(SimpleNamespace(
        components=SimpleNamespace(sound_tools=bot.sound_tools)))
    assert openai.closed
    bot.sound_tools.studio.close = AsyncMock(side_effect=RuntimeError("boom"))
    await shutdown_services(SimpleNamespace(
        components=SimpleNamespace(sound_tools=bot.sound_tools)))  # logged, not raised
