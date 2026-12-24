"""An HTML mail as the text its reader sees, with its links (#910).

"Total $10" and "20 items" can be two lines only because of a style. So text of
elements that a mail program may show apart is never joined into one word or
amount, while text inside of one, as in "$<b>10</b>.00", stays joined.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence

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

_COMMENT = re.compile(r"/\*.*?(?:\*/|\Z)|<!--|-->", re.S)
# A test in a selector: of an attribute, or like ":first-child".
_TEST = re.compile(
    r"\[\s*([\w-]+)\s*(?:([~|^$*]?)=\s*[\"']?([^\"'\[\]]*+)[^\[\]]*+)?\]"
    r"|:[\w-]+(?:\([^()]*\))?")
# Selectors of no element, of a part of one, or only for while somebody points at it.
_NOT_SHOWN = re.compile(r"^@|::|:(?:root|hover|active|focus|before|after|first-l)", re.I)

# Next to these a space is never needed.
_OPENING = "([{\"'‘“«"
_CLOSING = ".,;:!?)]}\"'’”»%…"
_IMAGE = re.compile(r"\[image: ([^\]]*)\]")


def _look(style: str) -> tuple[int, bool]:
    """How far a style sets an element apart, and whether its children are set apart too."""
    level = next((level for level, pattern in _STYLES if pattern.search(style)), 0)
    return level, bool(level and _BOX.search(style))


def _names(tag: str, values: dict[str, str]) -> tuple[list[str], str]:
    """What a selector can call an element: "" (any), "<a,", ",#pay,", ",.x,", ",.line,".
    And all it can ask for as one text: "<a,#pay,.x,.line,{X.LINE}[class][href]"."""
    classes = values.get("class", "")[:300].lower().split()
    called = [f"#{values.get('id', '').lower()}", *("." + name for name in classes)]
    text = f"<{tag},{','.join(called)},{{{'.'.join(classes).upper()}}}"
    text += "".join(f"[{name}]" for name in values)
    return ["", f"<{tag},", *(f",{name}," for name in called)], text[:1000]


def _wanted(match: re.Match[str]) -> str:
    """What the text of an element holds that passes a test: of values only the class counts."""
    name, test, value = match[1], match[2], ".".join((match[3] or "").split())
    if name is None:
        return "*"  # left out, so the rule counts for more elements than it is for
    if name.lower() != "class" or test is None:
        return f'"[{name.lower()}]"'
    if test == "~":
        return f'",.{value.lower()},"'
    start = "" if test in ("$", "*") else "{"
    end = "}" if test in ("", "$") else ""
    return f'"{start}{value.upper()}{end}"'


def _steps(selector: str) -> tuple[tuple[tuple[str, ...], str | None], ...]:
    """A selector as names of an element and of those around it, the element first.

    With each comes ">" if the next one is its parent.
    """
    selector = " ".join(selector.split())
    if not 0 < len(selector) <= 500 or _NOT_SHOWN.search(selector):
        return ()
    links = re.split(r" ?([>+~]) ?| ", _TEST.sub(_wanted, selector).strip())
    steps: list[tuple[tuple[str, ...], str | None]] = []
    for link, element in zip([None, *links[1::2]], links[::2], strict=True):
        names = tuple(
            name[1:-1] if name[0] == '"' else f",{name.lower()}," if name[0] in ".#"
            else f"<{name.lower()},"
            for name in re.findall(r'"[^"]*"|[.#]?[\w-]+', element or "")
        )
        if link in ("+", "~") and steps:
            link = steps.pop()[1]  # one beside it is not open any more
        steps.append((names, link))
    while len(steps) > 1 and set(steps[0][0]) <= {"<html,", "<body,"}:
        del steps[0]  # a mail can leave these tags out
    return tuple(reversed(steps))


class _Sheet:
    """The rules of a mail's style sheets that set elements apart."""

    def __init__(self) -> None:
        self._rules: dict[str, dict[tuple, tuple[int, bool]]] = {}
        self._opened: list[str] = []  # of each open element, all that a selector can ask for
        # After so much work no rule counts any more. Real mails need up to 15,000.
        self._work = 500_000

    def read(self, css: str) -> None:
        """A rule may be for another place or a small screen: it adds a space, not a line."""
        css = _COMMENT.sub("", css)
        for rule in css.split("}"):
            selectors, _, style = rule.rpartition("{")
            level, box = _look(style)
            if not level:
                continue
            for selector in selectors.rpartition("{")[2].rpartition(";")[2].split(","):
                steps = _steps(selector)
                if steps:
                    names = steps[0][0]
                    # Kept under one name, so that few rules are tried for an element.
                    key = next((name for name in names if name[0] in "<,"), "")
                    rules = self._rules.setdefault(key, {})
                    known = rules.get(steps, (0, False))
                    rules[steps] = max(known[0], min(level, _APART)), known[1] or box

    def open(self, tag: str, values: dict[str, str]) -> tuple[int, bool]:
        """Open an element, and say how far the rules set it apart, and its children."""
        names, element = _names(tag, values)
        self._opened.append(element)
        level, box = 0, False
        for name in names:
            rules = self._rules.get(name, {})
            self._work -= len(rules)
            if self._work < 0:
                break
            for steps, (ruled, holds) in rules.items():
                if (ruled > level or holds > box) and self._fits(steps):
                    level, box = max(level, ruled), box or holds
        return level, box

    def close(self) -> None:
        self._opened.pop()

    def _fits(self, steps: tuple[tuple[tuple[str, ...], str | None], ...]) -> bool:
        """Whether the element opened last, and those around it, are what a selector names."""
        places: Sequence[int] = [len(self._opened) - 1]
        for names, link in steps:
            self._work -= len(places) * (1 + len("".join(names)) // 10)
            if self._work < 0:
                return False
            places = [n for n in places if all(name in self._opened[n] for name in names)]
            if not places:
                return False
            places = [n - 1 for n in places if n] if link else range(places[-1])
        return True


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
        self._sheet = _Sheet()
        self._open: list[tuple[str, int, bool]] = []
        self._opened: Counter[str] = Counter()

    def _part(self, level: int) -> None:
        if level == _LINES:
            self._pending_gap = "\n"
        self._apart = max(self._apart, level)

    def _open_one(self, tag: str, values: dict[str, str]) -> tuple[int, bool]:
        """Open an element, and say how far it is set apart, and its children."""
        level, box = _look(values.get("style", ""))
        ruled, holds = self._sheet.open(tag, values)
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
        if tag == "tr" and self._open and self._open[-1][0] == "table":
            self.handle_starttag("tbody", [])  # as a browser does, for "tbody > tr"
        # Of an attribute that is there twice the first one counts.
        values = {name: value or "" for name, value in reversed(attrs)}
        level, box = self._open_one(tag, values)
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
        if tag in self._EMPTY_TAGS:
            self._sheet.close()
        else:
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
            self._sheet.close()
            self._part(level)
            if name == tag:
                break
        if tag in self._BLOCK_TAGS and tag != "br":
            self._part(_LINES)

    def handle_data(self, data: str) -> None:
        if self._skipping:
            if self._skipping[-1] == "style":
                self._sheet.read(data)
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
