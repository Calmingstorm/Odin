"""``validate_action``'s fixed checks on a Windows PC, taken from Odin Desktop.

Each prints exactly what the Linux probe prints, so the evaluation stays one code path:

* ``http``: Windows' curl.exe; the status code, or ``FAILED_<exit>``.
* ``port``: a TCP connect within the check's timeout; ``OPEN`` or ``CLOSED``.
* ``service``: the service named (or display-named) in systemctl's words (``active``,
  ``inactive``, ``activating``, ``deactivating``); a missing service is ``inactive``, and a
  service this user can't read says so instead of claiming a state.
* ``process``: command lines, matched in any case, since names have none on Windows;
  ``PRESENT``, ``ABSENT``, or ``PROCESS_CHECK_ERROR``. Windows shows a user only some command
  lines, so a process whose command line stays hidden is matched by its image name;
  ``-EncodedCommand`` payloads aren't text and aren't matched. ``OURS`` is left out.
* ``log_absent``/``log_present``: the Event Log stands in for the journal (Application and
  System, ``unit=`` naming the event provider), lines matched case-sensitively within the
  window, then ``LOG_READ_OK``; an invalid pattern is ``LOG_CHECK_ERROR``.
"""

from __future__ import annotations

from .calls import ps_quote
from .transport import _BOOT, _TRY, LOOK_LINE

# Seconds a check gets on top of its own limit for PowerShell to start.
POWERSHELL_START = 4
# What Odin itself runs on the PC, for this and for other calls, by the texts that stand
# together in a command line: the program that relays a call or keeps a job, a command's
# PowerShell, the look at what the PC has and the Python it tries, each with the shell the SSH
# server opened for it. A process check leaves them out. A job's PowerShell has only our
# variables: a check may be about the job, so it counts by its name.
OUR_VARIABLES = "$__odin_"
_LOOK_OPTIONS = LOOK_LINE.partition(" ")[2][:400]  # cmd adds a space behind the program's name
OURS = ((_BOOT,), ("-NonInteractive", OUR_VARIABLES), (_LOOK_OPTIONS,), (_TRY,))


def windows_probe(check) -> str | None:
    t, target, timeout = check.type, check.target, int(check.timeout_seconds)
    if t == "http":
        return (
            "$curl = Join-Path $env:SystemRoot 'System32\\curl.exe'\n"
            f"$o = & $curl -sS -o NUL -w '%{{http_code}}' --max-time {timeout} -L "
            f"{ps_quote(target)} 2>&1 | ForEach-Object {{ \"$_\" }}\n"
            "$r = $LASTEXITCODE\n"
            "$o -join \"`n\"\n"
            "if ($r -ne 0) { \"FAILED_$r\" }")
    if t == "port":
        host, port = target.rsplit(":", 1) if ":" in target else ("127.0.0.1", target)
        if not host or not port.isdigit():
            return None
        return (
            "$c = New-Object System.Net.Sockets.TcpClient\n"
            f"try {{ if ($c.ConnectAsync({ps_quote(host)}, {int(port)}).Wait({timeout * 1000})) "
            "{ 'OPEN' } else { 'CLOSED' } } catch { 'CLOSED' } finally { $c.Dispose() }")
    if t == "service":
        # One service by name, not a listing: a standard user may not list services. The
        # getter is called as a method because PowerShell hides a property getter's error.
        # 1060 is ERROR_SERVICE_DOES_NOT_EXIST.
        return (
            f"$n = {ps_quote(target)}\n"
            "try {\n"
            "  Add-Type -AssemblyName System.ServiceProcess\n"
            "  $service = New-Object System.ServiceProcess.ServiceController $n\n"
            "  $state = [string]$service.get_Status()\n"
            "} catch {\n"
            "  $e = $_.Exception; while ($e.InnerException) { $e = $e.InnerException }\n"
            "  if ($e.NativeErrorCode -eq 1060) { 'inactive' } else {\n"
            "    \"service check failed: $($e.Message)\" }\n"
            "  exit 0\n"
            "}\n"
            "switch ($state) { 'Running' { 'active' } 'StartPending' { 'activating' } "
            "'ContinuePending' { 'activating' } 'StopPending' { 'deactivating' } "
            "'PausePending' { 'deactivating' } default { 'inactive' } }")
    if t == "process":
        ours = " -or ".join(
            "(" + " -and ".join(f"$line.Contains({ps_quote(text)})" for text in texts) + ")"
            for texts in OURS
        )
        # A process that is starting or ending has no command line for a moment, one of ours
        # too. So a name alone counts only when the same process still has none a little later.
        return (
            f"$p = {ps_quote(target)}\n"
            "$look = { Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {\n"
            "  $line = [string]$_.CommandLine\n"
            f"  if (($_.ProcessId -eq $PID) -or {ours}) {{ return $false }}\n"
            f"  if (-not $line -or $line.Contains({ps_quote(OUR_VARIABLES)})) {{\n"
            "    $line = $_.Name }\n"
            "  ($line -replace ' -EncodedCommand [A-Za-z0-9+/=]+', '') -match $p } }\n"
            "try {\n"
            "  [void][regex]::new($p)\n"
            "  $m = @(& $look)\n"
            "  if ($m.Count -and -not @($m | Where-Object CommandLine).Count) {\n"
            "    $seen = @($m.ProcessId)\n"
            "    Start-Sleep -Milliseconds 500\n"
            "    $m = @(& $look | Where-Object {\n"
            "      $_.CommandLine -or $seen -contains $_.ProcessId }) }\n"
            "  if ($m.Count) { 'PRESENT' } else { 'ABSENT' }\n"
            "} catch { \"PROCESS_CHECK_ERROR $($_.Exception.Message)\" }")
    if t in ("log_absent", "log_present"):
        unit, pattern = "", target
        if target.startswith("unit="):
            rest = target[5:]
            if ":" not in rest:
                return None
            unit, pattern = rest.split(":", 1)
        return (
            f"$p = {ps_quote(pattern)}\n"
            f"$u = {ps_quote(unit)}\n"
            "try { [void][regex]::new($p) } catch {\n"
            "  'LOG_CHECK_ERROR invalid pattern'; $_.Exception.Message; exit 0 }\n"
            f"$f = @{{ LogName = 'Application', 'System'; "
            f"StartTime = (Get-Date).AddSeconds(-{int(check.window_seconds)}) }}\n"
            "if ($u) { $f.ProviderName = $u }\n"
            "$e = @()\n"
            "try { $e = @(Get-WinEvent -FilterHashtable $f -ErrorAction Stop) } catch {\n"
            "  $id = $_.FullyQualifiedErrorId\n"
            "  if ($id -notmatch 'NoMatchingEventsFound|NoMatchingProvider') {\n"
            "    \"LOG_CHECK_ERROR Get-WinEvent: $($_.Exception.Message)\"; exit 0 } }\n"
            "$e | ForEach-Object { \"$($_.Message)\" -split \"`r?`n\" } | "
            "Where-Object { $_ -cmatch $p } | Select-Object -First 20\n"
            "'LOG_READ_OK'")
    return None
