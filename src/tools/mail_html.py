"""An HTML mail as the text its reader sees, with its links (#910).

A style can make two lines of "Total $10" and "20 items", or one amount of "$1" and "29.00".
What the styles of a mail do in the end is not worked out here, only what they may do. Words
that one may set apart get a space. Between two numbers that one may set apart the mail's own
tags stay, as in "Total $10</b><b>20 items", so that no amount is ever put together or split.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import NamedTuple

from .page_links import PageParser, absolute_links
from .web import _HTMLToText

# Characters without any width. Newsletters pad the line shown in a mailbox's
# list with long runs of them; a single one is part of a word or an emoji.
_NO_WIDTH = "\u00ad\u034f\u200b-\u200f\u2060\ufeff"
_PADDING = re.compile(rf"(?:[^\S\n]|[{_NO_WIDTH}]){{3,}}")
INVISIBLE = re.compile(rf"[\s{_NO_WIDTH}]+")

# How far an element is set apart from the text beside it.
_MARKED = 1  # as raised or struck digits are: that matters only between two numbers
_APART = 2  # in the same line
_LINES = 3  # on lines of its own

# What a declaration may do, written as "margin:0 4px".
_SETS_APART = re.compile(
    r"display:(?!(?:inline|contents)$)|float:(?!none)|position:[af]|content:"
    r"|(?:margin|padding|left|right|inset)(?!-top|-bottom)[\w-]*:.*(?:[1-9]|var\()"
    r"|border(?!-top|-bottom)[\w-]*:(?!0).*"
    r"(?:solid|dotted|dashed|double|groove|ridge|inset|outset|var\()")
_MARKS = re.compile(
    r"vertical-align:(?!baseline)|(?:top|bottom):.*[1-9]|text-decoration[\w-]*:.*through"
    r"|font(?:-size)?:|opacity:|visibility:")
_AS_A_BLOCK = re.compile(r"display:(?:block|table|list-item|flex|grid)$")
_IN_A_LINE = re.compile(
    r"display:(?!(?:block|table|list-item|flex|grid)$)|float:(?!none)|position:[af]")
_AS_A_ROW = re.compile(r"display:.*(?:flex|grid|box)")

# In CSS: comments, quotes, and the escapes that can be in front of one.
_ASIDE = re.compile(
    r"""/\*.*?(?:\*/|\Z)|<!--|-->|\\.|"(?:[^"\\\n]|\\.)*+"?|'(?:[^'\\\n]|\\.)*+'?""", re.S)
_WORDS = re.compile(r"""["'][\w\s-]*["']""")
# In a selector: [class="line"] or [id=pay], and any other test or state.
_NAME_TEST = re.compile(
    r"""\[ ?(class|id) ?~?= ?["']?(?:[^"'\[\]]* )?([\w-]+) ?["']? ?[is]? ?\]""")
_OTHER_TEST = re.compile(r"\[[^\[\]]*\]|\([^()]*\)")
_NAMES = re.compile(r"\*?[\w%-]*(?:[.#][\w%-]+)*")

# Two numbers that touch, or the two parts of one.
_NUMBER_ENDS = re.compile(r"\d[.,:/'’–-]?$")
_NUMBER_BEGINS = re.compile(r"[.,:/'’–-]?\d")
# Next to these a space is never needed.
_OPENING = "([{\"'‘“«"
_CLOSING = ".,;:!?)]}\"'’”»%…"
_IMAGE = re.compile(r"\[image: ([^\]]*)\]")


class _Look(NamedTuple):
    """What styles may do to an element."""

    level: int = 0  # set it apart from the text beside it
    in_line: bool = False  # if it is a block: put it beside other text
    row: bool = False  # put its children beside each other
    block: bool = False  # give it lines of its own


class _Open(NamedTuple):
    """An element, as it stands to the text around it."""

    level: int = 0
    sure: bool = False  # it is a block, a cell or a picture
    beside: bool = False  # a style can put it, and all blocks in it, beside other text
    row: bool = False
    around: bool = False  # the element around it is such a row


def _clean(css: str) -> str:
    """CSS in small letters, without comments, and without quotes that hold more than words."""
    return " ".join(_ASIDE.sub(
        lambda match: " " if match[0][0] in "/<-" else match[0]
        if match[0][0] == "\\" or _WORDS.fullmatch(match[0]) else "", css.lower()).split())


def _look(css: str) -> _Look:
    """What the declarations of a rule, or of an element itself, may do."""
    pairs = (declaration.partition(":") for declaration in css.split(";"))
    texts = [f"{name.strip()}:{value.partition('!')[0].strip()}" for name, _, value in pairs]

    def one(pattern: re.Pattern[str]) -> bool:
        return any(pattern.match(text) for text in texts)

    return _Look(
        _APART if one(_SETS_APART) else _MARKED if one(_MARKS) else 0,
        one(_IN_A_LINE), one(_AS_A_ROW), one(_AS_A_BLOCK))


def _name(selector: str) -> str:
    """The name of the elements that a rule is for: ".line" of "td > a.line:hover".

    "" stands for all of them: for "*", or when the name is not a plain one. So a rule can
    count for more elements than it is for, but not for fewer.
    """
    last = re.split(r"[\s>+~]", selector.strip())[-1].partition(":")[0]
    if "\\" in selector or not _NAMES.fullmatch(last):
        return ""
    return re.split(r"(?=[.#])", last)[-1].strip("*")


class _Sheets(PageParser):
    """What the rules in a mail's style sheets may do, by the name of the element."""

    def __init__(self) -> None:
        super().__init__()
        self.looks: dict[str, _Look] = {}
        self._css: list[str] = []

    def handle_data(self, data: str) -> None:
        if self.cdata_elem == "style":
            self._css.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "style":
            return
        parts = [*re.split(r"([{}])", _clean("".join(self._css))), "}"]
        self._css = []
        rules: list[tuple[set[str], list[str]]] = [(set(), [])]  # names and declarations
        around = [rules[0]]  # one rule can be in another
        for text, sign in zip(parts[::2], parts[1::2], strict=True):
            style, _, selectors = text.rpartition(";") if sign == "{" else (text, "", "")
            around[-1][1].append(style)
            if sign == "}":
                del around[max(1, len(around) - 1):]
            elif selectors.strip().startswith("@"):
                around.append(around[-1])  # "@media" is no rule itself
            else:
                selectors = _NAME_TEST.sub(
                    lambda match: ".#"[match[1] == "id"] + match[2], selectors)
                selectors = _OTHER_TEST.sub(":", selectors)
                rules.append(({_name(one) for one in selectors.split(",") if one.strip()}, []))
                around.append(rules[-1])
        for names, styles in rules:
            # A rule may be for another place or a small screen: it gives no line of its own.
            look = _look(";".join(styles))._replace(block=False)
            for name in names if any(look) else ():
                self.looks[name] = _together(look, self.looks.get(name, _Look()))


def _together(*looks: _Look) -> _Look:
    return _Look(*(max(values) for values in zip(*looks, strict=True)))


class _MailText(_HTMLToText):
    """A mail has no menus to leave out: only what is never shown is skipped."""

    _SKIP_TAGS = _HTMLToText._HEAD_SKIP_TAGS | {"script", "style"}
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
    # Digits in these are often another number than those beside them: raised cents, an old price.
    _MARKED_TAGS = frozenset({"big", "del", "ins", "s", "small", "strike", "sub", "sup"})
    _EMPTY_TAGS = frozenset({
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
        "source", "track", "wbr",
    })

    def __init__(self, looks: dict[str, _Look]) -> None:
        super().__init__()
        self.base = ""
        self.links: list[tuple[str, str]] = []
        self._link = ("", "", 0)  # the open one: address, name, where its text begins
        self._after_link = False
        self._looks = looks
        self._open: defaultdict[str, list[_Open]] = defaultdict(list)  # by tag
        # A mail can leave out the tag of its body.
        self._row = self._styled("body", {}).row
        self._last, self._end = "", 0  # the text before: its last characters, and where it ends
        self._between = _Open()  # what the elements between it and the next text do
        self._tags: list[str] = []

    def _styled(self, tag: str, values: dict[str, str]) -> _Look:
        """What the mail's styles may do to an element."""
        names = ["", tag, "#" + values.get("id", "").strip()]
        names += ["." + name for name in values.get("class", "").split()]
        rules = (self._looks.get(name.lower(), _Look()) for name in names)
        return _together(_look(_clean(values.get("style", ""))), *rules)

    def _part(self, one: _Open, level: int) -> None:
        """The text before is set apart by the start or the end of an element."""
        if level == _LINES:
            self._pending_gap = "\n"
        self._between = _Open(max(self._between.level, level), self._between.sure or one.sure,
                              self._between.beside or one.beside)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if self._skipping or tag in ("html", "head"):
            return
        # Of an attribute that is there twice the first one counts.
        values = {name: value or "" for name, value in reversed(attrs)}
        look = self._styled(tag, values)
        if tag == "body":
            self._row = look.row
            return
        own_line, drawn = tag in self._BLOCK_TAGS or look.block, tag in self._DRAWN_TAGS
        apart = drawn or tag in ("td", "th")
        level = max(look.level, _LINES if own_line else _APART if apart or self._row
                    else _MARKED if tag in self._MARKED_TAGS else 0)
        if tag == "a":
            self.end_link()  # a link cannot hold another one
            address = values.get("href", "").strip()
            label = values.get("aria-label") or values.get("title") or ""
            self._link = (address, label, len(self._text))
            level = max(level, _APART if address and self._after_link else 0)
        elif tag == "base":
            self.base = self.base or values.get("href", "")
        one = _Open(level, own_line or apart,
                    self._row or look.in_line or (drawn and "align" in values), look.row, self._row)
        written = " ".join((self.get_starttag_text() or "").split())
        self._tags.append(written if len(written) <= 80 else f"<{tag}>")
        # The line of a block has begun already.
        self._part(one, min(level, _APART) if tag in self._BLOCK_TAGS else level)
        alt = " ".join(values.get("alt", "").split()) if tag == "img" else ""
        if alt:
            self.handle_data(f"[image: {alt}]")
            self._part(one, level)
        if tag not in self._EMPTY_TAGS:
            self._open[tag].append(one)
            self._row = one.row

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """In HTML the slash of "<span/>" means nothing: the element stays open."""
        self.handle_starttag(tag, attrs)
        if self._skipping:  # but this would leave out the rest of the mail
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        skipped = bool(self._skipping)
        super().handle_endtag(tag)
        if skipped:
            return
        if tag == "a":
            self.end_link()
        self._tags.append(f"</{tag}>")
        if self._open[tag]:
            one = self._open[tag].pop()
            self._row = one.around
        else:
            one = _Open(_LINES if tag in ("p", "br") else 0)  # browsers take only these as a start
        self._part(one, one.level)

    def handle_data(self, data: str) -> None:
        if self._skipping:
            return
        before, after = self._text[-1][-1:] if self._text else "", data[:1]
        level, sure, beside, *_ = self._between
        if level == _MARKED:
            numbers = self._last[-1:].isdigit() and after.isdigit()
            words = before.isdigit() and after in "$€£¥"
        else:
            numbers = bool(_NUMBER_ENDS.search(self._last) and _NUMBER_BEGINS.match(data))
            words = before not in _OPENING and after not in _CLOSING
        if level and numbers and (beside or not sure):
            # Only the tags stay between them.
            self._text[self._end:] = [""] * (len(self._text) - self._end)
            self._text[-1] += "".join(self._tags)
            self._pending_gap = ""
        elif level and (numbers or words):
            self._pending_gap = self._pending_gap or " "
        super().handle_data(data)
        self._last, self._end = (self._last + data)[-2:], len(self._text)
        self._between, self._tags, self._after_link = _Open(), [], False

    def end_link(self) -> None:
        address, name, start = self._link
        if address:
            label = _IMAGE.sub(r"\1", "".join(self._text[start:]))
            self.links.append((label if INVISIBLE.sub("", label) else name, address))
            self._after_link = True
        self._link = ("", "", 0)


def read_html(html: str) -> tuple[str, list[tuple[str, str]]]:
    """The mail's text ("" when it shows none), and each link as (label, address)."""
    sheets = _Sheets()
    sheets.feed(html + "</style>")
    parser = _MailText(sheets.looks)
    parser.feed(html)
    parser.close()  # it holds back a last text with an "&"
    parser.end_link()
    text = _PADDING.sub(" ", parser.get_text())
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text if INVISIBLE.sub("", text) else "", absolute_links(parser.links, parser.base)
