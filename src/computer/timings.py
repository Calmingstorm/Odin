"""Request-local capture costs. Measurements are never input or capture evidence."""

import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps

_WORKER_PHASES = (
    "connection",
    "scope",
    "inventory",
    "accessibility",
    "image_read",
    "resize",
    "encode",
)


@dataclass
class CaptureTimings:
    ms: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    counts: Counter[str] = field(default_factory=Counter)

    def publish(self, target):
        if self.ms:
            target.setdefault("phase_timings_ms", {}).update(
                {key: round(value, 3) for key, value in self.ms.items()}
            )
        if self.counts:
            target["capture_counts"] = dict(self.counts)


_CURRENT: ContextVar[CaptureTimings | None] = ContextVar("capture_timings", default=None)


@contextmanager
def collect():
    # _bounded and backend jobs use child tasks. They inherit this call's
    # accumulator, not a process-wide counter or a previous session's totals.
    costs = CaptureTimings()
    token = _CURRENT.set(costs)
    try:
        yield costs
    finally:
        _CURRENT.reset(token)


@contextmanager
def measure(phase):
    costs = _CURRENT.get()
    if costs is None:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        costs.ms[phase] += (time.perf_counter() - started) * 1000


def publish(target):
    costs = _CURRENT.get()
    if costs is not None:
        costs.publish(target)


def timed_capture(method):
    """Publish standalone views here; durable actions publish at settlement."""

    @wraps(method)
    async def timed(*args, **kwargs):
        with collect() as costs:
            result = await method(*args, **kwargs)
            if isinstance(result, dict) and "image_bytes" in result:
                costs.publish(result)
            return result

    return timed


def record_read(start_ns, reply, *, reused=False):
    """Measure through interpreter imports and the optional worker identity gate.

    The local Linux worker and parent share CLOCK_MONOTONIC. Accept only
    bounded durations and known labels; never reflect worker fields wholesale.
    """
    if type(reply) is not dict:
        return
    ready = reply.pop("read_ready_ns", None)
    phases = reply.pop("read_timings_ms", None)
    costs = _CURRENT.get()
    if costs is None:
        return
    costs.counts["read_worker_reuses" if reused else "read_workers"] += 1
    now = time.monotonic_ns()
    if type(ready) is not int or not start_ns <= ready <= now:
        return
    # A warm pipe round-trip isn't interpreter startup.
    costs.ms["spawn"] += 0 if reused else (ready - start_ns) / 1_000_000
    costs.counts["timed_workers"] += 1
    if type(phases) is dict:
        for name in _WORKER_PHASES:
            value = phases.get(name)
            if (type(value) is int or type(value) is float) and (
                0 <= value <= (now - ready) / 1_000_000
            ):
                costs.ms[name] += value


def record_reuse(miss):
    costs = _CURRENT.get()
    if costs is not None:
        if miss is None:
            costs.counts["reuse_hit"] += 1
        else:
            costs.counts["reuse_miss"] += 1
            costs.counts[f"reuse_miss_{miss}"] += 1
