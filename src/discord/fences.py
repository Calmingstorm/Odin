"""Discord's code fences, shared by full replies and shortened display copies."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

DISCORD_MAX_LEN = 2000


def discord_len(text: str) -> int:
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


@dataclass(frozen=True)
class _Fence:
    prefix: str
    tag: str

    @property
    def close(self) -> str:
        return f"\n{self.prefix}```"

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


def _after(line: str, fence: _Fence | None, *, continued: bool = False) -> _Fence | None:
    if "```" not in line:
        return fence
    for start, end, triple in _spans(line):
        if not triple:
            continue
        if fence:
            fence = None
            continue
        # Keep structural indentation, not "Run this:" or the list bullet.
        match = _STRUCTURE.match(line, 0, start)
        assert match is not None
        prefix, bullet, space = match.groups("")
        prefix += " " * len(bullet) + space
        # Never replay part of an overlong line as a language name.
        tag = line[end:].strip() if not continued else ""
        if (start and not re.fullmatch(r"[\w.+#-]*", tag)) or "```" in tag:
            tag = ""
        fence = _Fence(prefix, tag)
    return fence


def close_open_fence(text: str) -> str:
    """Close just the block still open at the display cut."""
    fence = None
    for line in text.split("\n"):
        fence = _after(line, fence)
    return text + fence.close if fence else text


def _cut(text: str, limit: int) -> int:
    """Cut on a character boundary, not partway through a Discord token."""
    if discord_len(text) <= limit:
        return len(text)
    cut = min(len(text), limit)
    if not text.isascii():
        units = 0
        for cut, char in enumerate(text):
            units += 1 + (ord(char) > 0xFFFF)
            if units > limit:
                break
    begin = text.rfind("\n", 0, cut) + 1
    line = text[begin:].partition("\n")[0]
    for start, end, _ in _spans(line):
        if begin + start < cut < begin + end:
            return begin + start or cut
    return cut


def truncated_copy(text: str, limit: int = 1950, *, suffix: str = "") -> str:
    """Leave room for the notice and the loop's optional stop marker."""
    notice = "\n... (truncated)"
    while True:
        cut = _cut(text, limit)
        result = close_open_fence(text[:cut]) + notice + suffix
        excess = discord_len(result) - DISCORD_MAX_LEN
        if excess <= 0:
            return result
        limit = max(0, limit - excess)


def split_reply(text: str) -> Iterator[str]:
    """Keep the original line packing and 10-character closing reserve (#375)."""
    current = ""
    fence: _Fence | None = None
    opener_at: int | None = None
    for raw in text.split("\n"):
        while True:
            # Fit even the first body line after moving a real opener. Never
            # replace that opener with a synthetic one: it may contain prose.
            limit = DISCORD_MAX_LEN - 20
            if fence and fence.prefix:
                limit = min(limit, DISCORD_MAX_LEN - 2 * len(fence.close) - 1)
                if discord_len(fence.tag) <= limit // 2:
                    limit -= discord_len(fence.tag)
            if fence and opener_at is not None:
                room = DISCORD_MAX_LEN - discord_len(current[opener_at:] + fence.close) - 1
                if room >= 3:
                    limit = min(limit, room)
            cut = _cut(raw, limit)
            line, raw = raw[:cut], raw[cut:]
            after = _after(line, fence, continued=bool(raw))
            # Pathological indentation can itself exceed a message when
            # doubled. Retain the original text, not a second copy of it.
            if after and after is not fence and (
                discord_len(line + after.close) + 1 > DISCORD_MAX_LEN
                or 2 * len(after.close) + 4 > DISCORD_MAX_LEN
            ):
                after = _Fence("", after.tag)
            size = discord_len(current + line) + 1
            reserve = max(10, len(after.close)) if after else 10
            if size + reserve > DISCORD_MAX_LEN:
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
                if (
                    opener_at is not None
                    and discord_len(current[opener_at:] + line + tail) + 1 <= DISCORD_MAX_LEN
                ):
                    head, current = current[:opener_at], current[opener_at:]
                    if head.strip():
                        yield head
                else:
                    if current.strip():
                        yield current + (fence.close if fence else "")
                    current = fence.reopen if fence else ""
                    if fence and discord_len(current + line + tail) + 1 > DISCORD_MAX_LEN:
                        current = f"{fence.prefix}```\n"
                    if after and discord_len(current + line + tail) + 1 > DISCORD_MAX_LEN:
                        # A single line can close one block and start a more
                        # deeply indented one. Only the synthetic marks shrink.
                        current = "```\n"
                        after = _Fence("", after.tag)
            opener_at = len(current) if after and not fence else None
            current += line + "\n"
            fence = after
            if not raw:
                break
    if current.strip():
        yield current + (fence.close if fence else "")
