"""Discord message boundaries, including the copies that never reach send_chunked."""

import random
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.discord.delivery import ResponseDelivery, close_open_fence
from src.discord.tool_loop import ToolLoopRunner
from src.tools.autonomous_loop import LOOP_STOP_SENTINEL, LoopManager


class Capture(ResponseDelivery):
    def __init__(self):
        super().__init__(channel_state=N(pending_files={}), change_presence=lambda: None)
        self.sent = []

    async def send_with_retry(self, message, text, as_reply=True, files=None):
        self.sent.append(text)


async def split(text, delivery=Capture):
    capture = delivery()
    await capture.send_chunked(N(channel=N(id=1)), text)
    return capture.sent


def check_chunks(chunks):
    for chunk in chunks:
        assert chunk.strip() and len(chunk) <= 2000
        assert chunk.count("```") % 2 == 0, (chunk[:50], chunk[-50:])


@pytest.mark.parametrize(("lead", "prefix"), [
    ("   ", "   "), ("> ", "> "), ("   > >   ", "   > >   "),
    ("Run this: ", ""), ("> Run this: ", "> "), ("   - ", "     "),
])
async def test_continuation_keeps_only_structure_and_language(lead, prefix):
    first = f"1. Check\n{lead}```bash\n{prefix}" + "x" * 1800 + "\n"
    last = prefix + "y" * 300 + f"\n{prefix}```\n2. Done\n"
    close = ("" if ">" in prefix else "\n") + prefix + "```"
    assert await split(first + last.rstrip()) == [
        first + close, f"{prefix}```bash\n" + last,
    ]
    assert close_open_fence(first) == first + close


async def test_close_and_reopen_in_one_line_changes_the_continuation():
    start = "```sh\ncmd\n``` and then ```python\n" + "a" * 1850
    chunks = await split(start + "\n" + "b" * 300 + "\n```")
    assert chunks == [start + "\n\n```", "```python\n" + "b" * 300 + "\n```\n"]


@pytest.mark.parametrize("literal", [
    "```uptime```", "```first``` or ```second```", "Run ` ``` ` now",
    "Use `` one ` and ``` here ``", r"Escape \```", r"Escape \`\`\`",
])
async def test_literal_or_complete_block_is_not_repeated(literal):
    line = literal + "\n"
    assert close_open_fence(line) == line
    assert close_open_fence(line + "Run: ```sh") == line + "Run: ```sh\n```"
    assert await split(line + "a" * 1800 + "\n" + "b" * 300) == [
        line + "a" * 1800 + "\n", "b" * 300 + "\n",
    ]


@pytest.mark.parametrize("lead", ["x" * 1978, "x" * 1979, "x" * 1980, "\U0001f680" * 995],
                         ids=["two-ticks", "one-tick", "at-cut", "astral"])
async def test_long_lines_do_not_cut_a_fence_or_repeat_inline_payload(lead):
    chunks = await split(lead + "```" + "y" * 3400 + "``` done")
    check_chunks(chunks)
    assert "".join(chunks).replace("```", "").replace("\n", "") == lead + "y" * 3400 + " done"


async def test_moved_opener_and_oversize_tag_are_not_discarded():
    lead = "      >   "
    for tag in ("typescriptreact", "L" * 1950):
        head = f"Run this: {lead}```{tag}"
        chunks = await split("intro\n" + head + "\n" + "z" * 4050 + "\n```")
        check_chunks(chunks)
        assert head in "".join(chunks)
        assert "".join(chunks).count("Run this:") == 1
        assert "".join(chunks).count("z") == 4050


async def test_only_a_cut_gets_a_synthetic_closer():
    literal = "Type ``` on a new line to open a block."
    assert await split(literal) == [literal]
    assert await split("```sh\n" + "x" * 1994) == ["```sh\n" + "x" * 1994]
    start = "```sh\n" + "x" * 1900 + "\n"
    end = "y" * 300
    assert await split(start + end) == [start + "\n```", "```sh\n" + end + "\n"]
    assert await split(literal + "\n" + start + end + "\n```") == [
        literal + "\n" + start + "\n```", "```sh\n" + end + "\n```\n",
    ]
    emoji = "\U0001f680" * 1900
    assert await split(emoji + "\n" + end) == [emoji + "\n", end + "\n"]


def test_shortened_copies_count_real_fences_in_the_whole_reply():
    from src.discord.fences import truncated_copy

    literal = "Type ``` on a new line.\n```uptime```\n"
    quoted = "> ```sh\n> " + "x" * 2100 + "\n> ```"
    for limit in (1900, 1950):
        text = literal + quoted
        assert truncated_copy(text, limit) == text[:limit] + "\n> ```\n... (truncated)"
        text = literal + "y" * 2100
        assert truncated_copy(text, limit) == text[:limit] + "\n... (truncated)"


async def test_closing_line_with_prose_does_not_start_an_empty_block():
    start = "```\n" + "x" * 1975 + "\n"
    tail = " back to explaining the result"
    assert await split(start + "```" + tail) == [start + "```\n", tail + "\n"]


async def test_move_leading_blank_lines_with_their_opener():
    intro = "x" * 1950 + "\n"
    for prefix in ("", "> "):
        block = f"{prefix}```python\n{prefix}\n{prefix}" + "y" * 100 + f"\n{prefix}```"
        assert await split(intro + block) == [intro, block + "\n"]


def test_shortened_copy_does_not_display_a_partial_language_name():
    from src.discord.fences import truncated_copy

    intro = "x" * 1885 + "\nRun: "
    text = intro + "```objective-c\ncmd\n```"
    assert truncated_copy(text, 1900) == intro + "\n... (truncated)"
    text = intro + "`` a ``` example `` and more"
    assert truncated_copy(text, 1900) == intro + "\n... (truncated)"


async def test_wrap_inside_a_quoted_line_keeps_quoting_the_body():
    chunks = await split("> ```py\n> " + "z" * 4600 + "\n> ```")
    check_chunks(chunks)
    assert all(line.startswith("> ") for chunk in chunks for line in chunk.splitlines())
    assert "".join(chunks).count("z") == 4600


@pytest.mark.parametrize("text", [
    " " * 1100 + "```sh\n" + "x" * 2200 + "\n```",
    "```py\nfoo\n" + "```" + "x" * 3000,
    " " * 500 + "```" + "L" * 1250 + "\n" + " " * 120 + "``` and then ```py\nx\n```",
    " " * 200 + "```sh\n" + "x" * 1000 + "\n" + " " * 480 + "```" + "x" * 990 + "```\n```",
], ids=["double-indent", "closer-reserve", "change-indent", "two-prefixes"])
async def test_a_different_block_can_open_on_a_long_closing_line(text):
    chunks = await split(text)
    check_chunks(chunks)
    assert "".join(chunks).count("x") == text.count("x")


async def test_loop_cuts_before_and_after_stop_detection():
    runner = object.__new__(ToolLoopRunner)
    runner._turn_recorder = N(_maybe_loop_reflect=lambda **kw: None)
    channel = N(send=AsyncMock())
    for prefix in ("> ", " " * 60):
        report = prefix + "```txt\n" + "x" * 3000 + "\n" + prefix + "```"
        result = await runner._finalize_loop(N(
            final_text=report + "\n" + LOOP_STOP_SENTINEL, completed_naturally=True,
            _trajectory=None, _loop_details=[], _loop_id="t", prompt="p", user_id="1",
        ))
        await LoopManager()._post_response(N(mode="notify"), channel, report)
        posted = channel.send.await_args.args[0]
        check_chunks([result, posted])
        assert result.endswith(f"\n{prefix}```\n... (truncated)\n{LOOP_STOP_SENTINEL}")
        assert posted.endswith(f"\n{prefix}```\n... (truncated)")


def generated_replies():
    rng = random.Random(888)
    for i in range(4800):
        lead, prefix = [
            ("", ""), ("", ""), ("   ", "   "), ("> ", "> "), ("  >   >  ", "  >   >  "),
            ("Run this: ", ""), ("    ", "    "), ("> Try: ", "> "),
        ][i % 8]
        # Literal triples are not real fences. Strip just these known examples in the oracle.
        literal = rng.choice(["` ``` `", "`` ` and ``` ``", r"\```", r"\`\`\`", ""])
        inline = rng.choice(["```uptime```", ""]) if i % 8 >= 2 else ""
        tag = rng.choice(["", "bash", "py", "json", "js", "sql"])
        before = f"1. {literal} {inline}\n" + "a" * rng.randint(1, 1920)
        line = rng.choice([26, 73, 350, 1950, 1980, 2800, 4200])
        body = ("z" * line + "\n") * max(1, rng.randint(2100, 5200) // (line + 1))
        text = f"{before}\n{lead}```{tag}\n{body}{prefix}```\n2. Done"
        yield text, literal, i % 8 < 2


async def test_generated_discord_messages():
    for text, literal, _ in generated_replies():
        chunks = await split(text)
        check_chunks([chunk.replace(literal, "") for chunk in chunks])
        joined = "".join(chunks).replace("bash", "")
        for marker in ("a", "z", "uptime", "Run this:", "Try:", "2. Done"):
            # 'a' occurs in the language name too, which may be repeated.
            assert joined.count(marker) == text.replace("bash", "").count(marker)
