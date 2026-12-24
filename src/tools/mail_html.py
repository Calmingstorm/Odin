"""An HTML mail as the text its reader sees, with its links (#910).

"Total $10" and "20 items" can be two lines only because of a style. So text of
elements that a mail program may show apart is never joined into one word or
amount, while text inside of one, as in "$<b>10</b>.00", stays joined.
"""

from __future__ import annotations

import re
from collections import Counter

from .page_links import absolute_links
from .web import _HTMLToText

# Characters without any width. Newsletters pad the line shown in a mailbox's
# list with long runs of them; a single one is part of a word or an emoji.
_NO_WIDTH = "\u00ad\u034f\u200b-\u200f\u2060\ufeff"
_PADDING = re.compile(rf"(?:[^\S\n]|[{_NO_WIDTH}]){{3,}}")
INVISIBLE = re.compile(rf"[\s{_NO_WIDTH}]+")

# How far an element is set apart from the text beside it.
_MARKED = 1  # as raised cents are: two numbers need a space between them
_APART = 2  # in the same line: two words need a space
_LINES = 3  # on lines of its own

_STYLES = (
    (_LINES, re.compile(
        r"(?:^|;)\s*display\s*:\s*(?:block|flex|grid|list-item|table(?!-))", re.I)),
    (_APART, re.compile(
        r"(?:^|;)\s*(?:display\s*:(?!\s*inline\s*(?:[;!]|$))|float\s*:(?!\s*none)"
        r"|position\s*:\s*[af]|(?:margin|padding|top|right|bottom|left)[\w-]*\s*:[^;]*[1-9]"
        r"|border(?!-top|-bottom)[\w-]*\s*:[^;]*(?:solid|dotted|dashed|double))", re.I)),
    (_MARKED, re.compile(
        r"(?:^|;)\s*(?:vertical-align\s*:\s*(?:su|t|[^;]*[1-9])"
        r"|text-decoration[^:;]*:[^;]*through)", re.I)),
)
_BOX = re.compile(r"(?:^|;)\s*display\s*:\s*(?:inline-)?(?:flex|grid)", re.I)

# Next to these a space is never needed.
_OPENING = "([{\"'‘“«"
_CLOSING = ".,;:!?)]}\"'’”»%…"
_IMAGE = re.compile(r"\[image: ([^\]]*)\]")


def _look(style: str) -> tuple[int, bool]:
    """How far a style sets an element apart, and whether its children are set apart too."""
    level = next((level for level, pattern in _STYLES if pattern.search(style)), 0)
    return level, bool(level and _BOX.search(style))


class _MailText(_HTMLToText):
    """A mail has no menus to leave out, so only code is skipped."""

    _SKIP_TAGS = frozenset({"script", "style"})
    _BLOCK_TAGS = _HTMLToText._BLOCK_TAGS | {
        "address", "article", "aside", "blockquote", "caption", "center", "dd", "details",
        "dialog", "dir", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h5",
        "h6", "header", "hgroup", "hr", "legend", "listing", "main", "menu", "nav", "ol", "pre",
        "search", "section", "summary", "table", "ul", "xmp",
    }
    # Drawn in the line, with something of their own beside the text.
    _DRAWN_TAGS = frozenset({
        "audio", "button", "canvas", "embed", "iframe", "img", "input", "marquee", "meter",
        "object", "optgroup", "option", "progress", "q", "select", "svg", "textarea", "video",
    })
    # Digits in these are another number than those beside them: raised cents, an old price.
    _MARKED_TAGS = frozenset({"big", "del", "ins", "s", "small", "strike", "sub", "sup"})
    _EMPTY_TAGS = frozenset({
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
        "source", "track", "wbr",
    })

    def __init__(self) -> None:
        super().__init__()
        self.base = ""
        self.links: list[tuple[str, str]] = []
        self._link = ("", "", 0)  # the open one: address, name, where its text begins
        self._after_link = False
        self._apart = 0  # from the text before
        # What the mail's style sheet says of a tag, ".class" or "#id".
        self._sheet: dict[str, tuple[int, bool]] = {}
        self._open: list[tuple[str, int, bool]] = []
        self._opened: Counter[str] = Counter()

    def _part(self, level: int) -> None:
        if level == _LINES:
            self._pending_gap = "\n"
        self._apart = max(self._apart, level)

    def _read_sheet(self, css: str) -> None:
        """A rule may be for another place or a small screen: it adds a space, not a line."""
        first, *others = css.split("/*")
        css = first + "".join(other.partition("*/")[2] for other in others)
        for rule in css.split("}"):
            selectors, _, style = rule.rpartition("{")
            level, box = _look(style)
            if not level:
                continue
            for selector in selectors.rpartition("{")[2].split(","):
                # Its element comes last, and that one's class: "td > a.line:hover" is ".line".
                element = re.split(r"[\s>+~]", selector.strip())[-1]
                names = re.findall(r"[.#]?[\w-]+", re.split(r"[:\[]", element)[0])
                if names:
                    name = names[-1] if names[-1][0] in ".#" else names[-1].lower()
                    known = self._sheet.get(name, (0, False))
                    self._sheet[name] = (max(known[0], min(level, _APART)), known[1] or box)

    def _stands(self, tag: str, values: dict[str, str]) -> tuple[int, bool]:
        """How far an element is set apart, and whether its children are."""
        level, box = _look(values.get("style", ""))
        classes = values.get("class", "").split()
        for name in (tag, "#" + values.get("id", ""), *("." + name for name in classes)):
            ruled, holds = self._sheet.get(name, (0, False))
            level, box = max(level, ruled), box or holds
        if tag in self._DRAWN_TAGS or (self._open and self._open[-1][2]):
            level = max(level, _APART)
        elif tag in self._MARKED_TAGS:
            level = max(level, _MARKED)
        return level, box

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if self._skipping:
            return
        values = {name: value or "" for name, value in attrs}
        level, box = self._stands(tag, values)
        if tag == "a":
            self.end_link()  # a link cannot hold another one
            if self._after_link:
                level = max(level, _APART)
            name = values.get("aria-label") or values.get("title") or ""
            self._link = (values.get("href", "").strip(), name, len(self._text))
        elif tag == "base":
            self.base = self.base or values.get("href", "")
        self._part(level)
        alt = " ".join(values.get("alt", "").split()) if tag == "img" else ""
        if alt:
            self.handle_data(f"[image: {alt}]")
            self._part(level)
        if tag not in self._EMPTY_TAGS:
            self._open.append((tag, level, box))
            self._opened[tag] += 1

    def handle_endtag(self, tag: str) -> None:
        skipped = bool(self._skipping)
        super().handle_endtag(tag)
        if skipped:
            return
        if tag == "a":
            self.end_link()
        while self._opened[tag]:  # with what was left open inside of it
            name, level, _ = self._open.pop()
            self._opened[name] -= 1
            self._part(level)
            if name == tag:
                break
        if tag in self._BLOCK_TAGS and tag != "br":
            self._part(_LINES)

    def handle_data(self, data: str) -> None:
        if self._skipping:
            if self._skipping[-1] == "style":
                self._read_sheet(data)
            return
        before, after = self._text[-1][-1:] if self._text else "", data[:1]
        if (
            before.isdigit() and (after.isdigit() or after in "$€£¥")
            if self._apart == _MARKED
            else self._apart and before not in _OPENING and after not in _CLOSING
        ):
            self._pending_gap = self._pending_gap or " "
        self._apart, self._after_link = 0, False
        super().handle_data(data)

    def end_link(self) -> None:
        address, name, start = self._link
        if address:
            label = _IMAGE.sub(r"\1", "".join(self._text[start:]))
            self.links.append((label if INVISIBLE.sub("", label) else name, address))
            self._after_link = True
        self._link = ("", "", 0)


def read_html(html: str) -> tuple[str, list[tuple[str, str]]]:
    """The mail's text ("" when it shows none), and each link as (label, address)."""
    parser = _MailText()
    parser.feed(html)
    parser.close()  # it holds back a last text with an "&"
    parser.end_link()
    text = _PADDING.sub(" ", parser.get_text())
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text if INVISIBLE.sub("", text) else "", absolute_links(parser.links, parser.base)
