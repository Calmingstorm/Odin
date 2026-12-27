"""Reads files on a Windows PC, with or without Python there.

A Linux or macOS host runs an awk program for ``read_file`` and ``head`` for whole files. Here
PowerShell sends the file's own bytes from the wanted line on. For ``read_file``, ``numbered``
and ``raw`` make of them exactly what the awk program prints, so the handler's parsing, secret
scrubbing and framing stay one code path:

* A line is what stands between LFs. A CR stays in it, and a last line without an LF counts.
* Numbered mode measures characters as awk does in a UTF-8 locale, an invalid byte counting
  as one. Raw mode measures bytes.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Awaitable, Callable, Iterator
from pathlib import PureWindowsPath
from typing import TYPE_CHECKING, Any

from ..command_shell import raw_command_result
from .calls import WindowsRead, ps_quote
from .transport import run_windows_command

if TYPE_CHECKING:
    from ..hosts import HostTarget

# A drive or a share. The device namespaces (\\.\ and \\?\ without a drive) and a pipe by its
# server's name are not files: opening one can wait for good.
_ABSOLUTE = re.compile(r"[A-Za-z]:[\\/]|[\\/]{2}[^\\/]")
_DEVICE = re.compile(
    r"(?i)[\\/]{2}(?:[.?][\\/](?![A-Za-z]:[\\/])|[^\\/]+[\\/]pipe(?:[\\/]|$))"
)

# The answer is one line, "odin-file <exit code> <error>", and then the bytes. A UTF-16 file
# (what `>` writes in Windows PowerShell) is sent as UTF-8 when it is read as text.
_READ = r"""$p=<path>;$skip=<start>-1;$left=<limit>
$o=[Console]::OpenStandardOutput()
function say($text){$t=[Text.Encoding]::UTF8.GetBytes("odin-file $text`n");$o.Write($t,0,$t.Length)}
if([IO.Directory]::Exists($p)){say "1 Error: $p is a directory, not a file.";exit 0}
if($p.Length -gt 240 -and $p -notlike '\\*'){$p='\\?\'+$p.Replace('/','\')}
$share='ReadWrite,Delete'
try{
if(<unchanged>){$share='Read'
$link=(Get-Item -LiteralPath $p -Force -ErrorAction Stop).LinkType
if($link -eq 'SymbolicLink'){throw 'it is a symbolic link'}}
$f=[IO.File]::Open($p,'Open','Read',$share)
}catch{
$e=$_.Exception;while($e.InnerException){$e=$e.InnerException}
say "2 read_file: cannot open $(<path>): $($e.Message)";exit 0}
$b=New-Object byte[] 1048576
if(<text> -and $f.Length -lt 64MB -and $f.Read($b,0,2) -eq 2){
if("$($b[0]) $($b[1])" -match '^(255 254|254 255)$'){
$f.Position=0;$r=New-Object IO.StreamReader($f,$true)
$f=New-Object IO.MemoryStream(,[Text.Encoding]::UTF8.GetBytes($r.ReadToEnd()))}}
$f.Position=0
while($skip -gt 0 -and ($n=$f.Read($b,0,$b.Length)) -gt 0){
$i=0
while($skip -gt 0 -and $i -lt $n){
$j=[Array]::IndexOf($b,[byte]10,$i,$n-$i)
if($j -lt 0){break}
$skip--;$i=$j+1}
if($skip -eq 0){$f.Position+=$i-$n}}
say 0
while($skip -eq 0 -and $left -gt 0){
$n=$f.Read($b,0,[Math]::Min($left,$b.Length))
if($n -le 0){break}
$o.Write($b,0,$n);$left-=$n}
$f.Close();$o.Flush()"""


def path_problem(path: object) -> str:
    """Why ``path`` can't be used on a Windows PC, or ""."""
    if isinstance(path, str) and _DEVICE.match(path):
        return "a device or pipe is not a file"
    if not isinstance(path, str) or not _ABSOLUTE.match(path):
        return r"this host runs Windows, so use a full path such as C:\Users\name"
    return ""


def file_name(path: str) -> str:
    return PureWindowsPath(path).name


def read_request(
    path: str, *, max_bytes: int, start_line: int = 1, text: bool = False, unchanged: bool = False
) -> WindowsRead:
    """The PowerShell text that sends ``path`` from ``start_line`` on, at most ``max_bytes``.

    ``unchanged``: no link, and no program may write the file while it is read.
    """
    words = {
        "<path>": ps_quote(path), "<start>": str(start_line), "<limit>": str(max_bytes),
        "<text>": f"${str(text).lower()}", "<unchanged>": f"${str(unchanged).lower()}",
    }
    command = re.sub("|".join(words), lambda found: words[found[0]], _READ)
    return WindowsRead(command, max_bytes)


def answer(request: WindowsRead) -> tuple[int, str, bytes]:
    """(exit code, error, the file's bytes) from what the PC sent for ``request``."""
    first, _, data = request.data.partition(b"\n")
    said = re.fullmatch(r"odin-file (\d)(?: (.*))?", first.decode("utf-8", "replace"), re.DOTALL)
    if not said:
        return 1, "The PC returned no usable answer.", b""
    return int(said[1]), (said[2] or "").rstrip("\r"), data


async def read_windows_file(
    target: HostTarget, path: str, *, max_bytes: int, timeout: int = 60, unchanged: bool = False
) -> tuple[bytes | None, str]:
    """``ssh.read_binary_file`` for a Windows PC: (bytes, "") or (None, the reason)."""
    if problem := path_problem(path):
        return None, f"cannot read {path}: {problem}"
    request = read_request(path, max_bytes=max_bytes + 1, unchanged=unchanged)
    code, output = await run_windows_command(target, request, timeout=timeout)
    if code:
        return None, output.strip()[:200] or f"remote read failed (exit {code})"
    code, error, data = answer(request)
    if code:
        return None, error.removeprefix("read_file: ")
    if len(data) > max_bytes:
        return None, f"file is over the {max_bytes}-byte limit"
    return data, ""


async def read_file_on_windows(
    run_on_host: Callable[..., Awaitable[Any]], host: str, path: str, *,
    start: int, count: int, budget: int, raw_mode: bool,
) -> Any:
    """What ``run_on_host`` returns for the awk command on Linux, for a file on a Windows PC."""
    # A line that passes the end of this window is over the budget in any case: a character is
    # at most four bytes.
    request = read_request(
        path, max_bytes=4 * budget + 8, start_line=start, text=not raw_mode)
    result = await run_on_host(host, request, machine_reply=True)
    if not isinstance(result, tuple) or result[1]:
        return result
    code, error, data = answer(request)
    if code:
        return raw_command_result(code, error), code
    make = raw if raw_mode else numbered
    return make(data, start=start, count=count, budget=budget).decode("utf-8", "replace"), 0


def _lines(data: bytes, start: int) -> Iterator[tuple[int, bytes]]:
    lines = data.split(b"\n")
    if not lines[-1]:
        lines.pop()  # the last LF ends a line, it doesn't begin one
    yield from enumerate(lines, start)


def _characters(data: bytes) -> int:
    return len(data.decode("utf-8", errors="surrogateescape"))


def numbered(data: bytes, *, start: int, count: int, budget: int) -> bytes:
    """The numbered awk program's output for the lines in ``data``, the first being ``start``."""
    used = continuation = oversize_line = 0
    shown: list[bytes] = []
    for number, line in _lines(data, start):
        if len(shown) >= count:
            continuation = number
            break
        text = b"%d: %s" % (number, line)
        needed = (1 if shown else 0) + _characters(text)
        if used + needed > budget:
            if shown:
                continuation = number
            else:
                oversize_line = number
            break
        shown.append(text)
        used += needed
    if oversize_line:
        end = (f"Error: source line {oversize_line} exceeds the read_file output budget; "
               "no lines returned.")
    elif not shown:
        end = f"[returned empty range starting at start_line={start}]"
    else:
        end = f"[returned {start}-{start + len(shown) - 1}"
        end += f", continue at start_line={continuation}]" if continuation else "]"
    return (b"\n".join(shown) + b"\n\n" if shown else b"") + end.encode("ascii")


def raw(data: bytes, *, start: int, count: int, budget: int) -> bytes:
    """The raw-mode pipeline's output: the lines as base64, a newline, the metadata line."""
    used = continuation = oversize_line = 0
    shown: list[bytes] = []
    pending: tuple[int, bytes] | None = None
    for number, line in _lines(data, start):
        if pending is not None or len(shown) >= count:
            continuation = pending[0] if pending is not None else number
            pending = None
            break
        needed = len(line) + 1
        if used + needed > budget:
            # A last line without an LF whose missing LF is the only byte over the budget is
            # decided at the end, as in awk.
            if used + len(line) <= budget:
                pending = number, line
                continue
            continuation = number
            break
        shown.append(line)
        used += needed
    ends_with_lf = data.endswith(b"\n")
    if pending is not None:
        if ends_with_lf:
            continuation = pending[0]
        else:
            shown.append(pending[1])
            used += len(pending[1])
    elif shown and not continuation and not ends_with_lf:
        used -= 1  # each line was counted with an LF, and the last one has none
    if continuation and not shown:
        oversize_line = continuation
    if oversize_line:
        return f"\nERROR\t{oversize_line}\n".encode("ascii")
    metadata = f"ODIN_READ_FILE_RAW_META_V1\t{start}\t{count}\t"
    metadata += f"{start}\t{start + len(shown) - 1}\t" if shown else "-\t-\t"
    metadata += f"{continuation}\t{used}\n" if continuation else f"-\t{used}\n"
    content = b"\n".join(shown)
    if shown and (continuation or ends_with_lf):
        content += b"\n"
    return base64.b64encode(content) + b"\n" + metadata.encode("ascii")
