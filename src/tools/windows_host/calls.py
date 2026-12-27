"""What Odin sends to a Windows PC: PowerShell text, or one of the programs in ``on_pc``.

Both take the place of a command's text, so they pass through everything that carries a command
to a host. ``transport.py`` sends them.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shlex
from pathlib import Path
from typing import Any

from ..command_shell import CommandUnavailable

_PROGRAMS = Path(__file__).parent / "on_pc"

# What stands around a command on PowerShell's own command line: one line, no double quotes.
# First UTF-8 both ways (Python would write a pipe in the PC's old code page), no progress bars.
OPENING = (
    "$ProgressPreference='SilentlyContinue';$__odin_utf8=[Text.UTF8Encoding]::new($false);"
    "[Console]::OutputEncoding=$__odin_utf8;$OutputEncoding=$__odin_utf8;"
    "if(-not $env:PYTHONIOENCODING){$env:PYTHONIOENCODING='utf-8'};$global:LASTEXITCODE=0;"
)
# Then the command, from $__odin_text. As a script block, not a script file: an error message
# counts the command's own lines, and no execution policy applies to it. It is read once by
# itself first, so that a syntax error is about the command alone. The exit code follows
# bash -c, the status of the last command: $? is that of the command's own last statement, and
# a program that failed left its exit code. It is asked right behind that statement: at the
# end of the text, or in the last of its named blocks (begin, process, end). Two exceptions:
# - A program that succeeds but writes a warning makes $? false when its error output is
#   redirected (2>&1). The last error is that warning then.
# - ssh passes on only the last 8 bits of an exit code (256 would read as success) and means a
#   lost connection by 255, so those are named and answered as 1.
RUN = (
    "try{$__odin_ast=[ScriptBlock]::Create($__odin_text).Ast}"
    "catch{$_.Exception.InnerException.Message;exit 1};"
    "$__odin_last=(@($__odin_ast.EndBlock,$__odin_ast.ProcessBlock,$__odin_ast.BeginBlock)"
    "-ne $null)[0];$__odin_at=$__odin_text.Length;"
    "if($__odin_last -and -not $__odin_last.Unnamed){$__odin_at=$__odin_last.Extent.EndOffset-1};"
    ". ([ScriptBlock]::Create($__odin_text.Insert($__odin_at,"
    "[string][char]10+'if(-not $?){$__odin_code=$global:LASTEXITCODE;"
    "if(-not $__odin_code){"
    "if($Error[0].FullyQualifiedErrorId -like ''NativeCommandError*''){exit 0};exit 1};"
    "if($__odin_code -lt 0 -or $__odin_code -gt 254){"
    "''[Windows exit code {0} (0x{0:X8})]'' -f $__odin_code;exit 1};exit $__odin_code};exit 0'"
    "+[char]10)))"
)

# A program on PATH that isn't one of the Microsoft Store's stand-ins, as $exe.
_FIND = (
    "$exe=@(Get-Command {} -All -CommandType Application -ErrorAction SilentlyContinue|"
    "Where-Object Source -notlike '*\\WindowsApps\\*'|ForEach-Object Source)[0]\n"
)
_INTERPRETERS = {
    "python": ("python.exe,python3.exe", ".py"),
    "python3": ("python.exe,python3.exe", ".py"),
    "node": ("node.exe", ".js"),
    "ruby": ("ruby.exe", ".rb"),
    "perl": ("perl.exe", ".pl"),
}
# The names Node runs as a script. It loads script.json as data instead.
_NODE_SCRIPTS = {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"}
# What ``build_http_probe_command`` can put on curl's command line without a value.
_CURL_FLAGS = {"-sS", "-I", "-i", "-L", "-k"}


class NothingStarted(CommandUnavailable):
    """A failure that comes with the proof that nothing ran on the PC."""


class WindowsCall(str):
    """Work for one of the programs in ``on_pc``. As text it is what a log shows.

    ``watch``: the connection's end ends the work.
    """

    modules: tuple[tuple[str, str | None], ...]
    request: dict[str, Any]
    watch: bool

    def __new__(
        cls,
        text: str,
        modules: tuple[tuple[str, str | None], ...],
        request: dict[str, Any],
        *,
        watch: bool = False,
    ) -> WindowsCall:
        value = super().__new__(cls, text)
        value.modules, value.request, value.watch = modules, request, watch
        return value

    def __getnewargs__(self):
        return str(self), self.modules, self.request  # a copy is built through __new__


class WindowsRead(str):
    """PowerShell text whose answer is bytes, at most ``limit`` of them after a first line. They
    end up here, in ``data``: the text route would decode them."""

    limit: int
    data: bytes

    def __new__(cls, text: str, limit: int) -> WindowsRead:
        value = super().__new__(cls, text)
        value.limit, value.data = limit, b""
        return value

    def __getnewargs__(self):
        return str(self), self.limit


def ps_quote(text: str) -> str:
    """A PowerShell single-quoted string. Its curly quotes close a string too."""
    return "'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", text) + "'"


@functools.cache
def program(name: str) -> str:
    """The text of one of the programs in ``on_pc``."""
    return (_PROGRAMS / f"{name}.py").read_text(encoding="utf-8")


def powershell_call(
    command: str, files: dict[str, str] | None = None, *, text: str | None = None
) -> WindowsCall:
    """PowerShell text for a PC with Python. ``files`` go into this run's own folder, which the
    text calls ``$__odin``."""
    return WindowsCall(
        command if text is None else text,
        (("run_once", program("run_once")),),
        {"opening": OPENING, "run": RUN, "text": command, "files": files or {}},
        watch=True,
    )


def script_call(interpreter: str, script: str, filename: str = "") -> WindowsCall:
    """``run_script`` for a Windows PC. Raises ValueError for an interpreter it can't use."""
    if interpreter == "powershell":
        return powershell_call(script)
    if interpreter not in _INTERPRETERS:
        raise ValueError(
            f"{interpreter} scripts can't run on this host, it runs Windows. Leave 'interpreter' "
            "out for a PowerShell script, or use python, node, ruby or perl."
        )
    names, extension = _INTERPRETERS[interpreter]
    stem, given = os.path.splitext(re.split(r"[\\/]", filename)[-1])
    if interpreter == "node" and given not in _NODE_SCRIPTS:
        given += extension
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", (stem or "odin_script")[:64] + (given or extension))
    if interpreter.startswith("python"):
        missing = "$exe=$__odin_python"
    else:
        missing = (
            f"\"{interpreter} isn't installed on this computer (not found on PATH).\"\nexit 127")
    return powershell_call(
        _FIND.format(names) + f"if(-not $exe){{{missing}}}\n& $exe \"$__odin\\{name}\"",
        {name: script}, text=script,
    )


def patch_call(root: str, plan: str) -> WindowsCall:
    """``apply_patch`` under ``root``. The modules get the names they import each other by."""
    platform = "src.desktop.platform"
    runner = (_PROGRAMS.parents[1] / "apply_patch.py").read_text(encoding="utf-8")
    ours = ("win32", "windows_files", "windows_dirfd", "apart", "windows_patch")
    return WindowsCall(
        f"apply_patch --root {root}",
        (
            ("src", None), ("src.tools", None), ("src.tools.apply_patch", runner),
            ("src.desktop", None), (platform, None),
            *((f"{platform}.{name}", program(name)) for name in ours),
        ),
        {"root": root, "plan": plan},
    )


def job_call(
    operation: str, root: str, token: str, *, scrubber: str = "", **request: Any
) -> WindowsCall:
    """One step of a background job in the folder ``root`` of the PC's %TEMP%: ``start`` (with
    ``text`` and ``lifetime``), or what ``process_manager``'s controller does, sent along as
    ``controller`` (``payload`` and ``wait`` are its arguments)."""
    if operation == "start":
        typed = OPENING + "[Console]::InputEncoding=$__odin_utf8;"
        request |= {"opening": typed, "run": RUN, "files": {}}
    ours = (("scrub", scrubber), *((n, program(n)) for n in ("run_once", "apart", "run_jobs")))
    return WindowsCall(
        f"background job {operation} {root}",
        (("odin", None), *((f"odin.{name}", source) for name, source in ours)),
        {"operation": operation, "root": root, "token": token, **request},
    )


def failed_start(output: str) -> tuple[str, bool] | None:
    """From the answer to ``start``: why the job doesn't run, and whether its command can have
    begun before it was ended. None when the PC has not said so."""
    if isinstance(output, NothingStarted):
        return output, False
    try:
        said = json.loads(output.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return None
    if isinstance(said, dict) and said.get("started", True) in (False, None):
        return str(said.get("error")), said["started"] is None
    return None


def curl_text(command: str) -> str:
    """``build_http_probe_command``'s command for the curl.exe that comes with Windows.

    Its arguments go through curl's input as a config file, because PowerShell would drop the
    double quotes in them.
    """
    lines = ["# from Odin"]  # PowerShell may put a byte order mark before the first line
    words = iter(shlex.split(command)[1:])
    for word in words:
        if word in _CURL_FLAGS:
            lines.append(word)
        elif word.startswith("-"):
            lines.append(f"{word} {_curl_quote(next(words))}")
        else:
            lines.append(f"url = {_curl_quote(word)}")
    config = ps_quote("\n".join(lines))
    return f"{config} | & \"$env:SystemRoot\\System32\\curl.exe\" -K -"


def _curl_quote(value: str) -> str:
    for char, escaped in (("\\", "\\\\"), ('"', '\\"'), ("\n", "\\n"), ("\r", "\\r"),
                          ("\t", "\\t")):
        value = value.replace(char, escaped)
    return f'"{value}"'
