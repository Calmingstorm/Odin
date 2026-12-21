"""Release lookup for the Update page, against a local stand-in for GitHub's API."""

from __future__ import annotations

import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.updates import releases


@pytest.fixture
async def github(monkeypatch):
    """A local server answering /repos/Calmingstorm/Odin/releases/latest."""
    state = {"status": 200, "body": None, "headers": {}, "hits": 0}

    async def latest(request: web.Request) -> web.Response:
        state["hits"] += 1
        assert request.headers["Accept"] == "application/vnd.github+json"
        assert request.headers["User-Agent"].startswith("Odin")
        body = state["body"]
        if body is None:
            body = {"tag_name": "v4.40.0", "body": "## [4.40.0]\nNotes",
                    "html_url": "https://github.com/Calmingstorm/Odin/releases/tag/v4.40.0"}
        if isinstance(body, (dict, list)):
            return web.json_response(body, status=state["status"], headers=state["headers"])
        return web.Response(body=body, status=state["status"], headers=state["headers"])

    app = web.Application()
    app.router.add_get("/repos/Calmingstorm/Odin/releases/latest", latest)
    server = TestServer(app)
    await server.start_server()
    monkeypatch.setattr(releases, "GITHUB_REPO_API",
                        str(server.make_url("/repos/Calmingstorm/Odin")))
    releases.clear_cache()
    yield state
    releases.clear_cache()
    await server.close()


async def test_latest_release_reads_tag_body_and_page(github):
    release = await releases.latest_release(user_agent="Odin/4.39.0")
    assert release.tag == "v4.40.0" and release.version == "4.40.0"
    assert release.body.startswith("## [4.40.0]")
    assert release.html_url == "https://github.com/Calmingstorm/Odin/releases/tag/v4.40.0"


async def test_answers_are_cached_unless_a_fresh_check_is_asked(github):
    await releases.latest_release()
    await releases.latest_release()
    assert github["hits"] == 1
    await releases.latest_release(force=True)
    assert github["hits"] == 2


async def test_cache_expires(github, monkeypatch):
    await releases.latest_release()
    real = time.monotonic
    monkeypatch.setattr(releases.time, "monotonic", lambda: real() + releases.CACHE_SECONDS + 1)
    await releases.latest_release()
    assert github["hits"] == 2


async def test_rate_limit_names_the_wait(github):
    github.update(status=403, body={"message": "API rate limit exceeded"},
                  headers={"X-RateLimit-Remaining": "0",
                           "X-RateLimit-Reset": str(int(time.time()) + 600)})
    with pytest.raises(releases.ReleaseLookupError, match="try again in about 10 minutes"):
        await releases.latest_release()


async def test_rate_limit_without_reset_header(github):
    github.update(status=429, body={"message": "slow down"})
    with pytest.raises(releases.ReleaseLookupError, match="hourly limit.*try again later"):
        await releases.latest_release()


@pytest.mark.parametrize("status, body, message", [
    (404, {"message": "Not Found"}, "no published Odin release"),
    (500, {"message": "boom"}, "HTTP 500"),
    (403, {"message": "forbidden"}, "HTTP 403"),
    (200, b"<html>not json</html>", "not valid JSON"),
    (200, {"tag_name": "nightly"}, "version tag"),
    (200, ["not", "an", "object"], "version tag"),
])
async def test_unusable_answers_raise_a_plain_error(github, status, body, message):
    github.update(status=status, body=body)
    with pytest.raises(releases.ReleaseLookupError, match=message):
        await releases.latest_release()


async def test_oversized_answer_is_refused(github, monkeypatch):
    monkeypatch.setattr(releases, "MAX_BODY_BYTES", 64)
    github.update(body={"tag_name": "v4.40.0", "body": "x" * 500})
    with pytest.raises(releases.ReleaseLookupError, match="unexpectedly large"):
        await releases.latest_release()


async def test_non_https_release_page_falls_back_to_the_known_page(github):
    github.update(body={"tag_name": "v4.40.0", "html_url": "javascript:alert(1)"})
    release = await releases.latest_release()
    assert release.html_url == "https://github.com/Calmingstorm/Odin/releases/tag/v4.40.0"


async def test_unreachable_github_is_a_lookup_error(monkeypatch):
    monkeypatch.setattr(releases, "GITHUB_REPO_API", "http://127.0.0.1:9/repos/Calmingstorm/Odin")
    releases.clear_cache()
    with pytest.raises(releases.ReleaseLookupError, match="Could not reach GitHub"):
        await releases.latest_release()


@pytest.mark.parametrize("candidate, current, newer", [
    ("v4.40.0", "4.39.0", True),
    ("v4.39.0", "4.39.0", False),
    ("v4.38.9", "4.39.0", False),
    ("v4.39.10", "4.39.9", True),
    ("v5.0.0", "4.99.99", True),
    ("v4.40.0", "0.0.0-dev", True),
    ("v4.40.0", "not a version", True),
    ("nightly", "4.39.0", False),
])
def test_is_newer_compares_numerically(candidate, current, newer):
    assert releases.is_newer(candidate, current) is newer


def test_version_tuple():
    assert releases.version_tuple("v4.39.0") == (4, 39, 0)
    assert releases.version_tuple(" 4.39.0-dev ") == (4, 39, 0)
    assert releases.version_tuple(None) is None
    assert releases.version_tuple("x4.39.0") is None


async def test_a_reply_delivered_in_pieces_is_read_to_the_end(monkeypatch):
    """Odin's review: StreamReader.read(n) returns what has arrived so far, so a
    valid release description sent in two chunks was rejected as invalid JSON."""
    import asyncio
    import json

    body = json.dumps({"tag_name": "v4.40.0", "body": "x" * 5000,
                       "html_url": "https://github.com/Calmingstorm/Odin/releases/tag/v4.40.0"})

    async def latest(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/json"})
        await response.prepare(request)
        await response.write(body[:100].encode())
        await asyncio.sleep(0.05)
        await response.write(body[100:].encode())
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_get("/repos/Calmingstorm/Odin/releases/latest", latest)
    server = TestServer(app)
    await server.start_server()
    try:
        monkeypatch.setattr(releases, "GITHUB_REPO_API",
                            str(server.make_url("/repos/Calmingstorm/Odin")))
        releases.clear_cache()
        release = await releases.latest_release()
        assert release.tag == "v4.40.0" and len(release.body) == 5000
    finally:
        await server.close()
