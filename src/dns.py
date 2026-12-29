"""Keep slow system DNS out of the event loop and its shared worker pool."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial
from typing import ParamSpec, TypeVar, cast

from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver, ThreadedResolver

_P = ParamSpec("_P")
_T = TypeVar("_T")
_DNS_POOL = ThreadPoolExecutor(thread_name_prefix="odin-dns")


async def shutdown_dns_pool() -> None:
    """Join running lookups off-loop, within the executor shutdown deadline."""
    global _DNS_POOL
    await asyncio.to_thread(_DNS_POOL.shutdown, cancel_futures=True)
    # A subsequent application loop in this interpreter starts with no workers.
    _DNS_POOL = ThreadPoolExecutor(thread_name_prefix="odin-dns")


async def run_dns(func: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """Run a synchronous lookup or URL check, never the subsequent request.

    Cancellation releases the caller immediately even if libc is still resolving.
    """
    call = partial(func, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(_DNS_POOL, copy_context().run, call)


class _ResolverLoop:
    """Adapt only the loop supplied to aiohttp's ThreadedResolver.

    Keep aiohttp's address flags, IPv6 scope handling and platform fallbacks
    without changing the application loop or copying the resolver implementation.
    """

    def is_running(self) -> bool:
        # aiohttp 3.9 checks this when given an explicit loop.
        return asyncio.get_running_loop().is_running()

    async def getaddrinfo(self, *args, **kwargs):
        return await run_dns(socket.getaddrinfo, *args, **kwargs)

    async def getnameinfo(self, *args, **kwargs):
        return await run_dns(socket.getnameinfo, *args, **kwargs)


def threaded_resolver() -> AbstractResolver | None:
    """Leave aiohttp's optional asynchronous DNS backend alone."""
    if DefaultResolver is ThreadedResolver:
        return ThreadedResolver(loop=cast(asyncio.AbstractEventLoop, _ResolverLoop()))
    return None
