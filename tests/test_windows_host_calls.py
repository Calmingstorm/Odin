"""What Odin sends to a Windows PC (``windows_host/calls.py`` and the programs in ``on_pc``).

The programs need Windows, and ``scripts/testing/probe_windows_host.py`` runs them on a real one.
Here they are held to what can be known without it: any Python 3.9 can read them, and the job
keeper's own logic, with Windows' functions stubbed.
"""

from __future__ import annotations

import ast
import base64
import contextlib
import ctypes
import errno
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import types
from ctypes import wintypes
from pathlib import Path, PureWindowsPath
from unittest.mock import MagicMock

import pytest

from src.tools import process_manager
from src.tools.http_probe_ops import build_http_probe_command
from src.tools.post_validation import Check
from src.tools.windows_host import calls, transport, windows_validate
from src.tools.windows_host.calls import NothingStarted, script_call

ON_PC = Path(calls.__file__).parent / "on_pc"


# --- PowerShell text --------------------------------------------------------------------------

def test_a_quoted_text_ends_where_it_should():
    # PowerShell takes the curly quotes for quotes too.
    assert calls.ps_quote("it's ‘here’, \"$HOME\"") == "'it''s ‘‘here’’, \"$HOME\"'"


@pytest.mark.parametrize(("interpreter", "given", "name"), [
    ("python", "", "odin_script.py"), ("python3", "../../my tool", "my_tool.py"),
    ("node", "C:\\temp\\a.mjs", "a.mjs"), ("node", "data.json", "data.json.js"),
    ("ruby", "x.rb", "x.rb"), ("perl", "ü.pl", "_.pl"),
])
def test_a_script_file_gets_a_plain_name(interpreter, given, name):
    call = script_call(interpreter, "the script", given)
    assert call.request["files"] == {name: "the script"} and str(call) == "the script"
    assert call.request["text"].endswith(f'& $exe "$__odin\\{name}"')


def test_what_an_answer_to_start_proves():
    assert calls.failed_start(NothingStarted("no way in")) == ("no way in", False)
    for started, began in ((False, False), (None, True)):
        said = json.dumps({"started": started, "error": "no such folder"})
        assert calls.failed_start(f"a warning\n{said}\n") == ("no such folder", began)
    for unclear in ("", "\n", "Traceback", '{"started": true}', '{"pid": 7}', "[]", "7"):
        assert calls.failed_start(unclear) is None


# --- A web check: curl gets the same arguments through its input ------------------------------

@pytest.fixture
def server():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def answer(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, sorted(self.headers.items()), body))
            moved = self.path == "/moved"
            self.send_response(302 if moved else 200)
            if moved:
                self.send_header("Location", "/there?from=1")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = do_PUT = do_HEAD = answer  # noqa: N815 - the library's names

        def log_message(self, *_args):
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", seen
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.skipif(not shutil.which("curl"), reason="needs curl")
@pytest.mark.parametrize("params", [
    {"url": "/plain?a=1&b=%20x"},
    {"url": "/moved"},
    {"url": "/moved", "follow_redirects": False, "verify_ssl": False},
    {"url": "/", "method": "HEAD"},
    {"url": "/items", "method": "POST", "retries": 2, "timeout": 7,
     "headers": [{"name": "X-Note", "value": "it's \"quoted\" \\ $HOME # ‘x’"}],
     "body": '{"name": "Zoë",\n\t"path": "C:\\\\new\\\\temp", "q": "it\'s"}'},
    {"url": "/items", "method": "PUT", "body": "# not a comment\nurl = \"nor a setting\""},
])
def test_curl_sends_the_same_request(server, params):
    address, seen = server
    command = build_http_probe_command({**params, "url": address + params["url"]})
    plain = subprocess.run(["sh", "-c", command], capture_output=True, timeout=20)
    expected = seen[:]
    seen.clear()

    text = calls.curl_text(command)
    config = re.fullmatch(r"'(.*)' \| & \"\$env:SystemRoot\\System32\\curl\.exe\" -K -", text,
                          re.DOTALL)[1]
    config = re.sub("(['\u2018\u2019\u201a\u201b])\\1", r"\1", config) + "\n"
    ours = subprocess.run(["curl", "-K", "-"], input=config.encode(), capture_output=True,
                          timeout=20)
    assert expected and seen == expected
    assert ours.returncode == plain.returncode == 0, ours.stderr


# --- The programs -----------------------------------------------------------------------------

@pytest.mark.parametrize("path", sorted(ON_PC.glob("*.py")), ids=lambda path: path.stem)
def test_a_program_suits_any_python_from_3_9_on(path):
    source = path.read_text(encoding="utf-8")
    ast.parse(source, feature_version=(3, 9))
    with pytest.raises(ImportError):  # it is never a part of Odin's own process
        exec(compile(source, path.name, "exec"), {"__name__": path.stem})


def _load_programs(monkeypatch, sources):
    """Load the programs by module name as on the PC, with Windows stubbed."""
    windows = MagicMock()
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: windows, raising=False)
    for name in ("_winapi", "msvcrt"):
        monkeypatch.setitem(sys.modules, name, windows)
    package = types.ModuleType("odin")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "odin", package)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "win32")
        # Windows has a 32-bit DWORD even on 64-bit machines, unlike LP64 Linux.
        patch.setattr(wintypes, "DWORD", ctypes.c_uint32)
        for name, source in sources.items():
            module = types.ModuleType(f"odin.{name}")
            module.__package__ = "odin"
            monkeypatch.setitem(sys.modules, module.__name__, module)
            setattr(package, name, module)
            exec(compile(source, name, "exec"), module.__dict__)
    return package


@pytest.fixture
def on_pc(monkeypatch):
    return _load_programs(monkeypatch, {
        "scrub": process_manager._REMOTE_SCRUBBER,
        **{name: calls.program(name) for name in ("run_once", "apart", "run_jobs")}})


@pytest.fixture
def patch_pc(monkeypatch):
    on_pc = _load_programs(monkeypatch, {
        name: calls.program(name) for name in ("win32", "windows_files", "windows_dirfd")})
    shim = on_pc.windows_dirfd.WindowsOs()
    shim._folders[1] = PureWindowsPath("C:/" + "long folder/" * 30)
    shim._created.add(str(shim.folder(1)).lower())
    on_pc.win32.CreateFileW.return_value = 0x123456789
    on_pc.win32.ntdll.NtSetInformationFile.return_value = 0
    return shim, on_pc.win32


@pytest.mark.parametrize("blocked", [False, True])
def test_nested_patch_rollback_finishes_each_delete_before_its_parent(
        patch_pc, monkeypatch, blocked):
    shim, api = patch_pc
    adapter = sys.modules["odin.windows_dirfd"]
    registry = types.SimpleNamespace()
    monkeypatch.setattr(adapter, "_shim", lambda: shim)
    monkeypatch.setattr(shim, "open", lambda *_: 1)
    monkeypatch.setitem(sys.modules, "odin.tools.apply_patch", MagicMock())
    shim._folders[2] = shim.folder(1) / "r"
    shim._folders[3] = shim.folder(2) / "deep"
    shim._created.update(str(shim.folder(fd)).lower() for fd in (2, 3))
    closed = []
    monkeypatch.setattr(adapter, "os", types.SimpleNamespace(close=closed.append))
    adapter.msvcrt.get_osfhandle.side_effect = lambda fd: fd + 100

    def delete(handle):
        if handle == 102 and (blocked or 3 not in closed):
            raise OSError(errno.ENOTEMPTY, "not empty")

    monkeypatch.setattr(api, "delete_by_handle", delete)
    # As in the shipped package, the adapter is two levels below its root.
    monkeypatch.setattr(adapter, "__package__", "odin.desktop.platform")
    adapter.directory_registry_init(registry, "C:/root", rename_noreplace=None)
    registry._fds.update({("r",): 2, ("r", "deep"): 3})
    shim.rmdir("deep", dir_fd=2)
    if blocked:
        with pytest.raises(OSError, match="not empty"):
            shim.rmdir("r", dir_fd=1)
        assert shim.folder(2).name == "r" and closed == [3]
        runner = MagicMock()
        runner._entry_info.side_effect = PermissionError("cannot inspect")
        for fd in (3, 2):
            adapter._keep_private(shim, runner, {"parent_fd": fd, "name": "stage",
                                                 "label": str(fd)}, [])
        runner._entry_info.assert_called_once_with(2, "stage")
        assert [label for label, _ in shim.unverified] == ["2"]
    else:
        shim.rmdir("r", dir_fd=1)
        assert closed == [3, 2]
    for fd in reversed(list(registry._fds.values())):
        shim.close(fd)
    assert closed == [3, 2, 1]


def assert_rename(buffer, size, flags, name):
    # 64-bit FILE_RENAME_INFORMATION: padded flags, NULL root, byte count, UTF-16 name.
    encoded = str(name).encode("utf-16-le")
    data = ctypes.string_at(buffer, size)
    assert data[:16] == flags.to_bytes(16, "little")
    assert data[16:20] == len(encoded).to_bytes(4, "little")
    assert data[20:20 + len(encoded)] == encoded


@pytest.mark.parametrize("directory", [True, False])
def test_patch_rename_does_not_reopen_its_parent(patch_pc, directory):
    shim, api = patch_pc
    old = shim.folder(1) / "stage"
    name = "新 folder 𐐀.txt"
    if directory:
        shim._folders[2] = old
        shim._created.add(str(old).lower())
        sys.modules["msvcrt"].get_osfhandle.return_value = 0x123456789
    shim.rename_noreplace("stage", name, src_dir_fd=1, dst_dir_fd=1)
    api.SetFileInformationByHandle.assert_not_called()
    native = api.ntdll.NtSetInformationFile
    native.assert_called_once()
    handle, iosb, buffer, size, kind = native.call_args.args
    assert (handle, kind) == (0x123456789, 65)
    assert ctypes.sizeof(iosb._obj) == 16
    assert_rename(buffer, size, 2, name)
    if directory:
        assert shim.folder(2) == shim.folder(1) / name
        assert shim._created == {str(shim.folder(fd)).lower() for fd in (1, 2)}
        api.CloseHandle.assert_not_called()
    else:
        assert api.CreateFileW.call_args.args[2] == api.FILE_SHARE_READ | api.FILE_SHARE_WRITE
        api.CloseHandle.assert_called_once_with(handle)


@pytest.mark.parametrize(("status", "code", "number", "exception"), [
    (0xC0000035, 183, errno.EEXIST, FileExistsError),
    (0xC0000043, 32, errno.EACCES, PermissionError),
    (0xC0000022, 5, errno.EACCES, PermissionError),
    (0xC0000034, 2, errno.ENOENT, FileNotFoundError),
])
def test_patch_rename_uses_the_windows_error_and_full_path(
        patch_pc, status, code, number, exception):
    shim, api = patch_pc
    signed = ctypes.c_int32(status).value
    api.ntdll.NtSetInformationFile.return_value = signed
    api.ntdll.RtlNtStatusToDosError.return_value = code
    target = shim.folder(1) / "taken"
    # Windows OSError selects the subclass from winerror; Linux needs errno instead.
    api.error = MagicMock(return_value=OSError(number, "error", str(target)))
    with pytest.raises(exception):
        shim.rename_noreplace("stage", "taken", src_dir_fd=1, dst_dir_fd=1)
    api.ntdll.RtlNtStatusToDosError.assert_called_once_with(signed)
    api.error.assert_called_once_with(code, target)
    api.SetFileInformationByHandle.assert_not_called()
    api.CloseHandle.assert_called_once_with(0x123456789)


def test_patch_rename_on_windows_without_class_65(patch_pc):
    shim, api = patch_pc
    api.ntdll.NtSetInformationFile.return_value = ctypes.c_int32(0xC0000003).value
    shim.rename_noreplace("stage", "new", src_dir_fd=1, dst_dir_fd=1)
    api.ntdll.NtSetInformationFile.assert_called_once()
    handle, kind, buffer, size = api.SetFileInformationByHandle.call_args.args
    assert (handle, kind) == (0x123456789, 22)
    assert_rename(buffer, size, 2, shim.folder(1) / "new")


def test_patch_rename_preserves_the_old_error_if_neither_api_supports_ex(patch_pc):
    shim, api = patch_pc
    api.ntdll.NtSetInformationFile.return_value = ctypes.c_int32(0xC0000003).value
    api.SetFileInformationByHandle.return_value = False
    api.error = MagicMock(return_value=OSError(errno.EINVAL, "unsupported"))
    with pytest.raises(OSError, match="unsupported"):
        shim.rename_noreplace("stage", "new", src_dir_fd=1, dst_dir_fd=1)
    api.ntdll.NtSetInformationFile.assert_called_once()
    api.SetFileInformationByHandle.assert_called_once()
    api.error.assert_called_once_with(filename=shim.folder(1) / "new")


@pytest.mark.parametrize("code", [32, 5])
def test_patch_rename_cannot_follow_a_stage_moved_by_another_handle(patch_pc, code):
    shim, api = patch_pc
    problem = PermissionError("in use")
    problem.winerror = code
    api.CreateFileW.side_effect = [problem, 42]
    if code == 32:  # An open DELETE handle: only the original full path is safe.
        shim.rename_noreplace("stage", "new", src_dir_fd=1, dst_dir_fd=1)
        assert api.CreateFileW.call_args.args[2] == 7
        assert_rename(*api.SetFileInformationByHandle.call_args.args[2:], 2, shim.folder(1) / "new")
    else:
        with pytest.raises(PermissionError, match="in use"):
            shim.rename_noreplace("stage", "new", src_dir_fd=1, dst_dir_fd=1)
        api.CreateFileW.assert_called_once()
    api.ntdll.NtSetInformationFile.assert_not_called()


def test_other_renames_keep_the_full_destination(patch_pc):
    shim, api = patch_pc
    shim._folders[2] = PureWindowsPath("C:/elsewhere")
    shim.rename_noreplace("stage", "new", src_dir_fd=1, dst_dir_fd=2)
    shim.rename_noreplace("existing", "recovery", src_dir_fd=2, dst_dir_fd=2)
    sys.modules["odin.windows_files"]._rename(42, shim.folder(1) / "new", replace=True)
    api.ntdll.NtSetInformationFile.assert_not_called()
    first, recovery, second = api.SetFileInformationByHandle.call_args_list
    assert_rename(*first.args[2:], 2, shim.folder(2) / "new")
    assert_rename(*recovery.args[2:], 2, shim.folder(2) / "recovery")
    assert_rename(*second.args[2:], 3, shim.folder(1) / "new")


@pytest.fixture
def folder(on_pc, tmp_path):
    made = on_pc.run_jobs.Folder("job")
    made.path = str(tmp_path / "job")
    os.makedirs(made("in"))
    return made


def printed(on_pc, folder, *pieces: bytes):
    read, write = os.pipe()
    output = on_pc.run_jobs.Output(folder, read)
    for piece in pieces:
        os.write(write, piece)
    os.close(write)
    output.reader.join(10)
    os.close(read)
    return output


def test_a_jobs_lines_end_as_on_linux(on_pc, folder):
    said = b"one\r\ntwo\r\n\r\nthree\rfour\r\n\r"
    for size in range(1, len(said) + 1):  # wherever the pieces are cut
        output = printed(on_pc, folder, *(said[i:i + size] for i in range(0, len(said), size)))
        assert output.tail == b"one\ntwo\n\nthree\rfour\n\r" and output.emitted == len(output.tail)
    kept = Path(folder("out")).read_bytes()
    assert kept == output.tail * len(said) and not os.path.exists(folder("tail.json"))


def test_a_jobs_output_is_bounded_and_its_secrets_are_masked(on_pc, folder, monkeypatch):
    monkeypatch.setattr(on_pc.run_jobs, "KEPT_BYTES", 60)
    monkeypatch.setattr(on_pc.run_jobs, "TAIL_BYTES", 40)
    secret = "password=" + "correct-horse-battery"
    text = f"{secret}\nand then some more words\n{secret}\nthe end\n".encode()
    output = printed(on_pc, folder, text)
    assert output.finish() and output.emitted == len(text)
    kept = Path(folder("out")).read_bytes()
    tail = folder.load("tail.json")
    assert (tail["emitted"], tail["masked"]) == (len(text), True)
    for part in (kept, base64.b64decode(tail["tail"])):
        assert b"correct-horse" not in part and part
    assert b"and then some more words" in kept


def test_a_job_whose_keeper_is_gone_has_ended(on_pc, folder, monkeypatch):
    jobs = on_pc.run_jobs
    Path(folder("out")).write_bytes(b"tick\n")
    monkeypatch.setattr(jobs, "held_job", lambda _token: object())
    assert jobs.settled(folder, "t") is None
    monkeypatch.setattr(jobs, "held_job", lambda _token: None)
    record = jobs.settled(folder, "t")
    assert (record["exit_code"], record["empty"]) == (1, True)
    assert jobs.settled(folder, "t") == record  # said once
    assert Path(folder("out")).read_bytes() == b"tick\n" + jobs.LOST


def replies(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_typed_text_reaches_the_job_in_order(on_pc, folder, monkeypatch, capsys):
    jobs = on_pc.run_jobs
    monkeypatch.setattr(jobs, "held_job", lambda _token: object())
    read, write = os.pipe()

    def feed():
        with contextlib.suppress(FileNotFoundError):  # the folder is gone: the end
            jobs.feed(folder, write)

    keeper = threading.Thread(target=feed, daemon=True)
    keeper.start()
    for payload in ("b25lCg==", "dHdvCg=="):
        assert jobs.write({"token": "t", "payload": payload}, folder, {"pid": 7}) == 0
    assert os.read(read, 100) == b"one\ntwo\n"
    assert replies(capsys) == [{"ok": True, "written": 4, "ready": {"pid": 7}}] * 2
    shutil.rmtree(folder("in"))
    keeper.join(5)
    os.close(read)
    os.close(write)


def test_a_job_that_takes_no_input(on_pc, folder, monkeypatch, capsys):
    jobs = on_pc.run_jobs
    held = [object()]
    monkeypatch.setattr(jobs, "held_job", lambda _token: held[0])
    assert jobs.write({"token": "t", "payload": "b25lCg=="}, folder, {}) == 7
    held[0] = None
    Path(folder("out")).touch()
    assert jobs.write({"token": "t", "payload": "b25lCg=="}, folder, {}) == 5
    full, over = replies(capsys)
    assert (full["ok"], full["written"]) == (False, 0) and os.listdir(folder("in")) == []
    assert over == {"ok": False, "error": "process is not running"}


@pytest.mark.parametrize("already", [True, False])
def test_stopping_a_job(on_pc, folder, monkeypatch, capsys, already):
    jobs = on_pc.run_jobs
    record = {"exit_code": 0 if already else jobs.STOPPED, "empty": True}

    class Held:
        def end(self, code):
            folder.save("exit.json", {**record, "exit_code": code})
            return True

    monkeypatch.setattr(jobs, "held_job", lambda _token: Held())
    if already:
        folder.save("exit.json", record)
    assert jobs.kill({"token": "t"}, folder, {"pid": 7}) == 0
    (said,) = replies(capsys)
    assert (said["killed"], said["already_exited"], said["exit"]) == (not already, already, record)


def test_what_a_command_is_started_with(on_pc, tmp_path, monkeypatch):
    once = on_pc.run_once
    monkeypatch.setattr(once, "powershell", lambda: "powershell.exe")
    request = calls.powershell_call("Get-Date", {"a.ps1": "é", "b.py": "é"}).request
    once.write_files(str(tmp_path), request)
    assert (tmp_path / "command").read_bytes() == b"Get-Date"
    assert (tmp_path / "a.ps1").read_bytes() == b"\xef\xbb\xbf\xc3\xa9"  # PowerShell needs it
    assert (tmp_path / "b.py").read_bytes() == b"\xc3\xa9"
    argv = once.powershell_argv(request, "C:\\it's")
    assert "-NonInteractive" in argv and "$__odin='C:\\it''s'" in argv[-1]
    assert '"' not in argv[-1] and "\n" not in argv[-1]
    assert "-NonInteractive" not in once.powershell_argv(request, "C:\\", typed=True)


def test_a_process_check_knows_odins_own_programs(on_pc, monkeypatch):
    """By their command lines, as they really are: two ways to run a call, two opening shells."""
    monkeypatch.setattr(on_pc.run_once, "powershell", lambda: "powershell.exe")

    def powershell(**options):
        request = calls.powershell_call("node server.js").request
        return " ".join(on_pc.run_once.powershell_argv(request, "C:\\job", **options))

    def ours(line):
        return any(all(text in line for text in texts) for texts in windows_validate.OURS)

    lines = [
        transport._line(transport.PcFacts(python, "3.14.2", "5.1", opens), "node server.js", "m")[0]
        for python in ("C:\\python.exe", "") for opens in (False, True)]
    lines += [powershell(), transport.LOOK_LINE, f'C:\\python.exe -I -S -B -c "{transport._TRY}"']
    assert all(ours(line.replace(" ", "  ", 1)) for line in lines)  # so cmd passes it on
    assert not ours("powershell.exe -NoProfile -NonInteractive -File C:\\backup.ps1")
    assert not ours("C:\\python.exe -I -S -B C:\\server.py")
    job = powershell(typed=True)  # counts by its name: "python" stands in our part of it
    assert not ours(job) and windows_validate.OUR_VARIABLES in job and "python" in job
    probe = windows_validate.windows_probe(Check(type="process", target="python"))
    for text in {text for texts in windows_validate.OURS for text in texts}:
        assert f"$line.Contains({calls.ps_quote(text)})" in probe
