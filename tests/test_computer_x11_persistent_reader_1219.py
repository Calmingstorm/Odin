"""Persistent attached-reader authority boundaries, with no native subprocesses."""

import asyncio
import base64
import io
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from src.computer.controller import ComputerController
from src.computer.models import ComputerError, LiveSession, RequestContext
from src.computer.runtime import recovery
from src.computer.runtime import x11_attached as attached
from src.computer.store import ComputerStore
from tests.test_computer_x11_attached_r5 import reply


def encode(message):
    return json.dumps(message).encode() + b"\n"


SOURCE = {"name": "fixture", "index": 0, "seal": "test", "width": 20, "height": 10}


def capture_reply():
    png = io.BytesIO()
    Image.new("RGB", (20, 10), "navy").save(png, "PNG")
    return {**reply(), "image": base64.b64encode(png.getvalue()).decode()}


class ReaderChild:
    def __init__(self, respond=None):
        self.stdin = self.stdout = self
        self.respond = respond or self.success
        self.writes = []
        self.lines = asyncio.Queue()
        self.received = asyncio.Event()
        self.done = asyncio.Event()
        self.closed = False
        self.returncode = None

    @staticmethod
    def success(request):
        result = {"ok": True, "read_id": request["read_id"]}
        if request["operation"] == "sources":
            result["sources"] = [SOURCE]
        elif request["operation"] == "capture":
            result.update(capture_reply())
        return encode(result)

    def write(self, wire):
        assert not self.closed
        message = json.loads(wire)
        self.writes.append(message)
        self.received.set()
        if (answer := self.respond(message)) is not None:
            self.lines.put_nowait(answer)

    async def drain(self):
        pass

    async def readline(self):
        return await self.lines.get()

    def close(self):
        if not self.closed:
            self.closed = True
            self.lines.put_nowait(b"")

    def exit(self, code):
        self.returncode = code
        self.done.set()

    def terminate(self):
        assert self.closed
        self.exit(-15)

    async def wait(self):
        await self.done.wait()
        return self.returncode


def backend(**kwargs):
    return attached.X11AttachedBackend(
        enabled=True, display_name=":177", monitor_names=["fixture"], **kwargs
    )


def install(monkeypatch, *children):
    available = iter(children)
    identities = {}

    async def spawn(*argv, **kwargs):
        assert any(arg.endswith("x11_attached_worker.py") for arg in argv[:-1])
        assert argv[-1] == "--persistent"
        child = next(available)
        child.pid = 10000 + len(identities)
        identities[child.pid] = {"pid": child.pid, "start_ticks": 12}
        return child

    fake = AsyncMock(side_effect=spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
    monkeypatch.setattr(recovery, "process_identity", identities.get)
    return fake


async def test_warm_replies_are_fresh_and_dead_idle_reader_is_not_replayed(monkeypatch):
    first, second = ReaderChild(), ReaderChild()
    spawn = install(monkeypatch, first, second)
    b = backend()
    record = []
    monkeypatch.setattr(
        attached, "record_read", lambda _, payload, *, reused: record.append(reused)
    )
    try:
        assert await b._read_worker("sources") == {"ok": True, "sources": [SOURCE]}
        assert await b._read_worker("scope", selected=SOURCE) == {"ok": True}
        assert b._read_child is first and spawn.await_count == 1 and not first.closed
        first.exit(7)
        assert await b._read_worker("capture", selected=SOURCE) == capture_reply()
        assert b._children == {second} and first.closed
        assert [x["operation"] for x in first.writes + second.writes] == [
            "sources",
            "scope",
            "capture",
        ]
        assert len({x["read_id"] for x in first.writes + second.writes}) == 3
        assert record == [False, True, False]
    finally:
        assert (await b.detach())["stopped"] is True


async def test_waiter_cancellation_cannot_close_or_read_the_first_jobs_pipe(monkeypatch):
    first = ReaderChild(respond=lambda request: None)
    spawn = install(monkeypatch, first)
    b = backend()
    active = asyncio.create_task(b._read_worker("sources"))
    await asyncio.wait_for(first.received.wait(), 1)
    waiting = asyncio.create_task(b._read_worker("scope", selected=SOURCE))
    try:
        await asyncio.sleep(0)
        assert len(b._jobs) == 2 and len(first.writes) == 1
        waiting.cancel()
        await asyncio.sleep(0)
        assert not first.closed and not active.done()
        first.lines.put_nowait(first.success(first.writes[0]))
        assert await active == {"ok": True, "sources": [SOURCE]}
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert b._read_child is first and not first.closed
        first.respond = first.success
        assert await b._read_worker("scope", selected=SOURCE) == {"ok": True}
        assert spawn.await_count == 1
        assert [x["operation"] for x in first.writes] == ["sources", "scope"]
    finally:
        await b.detach()


async def test_cancelled_inflight_exchange_discards_late_reply_and_never_reuses_pipe(monkeypatch):
    first, replacement = ReaderChild(respond=lambda request: None), ReaderChild()
    spawn = install(monkeypatch, first, replacement)
    b = backend()
    try:
        active = asyncio.create_task(b._read_worker("sources"))
        await asyncio.wait_for(first.received.wait(), 1)
        active.cancel()
        first.lines.put_nowait(first.success(first.writes[0]))
        with pytest.raises(asyncio.CancelledError):
            await active
        assert first.closed and first.done.is_set() and b._read_child is None
        assert await b._read_worker("scope", selected=SOURCE) == {"ok": True}
        assert b._read_child is replacement and spawn.await_count == 2
        assert replacement.writes[0]["read_id"] != first.writes[0]["read_id"]
    finally:
        await b.detach()


async def test_correlated_reader_cannot_dispatch_and_guardian_refusal_is_not_replayed(monkeypatch):
    scope = {"window": 20, "focused": True, "source_origin": [0, 0]}
    device_identity = [[7, "fixture device"]]
    reader = ReaderChild()

    def read_request(request):
        operation = request["operation"]
        if operation == "capture":
            result = {**capture_reply(), "input_scope": scope}
        elif operation == "scope_readiness":
            result = {"scope_readiness": [{"name": "fixture", "eligible": True, "reason": None}]}
        elif operation == "input_capabilities":
            result = {
                "released": True,
                "device_identity": device_identity,
                "pointer": "shared",
                "keyboard_focus": "shared",
                "persistent_input_devices": False,
            }
        else:
            assert operation == "sources"
            result = {"sources": [SOURCE]}
        return encode({**result, "ok": True, "read_id": request["read_id"]})

    reader.respond = read_request
    refusal = {
        "status": "unavailable",
        "reason": "application_scope_changed",
        "injected": False,
        "released": True,
        "input_opened": False,
        "diagnostics": {"phase": "preflight", "steps_completed": 0},
    }
    guardian = ReaderChild(respond=lambda request: encode(refusal))

    async def spawn(*argv, **kwargs):
        if argv[-1] == "--persistent":
            return reader
        assert argv[-1].endswith("x11_guardian.py")
        return guardian

    async def exit_after_receipt():
        await guardian.received.wait()
        guardian.exit(0)

    monitor_task = asyncio.create_task(exit_after_receipt())
    spawns = AsyncMock(side_effect=spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawns)
    b = backend(input_enabled=True)
    monkeypatch.setattr(b, "_start_topology", AsyncMock())
    try:
        assert (await b.start("test"))["input_supported"] is True
        frame = await b.observe()
        assert frame.focused
        action = {
            "type": "click",
            "x": 2,
            "y": 3,
            "expected": {"type": "visual_change"},
            **{
                key: getattr(frame.source, key)
                for key in ("source_id", "source_revision", "consent_generation")
            },
        }
        receipt = await b.act(action)
        assert receipt["status"] == "unavailable" and receipt["injected"] is False
        assert receipt["reason"] == "application_scope_changed"
        assert b._read_child is reader and not reader.closed
        assert len(guardian.writes) == 1
        assert guardian.writes[0]["scope"] == scope
        assert guardian.writes[0]["expected_device_identity"] == device_identity
        assert [req["operation"] for req in reader.writes] == [
            "sources",
            "scope_readiness",
            "input_capabilities",
            "capture",
        ]
        with pytest.raises(attached.AttachedFailure, match="fresh_app_scoped_observation_required"):
            await b.act(action)
        assert spawns.await_count == 2 and len(reader.writes) == 4
    finally:
        monitor_task.cancel()
        await asyncio.gather(monitor_task, return_exceptions=True)
        await b.detach()


async def test_pause_during_pending_spawn_owns_returned_child_before_settlement(monkeypatch):
    entering, finish = asyncio.Event(), asyncio.Event()
    child = ReaderChild()

    async def spawn(*argv, **kwargs):
        entering.set()
        await finish.wait()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    b = backend()
    read = asyncio.create_task(b._read_worker("sources"))
    await asyncio.wait_for(entering.wait(), 1)
    pause = asyncio.create_task(b.pause())
    try:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert b._paused and not pause.done()
        finish.set()
        with pytest.raises(attached.AttachedFailure, match="capture_revoked"):
            await read
        assert (await pause)["released"] is True
        assert not child.writes and child.closed and child.done.is_set()
        assert b._read_child is None and not b._children
    finally:
        finish.set()
        await b.detach()


@pytest.mark.parametrize("stopped_at", ["spawn", "identity", "before_detach"])
async def test_controller_stop_accounts_only_for_pending_privileged_reader(
    monkeypatch, tmp_path, stopped_at
):
    child = ReaderChild()
    child.pid = 5001
    wrapper = {"pid": child.pid, "start_ticks": 101}
    worker = {"pid": 5002, "start_ticks": 102}
    admitted, finish, stopping = asyncio.Event(), asyncio.Event(), asyncio.Event()
    b = backend(runtime_sudo=True)
    store = ComputerStore(tmp_path / "state.db", tmp_path / "evidence")
    controller = ComputerController(store, lambda _: b, lambda _: True, enabled=True)
    ctx = RequestContext("owner", "channel", "turn", "host")
    # Isolate startup only. Exercise the real reader, identity gate, durable
    # controller callbacks and stop receipt with a delayed fake sudo process.
    grant = store.create_session(ctx, "drawing", platform="x11", environment="existing_session")
    sid = grant.session_id
    controller._live[sid] = LiveSession(b, controller.monotonic() + 30, capabilities=b.capabilities)
    controller._prepare_runtime(grant, b)
    store.set_state(sid, "active")

    async def spawn(*argv, **kwargs):
        assert argv[-1] == "--persistent" and "--identity-gate" in argv
        if stopped_at != "identity":
            admitted.set()
            await finish.wait()
        return child

    async def ready():
        if stopped_at == "identity":
            admitted.set()
            await finish.wait()
        assert not child.closed
        return encode({"ready": "capture", "identity": worker})

    def identity(pid):
        if child.done.is_set():
            raise FileNotFoundError
        return {5001: wrapper, 5002: worker}[pid]

    def proc_text(path, *args, **kwargs):
        if str(path) == "/proc/5002/status":
            return "Uid:\t0 0 0 0"
        if str(path) == "/proc/5002/stat":
            return "5002 (reader) S 5001"
        return original_text(path, *args, **kwargs)

    async def wait():
        assert child.closed and not child.writes
        child.exit(0)
        return 0

    async def detach():
        stopping.set()
        if stopped_at == "before_detach":
            await asyncio.wait_for(child.done.wait(), 1)
        return await original_detach()

    original_text, original_detach = attached.Path.read_text, b.detach
    spawns = AsyncMock(side_effect=spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawns)
    monkeypatch.setattr(child, "readline", ready)
    monkeypatch.setattr(child, "wait", wait)
    monkeypatch.setattr(attached.Path, "read_text", proc_text)
    monkeypatch.setattr(recovery, "process_identity", identity)
    monkeypatch.setattr(b, "detach", detach)
    read = asyncio.create_task(b._read_worker("sources"))
    try:
        await asyncio.wait_for(admitted.wait(), 1)
        pending = store.runtime_descriptor(sid)
        assert pending["launch_pending"] is True
        assert pending["processes"] == ([wrapper] if stopped_at == "identity" else [])
        stop = asyncio.create_task(
            controller.session(ctx, {"operation": "stop", "session_id": sid})
        )
        await asyncio.wait_for(stopping.wait(), 1)
        assert store.get_session(sid).state == "quarantined"
        with pytest.raises(ComputerError, match="grant_revoked"):
            b._record_spawn()
        with pytest.raises(ComputerError, match="grant_revoked"):
            b._record_spawn(identity=worker)
        assert store.runtime_descriptor(sid) == pending
        finish.set()
        with pytest.raises(attached.AttachedFailure, match="capture_revoked"):
            await asyncio.wait_for(read, 1)
        assert (await asyncio.wait_for(stop, 1))["state"] == "cancelled"
        assert store.runtime_descriptor(sid) == {
            **pending, "processes": [wrapper, worker], "launch_pending": False
        }
        assert store.cleanup(sid)["complete"] is True
        assert spawns.await_count == 1 and not child.writes and child.closed
        assert child.done.is_set() and not b._children and not b._jobs
    finally:
        finish.set()
        await controller.close()
        store.close()


async def test_pending_reader_completion_cannot_follow_a_replaced_backend(tmp_path):
    b = backend(runtime_sudo=True)
    store = ComputerStore(tmp_path / "state.db", tmp_path / "evidence")
    controller = ComputerController(store, lambda _: b, lambda _: True, enabled=True)
    ctx = RequestContext("owner", "channel", "turn", "host")
    grant = store.create_session(ctx, "drawing", platform="x11", environment="existing_session")
    sid = grant.session_id
    task = asyncio.current_task()
    try:
        controller._live[sid] = LiveSession(b, controller.monotonic() + 30)
        controller._prepare_runtime(grant, b)
        async with b._spawn_lock:
            b._jobs[task] = ("capture", asyncio.Event())
            b._record_spawn()
            pending = store.runtime_descriptor(sid)
            controller._live.pop(sid)
            with pytest.raises(ComputerError, match="grant_revoked"):
                b._record_spawn(identity={"pid": 5001, "start_ticks": 101}, pending=True)
            assert store.runtime_descriptor(sid) == pending
    finally:
        b._jobs.pop(task, None)
        await controller.close()
        store.close()


def test_reader_completion_requires_exact_pending_prefix_and_generation(tmp_path):
    store = ComputerStore(tmp_path / "state.db", tmp_path / "evidence")
    try:
        ctx = RequestContext("owner", "channel", "turn", "host")
        admitted = store.create_session(
            ctx, "drawing", platform="x11", environment="existing_session"
        )
        sid = admitted.session_id
        wrapper = {"pid": 5001, "start_ticks": 101}
        worker = {"pid": 5002, "start_ticks": 102}
        pending = {**backend().startup_descriptor(sid), "processes": [wrapper],
                   "launch_pending": True}
        store.record_runtime(admitted, pending)
        stopped = store.set_state(sid, "quarantined", revoke=True)
        complete = {**pending, "processes": [wrapper, worker], "launch_pending": False}
        for bad in (pending, {**complete, "processes": [worker]},
                    {**complete, "processes": [worker, wrapper]},
                    {**complete, "processes": [wrapper, worker, worker]},
                    {**complete, "input_was_enabled": True}):
            with pytest.raises(ComputerError):
                store.complete_reader_identity(admitted, stopped, pending, bad, pending=False)
        assert store.runtime_descriptor(sid) == pending
        later = store.set_state(sid, "quarantined", revoke=True)
        for stale in (stopped, later):
            with pytest.raises(ComputerError, match="grant_revoked"):
                store.complete_reader_identity(admitted, stale, pending, complete, pending=False)
        assert store.runtime_descriptor(sid) == pending
    finally:
        store.close()


@pytest.mark.parametrize("failure", ["idle_exit", "bad_reply"])
@pytest.mark.parametrize("outcome", ["remaining", "gone", "guardian_failed", "reconcile"])
async def test_unverified_privileged_reader_exit_refuses_to_spawn_replacement(
    monkeypatch, failure, outcome
):
    child = ReaderChild()
    replacement = ReaderChild()
    spawn = install(monkeypatch, child, replacement)
    b = backend(runtime_sudo=True)
    identity = {"pid": 10001, "start_ticks": 30}
    exited = False

    def lookup(pid):
        assert pid == identity["pid"]
        if exited:
            raise FileNotFoundError
        return identity.copy()

    def remember(wrapper, role):
        b._worker_identities[wrapper] = [identity.copy()]

    ready = AsyncMock(side_effect=remember)
    monkeypatch.setattr(b, "_worker_ready", ready)
    monkeypatch.setattr(recovery, "process_identity", lookup)
    verify = b._identities_gone

    async def check(wrapper):
        assert wrapper is child and wrapper.returncode == 1
        assert b._worker_identities[wrapper] == [identity]
        return await verify(wrapper, timeout=0)

    checks = AsyncMock(side_effect=check)
    monkeypatch.setattr(b, "_identities_gone", checks)
    try:
        await b._read_worker("sources")
        ready.assert_awaited_once_with(child, "capture")
        if failure == "idle_exit":
            child.exit(1)
        else:
            child.respond = lambda request: b'{"ok":true}\n'

            async def settle_wrapper():
                # The wrapper exits after delivering the bad record. Absence of
                # its privileged descendant remains unproven.
                child.exit(1)
                return 1

            monkeypatch.setattr(child, "wait", settle_wrapper)
            with pytest.raises(attached.AttachedFailure, match="capture_unavailable"):
                await b._read_worker("scope", selected=SOURCE)
        # A failed first attempt must not clear the fence for all later requests.
        for _ in range(2):
            with pytest.raises(attached.AttachedFailure, match="capture_worker_failed_or_revoked"):
                await b._read_worker("sources")
        assert child.closed and len(child.writes) == (1 if failure == "idle_exit" else 2)
        assert b._read_child is None and child in b._children and not b._release_failed
        assert checks.await_count == 1 and spawn.await_count == 1
        assert (await b.detach())["state"] == "quarantined"
        assert checks.await_count == 2 and child in b._children
        exited = outcome != "remaining"
        b._release_failed = outcome in {"guardian_failed", "reconcile"}
        if outcome == "reconcile":
            from tests.test_computer_x11_live_reconcile_proof import backend as proof_backend

            fixture = proof_backend()
            b._device_identity = fixture._device_identity
            b._runtime_descriptor = fixture._runtime_descriptor
            b._reconciliation_census = fixture._reconciliation_census
            b._query_shared_all_up = fixture._query_shared_all_up
            assert (await b.reconcile_owned_cleanup())["reconciled"]
            assert b._reconciliation_census.await_count == 2 and b._release_failed
        first, second = await asyncio.gather(b.detach(), b.detach())
        assert first == second and checks.await_count == 3
        assert first["stopped"] is (outcome in {"gone", "reconcile"})
        assert (child in b._children) is not exited
        assert b._release_failed is (outcome in {"guardian_failed", "reconcile"})
        assert spawn.await_count == 1
    finally:
        replacement.exit(0)
        await b.detach()


@pytest.mark.parametrize("operation", ["pause", "close", "turn_end"])
@pytest.mark.parametrize("pending", [False, True])
async def test_lifecycle_fences_idle_and_busy_readers(monkeypatch, tmp_path, operation, pending):
    child, replacement = ReaderChild(), ReaderChild()
    spawn = install(monkeypatch, child, replacement)
    b = backend()
    # Model only topology/identity transport; the controller, reader, backend capture,
    # cleanup and store all run normally against the in-memory pipe.
    monkeypatch.setattr(b, "_start_topology", AsyncMock())

    @asynccontextmanager
    async def session():
        with_store = ComputerStore(tmp_path / "state.db", tmp_path / "evidence")
        controller = ComputerController(with_store, lambda _: b, lambda _: True, enabled=True)
        ctx = RequestContext("owner", "channel", "turn", "host")
        try:
            first = await controller.session(ctx, {"operation": "start"})
            yield controller, ctx, first
        finally:
            await controller.close()
            with_store.close()

    async with session() as (controller, ctx, first):
        sid = first["session_id"]
        assert [x["operation"] for x in child.writes] == ["sources", "capture"]
        assert b._read_child is child and not b._jobs and not child.closed
        if pending:
            child.respond = lambda request: None
            child.received.clear()
            read = asyncio.create_task(b._read_worker("sources"))
            await asyncio.wait_for(child.received.wait(), 1)
        if operation == "turn_end":
            result = await controller.finish_turn(ctx)
            assert result["continuity"]["reason"] == "turn_end_pause"
        else:
            result = await controller.session(ctx, {"operation": operation, "session_id": sid})
        if pending:
            with pytest.raises(attached.AttachedFailure):
                await read
        assert spawn.await_count == 1 and child.closed and child.done.is_set()
        assert b._read_child is None and not b._children and b._frame is None
        assert result["state"] == ("closed" if operation == "close" else "paused")
        with pytest.raises(attached.AttachedFailure, match="worker_revoked"):
            await b._read_worker("sources")
        if operation == "turn_end":
            from_next_turn = await controller.resume_turn(
                replace(ctx, turn_id="next"), session_id=sid
            )
            assert from_next_turn["requested_action_dispatched"] is False
            assert from_next_turn["observation_id"] != first["observation_id"]
            assert from_next_turn["consent_generation"] > first["consent_generation"]
            assert spawn.await_count == 2 and b._read_child is replacement
            assert [x["operation"] for x in replacement.writes] == ["capture"]


@pytest.mark.parametrize("failure", ["oversized_request", "oversized_reply", "native", "watcher"])
async def test_read_errors_close_the_current_pipe_before_recovery(monkeypatch, failure):
    child = ReaderChild()
    install(monkeypatch, child)
    b = backend()
    try:
        await b._read_worker("sources")
        if failure == "oversized_request":
            with pytest.raises(attached.AttachedFailure, match="capture_request_limit"):
                await b._read_worker("capture", verify_scope={"x": "x" * 32768})
            assert len(child.writes) == 1
        elif failure == "oversized_reply":
            monkeypatch.setattr(attached, "MAX_REPLY", 256)
            child.respond = lambda request: b"x" * 256 + b"\n"
            with pytest.raises(attached.AttachedFailure, match="capture_reply_limit"):
                await b._read_worker("sources")
        elif failure == "native":
            child.respond = lambda request: encode(
                {"read_id": request["read_id"], "ok": False, "error": "display_asleep"}
            )
            with pytest.raises(ComputerError, match="display_asleep"):
                await b._read_worker("capture", selected=SOURCE)
        else:
            # An actual watcher owner sees invalid topology and closes the idle reader.
            watcher = ReaderChild(respond=lambda request: b"{}\n")
            monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=watcher))
            ready = asyncio.get_running_loop().create_future()
            await b._watch_topology(asyncio.Event(), ready)
            with pytest.raises(attached.AttachedFailure, match="topology_monitor_unavailable"):
                await ready
            with pytest.raises(ComputerError, match="topology_monitor_unavailable"):
                await b._read_worker("sources")
        assert b._read_child is None and child.closed
    finally:
        await b.detach()
