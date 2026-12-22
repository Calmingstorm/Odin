"""Odin release lookup for the WebUI Update page.

Reads GitHub's public release API directly, so checking for updates needs no
GitHub CLI login. GitHub allows 60 unauthenticated API requests an hour per
network, so answers are cached for five minutes unless the operator asks for a
fresh check.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

import aiohttp

GITHUB_REPO_API = "https://api.github.com/repos/Calmingstorm/Odin"
RELEASES_PAGE = "https://github.com/Calmingstorm/Odin/releases"
CACHE_SECONDS = 300.0
REQUEST_TIMEOUT = 20.0
MAX_BODY_BYTES = 4 * 1024 * 1024
_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
_VERSION_PREFIX = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


class ReleaseLookupError(Exception):
    """GitHub could not answer; the message is shown to the operator."""


@dataclass(frozen=True)
class Release:
    tag: str
    body: str
    html_url: str

    @property
    def version(self) -> str:
        return self.tag[1:]


_cache: dict[str, tuple[float, Release]] = {}


def version_tuple(text: object) -> tuple[int, int, int] | None:
    """The leading X.Y.Z of a version or tag ("v4.39.0", "0.0.0-dev")."""
    match = _VERSION_PREFIX.match(str(text or "").strip())
    if not match:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def is_newer(candidate: object, current: object) -> bool:
    """True when `candidate` is a later release than `current`."""
    new = version_tuple(candidate)
    if new is None:
        return False
    old = version_tuple(current)
    return old is None or new > old


def clear_cache() -> None:
    _cache.clear()


def _rate_limit_message(reset_header: str | None) -> str:
    text = "GitHub's hourly limit for update checks from this network was reached"
    try:
        minutes = max(1, round((int(reset_header or "") - time.time()) / 60))
    except ValueError:
        return f"{text}; try again later."
    return f"{text}; try again in about {minutes} minute{'' if minutes == 1 else 's'}."


async def latest_release(*, force: bool = False, user_agent: str = "Odin") -> Release:
    """The newest published Odin release (drafts and prereleases excluded)."""
    base = GITHUB_REPO_API
    now = time.monotonic()
    cached = _cache.get(base)
    if cached is not None and not force and now - cached[0] < CACHE_SECONDS:
        return cached[1]
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": user_agent,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT), trust_env=True,
        ) as session:
            async with session.get(f"{base}/releases/latest", headers=headers) as response:
                limited = response.status == 429 or (
                    response.status == 403
                    and response.headers.get("X-RateLimit-Remaining") == "0"
                )
                if limited:
                    raise ReleaseLookupError(
                        _rate_limit_message(response.headers.get("X-RateLimit-Reset")))
                if response.status == 404:
                    raise ReleaseLookupError("GitHub lists no published Odin release yet.")
                if response.status != 200:
                    raise ReleaseLookupError(
                        f"GitHub answered HTTP {response.status} to the update check.")
                # read(n) returns whatever has arrived so far; read to the end.
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.content.iter_chunked(64 * 1024):
                    size += len(chunk)
                    if size > MAX_BODY_BYTES:
                        raise ReleaseLookupError(
                            "GitHub's release description was unexpectedly large.")
                    chunks.append(chunk)
                raw = b"".join(chunks)
    except ReleaseLookupError:
        raise
    except (aiohttp.ClientError, TimeoutError, OSError) as exc:
        raise ReleaseLookupError(
            f"Could not reach GitHub to check for updates ({type(exc).__name__}).") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ReleaseLookupError("GitHub's answer to the update check was not valid JSON.") from exc
    tag = data.get("tag_name") if isinstance(data, dict) else None
    if not isinstance(tag, str) or not _TAG.fullmatch(tag):
        raise ReleaseLookupError("GitHub's latest release does not have a version tag.")
    html_url = data.get("html_url")
    release = Release(
        tag=tag,
        body=str(data.get("body") or ""),
        html_url=html_url if isinstance(html_url, str) and html_url.startswith("https://")
        else f"{RELEASES_PAGE}/tag/{tag}",
    )
    _cache[base] = (now, release)
    return release
