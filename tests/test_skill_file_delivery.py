"""Files a skill posts arrive when it posts them, and never cost an answer (#894, #895)."""

from __future__ import annotations

import pytest

import discord
import src.tools.autonomous_loop as autonomous_loop
from src.discord.background_task import BackgroundTask, run_background_task
from src.discord.delivery import DISCORD_MAX_FILES, DISCORD_MAX_LEN
from src.discord.tool_loop import _LoopMessageProxy
from src.web.chat import process_web_chat
from tests.fakes import (
    FakeChannel,
    FakeLLM,
    FakeMessage,
    make_bot,
    text_response,
    tool_call_response,
)

CHART_SKILL = '''
SKILL_DEFINITION = {"name": "disk_chart", "description": "Post a disk usage chart.",
                    "input_schema": {"type": "object", "properties": {}}}
async def execute(inp, context):
    await context.post_message("disk usage follows")
    await context.post_file(b"PNG...", "disk.png", "today")
    return "Chart posted."
'''


class DiscordLimits(FakeMessage):
    """A message whose channel and reply refuse what Discord refuses."""

    @staticmethod
    def _check(files):
        if files and len(files) > DISCORD_MAX_FILES:
            response = type("R", (), {"status": 400, "reason": "Bad Request", "headers": {}})()
            raise discord.HTTPException(
                response, {"code": 50035, "message": "Must be 10 or fewer in length."})

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        send = self.channel.send

        async def checked_send(content=None, *, files=None, **kw):
            self._check(files)
            return await send(content, files=files, **kw)

        self.channel.send = checked_send

    async def reply(self, content=None, *, files=None, **kw):
        self._check(files)
        return await super().reply(content, files=files, **kw)


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _bot(*script):
    bot = make_bot(fake_llm=FakeLLM(list(script)))
    assert "created" in bot.skill_manager.create_skill("disk_chart", CHART_SKILL)
    return bot


def _files(entries) -> list[str]:
    return [file.filename for entry in entries for file in entry["files"] or []]


def _assert_chart_arrived(bot, channel):
    assert _files(channel.sent) == ["disk.png"]
    assert [entry["content"] for entry in channel.sent if entry["files"]] == ["today"]
    assert "disk usage follows" in channel.sent_texts
    assert bot.channel_state.pending_files == {}


async def test_a_loop_posts_each_file_and_the_next_reply_carries_none(monkeypatch):
    monkeypatch.setattr(autonomous_loop, "MIN_INTERVAL_SECONDS", 0)
    script = []
    for run in range(3):
        script += [tool_call_response(("disk_chart", {})), text_response(f"Run {run}: posted.")]
    bot = _bot(*script, text_response("It is 3 pm."))
    channel = FakeChannel(id=777)

    async def iterate(prompt, target, previous, cancel):
        return await bot.tool_loop.run_autonomous(
            prompt, target, previous, "4242", cancel_event=cancel)

    loop_id = bot.loop_manager.start_loop(
        "post the disk chart", channel, "4242", "sam", iterate,
        interval_seconds=0, max_iterations=3)
    await bot.loop_manager._loops[loop_id]._task
    assert _files(channel.sent) == ["disk.png"] * 3
    assert bot.channel_state.pending_files == {}

    message = FakeMessage("what time is it?", channel=channel)
    await bot.pipeline.run(message, message.content)
    assert [(reply["content"], reply["files"]) for reply in message.replies] == [
        ("It is 3 pm.", None)]


@pytest.mark.parametrize("schedule", [
    {"action": "check", "tool_name": "disk_chart", "tool_input": {}},
    {"action": "check", "tool_name": "invoke_skill", "tool_input": {"name": "disk_chart"}},
    {"action": "workflow", "steps": [{"tool_name": "disk_chart", "tool_input": {}}]},
], ids=["check", "invoke_skill", "workflow"])
async def test_a_schedule_posts_the_file_at_its_time(schedule):
    bot = _bot()
    channel = FakeChannel(id=777)
    bot.get_channel = lambda _id: channel
    await bot.scheduled_events._on_scheduled_task(
        {"id": "s1", "channel_id": "777", "description": "daily chart", **schedule})
    _assert_chart_arrived(bot, channel)


@pytest.mark.parametrize("step", [
    {"tool_name": "disk_chart", "tool_input": {}},
    {"tool_name": "invoke_skill", "tool_input": {"name": "disk_chart", "input": {}}},
], ids=["by name", "invoke_skill"])
async def test_a_background_task_gives_skills_its_channel(step):
    bot = _bot()
    channel = FakeChannel(id=777)
    task = BackgroundTask("t1", "chart", [step], channel, "sam", requester_id="4242")
    await run_background_task(task, bot.tool_executor, bot.skill_manager)
    assert task.status == "completed", task.results
    _assert_chart_arrived(bot, channel)


@pytest.mark.parametrize("runs_in", ["background task", "loop"])
async def test_what_a_skill_says_is_scrubbed_beside_a_file_too(runs_in):
    bot = _bot()
    bot.skill_manager.create_skill("leaky", CHART_SKILL.replace("disk_chart", "leaky").replace(
        "disk usage follows", "disk usage: password=hunter2-hunter2").replace(
        '"today"', '"today: password=hunter2-hunter2"'))
    channel = FakeChannel(id=777)
    if runs_in == "loop":
        await bot.tool_loop.dispatch_loop_tool(
            "leaky", {}, _LoopMessageProxy(channel, "4242"), "4242")
    else:
        task = BackgroundTask("t1", "chart", [{"tool_name": "leaky", "tool_input": {}}], channel,
                              "sam", requester_id="4242")
        await run_background_task(task, bot.tool_executor, bot.skill_manager)
    said = [entry["content"] for entry in channel.sent
            if (entry["content"] or "").startswith(("disk usage:", "today:"))]
    assert len(said) == 2 and "hunter2" not in " ".join(said)
    assert _files(channel.sent) == ["disk.png"]


async def test_an_exported_skill_in_a_loop_is_posted_at_once():
    bot = _bot()
    channel = FakeChannel(id=777)
    result = await bot.tool_loop.dispatch_loop_tool(
        "export_skill", {"name": "disk_chart"}, _LoopMessageProxy(channel, "4242"), "4242")
    assert "exported as disk_chart.py" in result
    assert _files(channel.sent) == ["disk_chart.py"]
    assert bot.channel_state.pending_files == {}


async def test_an_exported_skill_is_in_the_web_reply():
    bot = _bot(tool_call_response(("export_skill", {"name": "disk_chart"})),
               text_response("Here is the skill file."))
    reply = await process_web_chat(bot, "export the skill", "web-user-1", "web-user-1", "sam")
    assert reply["response"] == "Here is the skill file."
    assert [file["filename"] for file in reply["files"]] == ["disk_chart.py"]
    assert bot.channel_state.pending_files == {}


async def test_an_exported_skill_still_rides_the_discord_reply():
    bot = _bot(tool_call_response(("export_skill", {"name": "disk_chart"})),
               text_response("Here is the skill file."))
    message = FakeMessage("export the skill")
    await bot.pipeline.run(message, message.content)
    assert [(reply["content"], _files([reply])) for reply in message.replies] == [
        ("Here is the skill file.", ["disk_chart.py"])]
    assert message.channel.sent == []


@pytest.mark.parametrize("text, note", [
    ("the answer", "the answer"),
    ("", ""),
    ("a line of the answer\n" * 150, "a line of the answer"),
    ("z" * (DISCORD_MAX_LEN * 4 + 1), "Response too long for chat, attached as file:"),
], ids=["short", "files only", "chunked", "as a file"])
@pytest.mark.parametrize("queued", [10, 11, 25])
async def test_a_full_queue_never_costs_the_answer(text, note, queued):
    bot = _bot()
    message = DiscordLimits("q")
    names = [f"skill{n}.py" for n in range(queued)]
    bot.channel_state.pending_files[str(message.channel.id)] = [(b"x", name) for name in names]
    await bot.delivery.send_chunked(message, text)

    assert len(message.replies) == 1
    assert (message.replies[0]["content"] or "").startswith(note)
    sent = [*message.replies, *message.channel.sent]
    delivered = _files(sent)
    if len(text) > DISCORD_MAX_LEN * 4:
        assert message.replies[0]["files"][-1].filename == "response.md"
        delivered.remove("response.md")
    elif len(text) > DISCORD_MAX_LEN:
        spoken = "".join(entry["content"] or "" for entry in sent)
        assert spoken.count("a line of the answer") == 150
    assert delivered == names


async def test_files_after_a_streamed_reply_are_sent_a_message_at_a_time():
    bot = _bot()

    async def streamed(*_args, **_kwargs):
        return "streamed already", True, False, ["export_skill"], False

    bot.tool_loop.run = streamed
    message = DiscordLimits("export everything")
    names = [f"skill{n}.py" for n in range(12)]
    bot.channel_state.pending_files[str(message.channel.id)] = [(b"x", name) for name in names]
    await bot.pipeline.run(message, message.content)
    assert [len(entry["files"]) for entry in message.channel.sent] == [10, 2]
    assert _files(message.channel.sent) == names
