"""An HTML mail as the text its reader sees, with its links (#910).

A style can make two lines of "Total $10" and "20 items", or one amount of "$1" and "29.00",
and it can hide either of them. What the styles of a mail do in the end is not worked out here.
So between two numbers the tag that decides it stays, as in "Total $10<b class="line">20 items",
unless they certainly are one number or stand on two lines. Words that a style may set apart
get a space. Text with a style that usually hides it is marked, as in "<hidden?>-</hidden?>$42",
and so is text that is struck out, quoted or in a numbered list: "<s>$20</s> $10". An empty cell
stays, as "<td></td>", where the columns of a table would shift without it, and one with only a
picture as "[image]". A cell crossing two such columns reads "<td colspan=2>...</td>".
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
    r"all:|content:|display:(?!(?:inline|none)$)|float:(?!none$)"
    r"|position:(?!(?:static|relative)$)"
    r"|(?:margin|padding|left|right|inset)(?!-top|-bottom)[\w-]*:(?!(?:(?:0[a-z%]*|auto) ?)+$)"
    r"|border(?!-top|-bottom)[\w-]*:(?!0[a-z]* ).*"
    r"(?:solid|dotted|dashed|double|groove|ridge|inset|outset|var\()")
_IN_A_LINE = re.compile(
    r"all:|display:(?!(?:block|table|list-item|flex|grid)$)|float:(?!none$)"
    r"|position:(?!(?:static|relative)$)")
_AS_A_ROW = re.compile(
    r"all:|display:(?!(?:none|block|inline|inline-block|list-item|table[\w-]*)$)")
_AS_A_BLOCK = re.compile(r"display:(?:block|table|list-item|flex|grid)$")
_NOT_SHOWN = re.compile(
    r"display:none|visibility:(?:hidden|collapse)|max-height:0[a-z%]*$|opacity:[0.]+%?$"
    r"|color:transparent")
_STRUCK_OUT = re.compile(r"text-decoration(?:-line)?:.*line-through")
_ALIGNED = re.compile(r"white-space:(?:pre|pre-wrap|break-spaces)$")
_UNNUMBERED = re.compile(
    r"display:(?:none|block|inline|inline-block|flex|grid|contents|table[\w-]*)$")

# In CSS: comments, quotes, addresses, and the escapes that can be in front of one.
_ASIDE = re.compile(
    r"""/\*.*?(?:\*/|\Z)|<!--|-->|\\.|"(?:[^"\\\n]|\\.)*+"?|'(?:[^'\\\n]|\\.)*+'?"""
    r"""|url\((?!\s*["'])[^)]*+""", re.S)
_WORDS = re.compile(r"""["'][\w\s-]*["']""")
# Other blocks are for some screens or readers only.
_ANY_SCREEN = re.compile(r"@media (?:only )?(?:all|screen)")
# In a selector: [class="line"] or [id=pay], and any other test or state.
_NAME_TEST = re.compile(r"""\[ ?(class|id) ?~?= ?(["']?)([\w-]+)\2 ?\]""")
_OTHER_TEST = re.compile(r"\[[^\[\]]*\]|\([^()]*\)")
_NAMES = re.compile(r"\*?[\w%-]*(?:[.#][\w%-]+)*")

# Two numbers that would touch, or the parts of one: these signs can be in it.
_SIGN = r"[.,:/'’·⁄٫٬،．，：／－‐-―−-]"
_NUMBER_ENDS = re.compile(rf"\d{_SIGN}?$")
_NUMBER_BEGINS = re.compile(rf"{_SIGN}?\d")
_ONLY_A_SIGN = re.compile(_SIGN)
# Next to these a space is never needed.
_OPENING = "([{\"'‘“«"
_CLOSING = ".,;:!?)]}\"'’”»%…"
_IMAGE = re.compile(r"\[image: ([^\]]*)\]")
_OLD = frozenset({"hidden?", "s", "struck?"})
# In <pre> every blank is shown. There these two stand for them until the text is done.
_KEPT = str.maketrans(" \t", "\ufdd0\ufdd1")
_BLANKS = str.maketrans("\ufdd0\ufdd1", " \t")
_AT_THE_END = re.compile("(?<![\ufdd0\ufdd1])[\ufdd0\ufdd1]++(?=\n|\\Z)")


class _Look(NamedTuple):
    """What styles may do to an element."""

    apart: bool = False  # set it apart from the text beside it
    in_line: bool = False  # put it, with all that is in it, beside other text
    row: bool = False  # put its children beside each other
    block: bool = False  # give it a line of its own
    hidden: bool = False  # not show it
    struck: bool = False  # strike it out
    aligned: bool = False  # show every blank in it
    unnumbered: bool = False  # no list marker, unlike visibility:hidden or opacity:0


_DEFAULT = _Look()


class _Open(NamedTuple):
    """An element, as it stands to the text around it."""

    place: int = _JOINED  # if this is all there is between two numbers
    gap: str = ""  # between two words
    depth: int = 0
    row: bool = False
    around: bool = False  # the element around it is such a row
    aligned: bool = False


class _Cell(NamedTuple):
    column: int
    width: int
    start: int
    end: int
    empty: str  # what stands for the cell if it has no text


class _Table:
    """An open table, and the row that is open in it."""

    def __init__(self, layout: bool) -> None:
        self.layout = layout
        self.direct = 0  # end of the last text in this table, not in a table inside it
        self.filled: set[int] = set()  # the columns that have text
        self.column = 0  # of the next cell
        # The open cell: its column, where its text begins, and how many pictures were before it.
        self.cell: tuple[int, int, int] | None = None
        self.last = -1  # column of the last text in this row
        self.row: list[_Cell] = []
        self.pending: list[tuple[_Cell, int]] = []

    def finish_row(self) -> None:
        if not self.layout and self.last >= 0:
            self.pending.extend((cell, self.last) for cell in self.row)
        self.column, self.last, self.row = 0, -1, []

    def finish(self, text: list[str]) -> None:
        # Only now do we know which columns aren't just spacers. A span matters only
        # before another value, and only across columns with values of their own.
        for (column, width, start, end, empty), last in self.pending:
            count = sum(map(self.filled.__contains__, range(column, column + width)))
            if empty and count:
                if count > 1 and column < last:
                    inside = "[image]" if empty == "[image]" else ""
                    empty = f"<td colspan={count}>{inside}</td>"
                text[start] = f" {empty} "
            elif not empty and count > 1 and column < last:
                text[start] = f" <td colspan={count}>" + text[start].lstrip(" ")
                text[end - 1] += "</td>"


class _Mark(NamedTuple):
    """An open element that has a mark around its text."""

    text: str
    context: tuple[str, ...]  # style and quotation marks around a link here
    tag: str
    depth: int


def _clean(css: str) -> str:
    """CSS in small letters, without comments, and without quotes that hold more than words."""
    css = _ASIDE.sub(
        lambda match: match[0] if match[0][0] == "\\" or _WORDS.fullmatch(match[0]) else " ",
        css.casefold())
    return re.sub(r"[ \t\r\n\f]+", " ", css).strip()


def _look(css: str) -> _Look:
    """What the declarations of a rule, or of an element itself, may do."""
    if not css:
        return _DEFAULT
    pairs = (declaration.partition(":") for declaration in css.split(";"))
    texts = [f"{name.strip().removeprefix('-webkit-')}:{value.partition('!')[0].strip()}"
             for name, _, value in pairs]
    return _Look(*(any(pattern.match(text) for text in texts)
                   for pattern in (_SETS_APART, _IN_A_LINE, _AS_A_ROW, _AS_A_BLOCK,
                                   _NOT_SHOWN, _STRUCK_OUT, _ALIGNED, _UNNUMBERED)))


def _name(selector: str) -> str:
    """The name of the elements that a rule is for: ".line" of "td > a.line:hover".

    "" stands for all of them: for "*", or when the name is not a plain one. So a rule can
    count for more elements than it is for, but not for fewer.
    """
    last = re.split("[ >+~]", selector)[-1].partition(":")[0]
    if set(selector) & set("\\()[]") or not _NAMES.fullmatch(last):
        return ""
    return re.split(r"(?=[.#])", last)[-1].strip("*")


class _Step(NamedTuple):
    """One part of a selector, e.g. the span.sign in .credit > span.sign."""

    names: frozenset[str]
    previous: int
    child: bool
    number: int
    look: _Look


class _Sheets(PageParser):
    """What the rules in a mail's style sheets may do, by the name of the element."""

    def __init__(self) -> None:
        super().__init__()
        self.looks: dict[str, _Look] = {}
        self.steps: defaultdict[str, list[_Step]] = defaultdict(list)
        self._number = 0
        self.roots: set[str] = set()
        self._css: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("html", "body"):
            self.roots.add(tag)
        if tag == "style" and (media := dict(attrs).get("media")):
            self._css.append(f"@media {media} {{")

    def handle_data(self, data: str) -> None:
        if self.cdata_elem == "style":
            self._css.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "style":
            return
        parts = [*re.split(r"([{}])", _clean("".join(self._css))), "}"]
        self._css = []
        rules: list[tuple[str, bool, list[str]]] = []
        # One rule can be in another, or in a block for some screens, which is no rule itself.
        around: list[tuple[list[str], bool]] = [([], False)]
        for text, sign in zip(parts[::2], parts[1::2], strict=True):
            style, _, selectors = text.rpartition(";") if sign == "{" else (text, "", "")
            styles, some = around[-1]
            styles.append(style)
            if sign == "}":
                del around[max(1, len(around) - 1):]
            elif selectors.strip().startswith("@"):
                around.append((styles, some or not _ANY_SCREEN.fullmatch(selectors.strip())))
            else:
                selectors = _NAME_TEST.sub(
                    lambda match: ".#"[match[1] == "id"] + match[3], selectors)
                rules.append((_OTHER_TEST.sub(":", selectors), some, []))
                around.append((rules[-1][2], some))
        for selectors, some, styles in rules:
            # Layout may be uncertain. Only a matching rule can add a mark, a line
            # break inside a cell, or change the numbering of a list.
            look = _look(";".join(styles))
            layout = look._replace(hidden=False, struck=False, aligned=False, unnumbered=False,
                                   block=False)
            for selector in selectors.split(","):
                if not (one := selector.strip()):
                    continue
                name = _name(one)
                effect = layout
                if not some and look != layout and one != "*":
                    if name == one:
                        effect = look
                    else:
                        self._selector(one, look)
                self.looks[name] = _together(effect, self.looks.get(name, _DEFAULT))

    def _selector(self, selector: str, look: _Look) -> None:
        """Index by the last name in each part. Ignore states, sibling tests and the like."""
        parts = re.split(r"([ >])", selector.replace(" >", ">").replace("> ", ">"))
        if not all(part and _NAMES.fullmatch(part) for part in parts[::2]):
            return
        previous = 0
        for i in range(0, len(parts), 2):
            names = re.findall(r"[.#]?[\w%-]+", parts[i])
            self._number += 1
            step = _Step(frozenset(names), previous, parts[i - 1] == ">", self._number,
                         look if i == len(parts) - 1 else _DEFAULT)
            self.steps[names[-1] if names else ""].append(step)
            previous = step.number


def _together(*looks: _Look) -> _Look:
    if len(looks) == 2 and looks[0] == _DEFAULT:
        return looks[1]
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
    # What these say about their text stays, as a mark.
    _MARKS = {"blockquote": "blockquote", "del": "s", "q": "q", "s": "s", "strike": "s"}
    # A mail can leave out the end of these. Then one of those ends it, unless that one is in
    # another list or table (an <ol> has a mark of its own).
    _ENDED_BY = {
        "dd": {"dd", "dt"}, "dt": {"dd", "dt"}, "li": {"li"}, "option": {"option"},
        "p": _BLOCK_TAGS - {"br"} | {"td", "th"}, "td": {"td", "th", "tr"},
        "th": {"td", "th", "tr"}, "tr": {"tr"},
    }
    _NUMBERING = ("reversed", "start", "type", "value")  # of a list
    # These fields do not show their value.
    _OTHER_FIELDS = frozenset({"color", "file", "hidden", "password", "range"})
    # The end of a heading of any size ends the open one.
    _SAME = dict.fromkeys(("h2", "h3", "h4", "h5", "h6"), "h1")

    def __init__(self, sheets: _Sheets, size: int) -> None:
        super().__init__()
        self.base = ""
        self.links: list[tuple[str, str]] = []
        self.current: list[bool] = []  # which labels contain visible, unstruck text
        self._address = self._name = ""
        self._start = self._around = 0
        self._context: tuple[str, ...] = ()
        self._current = False
        self._after_link = False
        self._looks = sheets.looks
        self._steps = sheets.steps
        self._path: list[tuple[str, int, set[int]]] = []
        self._active: defaultdict[int, int] = defaultdict(int)
        self._budget = size  # bound the work even if thousands of selectors end in the same tag
        self._implicit_body = "body" not in sheets.roots
        self._open: defaultdict[str, list[_Open]] = defaultdict(list)  # by tag
        self._depth = 0  # how many are open
        # A mail can leave out the tag of its body.
        self._row = self._looks.get("body", _DEFAULT).row or self._looks.get("", _DEFAULT).row
        if self._steps and "html" not in sheets.roots:
            self._styled("html", {}, -1)
        self._rows = int(self._row)  # how many such rows are open
        self._tables: list[_Table] = []
        self._pictures = 0  # how many there were
        self._aligned = 0  # how many elements are open that show every blank
        self._kept: list[int] = []  # the parts of the text that are in one
        self._marks: list[_Mark] = []
        self._begun = 0  # how many of them have text in them, and so their mark in the text
        # The text before: its last characters, where it ends, and whether a blank follows it.
        self._last, self._end, self._blank = "", 0, False
        self._broken = 0  # where the last line break is that has text before and after it
        self._trailing_break = False
        # The tags since then: as shown, the element, and 1 for its start or -1 for its end.
        self._between: list[tuple[str, _Open, int]] = []
        # If the text before is only a sign: where the one before it ends, and the tags there.
        self._sign: tuple[int, str] | None = None

    def _leave(self) -> None:
        for number in self._path.pop()[2]:
            self._active[number] -= 1

    def _possible_marks(self) -> None:
        """A pathological sheet: mark possible matches by final name, not the whole path.

        As with conflicting rules, retain the words and don't discard a list number on
        the strength of a rule we couldn't match.
        """
        for key, steps in self._steps.items():
            for step in steps:
                if step.look != _DEFAULT:
                    possible = step.look._replace(unnumbered=False, aligned=False, block=False)
                    self._looks[key] = _together(self._looks.get(key, _DEFAULT), possible)
        self._steps.clear()

    def _styled(self, tag: str, values: dict[str, str], depth: int) -> _Look:
        """A child needs a match on its parent; a descendant anywhere on the open path."""
        names = {"", tag, "#" + values.get("id", "").casefold()}
        names.update("." + name for name in values.get("class", "").casefold().split())
        looks = [self._looks[name] for name in names if name in self._looks]
        if self._steps:
            while self._path and tag in self._ENDED_BY.get(self._path[-1][0], ()):
                self._leave()
            # Browsers insert a row group even if the sender writes <table><tr>.
            if tag == "tr" and self._path and self._path[-1][0] == "table":
                self._styled("tbody", {}, depth)
            parent = self._path[-1][2] if self._path else set()
            matched = set()
            for name in names:
                for step in self._steps.get(name, ()):
                    self._budget -= 1 + len(step.names)
                    if self._budget < 0:
                        self._possible_marks()
                        return self._styled(tag, values, depth)
                    previous = step.previous
                    if step.names <= names and (not previous or (
                            previous in parent if step.child else self._active[previous])):
                        matched.add(step.number)
                        looks.append(step.look)
            if tag not in self._EMPTY_TAGS:
                self._path.append((tag, depth, matched))
                for number in matched:
                    self._active[number] += 1
                if tag == "html" and self._implicit_body:
                    self._styled("body", {}, depth)
        return _together(*looks) if looks else _DEFAULT

    def _last_open(self, *tags: str) -> int:
        """How deep the innermost open one of these is."""
        return max(self._open[tag][-1].depth if self._open[tag] else -1 for tag in tags)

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
        # Of an attribute that is there twice the first one counts.
        values = {name: value or "" for name, value in reversed(attrs)}
        if tag in ("td", "th", "tr"):
            self._next_cell(tag, values.get("colspan", ""))
        while self._marks and not self._skipping and (
                tag in self._ENDED_BY.get(self._marks[-1].tag, ())) and (
                self._last_open("dl", "table", "ul") < self._marks[-1].depth):
            self._end_marks(self._marks[-1].depth)
        super().handle_starttag(tag, attrs)
        if self._skipping:
            return
        own = _look(_clean(values["style"]) if "style" in values else "")
        if "hidden" in values:
            own = own._replace(hidden=True, unnumbered=True, in_line=True)
        look = _together(own, self._styled(tag, values, self._depth)) if self._looks else own
        context = self._marks[-1].context if self._marks else ()
        mark = "s" if own.struck else self._MARKS.get(tag, "")
        if look.hidden and "hidden?" not in context:
            mark = "hidden?"
        elif look.struck and mark != "s":
            mark = "struck?"
        if tag == "ol" or (tag == "li" and not look.unnumbered and
                           self._last_open("ol") > self._last_open("ul")):
            numbering = self._numbering(tag, values)
            self._marks.append(_Mark(numbering, context, tag, self._depth))
        if mark and mark not in context:
            context = (*context, mark)
        block, cell = tag in self._BLOCK_TAGS, tag in self._BOX_TAGS
        own_line = block or own.block or (bool(self._tables) and look.block and not cell)
        box = cell or self._row or (
            tag == "table" and values.get("align", "").lower() in ("left", "right"))
        # In a row, a mail can leave out the end of the element before this one.
        plain = tag in self._PLAIN_TAGS and not (
            attrs or self._rows or self._looks.keys() & {"", tag})
        place = (_BESIDE if box or look.in_line else _BELOW if own_line
                 else _JOINED if plain else _UNSURE)
        gap = "\n" if own_line else " " if box or look.apart else ""
        if tag in ("a", "area"):
            self.end_link()  # a link cannot hold another one
            self._address = values.get("href", "").strip()
            self._name = values.get("alt") or values.get("aria-label") or values.get("title") or ""
            self._start, self._around = len(self._text), len(self._marks) + bool(mark)
            self._context, self._current = context, False
            gap = gap or (" " if self._address and self._after_link else "")
            if tag == "area":  # a part of a picture
                self.end_link()
        elif tag == "base":
            self.base = self.base or values.get("href", "")
        elif tag == "table":
            self._tables.append(_Table(values.get("role", "").lower() in ("presentation", "none")))
        elif tag == "img":
            self._pictures += 1
        one = _Open(place, gap, self._depth, look.row, self._row, look.aligned or tag == "pre")
        empty = tag in self._EMPTY_TAGS
        written = " ".join((self.get_starttag_text() or "").split())
        if block or cell or tag == "a" or len(written) > 40:
            written = f"<{tag}>"
        self._add(written, one, 0 if empty else 1)
        if mark:
            self._marks.append(_Mark(mark, context, tag, self._depth))
        if block:  # its line has begun already
            self._pending_gap = ""
        if empty:
            if text := self._in_words(tag, values):
                self.handle_data(text)
                self._add(written, one)
            self._end_marks(self._depth)
        else:
            self._open[self._SAME.get(tag, tag)].append(one)
            self._depth += 1
            self._row = one.row
            self._rows += one.row
            self._aligned += one.aligned

    def _numbering(self, tag: str, values: dict[str, str]) -> str:
        """Keep complete list numbers, never the first few digits of a larger one."""
        parts = [tag]
        for name in self._NUMBERING:
            if name not in values:
                continue
            value = values[name].strip()
            if name == "reversed":
                parts.append(name)
            elif name == "type":
                if value in ("1", "a", "A", "i", "I"):
                    parts.append(f"type={value}")
            elif match := re.match(r"[+-]?[0-9]+", value):
                number = match[0]
                if len(number) <= 11 and -(2**31) <= int(number) < 2**31:
                    parts.append(f"{name}={int(number)}")
        return " ".join(parts)

    def _in_words(self, tag: str, values: dict[str, str]) -> str:
        """What a picture or a field of a form shows."""
        kind = values.get("type", "").lower() if tag == "input" else tag
        if kind in ("checkbox", "radio"):
            return "[x]" if "checked" in values else "[ ]"
        if kind in ("img", "image"):
            says = values["alt"] if "alt" in values else (
                values.get("aria-label") or values.get("title") or "")
            says = " ".join(says.split())
            return f"[image: {says}]" if says else ""
        shown = tag == "input" and kind not in self._OTHER_FIELDS
        value = values.get("value", "")
        if kind in ("", "text", "search", "tel", "url", "email"):
            value = value.replace("\r", "").replace("\n", "")
        return " ".join(value.split()) if shown else ""

    def _next_cell(self, tag: str, span: str = "") -> None:
        """This tag ends the open cell. An empty one stays if its row and its column have text."""
        if self._skipping or not self._tables:
            return
        table = self._tables[-1]
        if table.cell:
            column, start, pictures = table.cell
            table.cell = None
            width = table.column - column
            shown = "<td></td>" if pictures == self._pictures else "[image]"
            if self._end > start:
                table.filled.add(column)
                table.last = column
                if width > 1 and table.direct > start:
                    self._end_marks(self._last_open("td", "th"))
                    table.row.append(_Cell(column, width, start, len(self._text), ""))
                    self._last = ""  # keep the span separate from any numeric boundary tags
                if self._broken > start:  # its last line is not beside the next cell's first
                    self._pending_gap = "\n"
                    self._last = ""  # a numeric boundary must not replace this break with tags
            elif not table.layout and width == 1 and table.last >= 0 and column in table.filled:
                self.handle_data(shown)
            else:  # that is not known yet
                self._last = ""  # a later numeric label must not erase this position
                if self._pending_gap == "\n":
                    self.handle_data("\n")
                table.row.append(_Cell(column, width, len(self._text), 0, shown))
                self._text.append("")
        if tag in ("td", "th"):
            table.cell = (table.column, len(self._text), self._pictures)
            digits = re.match(r"\s*\+?0*([0-9]{1,4})", span)
            width = max(1, min(1000, int(digits[1]))) if digits else 1
            table.column += width
            if width > 1:
                self._last = ""
        elif tag in ("tr", "/tr", "/table"):
            table.finish_row()
            if tag == "tr":
                self._last = ""
            if tag == "/table":
                table.finish(self._text)

    def _end_marks(self, depth: int) -> None:
        """The elements from this depth on have ended."""
        while self._marks and self._marks[-1].depth >= depth:
            if self._begun < len(self._marks) and self._marks[-1].tag == "li" and (
                    self._marks[-1].text.split()[0] == "li"):
                # An empty item still consumes a number, including in a reversed list.
                self._text.extend(f"<{m.text}>" for m in self._marks[self._begun:])
                self._begun = len(self._marks)
            mark = self._marks.pop()
            if self._begun > len(self._marks):
                self._begun -= 1
                self._text.append(f"</{mark.text.split()[0]}>")
                self._last = ""

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """In HTML the slash of "<span/>" means nothing: the element stays open."""
        self.handle_starttag(tag, attrs)
        if self._skipping:  # but this would leave out the rest of the mail
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        skipped = bool(self._skipping)
        if tag == "a" and not skipped:
            self.end_link()
        if tag in ("td", "th", "tr", "table"):
            self._next_cell("/" + tag)
        super().handle_endtag(tag)
        if skipped:
            return
        if ends := self._open[self._SAME.get(tag, tag)]:
            one = ends.pop()
            while self._path and self._path[-1][1] >= one.depth:
                self._leave()
            if tag == "table":
                self._tables.pop()
            self._end_marks(one.depth)
            self._row = one.around
            self._rows -= one.row
            self._aligned -= one.aligned
            self._depth -= 1
            if one.depth != self._depth:  # what was opened in it stays open
                one = one._replace(place=max(one.place, _UNSURE))
        else:  # browsers take only these as a start
            one = _Open(_BELOW, "\n") if tag in ("p", "br") else _Open()
        self._add(f"</{tag}>", one, -1)

    def handle_data(self, data: str) -> None:
        start = len(self._text)
        self._put(data)
        if self._aligned:
            self._kept += range(start, len(self._text))

    def _put(self, data: str) -> None:
        seen = _UNSEEN.sub("", data)
        text = seen.strip()
        if self._skipping or not text:
            super().handle_data(data)
            self._blank |= bool(seen and not self._skipping)
            return
        marks = [f"<{mark.text}>" for mark in self._marks[self._begun:]]
        if (self._address and (not self._marks or _OLD.isdisjoint(self._marks[-1].context))
                and any(c.isalnum() for c in text)):
            self._current = True
        if marks:  # they set the text apart from the one before
            self._last = ""
        place, tags = self._boundary()
        if self._tables:
            # Count breaks between words, not leading/trailing markup. This also sees
            # newlines inside one text node and breaks emitted by lists and inner tables.
            leading = seen[:len(seen) - len(seen.lstrip())]
            if (self._trailing_break or self._pending_gap == "\n" or "\n" in leading or
                    any("\n" in bit for bit in self._text[self._end:])):
                self._broken = self._end
                if self._tables[-1].direct and any(one.gap == "\n" for _, one, _ in self._between):
                    self._last = ""
            self._trailing_break = "\n" in seen[len(seen.rstrip()):]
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
        if marks:
            blanks, at = len(data) - len(data.lstrip()), len(self._text)
            self._text[-1:] = [data[:blanks], *marks, data[blanks:]]
            if self._address and self._around > self._begun:
                self._start = at + self._around - self._begun
            self._begun = len(self._marks)
        self._last, self._end = (self._last + text)[-2:], len(self._text)
        if self._tables:
            self._tables[-1].direct = self._end
        if "\n" in text:
            self._broken = self._end
        self._between, self._blank, self._sign = [], seen[-1].isspace(), sign
        self._after_link = False

    def _keep(self, start: int, tags: str, end: int) -> None:
        """Between these two parts of the text only the tags stay."""
        self._text[start - 1] = self._text[start - 1].rstrip() + tags
        self._text[start:end] = [""] * (end - start)

    def end_link(self) -> None:
        if self._address:
            label = _IMAGE.sub(r" \1 ", "".join(self._text[self._start:])).strip()
            if not INVISIBLE.sub("", label):
                label = self._name
                self._current = bool(label) and _OLD.isdisjoint(self._context)
            if label:
                for mark in reversed(self._context):
                    label = f"<{mark}>{label}</{mark}>"
            self.links.append((label, self._address))
            self.current.append(self._current)
            self._after_link = True
        self._address = ""

    def get_text(self) -> str:
        while self._tables:
            self._next_cell("/table")
            self._tables.pop()
        if self._open["ol"]:
            self._end_marks(self._open["ol"][0].depth)
        for at in self._kept:
            self._text[at] = self._text[at].translate(_KEPT)
        return super().get_text()


def _short(run: re.Match[str]) -> str:
    """Padding becomes one blank. But blanks alone can put words below each other."""
    if run[0].isspace() and len(run[0]) < 80:
        return run[0]
    return " " if re.search(r"\s", run[0]) else ""


def read_html(html: str) -> tuple[str, list[tuple[str, str]]]:
    """The mail's text ("" when it shows none), and each link as (label, address)."""
    html = html.replace("\r\n", "\n")  # as servers send it
    sheets = _Sheets()
    sheets.feed(html + "</style>")
    if re.search(r"<link\b|@import\b", html, re.I):  # a style sheet that is not in the mail
        sheets.looks.setdefault("", _Look())
    parser = _MailText(sheets, len(html))
    parser.feed(html)
    parser.close()  # it holds back a last text with an "&"
    parser.end_link()
    text = _PADDING.sub(_short, parser.get_text())
    text = re.sub(r" ?\n ?", "\n", _AT_THE_END.sub("", text))
    text = re.sub(r"\n{3,}", "\n\n", text).strip().translate(_BLANKS)
    # Resolve before choosing: a relative and a full address may name the same page.
    labels: dict[str, str] = {}
    chosen: set[str] = set()
    for (label, address), current in zip(absolute_links(parser.links, parser.base), parser.current,
                                         strict=True):
        if not labels.get(address) or (current and address not in chosen):
            labels[address] = label
            if current:
                chosen.add(address)
    return text if INVISIBLE.sub("", text) else "", [
        (label, address) for address, label in labels.items()]
