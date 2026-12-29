# Managed-host platform compatibility

Managed targets declare `os: linux`, `os: macos` or `os: windows`. For Linux and
macOS these values select target probes, not the platform of the machine running
Odin, and shell commands still use the remote account's login shell. A Windows PC
has no such shell, so everything sent to it takes the route under
[Windows](#windows). The sections before it describe Linux and macOS.

## Files

Raw `read_file` and both `apply_patch` transports use `chmod -- 600 FILES`, which
works with GNU and BSD chmod. The standalone patch runner supports Python 3.9
and newer, including Apple's `/usr/bin/python3` 3.9 when developer tools are
installed. Odin itself retains its separate Python requirement. A missing or
developer-tools installer stub is not a working Python interpreter.

Patches require a native atomic no-replace rename primitive: Linux
`renameat2(RENAME_NOREPLACE)` with glibc 2.28 or newer, or macOS
`renameatx_np(RENAME_EXCL)`. Unsupported filesystems fail explicitly; there is no
unsafe copy/delete fallback. A case-only move on a case-insensitive volume is
allowed when the destination is an alias of the source directory entry, not a
separate existing file or hard link. Publication and rollback retain no-overwrite
protection. A concurrent destination that blocks rollback is preserved, with
private recovery artifacts reported rather than a false success.

## Validation

For Linux targets, port and service commands remain GNU `timeout` plus Bash
`/dev/tcp`, and `systemctl is-active`. Log probes capture the output and exit
status of a **single** journalctl query in a private temporary file. Failed reads
never establish absence. Permission warnings continue to yield partial evidence.

For macOS targets:

- Port probes bound the same Bash `/dev/tcp` connection using Perl `alarm`, so
  stock hosts do not need GNU coreutils.
- Service probes use `launchctl print`. A bare label selects `system/LABEL`;
  explicit `system/LABEL` and `gui/UID/LABEL` are supported. Specify the actual
  graphical user's UID for GUI jobs, not necessarily the SSH user's UID. The
  default expected `active` maps to launchd's `running`; explicit launchd states
  and lists are also accepted. An unavailable/unreadable job is an error.
- Log probes use `/usr/bin/log show --last Ns --style ndjson`. `unit=NAME:PATTERN` scopes
  the query to `process == "NAME" OR subsystem == "NAME"`. The same single-query
  exit-status rule applies. After a successful read, stock `/usr/bin/perl` with
  core `JSON::PP` extracts only string `eventMessage` values. Patterns match message
  text, not timestamps, process prefixes, column headers, or the final query summary.
  Malformed or unsupported records, missing/nonfinal summaries, and extraction
  failures are errors, never absence evidence. Stdout and stderr remain separate
  in private temporary files that are removed on exit. A successful query proves
  only the readable unified log view, not access to private or unavailable log records.

## SSH trust and enrollment

Trust filenames containing whitespace or quote/backslash characters are quoted
for OpenSSH's own `UserKnownHostsFile` tokenizer, not merely for subprocess argv.
Ordinary filenames retain their previous option text. NUL and line breaks are
refused clearly. This applies to one-shot commands, pooled masters, binary file
reads, and enrollment tests.

Failed enrollment reports leave `platform` empty unless the probe's own
`odin-host-test ` prefix returned. Discarding or pruning an abandoned tested
candidate removes its temporary trust file without deleting files still owned by
pending candidates, committed hosts, or draining leased generations. Cleanup is
best effort on filesystem errors and retries on a later lifecycle operation.

## Windows

A PC with Windows 11, Windows 10 (version 1809 or later) or Windows Server 2019 or later is
reached through its own OpenSSH server. Odin installs nothing there.

### What the PC needs

1. **OpenSSH Server**, once, in PowerShell opened as administrator:

   ```powershell
   Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
   Set-Service sshd -StartupType Automatic; Start-Service sshd
   ```

2. **Python 3.9 or newer**, from python.org or with
   `winget install -e --id Python.Python.3.14`. Python from the Microsoft Store can't be
   used: Windows gives its programs a private copy of the user's AppData folder.
3. **Odin's key.** Add the host under **System → Hosts** with the operating system
   **Windows**. A domain account is `DOMAIN\user`, which the page then shows as `DOMAIN/user`.
   The page shows the command that installs the key. An administrator's keys
   are in one file for all of them, so for such an account it needs PowerShell opened as
   administrator. To compare the host key, run
   `ssh-keygen -lf C:\ProgramData\ssh\ssh_host_ed25519_key.pub` on the PC.

The connection test says which Python it found. Without one the host can still be added, but
only short commands (about 3,000 characters) and file reads work, and a command that is
cancelled or runs out of time keeps running on the PC. Scripts, patches, background jobs and
longer commands are refused with the command that installs Python.

### Commands, scripts and jobs

- Commands are Windows PowerShell 5.1 text, whichever shell the SSH server opens.
  `run_script` uses PowerShell too unless `interpreter` names `python`, `node`, `ruby` or
  `perl`; `bash` and `sh` are refused.
- The exit code is that of the last command, as with `bash -c`. SSH carries only 0 to 254,
  so a program that ends with another code is reported as 1, with a line that names the code.
- Text is UTF-8 both ways.
- A cancelled command, one that runs out of time, and one whose connection is lost are ended
  together with everything they started. After a normal end, a program that was started on
  purpose keeps running.
- A background job runs outside the SSH session, with its files in the user's `%TEMP%`. It
  ends after an hour, as on Linux, and whatever it started ends with it.
- The [command governor](security.md) reads PowerShell for these hosts and applies the same
  block settings and the same admin override. Scripts in other languages are rated as on Linux.

### Files

Paths are full Windows paths: `C:\folder\file` or `\\server\share\file`. `read_file` also reads
UTF-16 text, which Windows PowerShell writes by default. `apply_patch` works on the PC's own
NTFS drives, not on a network share or an exFAT stick. It keeps the line ends of a file and
never follows links or junctions.

### Validation

| Check | On Windows |
|---|---|
| `http` | Windows' own `curl.exe` |
| `port` | a TCP connection from the PC |
| `service` | the service's name or display name, in systemctl's words (`active`, `inactive`) |
| `process` | the command line, in any letter case; the image name where Windows hides the command line. What Odin itself runs there for a call doesn't count |
| `log_absent`, `log_present` | the Application and System event logs; `unit=NAME:PATTERN` names the event provider |

### Limits and upgrades

Computer use, PowerShell 7 and WSL are not supported on these hosts. Before 4.45.0 a host with
`os: windows` typed into `config.yml` was treated like Linux. It now gets PowerShell.

`scripts/testing/probe_windows_host.py` runs every tool against a Windows PC you name, in one
temporary folder there. CI has no Windows machine, so run it after changing
`src/tools/windows_host/`.

## Reproducing native patch checks

`scripts/testing/probe_managed_patch.py` captures the production plain,
compressed, and raw transports in a development environment, then runs them and
case-insensitive move/rollback fixtures in an explicitly supplied temporary
directory on a Mac. It never accesses a profile, service, GUI, or live data. Run
the native phase with Apple's interpreter and stock system PATH to distinguish
system compatibility from a Homebrew environment.
