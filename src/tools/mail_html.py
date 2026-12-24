"""An HTML mail as the text its reader sees, with its links (#910).

A style can make two lines of "Total $10" and "20 items", or one amount of "$1" and "29.00",
and it can hide either of them. What the styles of a mail do in the end is not worked out here.
So between two numbers the tag that decides it stays, as in "Total $10<b class="line">20 items",
unless they certainly are one number or stand on two lines. Words that a style may set apart
get a space.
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
_UNSEEN = re.compile(rf"[{_NO_WIDTH}]+")
_PADDING = re.compile(rf"(?:[^\S\n]|[{_NO_WIDTH}]){{3,}}")
INVISIBLE = re.compile(rf"[\s{_NO_WIDTH}]+")

# How the text after some tags stands to the text before them.
_JOINED = 0  # nothing can be between them
_UNSURE = 1  # that depends on the styles
_BESIDE = 2  # in one line, or not even shown: a style decides whether there is a gap
_BELOW = 3  # on another line

# What a declaration may do, written as "margin:0 4px". An unknown value may do anything.
_SETS_APART = re.compile(
    r"all:|content:|display:(?!inline$)|float:(?!none$)|position:(?!(?:static|relative)$)"
    r"|(?:margin|padding|left|right|inset)(?!-top|-bottom)[\w-]*:(?!(?:(?:0[a-z%]*|auto) ?)+$)"
    r"|border(?!-top|-bottom)[\w-]*:(?!0[a-z]* ).*"
    r"(?:solid|dotted|dashed|double|groove|ridge|inset|outset|var\()")
_IN_A_LINE = re.compile(
    r"all:|display:(?!(?:block|table|list-item|flex|grid)$)|float:(?!none$)"
    r"|position:(?!(?:static|relative)$)")
_AS_A_ROW = re.compile(
    r"all:|display:(?!(?:none|block|inline|inline-block|list-item|table[\w-]*)$)")
_AS_A_BLOCK = re.compile(r"display:(?:block|table|list-item|flex|grid)$")

# In CSS: comments, quotes, and the escapes that can be in front of one.
_ASIDE = re.compile(
    r"""/\*.*?(?:\*/|\Z)|<!--|-->|\\.|"(?:[^"\\\n]|\\.)*+"?|'(?:[^'\\\n]|\\.)*+'?""", re.S)
_WORDS = re.compile(r"""["'][\w\s-]*["']""")
# In a selector: [class="line"] or [id=pay], and any other test or state.
_NAME_TEST = re.compile(r"""\[ ?(class|id) ?~?= ?(["']?)([\w-]+)\2 ?\]""")
_OTHER_TEST = re.compile(r"\[[^\[\]]*\]|\([^()]*\)")
_NAMES = re.compile(r"\*?[\w%-]*(?:[.#][\w%-]+)*")

# Two numbers that would touch, or the parts of one.
_SIGN = r"[.,:/'’‐-―−-]"
_NUMBER_ENDS = re.compile(rf"\d{_SIGN}?$")
_NUMBER_BEGINS = re.compile(rf"{_SIGN}?\d")
_ONLY_A_SIGN = re.compile(_SIGN)
# Next to these a space is never needed.
_OPENING = "([{\"'‘“«"
_CLOSING = ".,;:!?)]}\"'’”»%…"
_IMAGE = re.compile(r"\[image: ([^\]]*)\]")


class _Look(NamedTuple):
    """What styles may do to an element."""

    apart: bool = False  # set it apart from the text beside it
    in_line: bool = False  # put it, with all that is in it, beside other text
    row: bool = False  # put its children beside each other
    block: bool = False  # give it a line of its own


class _Open(NamedTuple):
    """An element, as it stands to the text around it."""

    place: int = _JOINED  # if this is all there is between two numbers
    gap: str = ""  # between two words
    depth: int = 0
    row: bool = False
    around: bool = False  # the element around it is such a row


def _clean(css: str) -> str:
    """CSS in small letters, without comments, and without quotes that hold more than words."""
    css = _ASIDE.sub(
        lambda match: match[0] if match[0][0] == "\\" or _WORDS.fullmatch(match[0]) else " ",
        css.casefold())
    return re.sub(r"[ \t\r\n\f]+", " ", css).strip()


def _look(css: str) -> _Look:
    """What the declarations of a rule, or of an element itself, may do."""
    pairs = (declaration.partition(":") for declaration in css.split(";"))
    texts = [f"{name.strip().removeprefix('-webkit-')}:{value.partition('!')[0].strip()}"
             for name, _, value in pairs]
    return _Look(*(any(pattern.match(text) for text in texts)
                   for pattern in (_SETS_APART, _IN_A_LINE, _AS_A_ROW, _AS_A_BLOCK)))


def _name(selector: str) -> str:
    """The name of the elements that a rule is for: ".line" of "td > a.line:hover".

    "" stands for all of them: for "*", or when the name is not a plain one. So a rule can
    count for more elements than it is for, but not for fewer.
    """
    last = re.split("[ >+~]", selector.strip())[-1].partition(":")[0]
    if set(selector) & set("\\()[]") or not _NAMES.fullmatch(last):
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
                    lambda match: ".#"[match[1] == "id"] + match[3], selectors)
                selectors = _OTHER_TEST.sub(":", selectors)
                rules.append(({_name(one) for one in selectors.split(",") if one.strip()}, []))
                around.append(rules[-1])
        for names, styles in rules:
            # A rule may be for another place or a small screen: it gives no line of its own.
            look = _look(";".join(styles))._replace(block=False)
            for name in names:
                self.looks[name] = _together(look, self.looks.get(name, look))


def _together(*looks: _Look) -> _Look:
    return _Look(*(any(values) for values in zip(*looks, strict=True)))


class _MailText(_HTMLToText):
    """A mail has no menus to leave out: only what is never shown is skipped."""

    _SKIP_TAGS = _HTMLToText._HEAD_SKIP_TAGS | {"script", "style"}
    _BLOCK_TAGS = _HTMLToText._BLOCK_TAGS | {
        "address", "article", "aside", "blockquote", "caption", "center", "dd", "details",
        "dialog", "dir", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h5",
        "h6", "header", "hgroup", "hr", "legend", "listing", "main", "menu", "nav", "ol", "pre",
        "search", "section", "summary", "table", "ul", "xmp",
    }
    # Cells, and what is drawn in the line with something of its own beside the text.
    _BOX_TAGS = frozenset({
        "audio", "button", "canvas", "embed", "iframe", "img", "input", "marquee", "meter",
        "object", "optgroup", "option", "progress", "q", "select", "svg", "td", "textarea", "th",
        "video",
    })
    _PLAIN_TAGS = frozenset({"b", "em", "i", "span", "strong", "u", "wbr"})
    _EMPTY_TAGS = frozenset({
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
        "source", "track", "wbr",
    })
    # The end of a heading of any size ends the open one.
    _SAME = dict.fromkeys(("h2", "h3", "h4", "h5", "h6"), "h1")

    def __init__(self, looks: dict[str, _Look]) -> None:
        super().__init__()
        self.base = ""
        self.links: list[tuple[str, str]] = []
        self._link = ("", "", 0)  # the open one: address, name, where its text begins
        self._after_link = False
        self._looks = looks
        self._open: defaultdict[str, list[_Open]] = defaultdict(list)  # by tag
        self._depth = 0  # how many are open
        # A mail can leave out the tag of its body.
        self._row = self._styled("body", {}).row
        self._rows = int(self._row)  # how many such rows are open
        # The text before: its last characters, where it ends, and whether a blank follows it.
        self._last, self._end, self._blank = "", 0, False
        # The tags since then: as shown, the element, and 1 for its start or -1 for its end.
        self._between: list[tuple[str, _Open, int]] = []
        # If the text before is only a sign: where the one before it ends, and the tags there.
        self._sign: tuple[int, str] | None = None

    def _styled(self, tag: str, values: dict[str, str]) -> _Look:
        """What the mail's styles may do to an element."""
        names = ["", tag, "#" + values.get("id", "")]
        names += ["." + name for name in values.get("class", "").split()]
        rules = (self._looks.get(name.casefold(), _Look()) for name in names)
        return _together(_look(_clean(values.get("style", ""))), *rules)

    def _add(self, written: str, one: _Open, step: int = 0) -> None:
        self._between.append((written, one, step))
        if one.gap == "\n":
            self._pending_gap = "\n"

    def _boundary(self) -> tuple[int, str]:
        """How the next text stands to the text before, and the tags that decide it."""
        place, tags, inside = _JOINED, "", 0
        for written, one, step in self._between:
            box = one.place == _BESIDE
            if inside:  # the box with the next text: what else begins in it changes nothing
                inside += step * box
                continue
            if one.place > place or (box and step < 0):  # nor do the lines of a box that ends
                place, tags = one.place, written
            elif one.place == place != _JOINED:
                tags += written
            inside = box and step > 0
        return place, tags

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if self._skipping:
            return
        # Of an attribute that is there twice the first one counts.
        values = {name: value or "" for name, value in reversed(attrs)}
        look = self._styled(tag, values)
        block, cell = tag in self._BLOCK_TAGS, tag in self._BOX_TAGS
        own_line = block or look.block
        box = cell or "hidden" in values or self._row or (
            tag == "table" and values.get("align", "").lower() in ("left", "right"))
        # In a row, a mail can leave out the end of the element before this one.
        plain = tag in self._PLAIN_TAGS and not (
            attrs or self._rows or self._looks.keys() & {"", tag})
        place = (_BESIDE if box or look.in_line else _BELOW if own_line
                 else _JOINED if plain else _UNSURE)
        gap = "\n" if own_line else " " if box or look.apart else ""
        if tag == "a":
            self.end_link()  # a link cannot hold another one
            address = values.get("href", "").strip()
            label = values.get("aria-label") or values.get("title") or ""
            self._link = (address, label, len(self._text))
            gap = gap or (" " if address and self._after_link else "")
        elif tag == "base":
            self.base = self.base or values.get("href", "")
        one = _Open(place, gap, self._depth, look.row, self._row)
        empty = tag in self._EMPTY_TAGS
        written = " ".join((self.get_starttag_text() or "").split())
        if block or cell or tag == "a" or len(written) > 40:
            written = f"<{tag}>"
        self._add(written, one, 0 if empty else 1)
        if block:  # its line has begun already
            self._pending_gap = ""
        alt = " ".join(values.get("alt", "").split()) if tag == "img" else ""
        if alt:
            self.handle_data(f"[image: {alt}]")
            self._add(written, one)
        if not empty:
            self._open[self._SAME.get(tag, tag)].append(one)
            self._depth += 1
            self._row = one.row
            self._rows += one.row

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
        if ends := self._open[self._SAME.get(tag, tag)]:
            one = ends.pop()
            self._row = one.around
            self._rows -= one.row
            self._depth -= 1
            if one.depth != self._depth:  # what was opened in it stays open
                one = one._replace(place=max(one.place, _UNSURE))
        else:  # browsers take only these as a start
            one = _Open(_BELOW, "\n") if tag in ("p", "br") else _Open()
        self._add(f"</{tag}>", one, -1)

    def handle_data(self, data: str) -> None:
        seen = _UNSEEN.sub("", data)
        text = seen.strip()
        if self._skipping or not text:
            super().handle_data(data)
            self._blank |= bool(seen and not self._skipping)
            return
        place, tags = self._boundary()
        # A blank beside a box is not always shown.
        touch = place == _BESIDE or (
            place != _BELOW and not self._blank and seen[0] == text[0])
        sign = None
        if touch and _NUMBER_ENDS.search(self._last) and _NUMBER_BEGINS.match(text):
            if self._sign:
                self._keep(*self._sign, self._end - 1)
            self._keep(self._end, tags, len(self._text))
            self._pending_gap, data = "", data.lstrip()
        else:
            if touch and _ONLY_A_SIGN.fullmatch(text):
                sign = (self._end, tags)
            before = self._text[-1][-1:] if self._text else ""
            if any(one.gap for _, one, _ in self._between) and (
                    before not in _OPENING and text[0] not in _CLOSING):
                self._pending_gap = self._pending_gap or " "
        super().handle_data(data)
        self._last, self._end = (self._last + text)[-2:], len(self._text)
        self._between, self._blank, self._sign = [], seen[-1].isspace(), sign
        self._after_link = False

    def _keep(self, start: int, tags: str, end: int) -> None:
        """Between these two parts of the text only the tags stay."""
        self._text[start - 1] = self._text[start - 1].rstrip() + tags
        self._text[start:end] = [""] * (end - start)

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
    if re.search(r"<link\b|@import\b", html, re.I):  # a style sheet that is not in the mail
        sheets.looks.setdefault("", _Look())
    parser = _MailText(sheets.looks)
    parser.feed(html)
    parser.close()  # it holds back a last text with an "&"
    parser.end_link()
    text = _PADDING.sub(lambda run: " " if re.search(r"\s", run[0]) else "", parser.get_text())
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text if INVISIBLE.sub("", text) else "", absolute_links(parser.links, parser.base)
