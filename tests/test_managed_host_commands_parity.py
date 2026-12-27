"""Linux, macOS and local hosts get exactly what they got before Windows hosts existed.

Windows support sends a Windows host's work another way. Every other host must keep
the same processes, arguments, stdin and answers, so each case here drives a real tool
with only the process start replaced, and compares everything with a recording made on
v4.44.1 (``12b268be``), before the first change.

A deliberate change to what those hosts get is recorded again with

    python -m tests.test_managed_host_commands_parity

(``--exact PATH`` also keeps the embedded programs' text, to compare two trees.)
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.config.schema import ToolHost, ToolsConfig
from src.discord.native_tools.media import MediaTools
from src.discord.prompts import PromptBuilder
from src.discord.scheduled_events import _digest_probes
from src.tools import executor as executor_module
from src.tools.executor import ToolExecutor
from src.tools.handlers import audio_source
from src.tools.hosts import HostRegistry, control
from src.tools.output_delivery import delivery_scope

_GOLDEN = Path(__file__).parent / "fixtures" / "managed_host_commands_parity.json"
_KEY = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519" + bytes(36)).decode()
_HOST_ID = "11111111-2222-4333-8444-555555555555"
_HOSTS = {
    # The two ways a remote host is trusted: the plain known_hosts file, and pinned keys.
    "linux": dict(address="linux.test", ssh_user="ops", os="linux", description="A box"),
    "macos": dict(address="mac.test", ssh_user="ops", os="macos", port=2222,
                  trust_mode="pinned", host_keys=[_KEY], host_id=_HOST_ID),
    "localhost": dict(address="127.0.0.1", os="linux", description="Here"),
}
_KINDS = {asyncio.subprocess.PIPE: "pipe", asyncio.subprocess.DEVNULL: "devnull",
          asyncio.subprocess.STDOUT: "stdout", None: None}
_PNG = b"\x89PNG\r\n\x1a\n" + bytes(16)
_PATCH = "*** Begin Patch\n*** Add File: notes.txt\n+hello\n*** End Patch\n"


class _Process:
    """A process that has already said and done everything it will."""

    pid = 4_194_000

    def __init__(self, code: int, output: bytes, *, runs_on: bool = False):
        self._code, self._gone = code, asyncio.Event()
        self.returncode = None
        self.sent = bytearray()
        self.stdin = SimpleNamespace(write=self.sent.extend, drain=AsyncMock(),
                                     close=lambda: None, wait_closed=AsyncMock())
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.stdout.feed_data(output)
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        if not runs_on:
            self._gone.set()

    async def wait(self):
        await self._gone.wait()
        self.returncode = self._code
        return self._code

    async def communicate(self, data=None):
        self.sent.extend(data or b"")
        output = await self.stdout.read()
        await self.wait()
        return output, b""

    def terminate(self):
        self._gone.set()

    kill = terminate


class _Recorder:
    """Stands in for the process start; answers from the case's own script."""

    def __init__(self, root: Path):
        self.root, self.calls, self.answers, self.masters = root, [], [], []

    def answer(self, command: str) -> tuple[int, str]:
        for wanted, code, text in self.answers:
            if re.search(wanted, command):
                return code, text(command) if callable(text) else text
        return 0, ""

    async def exec(self, *argv, stdin=None, stdout=None, stderr=None, **other):
        call = {"argv": list(argv), "stdin": _KINDS[stdin], "stdout": _KINDS[stdout],
                "stderr": _KINDS[stderr], "other": sorted(other)}
        self.calls.append(call)
        if "ControlMaster=yes" in argv:
            socket = next(a for a in argv if a.startswith("ControlPath=")).split("=", 1)[1]
            Path(socket).parent.mkdir(parents=True, exist_ok=True)
            Path(socket).touch()
            self.masters.append(_Process(0, b"", runs_on=True))
            return self.masters[-1]
        if "exit" in argv:
            for master in self.masters:
                master.terminate()
        code, text = self.answer(argv[-1])
        marker = re.search(r"odin-reply-[0-9a-f]{32}", argv[-1])
        data = text if isinstance(text, bytes) else text.encode()
        if marker:
            data = f"\n{marker[0]}\n".encode() + data
        process = _Process(code, data)
        call["sent"] = process.sent
        return process

    async def local(self, command, timeout=30, on_output=None, cwd=None, command_shell="sh"):
        self.calls.append({"local": command, "timeout": timeout, "cwd": cwd,
                           "streams": on_output is not None, "shell": command_shell})
        code, text = self.answer(command)
        return code, text

    async def supervised(self, command, **options):
        self.calls.append({"supervised": command, "options": {
            key: _KINDS.get(value) if key.startswith("std") else value
            for key, value in options.items() if key not in {"env", "shell_choice"}}})
        raise OSError("recorded")


def _plain(value, root: Path, exact: bool):
    """JSON, without this run's own random names, folders and times."""
    if isinstance(value, dict):
        return {str(k): 0 if k == "duration_ms" else _plain(v, root, exact)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v, root, exact) for v in value]
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("latin-1")
    if not isinstance(value, str):
        return value if value is None or isinstance(value, (bool, int, float)) else repr(value)
    value = value.replace(str(root), "<root>")
    value = re.sub(r"(odin-(?:reply|process)-)[0-9a-f]{32}", r"\1<token>", value)
    value = re.sub(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", "<token>", value)
    value = re.sub(r'("(?:duration_ms|lifetime_deadline)": ?|uptime=)[\d.]+', r"\g<1>0", value)
    # The programs sent along (the patch runner, the job supervisor...) have their own tests.
    return value if exact else re.sub(r"[A-Za-z0-9+/=]{400,}", "<program>", value)


def _executor(root: Path, *, pool: bool = False, stream: bool = False) -> ToolExecutor:
    config = ToolsConfig(
        ssh_key_path="/keys/id", ssh_known_hosts_path="/keys/known_hosts",
        ssh_pool={"enabled": pool, "socket_dir": str(root / "s")},
        local_working_dir=str(root / "work"), audit_log_path=str(root / "audit.log"),
    )
    registry = HostRegistry(
        {name: ToolHost(**fields) for name, fields in _HOSTS.items()},
        key_path=config.ssh_key_path, legacy_known_hosts_path=config.ssh_known_hosts_path,
        default_host="localhost", trust_dir=root / "trust",
    )
    streamer = None
    if stream:
        async def ignore(*_):
            return None

        streamer = SimpleNamespace(is_enabled=lambda _tool: True,
                                   create_callback=lambda *_a, **_k: (None, ignore, ignore))
    return ToolExecutor(config, host_registry=registry, output_streamer=streamer)


# --- The cases: (tool, input, scripted answers) ----------------------------------------------

_JOB = {"pid": 77, "pgid": 77, "sid": 70, "start_id": "123", "supervisor_pid": 70}


def _ready(command: str) -> str:
    token = re.search(r"/tmp/odin-process-([0-9a-f]{32})", command)[1]
    return json.dumps({"token": token, **_JOB})


def _reply(**fields):
    return json.dumps({"ok": True, "ready": _JOB, "exit": None, **fields})


_GIT = [("abbrev-ref HEAD", 0, "main\n"), ("symbolic-full-name", 0, "origin/main\n"),
        ("git fetch", 0, ""), ("rev-list", 0, "3\n"), ("", 1, "2 failed\n")]
_RAW = (base64.b64encode(b"hello\n").decode() + "\n"
        "ODIN_READ_FILE_RAW_META_V1\t1\t200\t1\t1\t-\t6\n")
_CHECKS = [
    dict(type="http", target="http://127.0.0.1:8080/health?a=1&b='2'"),
    dict(type="port", target="db.test:5432"), dict(type="port", target="22"),
    dict(type="service", target="nginx"), dict(type="process", target="python.*app"),
    dict(type="log_absent", target="unit=nginx:panic|fatal"),
    dict(type="log_present", target="started", window_seconds=30),
    dict(type="command", target="echo ready", compare="contains", expected="ready"),
]
_CHECK_ANSWERS = [("curl ", 0, "200"), ("/dev/tcp/", 0, "OPEN\n"), ("systemctl", 0, "active\n"),
                  ("launchctl", 0, "running\n"), ("odin-process-check", 0, "PRESENT\n"),
                  ("odin-log-check.* started", 0, "started\nLOG_READ_OK\n"),
                  ("odin-log-check", 0, "LOG_READ_OK\n"), ("echo ready", 0, "ready\n")]
_PROBE = dict(url="https://api.test/items?x=1&y=2", method="POST", timeout=7, retries=2,
              headers=[{"name": "X-Note", "value": "it's \"quoted\" $HOME"}],
              body='{"name": "Zoë", "path": "C:\\\\x"}', verify_ssl=False)

_ON_A_HOST = {
    "command": ("run_command", dict(command="echo \"it's $HOME\" && ls -la"), [("", 0, "hi\n")]),
    "command that fails": ("run_command", dict(command="false"), [("", 3, "no\n")]),
    "command with no answer": ("run_command", dict(command="true"), []),
    "failed tests": ("run_command", dict(command="cd 'my repo' && pytest -q"), _GIT),
    "script": ("run_script", dict(script="echo one\necho \"two's\"\n"), [("", 0, "one\n")]),
    "script that fails": ("run_script", dict(script="cd /srv/app; pytest"), _GIT),
    "script by name": ("run_script", dict(
        script="import os", interpreter="node", filename="my tool.mjs"), []),
    "script in PowerShell": ("run_script", dict(script="Get-Date", interpreter="powershell"), []),
    "file": ("read_file", dict(path="/srv/it's here.txt"), [("", 0, "1: a\n\n[returned 1-1]")]),
    "part of a file": ("read_file", dict(path="/etc/hosts", start_line=40, lines=5),
                       [("", 0, "40: a\n\n[returned 40-40]")]),
    "raw file": ("read_file", dict(path="/etc/hosts", raw=True), [("", 0, _RAW)]),
    "file by a Windows path": ("read_file", dict(path="C:\\notes.txt"), []),
    "patch": ("apply_patch", dict(root="/srv/it's app", patch_text=_PATCH),
              [("", 0, '{"ok":true,"changed":["A notes.txt"]}')]),
    "large patch": ("apply_patch", dict(root="/srv/app", patch_text=_PATCH.replace(
        "+hello\n", "".join(f"+line {n} of many\n" for n in range(2400)))),
        [("", 0, '{"ok":true,"changed":["A notes.txt"]}')]),
    "patch under a Windows path": ("apply_patch", dict(root="C:\\app", patch_text=_PATCH), []),
    "web check": ("http_probe", _PROBE, [("", 0, "HTTP/1.1 200 OK\n")]),
    "web check, headers only": ("http_probe", dict(url="https://api.test/", method="HEAD"),
                                [("", 7, "")]),
}
_ON_A_HOST.update({
    f"script in {name}": ("run_script", dict(script="x = 1", interpreter=name), [])
    for name in ("bash", "sh", "python3", "python", "node", "ruby", "perl")
})


async def _tool(recorder, executor, tool, inp):
    result = await executor.execute(tool, inp, user_id="42")
    return {"output": result.output, "ok": result.ok, "error": result.error,
            "uncertain": result.uncertain_outcome}


async def _hosted_case(recorder, root, name, *, pool=False, stream=False):
    tool, inp, answers = _ON_A_HOST[name]
    seen = {}
    for host in _HOSTS:
        executor = _executor(root, pool=pool, stream=stream)
        recorder.calls, recorder.answers = [], answers
        result = await _tool(recorder, executor, tool, {**inp, "host": host})
        seen[host] = {"started": recorder.calls, "result": result}
        if executor.ssh_pool is not None:
            recorder.calls = []
            await executor.ssh_pool.close_all()
    return seen


async def _shared_cases(recorder, root):
    """The tools that name no host, or several."""
    executor = _executor(root)
    seen = {}

    async def case(name, tool, inp, answers):
        recorder.calls, recorder.answers = [], answers
        result = await _tool(recorder, executor, tool, inp)
        # Checks run side by side: their order is not part of the answer.
        started = sorted(recorder.calls, key=lambda call: json.dumps(
            _plain(call, root, False), sort_keys=True))
        seen[name] = {"started": started, "result": result}

    await case("several hosts", "run_command_multi",
               dict(hosts=list(_HOSTS), command="uptime; id -un"), [("", 0, "ok\n")])
    await case("web check without a host", "http_probe", dict(url="https://api.test/"),
               [("", 0, "HTTP/1.1 200 OK\n")])
    for host in _HOSTS:
        await case(f"checks on {host}", "validate_action",
                   dict(format="json", checks=[{**check, "host": host} for check in _CHECKS]),
                   _CHECK_ANSWERS)
    return seen


async def _jobs(recorder, root, patch):
    seen = {}
    job_token = delivery_scope.set(("42", "7"))
    try:
        for host in _HOSTS:
            patch.chdir(tempfile.mkdtemp(dir=root))  # where finished jobs are kept
            executor = _executor(root)
            recorder.calls = []
            recorder.answers = [
                ("nohup", 0, _ready),
                (" status ", 0, _reply(
                    status="running", output=base64.b64encode(b"tick\n").decode(), start=0,
                    cursor=5, size=5, emitted=5)),
                (" write ", 0, _reply(written=4)),
                (" kill ", 0, _reply(killed=True, empty=True, group_empty=True,
                                     containment="process_group_only")),
            ]
            results = [await _tool(recorder, executor, "manage_process", dict(
                action="start", host=host, command="while :; do echo \"it's\"; done"))]
            started = re.search(r"\(PID (-\d+)\)", results[0]["output"])
            if started:
                pid = int(started[1])
                for step in (dict(action="poll", wait_seconds=2), dict(action="poll", offset=3),
                             dict(action="write", input_text="yes\n"), dict(action="kill")):
                    results.append(await _tool(recorder, executor, "manage_process",
                                               {**step, "pid": pid}))
            seen[host] = {"started": recorder.calls, "result": results}
    finally:
        delivery_scope.reset(job_token)
    return seen


async def _media(recorder, root):
    """The tools that read a whole file from a host."""
    seen = {}
    (root / "a picture.png").write_bytes(_PNG)
    for host in _HOSTS:
        executor = _executor(root)
        posted = []

        async def send(content=None, file=None, **_other):
            posted.append([content, file.filename, len(file.fp.read())])

        message = SimpleNamespace(author=SimpleNamespace(id=42), channel=SimpleNamespace(send=send))
        media = MediaTools(
            get_config=lambda: None, browser_manager=None, tool_executor=executor,
            image_selector=None)
        path = str(root / "a picture.png") if host == "localhost" else "/srv/a\\b's.png"
        recorder.calls, recorder.answers = [], [("", 0, _PNG)]
        results = [
            await media._handle_post_file(message, dict(host=host, path=path, caption="Look")),
            await media._handle_analyze_image(message, dict(host=host, path=path, prompt="What?")),
            await _tool(recorder, executor, "analyze_pdf", dict(host=host, path=path)),
            posted,
        ]
        if host != "localhost":
            item = await audio_source.prepare_audio(executor, dict(
                host=host, path="/srv/it's\\a.wav"), "host")
            results.append(item)
        for wrong in ("notes.wav", "C:\\notes.wav"):
            with pytest.raises(ValueError) as refused:
                audio_source.validate_audio_args(dict(host=host, path=wrong))
            results.append(str(refused.value))
        seen[host] = {"started": recorder.calls, "result": results}
    return seen


async def _host_admin(recorder, root):
    """Adding a host, what the prompt says about hosts, and how a command is rated."""
    executor = _executor(root)
    manager = control.HostEnrollmentManager(executor.host_registry)
    seen = {"tests": {}, "refused": []}
    for name, fields in _HOSTS.items():
        details = control.validate_host_details(name, {"trust_mode": "legacy", **fields})
        candidate = control.HostCandidate(
            token=name, host_id=_HOST_ID, host_keys=tuple(fields.get("host_keys", ())),
            fingerprints=(), local_confirmed=True, tofu_confirmed=False, created_monotonic=0.0,
            **details)
        recorder.calls = []
        recorder.answers = [("", 0, f"Welcome\n\nodin-host-test {fields['os']}\n")]
        tested = await manager._test(candidate)
        outcome = {key: tested.test_result[key] for key in ("ok", "platform", "detail")}
        seen["tests"][name] = {"started": recorder.calls, "details": details, "result": outcome}
    for wrong in ({"os": "beos"}, {"ssh_user": "two words"}, {"address": "a b"}):
        with pytest.raises(control.HostTrustError) as refused:
            control.validate_host_details("box", {**_HOSTS["linux"], **wrong})
        seen["refused"].append(sorted(wrong))
        assert str(refused.value)
    (root / "id").touch()
    recorder.calls = []
    recorder.answers = [("", 0, _KEY)]
    keys = await control.public_key_info(str(root / "id"))
    seen["key"] = {name: keys[name] for name in (
        "public_key", "fingerprint", "authorized_keys_command", "permissions")}
    prompts = PromptBuilder(
        get_config=lambda: None, context_loader=None, reflector=None, skill_manager=None,
        tool_executor=executor, channel_state=None, get_codex_client=lambda: None,
        host_registry=executor.host_registry)
    seen["prompt"] = prompts.cached_hosts_map()
    seen["digest"] = {str(name): _digest_probes(name) for name in ("linux", "macos", None, "beos")}
    seen["ratings"] = {
        f"{host}: {command}": executor._govern_command(command, host)
        for host in (*_HOSTS, None)
        for command in ("ls -la", "systemctl restart nginx", "git push --force origin main",
                        "Get-Content notes.txt", "Stop-Service nginx", "python3 tool.py")}
    return seen


_CASES = {name: (_hosted_case, dict(name=name)) for name in _ON_A_HOST}
_CASES.update({
    "command over a shared connection": (_hosted_case, dict(name="command", pool=True)),
    "file over a shared connection": (_hosted_case, dict(name="file", pool=True)),
    "command while it streams": (_hosted_case, dict(name="command", stream=True)),
    "script while it streams": (_hosted_case, dict(name="script", stream=True)),
    "tools without one host": (_shared_cases, {}),
    "background jobs": (_jobs, {}),
    "whole files": (_media, {}),
    "adding and describing hosts": (_host_admin, {}),
})


async def _record(name: str, patch: pytest.MonkeyPatch, root: Path, *, exact=False):
    recorder = _Recorder(root)
    (root / "work").mkdir(exist_ok=True)
    patch.chdir(root)
    patch.setattr(asyncio, "create_subprocess_exec", recorder.exec)
    patch.setattr(executor_module, "run_local_command", recorder.local)
    patch.setattr("src.tools.local_supervisor.create_supervised_shell", recorder.supervised)
    patch.setattr(ToolExecutor, "_ensure_local_workspace", lambda _self: str(root / "work"))

    def opened(stream, filetype):
        raise ValueError(f"{filetype} of {len(stream)} bytes")

    patch.setattr("src.tools.pdf_library.load_pdf_library", lambda: SimpleNamespace(open=opened))
    patch.setattr(audio_source, "_prepare_source",
                  AsyncMock(side_effect=lambda _e, _i, source, raw: [source, *raw]))
    run, options = _CASES[name]
    if run is _jobs:
        options = {"patch": patch}
    return _plain(await run(recorder, root, **options), root, exact)


@pytest.mark.parametrize("name", _CASES)
async def test_other_hosts_get_what_they_got(name, tmp_path, monkeypatch):
    recorded = json.loads(_GOLDEN.read_text())[name]
    assert json.loads(json.dumps(await _record(name, monkeypatch, tmp_path))) == recorded


def _capture(path: Path, exact: bool) -> None:
    async def one(name):
        with pytest.MonkeyPatch.context() as patch, tempfile.TemporaryDirectory() as folder:
            try:
                return await _record(name, patch, Path(folder), exact=exact)
            finally:
                patch.chdir(Path(__file__).parent)

    seen = {name: asyncio.run(one(name)) for name in _CASES}
    path.write_text(json.dumps(seen, indent=1, sort_keys=True, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    options = argparse.ArgumentParser()
    options.add_argument("--exact", type=Path)
    chosen = options.parse_args(sys.argv[1:])
    _capture(chosen.exact or _GOLDEN, exact=chosen.exact is not None)
