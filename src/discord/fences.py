"""Discord's code fences, shared by full replies and shortened display copies."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

DISCORD_MAX_LEN = 2000


@dataclass(frozen=True)
class _Fence:
    prefix: str
    tag: str

    @property
    def close(self) -> str:
        return f"\n{self.prefix}```"

    def finish(self, text: str) -> str:
        # An unquoted blank line would end the quote before its closer.
        if ">" in self.prefix and text.endswith("\n"):
            return text + self.close[1:]
        return text + self.close

    @property
    def reopen(self) -> str:
        return f"{self.prefix}```{self.tag}\n"


_TOKENS = re.compile(r"\\.|`+")
_STRUCTURE = re.compile(r"([ \t>]*)(?:([-+*]|\d+[.)])([ \t]+))?")


def _spans(line: str) -> Iterator[tuple[int, int, bool]]:
    """Indivisible spans: escapes, matched inline runs, and actual triples."""
    tokens = list(_TOKENS.finditer(line))
    last = {m[0]: m.start() for m in tokens if m[0] in ("`", "``")}
    inline = ""
    start = 0
    for m in tokens:
        run = m[0]
        if inline:
            if run == inline:
                yield start, m.end(), False
                inline = ""
        elif run.startswith("\\"):
            yield m.start(), m.end(), False
        elif len(run) < 3:
            if m.start() < last[run]:
                inline, start = run, m.start()
        else:
            for pos in range(m.start(), m.end() - 2, 3):
                yield pos, pos + 3, True


def _unpaired(text: str) -> bool:
    """Odd count? Don't turn a lone triple in prose into a block opener."""
    count = sum(
        triple for line in text.split("\n") if "```" in line for _, _, triple in _spans(line)
    )
    return count % 2 == 1


def _after(
    line: str, fence: _Fence | None, anchored: bool, *, continued: bool = False,
) -> _Fence | None:
    if "```" not in line:
        return fence
    positions = [(start, end) for start, end, triple in _spans(line) if triple]
    if anchored and len(positions) % 2 == 0:
        return fence
    for start, end in positions:
        match = _STRUCTURE.match(line, 0, start)
        assert match is not None
        if anchored and match.end() != start:
            continue
        if fence:
            fence = None
            continue
        # Keep structural indentation, not "Run this:" or the list bullet.
        prefix, bullet, space = match.groups("")
        prefix += " " * len(bullet) + space
        # Prose is not a language name, even at column zero. It must not
        # be repeated on continuations or dropped for a long first line.
        tag = line[end:].strip() if not continued else ""
        if not re.fullmatch(r"[\w.+#-]*", tag):
            tag = ""
        fence = _Fence(prefix, tag)
    return fence


def close_open_fence(text: str, *, anchored: bool = False) -> str:
    """Close just the block still open at the display cut."""
    fence = None
    for line in text.split("\n"):
        fence = _after(line, fence, anchored)
    return fence.finish(text) if fence else text


def _cut(line: str, limit: int) -> int:
    """Keep tokens together when they fit, without stranding a line prefix."""
    if len(line) <= limit:
        return len(line)
    for start, end, triple in _spans(line):
        if start < limit < end:
            # A quote or indent alone can be dropped as a blank chunk, or
            # leave the code outside the quote. Keep it with the first part.
            if not triple and line[start] == "`" and not line[:start].strip(" \t>"):
                return limit
            return start or limit
    return limit


def truncated_copy(text: str, limit: int = 1950, *, suffix: str = "") -> str:
    """Leave room for the notice and the loop's optional stop marker."""
    ending = "\n... (truncated)" + suffix
    anchored = _unpaired(text)
    # Count original text, not synthetic closers, even on a retry for space.
    minimum = (limit + 1) // 2
    while True:
        cut = min(len(text), limit)
        # A cut in a language name would display the partial tag as code.
        # Omit the empty block, not the preceding label or any body text.
        start = text.rfind("\n", 0, cut) + 1
        header = text[start:].partition("\n")[0]
        for left, right, triple in _spans(header):
            if not triple and minimum <= start + left < cut < start + right:
                cut = start + left
        match = re.search(r"```[\w.+#-]+$", header)
        if match and start + match.end() >= cut >= start + match.start() + 3:
            if start + match.start() >= minimum and _after(header, None, anchored):
                cut = start + match.start()
        result = close_open_fence(text[:cut], anchored=anchored) + ending
        excess = len(result) - DISCORD_MAX_LEN
        if excess <= 0:
            return result
        if cut - excess < minimum:
            # As in split_reply, drop an oversized synthetic indent, not text.
            tail = "\n```" + ending
            return text[:min(cut, DISCORD_MAX_LEN - len(tail))] + tail
        limit = cut - excess


def split_reply(text: str) -> Iterator[str]:
    """Keep the original line packing and 10-character closing reserve (#375)."""
    current = ""
    anchored = _unpaired(text)
    fence: _Fence | None = None
    opener_at: int | None = None
    for raw in text.split("\n"):
        while True:
            # Fit even the first body line after moving a real opener. Never
            # replace that opener with a synthetic one: it may contain prose.
            limit = DISCORD_MAX_LEN - 20
            if fence and fence.prefix:
                limit = min(limit, DISCORD_MAX_LEN - 2 * len(fence.close) - 1)
                if len(fence.tag) <= limit // 2:
                    limit -= len(fence.tag)
            # 4.42 dropped a long language tag rather than rewrapping the
            # first body line. Only a real column-zero header can be replaced
            # that way, not prose or a piece of an overlong inline block.
            plain_header = (
                fence is not None and opener_at is not None
                and not fence.prefix and current[opener_at:] == fence.reopen
            )
            if fence and opener_at is not None and not plain_header:
                room = DISCORD_MAX_LEN - len(current[opener_at:] + fence.close) - 1
                if room >= 3:
                    limit = min(limit, room)
            cut = _cut(raw, limit)
            line, raw = raw[:cut], raw[cut:]
            after = _after(line, fence, anchored, continued=bool(raw))
            # Pathological indentation can itself exceed a message when
            # doubled. Retain the original text, not a second copy of it.
            if after and after is not fence and (
                len(line + after.close) + 1 > DISCORD_MAX_LEN
                or 2 * len(after.close) + 4 > DISCORD_MAX_LEN
            ):
                after = _Fence("", after.tag)
            size = len(current + line) + 1
            reserve = max(10, len(after.close)) if after else 10
            if size + reserve > DISCORD_MAX_LEN:
                if fence and not after:
                    # If only the fence fits, send its trailing prose separately
                    # rather than reopening an empty block for the real closer.
                    end = next(end for _, end, triple in _spans(line) if triple)
                    if size > DISCORD_MAX_LEN and len(current) + end + 1 <= DISCORD_MAX_LEN:
                        line, raw = line[:end], line[end:] + raw
                        size = len(current + line) + 1
                if fence and not after and size <= DISCORD_MAX_LEN:
                    # A real closer may use the closing reserve.
                    current += line + "\n"
                    yield current
                    current = ""
                    opener_at = fence = None
                    if raw:
                        continue
                    break
                tail = after.close if after else ""
                if opener_at is not None and (
                    (plain_header and after is fence)
                    or len(current[opener_at:] + line + tail) + 1 <= DISCORD_MAX_LEN
                ):
                    head, current = current[:opener_at], current[opener_at:]
                    if head.strip():
                        yield head
                    if (plain_header and after is fence
                            and len(current + line) + 5 > DISCORD_MAX_LEN):
                        current = "```\n"
                else:
                    if current.strip():
                        yield fence.finish(current) if fence else current
                    current = fence.reopen if fence else ""
                    if fence and len(current + line + tail) + 1 > DISCORD_MAX_LEN:
                        current = f"{fence.prefix}```\n"
                    if after and len(current + line + tail) + 1 > DISCORD_MAX_LEN:
                        # A single line can close one block and start a more
                        # deeply indented one. Only the synthetic marks shrink.
                        current = "```\n"
                        after = _Fence("", after.tag)
            if after and not fence:
                opener_at = len(current)
            elif not after or line.strip(" \t>"):
                # Blank code lines (including quoted ones) still belong to
                # the opener until the first visible body line arrives.
                opener_at = None
            current += line + "\n"
            fence = after
            if not raw:
                break
            if (
                fence and ">" in fence.prefix and line.startswith(fence.prefix)
                and cut > len(fence.prefix)
            ):
                # A wrapped code line is another quoted line, not just the
                # continuation fence. Do not insert unquoted body text.
                raw = fence.prefix + raw
    if current.strip():
        yield current
