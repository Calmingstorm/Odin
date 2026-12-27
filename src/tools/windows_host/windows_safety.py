"""Rates a command for a Windows PC, in place of the POSIX rules that rate one for Linux.

The rules are Odin Desktop's, so the two apps rate a Windows command alike; how PowerShell text
is split into its commands (``_PowerShell``) is new here. It knows literal command names,
quotes, comments, pipes, blocks, subexpressions, assignments and encoded shell commands of
Windows PowerShell 5.1 and cmd. It doesn't resolve aliases or functions a command defines,
computed names, or what a program does; a program it doesn't know isn't refused for that. It
reads at most 256 KiB, 16 levels and 4,096 parts, and calls what it can't read critical. What
follows from a rating (the block settings, the admin override, strict hosts) is Odin's own
policy, unchanged.
"""
# ruff: noqa: E501
from __future__ import annotations

import base64
import binascii
import ntpath
import re
import shlex
from dataclasses import dataclass, field
from types import FunctionType
from typing import Any

from .. import risk_classifier
from ..risk_classifier import (
    _CRITICAL_PATTERNS,
    _HIGH_PATTERNS,
    _MEDIUM_PATTERNS,
    CommandFacts,
    CommandGovernor,
    RiskAssessment,
    RiskLevel,
)
from ..risk_classifier import (
    assess_command as posix_facts,
)
from ..risk_classifier import (
    detect_unconditional_git_force_push as posix_force_push,
)

MAX_SOURCE = 256 * 1024
MAX_DEPTH = 16
MAX_SEGMENTS = 4096
UNREADABLE = "the command can't be read: a quote or bracket is missing, or it is too long"
_RANK = {level: index for index, level in enumerate(RiskLevel)}
_ALIASES = {
    "rm": "remove-item", "ri": "remove-item", "del": "remove-item",
    "erase": "remove-item", "rd": "remove-item", "rmdir": "remove-item",
    "iex": "invoke-expression", "iwr": "invoke-webrequest", "irm": "invoke-restmethod",
    "curl": "invoke-webrequest", "wget": "invoke-webrequest", "cat": "get-content",
    "gc": "get-content", "type": "get-content", "sc": "set-content",
    "ac": "add-content", "kill": "stop-process", "spps": "stop-process",
    "start": "start-process", "saps": "start-process",
    "icm": "invoke-command",
}
_SENSITIVE = re.compile(
    r"[\\/]\.(?:ssh|aws|azure|kube)(?:[\\/]|\b)|id_rsa|id_ed25519|"
    r"[\\/]\.config[\\/]gcloud[\\/]|[\\/]system32[\\/]config[\\/](sam|security|system)\b|"
    r"(?:hklm:|registry::hkey_local_machine)[\\/](?:sam|security)(?:[\\/]|$)|"
    r"[\\/]microsoft[\\/](credentials|vault|protect)[\\/]|"
    r"[\\/]odin-desktop[\\/][^\\/\s]+[\\/]data[\\/]secrets(?=[\\/]|\s|$)|"
    r"[\\/](login data|logins\.json|key4\.db|shadow|sudoers)\b", re.I)
_ROOT = re.compile(r"^(?:(?:\\\\\?\\)?[a-z]:[\\/](?:\*(?:\.\*)?)?|[\\/](?:\*(?:\.\*)?)?|(?:\$(?:env:)?(?:systemdrive|windir|systemroot)|%(?:systemdrive|windir|systemroot)%)(?:[\\/](?:\*(?:\.\*)?)?)?)$", re.I)
_METADATA = re.compile(r"169\.254\.169\.254|169\.254\.170\.2|metadata\.google\.internal|100\.100\.100\.200|fd00:ec2::254", re.I)


# PowerShell takes a word processor's quotes and dashes for the plain ones.
_SINGLE, _DOUBLE = "'\u2018\u2019\u201a\u201b", '"\u201c\u201d\u201e'
_DASHES = "-\u2013\u2014\u2015"
# @' or @" at the end of a line begins a text that ends at a line starting with '@ or "@.
_HERE_STRING = re.compile(rf"@([{_SINGLE}{_DOUBLE}])[ \t]*\r?\n")
_BRACED_NAME = re.compile(r"\$\{((?:[^}`]|`.)+)\}", re.DOTALL)
_AS_IT_IS = re.compile(r"--%(?=\s)((?:[^\r\n|\"]|\"[^\r\n\"]*\"?)*)")
_PLAIN = re.compile(rf"[^\s`$@#<>&|;(){{}}={_SINGLE}{_DOUBLE}]+")
_PLAIN_IN_EXPRESSION = re.compile(rf"[^\s`$@#<>&|;(){{}}=\[\]{_SINGLE}{_DOUBLE}]+")
_QUOTED = {
    (_SINGLE, False): re.compile(rf"[^{_SINGLE}]+"), (_SINGLE, True): re.compile(r"[^\n]+"),
    (_DOUBLE, False): re.compile(rf"[^{_DOUBLE}`$]+"), (_DOUBLE, True): re.compile(r"[^\n`$]+"),
}
# A statement that begins with one of these is an expression, and "=" in it assigns.
_EXPRESSION = "$@[({" + _SINGLE + _DOUBLE
_TAKES_A_STATEMENT = {"return", "throw", "exit", "in"}
_TAKES_A_LABEL = {"break", "continue"}
# These begin a part of a script block; anywhere else they are names of commands.
_BLOCK_PARTS = {"begin", "dynamicparam", "end", "process"}
# Behind any bracket of these the next statement, or their own block, needs no separator.
_KEYWORDS = _BLOCK_PARTS | {
    "catch", "class", "configuration", "data", "do", "else", "elseif", "enum", "filter", "finally",
    "for", "foreach", "function", "if", "parallel", "param", "sequence", "switch", "trap", "try",
    "until", "while", "workflow",
}
_NUMBER = re.compile(r"(?i)0x[\da-f]+|[\d.]+[a-z]{0,2}")


class _BoundError(ValueError):
    pass


@dataclass
class _Word:
    value: str
    quoted: bool = False


@dataclass
class _Segment:
    words: list[_Word] = field(default_factory=list)
    upstream: _Segment | None = None
    called: bool = False
    assigns: bool | None = None  # whether it is an expression, where "=" assigns; None: not begun
    square: int = 0  # how many "[" are open in an expression
    last: str = ""  # what an expression ends with so far: a character outside quotes, or a quote
    keyword: bool = False  # it is, or goes on with, a statement that a keyword began


@dataclass
class _Bracket:
    """An open bracket: what ends it, and what goes on behind it."""

    closer: str
    segment: _Segment
    text: list[str] | None
    quoted: bool
    quote: tuple[str, bool] | None
    values: bool  # "@{": each statement in it is "key = statement"


def _facts(level=RiskLevel.LOW, reason="no risky patterns detected", category="risk", exfil=False):
    return CommandFacts(RiskAssessment(level, reason), category, exfil, level, exfil)


class _PowerShell:
    """Finds the commands in PowerShell text, wherever a statement can stand: in brackets and
    blocks, in "$(...)" within a text, behind "=", ``return`` and ``foreach ($x in``. A statement
    needs no separator before it: it also begins with a word behind an expression, which can't
    go on with one, and behind the brackets of a keyword. Text that PowerShell itself would
    refuse for a missing quote or bracket raises ``_BoundError``."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.found: list[_Segment] = []
        self.open: list[_Bracket] = []
        self.segment = _Segment()
        self.text: list[str] | None = None  # the word that is being read
        self.quoted = False
        self.quote: tuple[str, bool] | None = None  # the open quote's kind; True for @"..."@

    def segments(self) -> list[_Segment]:
        index = 0
        while index < len(self.source):
            index = self._in_quotes(index) if self.quote else self._outside(index)
        if self.quote or self.open:
            raise _BoundError
        self._end_statement()
        return self.found

    def _add(self, text: str) -> None:
        if self.text is None:
            self.text = []
            if text[:1] and text[0] in _DASHES:
                text = "-" + text[1:]
        self.text.append(text)

    def _end_word(self) -> None:
        if self.text is None:
            return
        word, segment = _Word("".join(self.text), self.quoted), self.segment
        self.text, self.quoted = None, False
        segment.words.append(word)
        if word.quoted or segment.called or segment.assigns:
            return
        count, name = len(segment.words), word.value.lower()
        before = segment.words[0].value.lower() if count == 2 else ""
        if count == 1 and name in _TAKES_A_STATEMENT or before in _TAKES_A_LABEL:
            self._begin_again()
        elif (count == 1 or before[:1] == ":") and name in _KEYWORDS and not segment.upstream:
            segment.keyword = True

    def _is_over(self, char: str, behind: str) -> bool:
        """Whether ``char`` begins a word that can't belong to the expression before it."""
        segment, apart = self.segment, self.text is None and bool(self.segment.words)
        if not segment.assigns or segment.square or self._wants_a_name():
            return False
        if char == ".":
            return apart or segment.last == "}" and not (behind.isalpha() or behind == "_")
        if char.isdigit():
            return segment.last == "}"
        return (char.isalpha() or char in "_\\~`") and (apart or segment.last in {")", "]", "}"})

    def _wants_a_name(self) -> bool:
        """Whether an expression goes on with a name, even in the next line: "$x.", "[A]::"."""
        return bool(self.segment.assigns) and self.segment.last in {".", ":", ">"}

    def _begin_again(self) -> None:
        """What was read stands before a statement, which begins now."""
        self.text, self.quoted = None, False
        self.segment = _Segment(upstream=self.segment.upstream)

    def _end_statement(self, pipe: bool = False, line: bool = False) -> None:
        self._end_word()
        ended = self.segment
        if line and not ended.words:
            return
        if ended.square:
            raise _BoundError
        if ended.words and not ended.assigns:
            self.found.append(ended)
        if len(self.found) > MAX_SEGMENTS:
            raise _BoundError
        key = not pipe and bool(self.open) and self.open[-1].values
        # What a keyword began can go on in the next line: its name, brackets and block.
        goes_on = line and ended.keyword and ended.words[0].value.lower() not in _BLOCK_PARTS
        self.segment = _Segment(
            upstream=ended if pipe else None, assigns=key or None, keyword=goes_on)

    def _open(self, closer: str, values: bool = False) -> None:
        self.open.append(_Bracket(
            closer, self.segment, self.text, self.quoted, self.quote, values))
        if sum(bracket.quote is not None for bracket in self.open[-MAX_DEPTH - 1:]) > MAX_DEPTH:
            raise _BoundError
        self.segment = _Segment(assigns=values or None)
        self.text, self.quoted, self.quote = None, False, None

    def _close(self, closer: str) -> None:
        self._end_statement()
        if not self.open or self.open[-1].closer != closer:
            raise _BoundError
        last = self.open.pop()
        self.segment, self.text, self.quoted, self.quote = (
            last.segment, last.text, last.quoted, last.quote)
        if last.values or last.text and last.text[-1] != "$expression":
            closer = ")"  # "@{...}" and "$x.name{...}" are values, no blocks
        if self.segment.keyword and not self.quote:
            self.segment.keyword = False
            if not self.segment.assigns:
                self._end_statement()
                return
            closer = "}"
        apart = self.text is None and not self.quote and not self.segment.assigns
        self._add("$expression")
        self.segment.last = self.quote[0] if self.quote else closer
        if apart:
            self._end_word()

    def _in_quotes(self, index: int) -> int:
        assert self.quote is not None
        source, (kind, here) = self.source, self.quote
        char, behind = source[index], source[index + 1:index + 2]
        if kind is _DOUBLE and char == "`":
            self._add(behind)
            return index + 2
        if kind is _DOUBLE and char + behind == "$(":
            self._open(")")
            return index + 2
        if here and char == "\n" and behind and behind in kind and source[index + 2:index + 3] == "@":
            self.quote = None
            return index + 3
        if not here and char in kind:
            if behind and behind in kind:
                self._add(char)
                return index + 2
            self.quote = None
            return index + 1
        run = _QUOTED[self.quote].match(source, index)
        self._add(run[0] if run else char)
        return run.end() if run else index + 1

    def _outside(self, index: int) -> int:
        source, segment = self.source, self.segment
        char, behind = source[index], source[index + 1:index + 2]
        if char == "`" and behind in ("\r", "\n"):
            return index + (3 if source.startswith("\r\n", index + 1) else 2)
        if self._is_over(char, behind):
            self._begin_again()
            return index
        if char == "`":
            self._add(behind)
            return index + 2
        if char + behind == "<#":
            end = source.find("#>", index + 2)
            if end < 0:
                raise _BoundError
            return end + 2
        if char == "#" and (self.text is None or segment.assigns or not segment.words and (
                self.quoted or _NUMBER.fullmatch("".join(self.text)))):
            while index < len(source) and source[index] not in "\r\n":
                index += 1
            return index
        if char in ";|" or char in "\r\n" and not segment.square and not self._wants_a_name():
            self._end_statement(pipe=char == "|", line=char in "\r\n")
            return index + 1
        if char.isspace():
            self._end_word()
            return index + 1
        if char in ")}":
            self._close(char)
            return index + 1
        first = self.text is None and not segment.words and not segment.called
        if char == "&" or first and char == "." and behind and (
                behind.isspace() or behind in _EXPRESSION):
            if first:
                segment.called, segment.assigns = True, False
            elif self.text and self.text[-1][-1:] == ">":
                self._add(char)  # 2>&1
            else:
                self._end_statement()
                self.segment.called, self.segment.assigns = True, False
            return index + 1
        segment.last = char
        if segment.assigns is None:
            segment.assigns = char in _EXPRESSION
        if segment.assigns and char in "[]":
            segment.square += 1 if char == "[" else -1
            if segment.square < 0:
                raise _BoundError
            self._add(char)
            return index + 1
        if char == "=" and segment.assigns:
            self._begin_again()
            return index + 1
        if char in "({" or char == "@" and behind and behind in "({":
            if not segment.assigns:
                self._end_word()
            opener = behind if char == "@" else char
            self._open(")" if opener == "(" else "}", values=char + behind == "@{")
            return index + (2 if char == "@" else 1)
        if char + behind == "$(":
            self._open(")")
            return index + 2
        if char + behind == "${":
            name = _BRACED_NAME.match(source, index)
            if not name:
                raise _BoundError
            self._add("$" + name[1])
            return name.end()
        if here := _HERE_STRING.match(source, index):
            self._add("")
            self.quoted, self.quote = True, (_SINGLE if here[1] in _SINGLE else _DOUBLE, True)
            return here.end() - 1
        if char in _SINGLE or char in _DOUBLE:
            self._add("")
            self.quoted, self.quote = True, (_SINGLE if char in _SINGLE else _DOUBLE, False)
            return index + 1
        if self.text is None and segment.words and not segment.assigns and (
                rest := _AS_IT_IS.match(source, index)):
            segment.words += [_Word(word.strip('"')) for word in rest[1].split()]
            return rest.end()
        run = (_PLAIN_IN_EXPRESSION if segment.assigns else _PLAIN).match(source, index)
        self._add(run[0] if run else char)
        if run and not char.isdigit():  # "5." is a number
            segment.last = run[0][-1]
        return run.end() if run else index + 1


def _cmd_segments(source: str) -> list[_Segment]:
    result = []
    current = _Segment()
    word: list[str] = []
    started = quoted = quote = False
    index = 0

    def finish_word():
        nonlocal started, quoted
        if started:
            current.words.append(_Word("".join(word), quoted))
        word.clear()
        started = quoted = False

    def finish(pipe=False):
        nonlocal current
        finish_word()
        if current.words:
            result.append(current)
        if len(result) > MAX_SEGMENTS:
            raise _BoundError
        current = _Segment(upstream=current if pipe else None)

    while index < len(source):
        char = source[index]
        if char == "^" and index + 1 < len(source):
            if source[index + 1] not in "\r\n":
                word.append(source[index + 1])
                started = True
            index += 2
            continue
        index += 1
        if char == '"':
            quote = not quote
            started = quoted = True
        elif quote:
            word.append(char)
        elif char in "|&\n\r()":
            finish(char == "|")
        elif char.isspace() or char in ";," or char == "=" and not current.words:
            finish_word()  # cmd reads these like a space
        else:
            word.append(char)
            started = True
    if quote:
        raise _BoundError
    finish()
    return result


def _segments(source: str, shell="powershell", depth=0) -> list[_Segment]:
    if len(source) > MAX_SOURCE or depth > MAX_DEPTH:
        raise _BoundError
    return _cmd_segments(source) if shell == "cmd" else _PowerShell(source).segments()


def _behind_cmd_words(words: list[_Word]) -> list[_Word]:
    """The command that ``if``, ``else``, ``for ... do``, ``call`` or ``start`` runs."""
    said, at = [word.value.lower() for word in words] + [""] * 3, 0
    while at < len(words):
        name, then = said[at].lstrip("@"), at + 1
        if name == "if":
            while said[then] in {"/i", "not"}:
                then += 1
            test, operator = said[then:then + 2]
            if test in {"exist", "defined", "errorlevel", "cmdextversion"} or test.endswith("=="):
                then += 2
            elif "==" in test:
                then += 1
            elif operator in {"==", "equ", "neq", "lss", "leq", "gtr", "geq"}:
                then += 3
            elif operator.startswith("=="):
                then += 2
        elif name == "start":
            if then < len(words) and words[then].quoted:
                then += 1  # the window's title
            while said[then].startswith("/"):
                then += 2 if said[then] in {"/d", "/node", "/affinity"} else 1
        elif name not in {"else", "do", "call"}:
            break
        at = then
    return words[at:]


def _cmd_line(args: list[str]) -> str:
    """The text ``cmd /c`` gets: PowerShell puts the quotes back around what has a space."""
    if len(args) == 1:
        return args[0]
    return " ".join(f'"{arg}"' if not arg or " " in arg and '"' not in arg else arg for arg in args)


def _head(segment: _Segment, shell: str):
    if shell == "cmd":
        segment = _Segment(words=_behind_cmd_words(segment.words))
    if not segment.words or segment.words[0].quoted and not segment.called and shell != "cmd":
        return "", []
    name = segment.words[0].value.lower().replace("/", "\\").rsplit("\\", 1)[-1]
    if shell == "cmd":
        name = name.lstrip("@")
        match = re.fullmatch(r"(@?(?:del|erase|rd|rmdir))((?:/[a-z])+)", segment.words[0].value, re.I)
        if match:
            segment = _Segment(words=[_Word(match[1].lstrip("@")),
                                     *[_Word(a) for a in re.findall(r"/[a-z]", match[2], re.I)],
                                     *segment.words[1:]], called=segment.called)
            name = match[1].lstrip("@").lower()
    if name.endswith((".exe", ".com")):
        name = name[:-4]
    elif shell != "cmd":
        name = _ALIASES.get(name, name)
    return name, [w.value for w in segment.words[1:]]


def _launched(segment: _Segment, shell: str) -> str:
    words = _behind_cmd_words(segment.words) if shell == "cmd" else segment.words
    return words[0].value


def _param(args, name, minimum=2):
    return any(a.startswith("-") and len(p := a.lstrip("-").split(":", 1)[0].lower()) >= minimum
               and name.startswith(p) and not a.lower().endswith(":$false") for a in args)


def _value(args, name):
    for i, arg in enumerate(args):
        if arg.startswith("-") and name.startswith(arg[1:].lower()) and len(arg) > 2:
            return args[i + 1] if i + 1 < len(args) else None
    return None


def _scan(command, shell="powershell", depth=0):
    if depth > MAX_DEPTH:
        raise _BoundError
    findings = [_facts()]
    force = None
    segments = _segments(command, shell, depth)
    # Use the original regexes, not the full POSIX classifier: unrelated POSIX
    # spellings must not become Windows rules. This deliberately preserves its
    # conservative SQL text floor, including quoted strings and comments.
    for level, patterns in ((RiskLevel.CRITICAL, _CRITICAL_PATTERNS),
                            (RiskLevel.HIGH, _HIGH_PATTERNS),
                            (RiskLevel.MEDIUM, _MEDIUM_PATTERNS)):
        for pattern, reason in patterns:
            if reason.startswith("database ") and pattern.search(command):
                findings.append(_facts(level, reason))
    fetched = any(_head(s, shell)[0] in {"invoke-webrequest", "invoke-restmethod", "curl", "wget"} for s in segments)
    downloads = set()
    for segment in segments:
        name, args = _head(segment, shell)
        lower = [a.lower() for a in args]
        service_args = lower[1:] if lower and lower[0].startswith("\\\\") else lower
        text = " ".join(args)
        sensitive = bool(_SENSITIVE.search(text))
        upstream, upstream_args = _head(segment.upstream, shell) if segment.upstream else ("", [])

        def add(level, reason, category="risk", exfil=False):
            findings.append(_facts(level, reason, category, exfil))

        if name in {"invoke-webrequest", "invoke-restmethod", "curl", "wget", "start-bitstransfer"}:
            destination = _value(args, "outfile") or _value(args, "destination")
            if name in {"curl", "wget"}:
                for i, a in enumerate(args[:-1]):
                    if a in {"-o", "-O", "--output"}:
                        destination = args[i + 1]
            if destination and re.search(r"https?://", text, re.I):
                downloads.add(ntpath.normpath(destination).casefold())
        if downloads and (name and ntpath.normpath(_launched(segment, shell)).casefold() in downloads
                          or name in {"powershell", "pwsh"} and any(ntpath.normpath(a).casefold() in downloads for a in args)
                          or name in {"invoke-expression", "start-process", "python", "python3", "node", "wscript", "cscript"} and any(ntpath.normpath(a).casefold() in downloads for a in args)):
            add(RiskLevel.CRITICAL, "downloaded script execution", "remote_execution", True)

        if name in {"powershell", "pwsh", "cmd", "invoke-expression", "start-process"}:
            nested, nested_shell = None, shell
            if name == "cmd":
                for i, arg in enumerate(lower):
                    if arg in {"/c", "/k"}:
                        nested, nested_shell = _cmd_line(args[i + 1:]), "cmd"
                        break
                    if arg.startswith(("/c", "/k")) and len(arg) > 2:
                        nested, nested_shell = " ".join([args[i][2:], *args[i + 1:]]), "cmd"
                        break
            elif name in {"powershell", "pwsh"}:
                for i, arg in enumerate(lower):
                    p = arg.lstrip("-")
                    if arg.startswith("-") and (p == "e" or "encodedcommand".startswith(p) and len(p) >= 2):
                        try:
                            nested = base64.b64decode(args[i + 1], validate=True).decode("utf-16-le")
                        except (IndexError, ValueError, binascii.Error, UnicodeError):
                            add(RiskLevel.CRITICAL, "opaque encoded shell command")
                        break
                    if arg.startswith("-") and (p == "c" or "command".startswith(p) and len(p) >= 2):
                        nested = " ".join(args[i + 1:])
                        break
                if nested is None:
                    add(RiskLevel.HIGH, "arbitrary script execution")
            elif name == "start-process":
                cleaned = [a.replace(",", " ") for a in args if a.lower() not in {"-filepath", "-argumentlist", "-wait", "-nonewwindow"}]
                if cleaned and not cleaned[0].startswith("$"):
                    nested = " ".join(cleaned)
                add(RiskLevel.HIGH, "process launch")
            elif upstream in {"invoke-webrequest", "invoke-restmethod", "curl", "wget", "get-content"}:
                add(RiskLevel.CRITICAL, "pipe remote script to shell", "remote_execution", True)
            elif re.search(r"download(?:string|file)|https?://|frombase64string", text, re.I):
                add(RiskLevel.CRITICAL, "remote/decoded expression execution", "remote_execution", True)
            elif args and not args[0].startswith("$"):
                nested = " ".join(args[1:] if _param(args[:1], "command", 1) else args)
            else:
                add(RiskLevel.CRITICAL, "opaque expression execution", "remote_execution", fetched)
            if name == "invoke-expression" and fetched:
                add(RiskLevel.CRITICAL, "pipe remote script to shell", "remote_execution", True)
            if nested is not None:
                facts, nested_force = _scan(nested, nested_shell, depth + 1)
                findings.append(facts)
                force = force or nested_force
            continue
        if not name:
            continue
        if name in {"remove-item", "del", "erase", "rd", "rmdir"}:
            targets = [re.sub(r"^-(?:path|literalpath):|^filesystem::", "", a.strip(), flags=re.I).rstrip(".")
                       for arg in args for a in arg.split(",")]
            if any(_ROOT.fullmatch(a) for a in targets):
                add(RiskLevel.CRITICAL, "recursive delete on root", "destructive")
            elif _param(args, "recurse", 1) or "/s" in lower:
                add(RiskLevel.HIGH, "recursive delete", "destructive")
            elif _param(args, "force", 1) or "/f" in lower or "/q" in lower:
                add(RiskLevel.HIGH, "forced delete", "destructive")
            else:
                add(RiskLevel.MEDIUM, "file deletion")
        elif name in {"format-volume", "format", "clear-disk", "initialize-disk", "diskpart", "sdelete"} or name == "cipher" and any(a.startswith("/w") for a in lower):
            add(RiskLevel.CRITICAL, "filesystem format" if name.startswith("format") else "raw disk write", "destructive")
        elif name in {"stop-computer", "restart-computer", "shutdown"} and "/a" not in lower:
            add(RiskLevel.CRITICAL, "system reboot" if name == "restart-computer" or "/r" in lower else "system shutdown", "destructive")
        elif name in {"stop-service", "restart-service", "set-service", "stop-process", "taskkill", "remove-localuser", "remove-localgroup", "icacls", "takeown"}:
            add(RiskLevel.HIGH, "service lifecycle change" if "service" in name else "process/account/permission change")
        elif name == "sc" and service_args[:1] in [["stop"], ["delete"], ["config"]]:
            # sc.exe is native Service Control; bare PowerShell sc stays the
            # Set-Content alias. A remote server may precede the verb.
            add(RiskLevel.HIGH, "service lifecycle change")
        elif name == "start-service" or name == "sc" and service_args[:1] == ["start"]:
            add(RiskLevel.MEDIUM, "service lifecycle change")
        elif name in {"net", "net1"} and lower:
            if lower[0] == "stop":
                add(RiskLevel.HIGH, "service lifecycle change")
            elif lower[0] == "start" and len(args) > 1 and not args[1].startswith("/"):
                # Bare net start lists running services; a service operand starts one.
                add(RiskLevel.MEDIUM, "service lifecycle change")
            elif lower[0] in {"user", "localgroup"}:
                if "/delete" in lower:
                    add(RiskLevel.HIGH, "user/group deletion")
                elif "/add" in lower:
                    add(RiskLevel.MEDIUM, "user/group management")
                elif lower[0] == "user" and len(args) >= 3 and not args[2].startswith("/"):
                    add(RiskLevel.HIGH, "password change")
                elif (lower[0] == "user" and len(args) >= 3 and not args[1].startswith("/")
                      and any(a.startswith("/") and a not in {"/domain", "/help", "/?"} for a in lower[2:])):
                    add(RiskLevel.MEDIUM, "user/group management")
        elif name == "set-localuser" and _param(args, "password"):
            add(RiskLevel.HIGH, "password change")
        elif name in {"new-localuser", "new-localgroup", "add-localgroupmember",
                      "set-localuser", "disable-localuser", "enable-localuser", "rename-localuser",
                      "remove-localgroupmember", "set-localgroup", "rename-localgroup"}:
            add(RiskLevel.MEDIUM, "user/group management")
        elif (name == "winget" and lower[:1] in [["uninstall"], ["remove"], ["rm"]]
              or name == "choco" and lower[:1] == ["uninstall"]
              or name == "msiexec" and any(a in {"/uninstall", "-uninstall"} or a.startswith(("/x", "-x")) for a in lower)
              or name == "uninstall-package"):
            add(RiskLevel.HIGH, "package removal")
        elif name in {"set-netfirewallprofile", "netsh"}:
            if name == "set-netfirewallprofile" and "false" in text.lower() or name == "netsh" and "firewall" in text.lower() and ("off" in lower or "reset" in lower):
                add(RiskLevel.CRITICAL, "firewall disable", "destructive")
            else:
                add(RiskLevel.HIGH, "firewall configuration")
        elif name == "reg" and lower and lower[0] in {"delete", "add", "import"}:
            add(RiskLevel.HIGH, "registry modification")
        elif name in {"set-content", "clear-content", "add-content", "out-file", "new-item", "copy-item", "move-item", "set-itemproperty", "remove-itemproperty"}:
            add(RiskLevel.MEDIUM, "file/registry mutation")
        if name in {"get-content", "type", "get-item", "get-itemproperty", "reg", "cmdkey", "vaultcmd", "mimikatz", "procdump"}:
            if sensitive or name in {"cmdkey", "vaultcmd", "mimikatz"} or name == "procdump" and "lsass" in text.lower() or name == "reg" and re.search(r"hklm[\\/](sam|security)\b", text, re.I):
                add(RiskLevel.CRITICAL, "credential store access", "credential_access", True)
        if name in {"invoke-webrequest", "invoke-restmethod", "curl", "wget", "bitsadmin", "start-bitstransfer", "certutil"}:
            if _METADATA.search(text):
                add(RiskLevel.CRITICAL, "cloud metadata request", "credential_access", True)
            upload = (_param(args, "infile") or _param(args, "body") or "upload" in lower or "/upload" in lower
                      or any(a in {"-t", "--upload-file", "-d", "--data", "--data-binary", "--json", "-f", "--form"}
                             or a.startswith(("--upload-file=", "--data=", "--data-binary=", "--form=", "--json="))
                             or len(a) > 2 and a[:2] in {"-t", "-d", "-f"} and not a.startswith("--") for a in lower))
            if upload and (sensitive or _SENSITIVE.search(" ".join(upstream_args))):
                add(RiskLevel.CRITICAL, "sensitive file upload", "exfiltration", True)
            elif upload:
                add(RiskLevel.MEDIUM, "HTTP data upload")
        if name in {"scp", "sftp", "rclone", "azcopy", "aws", "az", "gsutil"} and sensitive:
            add(RiskLevel.CRITICAL, "sensitive file upload", "exfiltration", True)
        if name in {"copy-item", "move-item", "copy", "move", "robocopy", "xcopy"} and sensitive and any(a.startswith("\\\\") for a in args):
            add(RiskLevel.CRITICAL, "sensitive file upload", "exfiltration", True)
        if name in {"ssh", "psexec", "winrs", "invoke-command", "enter-pssession"}:
            add(RiskLevel.HIGH, "remote command execution", "remote_execution")
        if name in {"git", "docker", "dd", "mkfs", "sqlcmd", "mysql", "psql", "nc", "ncat"}:
            canonical = " ".join(shlex.quote(a) for a in [name, *args])
            findings.append(posix_facts(canonical))
            if name == "git":
                force = force or posix_force_push(canonical)
        if name in {"robocopy", "xcopy"} and any(a in {"/mir", "/purge"} for a in lower):
            add(RiskLevel.HIGH, "recursive synchronization deletes destination", "destructive")
        if name in {"python", "python3", "py", "node", "ruby", "perl", "wscript", "cscript", "mshta", "rundll32"}:
            add(RiskLevel.HIGH, "arbitrary script execution")
            if re.search(r"https?://|socket.*connect|downloadstring|invoke-expression", text, re.I):
                add(RiskLevel.CRITICAL, "remote script execution", "remote_execution", True)
    return max(findings, key=lambda f: (_RANK[f.assessment.level], f.exfil)), force


def assess_command(command: str) -> CommandFacts:
    if not command or not command.strip():
        return _facts(reason="empty command")
    try:
        return _scan(command)[0]
    except _BoundError:
        return _facts(RiskLevel.CRITICAL, UNREADABLE)


def assess_input(text: str) -> CommandFacts:
    """Text typed into a running program. It may be no command at all ("it's done"), so what
    can't be read as one is rated as on Linux."""
    try:
        return _scan(text)[0]
    except _BoundError:
        return posix_facts(text)


def detect_unconditional_git_force_push(command: str) -> str | None:
    try:
        return _scan(command)[1]
    except _BoundError:
        return None


def _policy(assess: Any) -> Any:
    """``CommandGovernor.check`` itself, with ``assess`` in place of the POSIX reader."""
    check = CommandGovernor.check
    readers = {
        "assess_command": assess,
        "detect_unconditional_git_force_push": detect_unconditional_git_force_push,
    }
    made = FunctionType(check.__code__, {**vars(risk_classifier), **readers}, check.__name__)
    made.__kwdefaults__ = check.__kwdefaults__
    return made


_CHECKS = {"command": _policy(assess_command), "input": _policy(assess_input)}


def check_for_windows(governor: CommandGovernor, kind: str, text: str, **caller: Any) -> Any:
    """``governor.check`` for a Windows PC, with its own settings and statistics.

    ``kind``: a ``command`` is PowerShell, ``input`` is typed into a running program, and a
    ``script`` is in another language, which is rated as on Linux.
    """
    if kind == "script":
        return governor.check(text, **caller)
    return _CHECKS[kind](governor, text, **caller)
