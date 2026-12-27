"""Every tool that names a host, on a Windows PC (see ``windows_pc`` for the stand-in).

``test_managed_host_commands_parity`` holds what Linux, macOS and local hosts get.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.config.schema import ToolHost
from src.discord.native_tools.media import MediaTools
from src.discord.prompts import PromptBuilder
from src.discord.scheduled_events import ScheduledEventHandlers, _digest_probes
from src.tools.apply_patch import parse_patch
from src.tools.branch_freshness import command_directory_on_windows
from src.tools.bulkhead import BulkheadFullError
from src.tools.handlers import audio_source
from src.tools.output_delivery import delivery_scope
from src.tools.skill_context import SkillContext
from src.tools.windows_host.transport import forget
from src.tools.windows_host.windows_read import answer, read_request, read_windows_file
from tests import windows_pc
from tests.windows_pc import WindowsPc

LINUX = ToolHost(address="linux.test", ssh_user="ops", os="linux")
# Odin inside WSL, say: this was always run as Linux, and still is.
HERE = ToolHost(address="127.0.0.1", os="windows")
HOSTS = {"pc": windows_pc.host(description="The office PC"), "linux": LINUX, "here": HERE}


@pytest.fixture
def pc(monkeypatch):
    return WindowsPc(monkeypatch)


@pytest.fixture
def tools(tmp_path, pc):
    return windows_pc.executor(tmp_path, hosts=HOSTS)


async def call(executor, tool, **inp):
    return await executor.execute(tool, inp, user_id="42")


# --- Commands and scripts ---------------------------------------------------------------------

@pytest.mark.parametrize(("code", "said"), [(0, "ready\n"), (3, "no such thing\n"), (0, "")])
async def test_a_result_reads_like_one_from_linux(pc, tools, code, said):
    pc.says = [("Get-Thing", code, said)]
    ours = await call(tools, "run_command", host="pc", command="Get-Thing")
    pc.runs = [(code, said)]
    theirs = await call(tools, "run_command", host="linux", command="get-thing")
    assert (ours.output, ours.ok, ours.error) == (theirs.output, theirs.ok, theirs.error)
    assert pc.requests == [{**pc.requests[0], "text": "Get-Thing", "files": {}, "watch": True}]


async def test_one_command_on_several_hosts(pc, tools):
    pc.runs = []
    pc.says = [("hostname", 0, "PC\r\n")]
    result = await call(tools, "run_command_multi", hosts=["pc", "here"], command="echo hostname")
    assert "### pc\n```\nPC\n```" in result.output
    assert "### here\n```\nhostname\n```" in result.output


async def test_a_script_runs_in_powershell_unless_another_language_is_named(pc, tools):
    pc.says = [("", 0, "done\n")]
    script = "Write-Output \"it's\"\nGet-Date"
    for unused in ({}, {"interpreter": "", "filename": ""}, {"interpreter": "powershell"}):
        assert (await call(tools, "run_script", host="pc", script=script, **unused)).ok
        assert (pc.requests[-1]["text"], pc.requests[-1]["files"]) == (script, {})

    assert (await call(tools, "run_script", host="pc", script="print(1)", interpreter="python",
                       filename="my tool")).ok
    sent = pc.requests[-1]
    assert sent["files"] == {"my_tool.py": "print(1)"}
    assert sent["text"].endswith('& $exe "$__odin\\my_tool.py"')
    assert "python.exe,python3.exe" in sent["text"] and "$__odin_python" in sent["text"]


@pytest.mark.parametrize("interpreter", ["bash", "sh"])
async def test_a_shell_script_is_refused_with_what_works(pc, tools, interpreter):
    result = await call(tools, "run_script", host="pc", script="ls", interpreter=interpreter)
    assert not result.ok and pc.argv == []
    assert result.output.endswith(
        f"{interpreter} scripts can't run on this host, it runs Windows. Leave 'interpreter' out "
        "for a PowerShell script, or use python, node, ruby or perl.")


async def test_failed_tests_are_checked_against_the_branch(pc, tools):
    pc.says = [("pytest", 1, "2 failed\n"), ("abbrev-ref HEAD", 0, "main\n"),
               ("symbolic-full-name", 0, "origin/main\n"), ("git fetch", 0, ""),
               ("rev-list", 0, "3\n")]
    result = await call(tools, "run_command", host="pc", command="cd 'C:\\my repo'; pytest -q")
    assert "2 failed" in result.output and "3 commit" in result.output
    asked = [request["text"] for request in pc.requests[1:]]
    assert asked and all(text.startswith(
        "Set-Location -LiteralPath 'C:\\my repo' -ErrorAction Stop; git ") for text in asked)
    assert not any("/dev/null" in text for text in asked)


@pytest.mark.parametrize(("command", "directory"), [
    ("cd C:\\app; pytest", "C:\\app"), ("Set-Location -Path 'C:\\my app'\npytest", "C:\\my app"),
    ('sl "C:\\my app"; pytest', "C:\\my app"), ("cd $env:TEMP; pytest", None),
    ("cd C:\\app && pytest", None), ("pytest", None), ("cd *app; pytest", None),
])
def test_the_folder_a_test_command_goes_to(command, directory):
    assert command_directory_on_windows(command) == directory


# --- Which commands are allowed ---------------------------------------------------------------

async def test_a_windows_command_is_rated_as_one(pc, tmp_path):
    strict = {"host_overrides": dict.fromkeys(HOSTS, "strict")}
    tools = windows_pc.executor(tmp_path, hosts=HOSTS, governor=strict)
    rated = {host: tools._govern_command("python tool.py", host)[0] for host in HOSTS}
    assert rated == {"pc": False, "linux": True, "here": True}
    result = await call(tools, "run_command", host="pc", command="python tool.py")
    assert not result.ok and "arbitrary script execution" in result.output and pc.argv == []

    # A script in another language is no PowerShell, so it is rated as on Linux.
    pc.says = [("", 0, "ok\n")]
    script = "python = 'a name here, and a program in PowerShell'"
    assert not (await call(tools, "run_script", host="pc", script=script)).ok
    assert (await call(tools, "run_script", host="pc", script=script, interpreter="python")).ok


# --- Files ------------------------------------------------------------------------------------

_LONG = "".join(f"line {n}, which says a little more than its number\n" for n in range(1, 1500))
_FILES = {
    "empty": b"", "one line": b"alpha", "one ended line": b"alpha\n", "only line ends": b"\n\n\n",
    "crlf": b"alpha\r\nbeta\r\n\r\ngamma\r\n", "long": _LONG.encode(),
    "wide": "Zoë mißt 3 µm\n日本語\n".encode() * 4, "tabs and quotes": b"\t'a'\t\"b\" $HOME `x`\n",
    "a line over the limit": b"short\n" + b"x" * 30_000 + b"\nend\n", "nul": b"a\0b\nc\n",
    # Raw text is given up to 8,000 bytes: the last line end is the one byte too many.
    "just fits": b"x" * 3999 + b"\n" + b"y" * 4000,
    "one byte over": b"x" * 3999 + b"\n" + b"y" * 4000 + b"\n",
    "a line more": b"x" * 3999 + b"\n" + b"y" * 4000 + b"\nz",
}


async def test_read_file_says_what_it_says_on_linux(pc, tools, tmp_path):
    cases = []
    for name, data in _FILES.items():
        (tmp_path / name).write_bytes(data)
        pc.files[f"C:\\it's here\\{name}"] = str(tmp_path / name)
        for window in ({}, {"start_line": 2, "lines": 1}, {"start_line": 3, "lines": 400},
                       {"start_line": 5000}):
            cases += [(name, {**window, "raw": raw}) for raw in (False, True)]

    a_few = asyncio.Semaphore(4)

    async def both(name, options):
        async with a_few:
            ours = await call(
                tools, "read_file", host="pc", path=f"C:\\it's here\\{name}", **options)
            theirs = await call(
                tools, "read_file", host="here", path=str(tmp_path / name), **options)
        return (ours.output, ours.ok), (theirs.output, theirs.ok)

    for case, (ours, theirs) in zip(
            cases, await asyncio.gather(*(both(*case) for case in cases)), strict=True):
        assert ours == theirs, case


async def test_read_file_wants_a_windows_path(pc, tools):
    for path in ("/etc/hosts", "notes.txt", "C:notes.txt", "\\\\.\\pipe\\x", "\\\\pc\\pipe\\x"):
        result = await call(tools, "read_file", host="pc", path=path)
        assert "requires an absolute path" in result.output and repr(path) in result.output
    assert "device or pipe" in result.output and pc.argv == []
    result = await call(tools, "read_file", host="pc", path="C:\\missing.txt")
    assert not result.ok and "read_file: cannot open it: Could not find file." in result.output


async def test_a_file_that_cant_be_had(pc, tools, tmp_path):
    (tmp_path / "f").write_bytes(b"x" * 101)
    pc.files["C:\\f"] = str(tmp_path / "f")
    target = tools.host_registry.get("pc")
    read = functools.partial(read_windows_file, target)
    assert await read("C:\\f", max_bytes=101) == (b"x" * 101, "")
    assert await read("C:\\f", max_bytes=100) == (None, "file is over the 100-byte limit")
    data, why = await read("/srv/f", max_bytes=100)
    assert data is None and why.startswith("cannot read /srv/f: ")
    pc.runs = [(255, "")]
    assert await read("C:\\f", max_bytes=100) == (None, "remote read failed (exit 255)")
    request = read_request("C:\\f", max_bytes=100)
    request.data = b"something else"
    assert answer(request) == (1, "The PC returned no usable answer.", b"")

    pc.looks = [(255, "Permission denied (publickey).\n")]
    forget(target)
    result = await call(tools, "read_file", host="pc", path="C:\\f")
    assert not result.ok and "Permission denied (publickey)." in result.output


async def test_too_much_at_once_is_said_as_on_linux(pc, tools, monkeypatch):
    def full():
        raise BulkheadFullError("ssh", 1, 1)

    monkeypatch.setattr(tools.bulkheads.get("ssh"), "acquire", full)
    said = {(await call(tools, "run_command", host=host, command="hostname")).output
            for host in ("pc", "linux")}
    assert len(said) == 1 and "SSH bulkhead full" in said.pop() and pc.argv == []


_PATCH = "*** Begin Patch\n*** Add File: notes.txt\n+hello\n*** End Patch\n"


@pytest.mark.parametrize("answer", [
    {"ok": True, "changed": ["A notes.txt"]},
    {"ok": False, "error": "PatchError: notes.txt already exists", "rollback_failed": False},
])
async def test_a_patch_is_the_one_linux_gets(pc, tools, answer):
    said = json.dumps(answer)
    pc.answers["patch"] = (0, said)
    ours = await call(tools, "apply_patch", host="pc", root="C:\\my app", patch_text=_PATCH)
    pc.runs = [(0, said)]
    theirs = await call(tools, "apply_patch", host="linux", root="/srv/app", patch_text=_PATCH)
    assert (ours.output, ours.ok) == (theirs.output, theirs.ok)
    sent = pc.requests[0]
    assert (sent["root"], json.loads(sent["plan"])) == ("C:\\my app", parse_patch(_PATCH))

    before = len(pc.argv)
    result = await call(tools, "apply_patch", host="pc", root="/srv/app", patch_text=_PATCH)
    assert "'root' must be an absolute path" in result.output and len(pc.argv) == before


async def test_whole_files_are_fetched_and_named(pc, tools, tmp_path, monkeypatch):
    picture = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 9
    path = "C:\\it's here\\a picture.png"
    (tmp_path / "p").write_bytes(picture)
    pc.files[path] = str(tmp_path / "p")
    posted = []

    async def send(content=None, file=None, **_other):
        posted.append((content, file.filename, file.fp.read()))

    message = SimpleNamespace(author=SimpleNamespace(id=42), channel=SimpleNamespace(send=send))
    media = MediaTools(get_config=lambda: None, browser_manager=None, tool_executor=tools,
                       image_selector=None)
    await media._handle_post_file(message, dict(host="pc", path=path, caption="Look"))
    assert posted == [("Look", "a picture.png", picture)]
    shown = await media._handle_analyze_image(message, dict(host="pc", path=path, prompt="What?"))
    assert base64.b64encode(picture).decode() in json.dumps(shown)
    said = await media._handle_post_file(message, dict(host="pc", path="C:\\missing.png"))
    assert "Could not find file" in said and len(posted) == 1

    opened = []
    monkeypatch.setattr("src.tools.pdf_library.load_pdf_library", lambda: SimpleNamespace(
        open=lambda stream, filetype: opened.append(stream) or 1 / 0))
    await call(tools, "analyze_pdf", host="pc", path=path)
    assert opened == [picture]

    monkeypatch.setattr(audio_source, "_prepare_source",
                        AsyncMock(side_effect=lambda _e, _i, _source, raw: raw))
    assert await audio_source.prepare_audio(tools, dict(host="pc", path=path), "host") == (
        picture, "a picture.png", "image/png")
    with pytest.raises(ValueError, match="Could not find file"):
        await audio_source.prepare_audio(tools, dict(host="pc", path="C:\\missing.wav"), "host")


def test_a_recording_is_named_by_a_windows_path():
    recording = dict(host="pc", path="C:\\it's here\\note.wav")
    assert audio_source.validate_audio_args(recording, windows=True) == "host"
    with pytest.raises(ValueError, match="full path such as"):
        audio_source.validate_audio_args(dict(host="pc", path="/srv/note.wav"), windows=True)


# --- Checks -----------------------------------------------------------------------------------

_CHECKS = {
    "http": (dict(target="http://127.0.0.1:8080/it's?a=1&b=2"), "curl.exe", "200\n"),
    "port": (dict(target="db.test:5432"), "TcpClient", "OPEN\n"),
    "service": (dict(target="Spooler"), "ServiceController", "active\n"),
    "process": (dict(target="python.*app"), "Win32_Process", "PRESENT\n"),
    "log_absent": (dict(target="unit=App:panic|fatal"), "Get-WinEvent", "LOG_READ_OK\n"),
    "command": (dict(target="echo ready", compare="contains", expected="ready"), "ready", None),
}


@pytest.mark.parametrize("host", ["pc", "here"])
async def test_checks_ask_windows_in_its_own_words(pc, tools, host, monkeypatch):
    here = []

    async def local(command, *_args, **_options):
        here.append(command)
        return 1, ""

    monkeypatch.setattr("src.tools.executor.run_local_command", local)
    pc.says = [(words, 0, said) for _, words, said in _CHECKS.values() if said]
    result = await call(tools, "validate_action", format="json", checks=[
        {"type": kind, "host": host, **check} for kind, (check, _, _) in _CHECKS.items()])
    if host == "here":
        assert pc.argv == [] and len(here) == len(_CHECKS)
        assert not any("curl.exe" in command or "TcpClient" in command for command in here)
        return
    report = json.loads(result.output)
    assert {check["type"]: check["status"] for check in report["checks"]} == dict.fromkeys(
        _CHECKS, "pass")


async def test_a_check_that_cant_be_made(pc, tools):
    result = await call(tools, "validate_action", format="json", checks=[
        {"type": "port", "host": "pc", "target": "db.test:ssh"},
        {"type": "log_present", "host": "pc", "target": "unit=App"}])
    assert [check["status"] for check in json.loads(result.output)["checks"]] == ["error"] * 2
    assert pc.argv == []


async def test_a_web_check_goes_through_curls_input(pc, tools):
    pc.says = [("curl.exe", 0, "HTTP/1.1 200 OK\r\n")]
    result = await call(tools, "http_probe", host="pc", url="https://api.test/x?a=1&b=2",
                        headers=[{"name": "X-Note", "value": "it's \"quoted\""}])
    assert result.ok and "200 OK" in result.output
    text = pc.requests[0]["text"]
    assert text.endswith("| & \"$env:SystemRoot\\System32\\curl.exe\" -K -")
    assert 'X-Note: it\'\'s \\"quoted\\"' in text


# --- Background jobs --------------------------------------------------------------------------

_JOB = {"pid": 77, "pgid": 77, "sid": 77, "start_id": "job:77", "supervisor_pid": 70}


@pytest.fixture
def job(pc, tmp_path, monkeypatch):
    def reply(**fields):
        return 0, json.dumps({"ok": True, "ready": _JOB, "exit": None, **fields})

    monkeypatch.chdir(tmp_path)  # where finished jobs are kept
    pc.answers.update({
        "start": (0, json.dumps({"token": "<token>", **_JOB})),
        "status": reply(status="running", output=base64.b64encode(b"tick\n").decode(), start=0,
                        cursor=5, size=5, emitted=5),
        "write": reply(written="<typed>"),
        "kill": reply(killed=True, empty=True, group_empty=True, containment="owned_descendants"),
    })
    token = delivery_scope.set(("42", "7"))
    yield pc.answers
    delivery_scope.reset(token)


async def manage(tools, **inp):
    return await call(tools, "manage_process", **inp)


async def test_a_background_job_from_start_to_stop(pc, tools, job):
    started = await manage(tools, action="start", host="pc", command="while(1){'tick'}")
    assert started.ok, started.output
    pid = int(started.output.split("(PID ")[1].split(")")[0])
    assert "tick" in (await manage(tools, action="poll", pid=pid)).output
    assert (await manage(tools, action="write", pid=pid, input_text="it's\n")).ok
    assert (await manage(tools, action="kill", pid=pid)).ok

    start, status, write, kill = pc.requests
    assert [r["operation"] for r in pc.requests] == ["start", "status", "write", "kill"]
    assert (start["text"], start["lifetime"]) == ("while(1){'tick'}", 3600)
    assert start["root"] == f"odin-process-{start['token']}"
    assert {(r["root"], r["token"]) for r in pc.requests} == {(start["root"], start["token"])}
    assert base64.b64decode(write["payload"]) == b"it's\n"
    assert "_scrub" in tools._process_registry._remote_controller_command.__globals__[
        "_REMOTE_SCRUBBER"] and status["controller"]


@pytest.mark.parametrize("why", ["no python", "it did not start"])
async def test_a_job_that_certainly_did_not_start(pc, tools, job, why):
    if why == "no python":
        pc.python = ""
    else:
        job["start"] = (1, json.dumps({"started": False, "error": "it did not start in time"}))
    result = await manage(tools, action="start", host="pc", command="Get-Date")
    assert not result.ok and result.output.count("outcome_unknown") == 0
    assert ("needs Python on that PC" if why == "no python" else "in time") in result.output
    assert [r["operation"] for r in pc.requests] == ["start"] * (why != "no python")


async def test_a_job_the_pc_has_ended_may_have_begun(pc, tools, job):
    job["start"] = (1, json.dumps({"started": None, "error": "the disk is full"}))
    result = await manage(tools, action="start", host="pc", command="Get-Date")
    assert not result.ok and "outcome_unknown=true" in result.output
    assert "the disk is full. It was ended, but it may have begun" in result.output
    assert [r["operation"] for r in pc.requests] == ["start"]
    assert not tools._process_registry._processes


async def test_a_start_with_no_clear_answer_is_ended(pc, tools, job):
    job["start"] = (1, "Traceback: something else")
    result = await manage(tools, action="start", host="pc", command="Get-Date")
    assert not result.ok and "outcome_unknown=true" in result.output
    start, kill = pc.requests
    assert (kill["operation"], kill["root"]) == ("kill", start["root"])


async def test_what_is_typed_into_a_job_need_not_be_a_command(pc, tools, job):
    started = await manage(tools, action="start", host="pc", command="Read-Host")
    pid = int(started.output.split("(PID ")[1].split(")")[0])
    assert not tools._govern_command("it's done", "pc")[0]  # as a command it can't be read
    assert (await manage(tools, action="write", pid=pid, input_text="it's done")).ok


# --- What a skill may read ---------------------------------------------------------------------

async def skill_reads(tools, host, path):
    """Both ways a skill has to read a file."""
    context = SkillContext(tools, "a_skill", requester_id="42")
    said = [await context.read_file(host, path),
            await context.execute_tool("read_file", {"host": host, "path": path})]
    assert said[0] == said[1]
    return said[0]


@pytest.mark.parametrize("path", [
    r"C:\app\config.yaml", "C:/app/config.yaml", "C:/app/CONFIG.YML", r"C:\app\.env.local",
    r"c:\Users\ops\.SSH\notes", r"C:\app\config.yaml::$DATA", r"C:\app\config.yaml. .",
    r"C:\app\CONFIG~1.YAM", r"C:\Users\ops\SSH~1\notes", r"\\nas\share\Credentials.json",
    "//nas/share/Credentials.json", r"\\?\C:\app\config.yaml", r"C:\Users\ops\.kube\config",
    r"C:\Users\ops\.kube\.\config", r"C:\Users\ops\.kube\x\..\config", r"C:\ops\.kube\\config",
    "C:/ops/.kube/./config", r"C:\ops\.kube\x\.. \config", r"C:\ops\...\a.txt", r"C:\ops\. .\a.txt",
    r"C:\ops\.ssh\..\.ssh\notes",
])
async def test_a_skills_limits_hold_however_windows_spells_the_name(pc, tools, path):
    assert await skill_reads(tools, "pc", path) == f"Access denied: '{path}' is a restricted path."
    assert not pc.argv


async def test_a_skill_reads_other_files_there_and_linux_keeps_its_rule(pc, tools, tmp_path):
    (tmp_path / "file").write_text("hello\n")
    for path in (r"C:\app\my.config.yaml.txt", r"C:\Users\ops\notes~old.txt", "C:/env/a.txt",
                 r"C:\app\.\x\..\a.txt", r"C:\app\.kube\..\config", r"C:\app\.kube\a\config"):
        pc.files[path] = str(tmp_path / "file")
        assert "hello" in await skill_reads(tools, "pc", path)
    for path in ("//srv/app/CONFIG.YML", "/srv/app/.ENV", "/srv/CONFIG~1.YAM", "/srv/.env:a"):
        pc.runs = [(0, "")] * 2
        assert "restricted path" not in await skill_reads(tools, "linux", path)
    assert "restricted path" in await skill_reads(tools, "linux", "/srv/app/config.yml")


# --- What Odin is told, and scheduled digests -------------------------------------------------

def test_the_prompt_marks_a_windows_pc(tools):
    prompts = PromptBuilder(
        get_config=lambda: None, context_loader=None, reflector=None, skill_manager=None,
        tool_executor=tools, channel_state=None, get_codex_client=lambda: None,
        host_registry=tools.host_registry)
    assert prompts.cached_hosts_map() == {
        "pc": "ops@pc.test [Windows; shell=PowerShell 5.1] — The office PC",
        "linux": "ops@linux.test", "here": "root@127.0.0.1"}


def test_a_digest_asks_windows_about_its_disks_and_memory(tools):
    handlers = ScheduledEventHandlers.__new__(ScheduledEventHandlers)
    for registry, legacy in ((tools.host_registry, None), (None, HOSTS)):
        handlers._host_registry = registry
        assert [handlers._declared_os(name, legacy) for name in (*HOSTS, "gone")] == [
            "windows", "linux", None, None]
    disks, memory = _digest_probes("windows")
    assert "Win32_LogicalDisk" in disks and "FreePhysicalMemory" in memory
