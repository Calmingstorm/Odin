"""An HTML mail as the text its reader sees, with its links (#910).

"Total $10" and "20 items" can be two lines only because of a style. So text of
elements that a mail program may show apart is never joined into one word or
amount, while text inside of one, as in "$<b>10</b>.00", stays joined.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import NamedTuple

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

# Comments; and quotes, brackets and escapes, in which the signs "{};," have no meaning.
_ASIDE = re.compile(
    r"""/\*.*?(?:\*/|\Z)|<!--|-->
      |\\.|"(?:[^"\\\n]|\\.)*+"|'(?:[^'\\\n]|\\.)*+'|\([^()"']*\)""", re.S | re.X)
_HIDDEN = str.maketrans("{};,", "\ue000\ue001\ue002\ue003")
_SHOWN = {hidden: sign for sign, hidden in _HIDDEN.items()}
# A selector in parts: a test of an attribute, a state like ":first-child", the name of a tag,
# ".class" or "#id", and how the element after it stands to this one.
_PART = re.compile(
    r"""\[\s*(?P<attribute>[\w-]+)\s*(?:(?P<test>[~|^$*]?)=\s*
            (?:(?P<quote>["'])(?P<quoted>(?:\\.|(?!(?P=quote))[^\\])*)(?P=quote)
              |(?P<bare>(?:[\w-]|\\.)+))\s*[is]?\s*)?\]
      | (?P<state>::?[\w-]+)(?:\([^()]*\))?
      | (?P<name>[.#]?(?:[\w-]|\\[0-9a-f]{1,6}\s?|\\.)+)
      | \s*(?P<link>[>+~\s])\s*
      | \*
      | (?P<unknown>.)""", re.X | re.I | re.S)
_ESCAPE = re.compile(r"\\(?:([0-9a-f]{1,6})\s?|(.))", re.I | re.S)
# A selector with one of these is about a part of an element, or only for while somebody
# points at it, or it is not understood: it does not count.
_NOT_COUNTED = re.compile(r"::|:(?:hover|active|focus|before|after|first-l|is|where|has)", re.I)
_TESTS: dict[str, Callable[[str, str], bool]] = {
    "": str.__eq__, "^": str.startswith, "$": str.endswith, "*": str.__contains__,
    "~": lambda text, value: value in text.split(),
    "|": lambda text, value: f"{text}-".startswith(f"{value}-"),
}
# These two are open from the start, as a mail can leave their tags out.
_AROUND = ("html", "body")

# Next to these a space is never needed.
_OPENING = "([{\"'‘“«"
_CLOSING = ".,;:!?)]}\"'’”»%…"
_IMAGE = re.compile(r"\[image: ([^\]]*)\]")


def _look(style: str) -> tuple[int, bool]:
    """How far a style sets an element apart, and whether its children are set apart too."""
    level = next((level for level, pattern in _STYLES if pattern.search(style)), 0)
    return level, bool(level and _BOX.search(style))


def _plain(css: str) -> str:
    """A name or value without the escapes of CSS: "sm\\:block" is "sm:block"."""
    return _ESCAPE.sub(
        lambda match: chr(min(int(match[1], 16), 0x10FFFF)) if match[1] else match[2], css,
    ).translate(_SHOWN).lower()


class _Step(NamedTuple):
    """What a selector wants of one element."""

    names: frozenset[str]  # "td", ".total", "#pay", "[href]"
    tests: tuple[tuple[str, str, str], ...]  # an attribute, one of _TESTS, and the value
    in_parent: bool  # the next step is about its parent, not about any element around it
    price: int  # the work of one comparison


def _steps(selector: str) -> tuple[_Step, ...]:
    """What a selector wants of an element, and then of those around it, from the inside out.

    () is for one that does not count, or is not understood. A state like ":first-child" and
    an element beside this one are left out: the rule then counts for more than it is for.
    """
    selector = selector.strip()
    if not 0 < len(selector) <= 300:  # no real one is as long
        return ()
    steps: list[_Step] = []
    names: list[str] = []
    tests: list[tuple[str, str, str]] = []
    in_parent = False

    def step() -> _Step:
        price = 1 + (len(names) + sum(len(value) for _, _, value in tests)) // 4
        return _Step(frozenset(names), tuple(tests), in_parent, price)

    for part in _PART.finditer(selector):
        attribute, state, name, link = part.group("attribute", "state", "name", "link")
        if link:
            if link not in "+~":
                steps.append(step())
                in_parent = link == ">"
            names, tests = [], []
        elif attribute:
            names.append(f"[{attribute.lower()}]")
            test, value = part["test"], _plain(part["quoted"] or part["bare"] or "")
            if test and not value:
                return ()  # a test for an empty part fails
            if test is not None:
                tests.append((attribute.lower(), test, value))
        elif name:
            names.append(_plain(name))
        elif state and state.lower() == ":root":
            names.append("html")
        elif part["unknown"] or (state and _NOT_COUNTED.match(state)):
            return ()
    return (step(), *reversed(steps))


class _Sheet:
    """The rules of a mail's style sheets that set elements apart."""

    def __init__(self) -> None:
        self._rules: dict[str, dict[tuple[_Step, ...], tuple[int, bool]]] = {}
        # Of each open element its names, and its attributes.
        self._opened: list[tuple[frozenset[str], dict[str, str]]] = [
            (frozenset((tag,)), {}) for tag in _AROUND]
        # After so much work no rule counts any more. Real mails need up to 12,000.
        self._left = 500_000

    def read(self, css: str) -> None:
        """A rule may be for another place or a small screen: it adds a space, not a line."""
        css = _ASIDE.sub(
            lambda match: "" if match[0][0] in "/<-" else match[0].translate(_HIDDEN), css)
        for rule in css.split("}"):
            selectors, _, style = rule.rpartition("{")
            level, box = _look(style)
            if not level:
                continue
            for selector in selectors.rpartition("{")[2].rpartition(";")[2].split(","):
                steps = _steps(selector)
                if steps:
                    # Kept under one name, so that few rules are tried for an element.
                    rules = self._rules.setdefault(min(steps[0].names, default=""), {})
                    known = rules.get(steps, (0, False))
                    rules[steps] = max(known[0], min(level, _APART)), known[1] or box

    def open(self, tag: str, values: dict[str, str]) -> tuple[int, bool]:
        """Open an element, and say how far the rules set it apart, and its children."""
        values = {name: value[:1000].lower() for name, value in values.items()}
        names = frozenset((
            tag, "#" + values.get("id", ""),
            *("." + name for name in values.get("class", "").split()),
            *(f"[{name}]" for name in values)))
        place = _AROUND.index(tag) if tag in _AROUND else len(self._opened)
        self._opened[place:place + 1] = [(names, values)]
        level, box = 0, False
        for name in ("", *names):
            rules = self._rules.get(name, {})
            self._left -= len(rules)
            if self._left < 0:
                break
            for steps, (ruled, holds) in rules.items():
                if (ruled > level or holds > box) and self._fits(steps, place):
                    level, box = max(level, ruled), box or holds
        return level, box

    def close(self) -> None:
        self._opened.pop()

    def _fits(self, steps: tuple[_Step, ...], place: int) -> bool:
        """Whether the element at *place*, and those around it, are what a selector wants."""
        places: Sequence[int] = [place]
        for step in steps:
            self._left -= len(places) * step.price
            if self._left < 0:
                return False
            places = [
                n for n in places if step.names <= self._opened[n][0] and all(
                    _TESTS[test](self._opened[n][1][attribute], value)
                    for attribute, test, value in step.tests)
            ]
            if not places:
                return False
            places = [n - 1 for n in places if n] if step.in_parent else range(places[-1])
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
        self._open = [(tag, 0, False) for tag in _AROUND]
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
        if tag in self._DRAWN_TAGS or self._open[-1][2]:
            level = max(level, _APART)
        elif tag in self._MARKED_TAGS:
            level = max(level, _MARKED)
        return level, box

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if self._skipping or tag == "head":
            return
        if tag == "tr" and self._open[-1][0] == "table":
            self.handle_starttag("tbody", [])  # as a browser does, for "tbody > tr"
        # Of an attribute that is there twice the first one counts.
        values = {name: value or "" for name, value in reversed(attrs)}
        level, box = self._open_one(tag, values)
        if tag in _AROUND:
            self._open[_AROUND.index(tag)] = (tag, level, box)
            return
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
