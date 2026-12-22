"""Coverage for src/tools/web.py fetch/search/parse (RFC-006 P17, safe).

Pure HTML→text conversion and DuckDuckGo result parsing, plus fetch_url and
web_search with aiohttp.ClientSession FAKED (a queue-backed fake session/response)
and the SSRF is_url_blocked guard patched. SAFE: no real HTTP request, no network;
only in-memory HTML strings and faked transport. Covers the blocked-URL, non-200,
network-error, and content-type branches.
"""
from __future__ import annotations

from unittest.mock import patch

import aiohttp
import pytest

from src.tools import web


class _Resp:
    """Fake aiohttp response context manager."""

    def __init__(self, status=200, reason="OK", headers=None, body=""):
        self.status = status
        self.reason = reason
        self.headers = headers or {}
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self, errors="strict"):
        return self._body


class _Session:
    """Fake aiohttp.ClientSession context manager; .get() returns a queued _Resp."""

    def __init__(self, resp=None, raise_on_get=None):
        self._resp = resp
        self._raise = raise_on_get
        self.requests = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kw):
        self.requests += 1
        if self._raise is not None:
            raise self._raise
        return self._resp


def _session_patch(session):
    return patch("aiohttp.ClientSession", return_value=session)


class TestHtmlToText:
    @pytest.mark.parametrize("boundary", ["</head><body>", "<body>", ""])
    def test_implicit_head_end(self, boundary):
        html = (
            "<html><head><title>Title</title><meta charset='utf-8'>"
            "<style>p { color: red }</style><script>hidden()</script>"
            "<template><p>Hidden</p></template>"
            f"{boundary}<p>Visible</p><nav>Menu</nav></html>"
        )
        assert web._html_to_text(html) == "Visible"

    def test_compact_table_separates_cells(self):
        html = (
            "<table><tr><th>A</th><th>B</th></tr>"
            "<tr><td>1</td><td>234</td></tr><tr><td>12</td><td>34</td></tr></table>"
        )
        assert web._html_to_text(html) == "A B\n1 234\n12 34"

    def test_body_can_start_with_text(self):
        html = "<head>\n<title>Hidden</title>\n<meta charset='utf-8'>First<p>Second"
        assert web._html_to_text(html) == "First\nSecond"

    def test_block_in_skipped_navigation_still_separates_text(self):
        html = "<section>left<nav><div>Hidden</div></nav>right</section>"
        assert web._html_to_text(html) == "left\nright"

    def test_head_end_inside_a_hidden_template_does_not_hide_the_page(self):
        html = "<head><template><head></head></template></head><body>Body</body>"
        assert web._html_to_text(html) == "Body"

    @pytest.mark.parametrize("element", [
        "<noframes>Fallback</noframes>", "<basefont size=3>", "<bgsound src=a.wav>",
    ])
    def test_legacy_head_elements_keep_the_head_open(self, element):
        html = f"<head>{element}<title>Title</title></head><body>Body</body>"
        assert web._html_to_text(html) == "Body"

    def test_a_cell_that_starts_with_a_block_gets_no_trailing_space(self):
        html = "<table><tr><td>A</td><td><p>B</p></td></tr></table>"
        assert web._html_to_text(html) == "A\nB"

    def test_text_after_a_nested_table_starts_a_new_line(self):
        html = "<table><tr><td><table><tr><td>1</td></tr></table>234</td></tr></table>"
        assert web._html_to_text(html) == "1\n234"

    def test_an_element_left_open_in_hidden_navigation_closes_with_it(self):
        assert web._html_to_text("<nav><header>menu</nav>after") == "after"

    @pytest.mark.parametrize("html, expected", [
        ("<table><tr><td>A</td><td>\nB</td></tr></table><p>C</p>", "A\nB\nC"),
        ("<table><tr><td>a</td><td>b</td></tr></table><p>Next</p>", "a b\nNext"),
        ("<table><tr><td>A</td></tr></table>\n  <span>C</span>", "A\n C"),
    ])
    def test_table_separators_add_no_extra_whitespace(self, html, expected):
        assert web._html_to_text(html) == expected

    def test_pretty_printed_table_text_is_unchanged(self):
        html = "<table>\n  <tr>\n    <td>Milk</td>\n    <td>2</td>\n  </tr>\n</table>"
        assert web._html_to_text(html) == "Milk\n 2"

    def test_skips_script_keeps_block_text(self):
        out = web._html_to_text(
            "<script>var x=1;</script><style>.a{}</style><p>Hello</p><div>World</div>")
        assert "Hello" in out and "World" in out
        assert "var x" not in out and ".a{}" not in out  # script/style skipped


class TestParseDdgResults:
    def test_parses_links_snippets_and_uddg(self):
        html = (
            '<a class="result__a" href="https://example.com/page">Example <b>Title</b></a>'
            '<td class="result__snippet">A useful snippet.</td>'
            '<a class="result__a" '
            'href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Freal.com%2Fx&rut=z">Second</a>'
            '<td class="result__snippet">Second snippet.</td>'
        )
        out = web._parse_ddg_results(html, max_results=5)
        assert "1. Example Title" in out and "https://example.com/page" in out
        assert "A useful snippet." in out
        assert "https://real.com/x" in out  # uddg redirect unwrapped

    def test_decodes_html_entities_in_title_snippet_and_link(self):
        """#763: results reached the model as "AT&amp;T" and "Don&#x27;t"."""
        html = (
            '<a class="result__a" href="https://example.com/a?x=1&amp;y=2">'
            "Tom &amp; Jerry&#x27;s &quot;<b>Best</b>&quot; &lt;1940&gt;</a>"
            '<td class="result__snippet">It&#x27;s a cat &amp; mouse story</td>'
            '<a class="result__a" '
            'href="//duckduckgo.com/l/?uddg=https%3A%2F%2Freal.com%2Fx%3Fa%3D1%26b%3D2&amp;rut=z">'
            "Second</a>"
            '<td class="result__snippet">Second snippet.</td>'
        )
        out = web._parse_ddg_results(html, max_results=5)
        assert '**1. Tom & Jerry\'s "Best" <1940>**' in out
        assert "https://example.com/a?x=1&y=2" in out
        assert "It's a cat & mouse story" in out
        # A redirect-wrapped link still unwraps to its own, percent-decoded target.
        assert "https://real.com/x?a=1&b=2" in out
        assert "&amp;" not in out and "&#x27;" not in out and "&quot;" not in out

    def test_an_unwrapped_destination_is_not_html_decoded_a_second_time(self):
        """The attribute is decoded once, before the destination is taken out
        of the redirect. What percent-decoding then yields is the address."""
        html = (
            '<a class="result__a" '
            'href="//duckduckgo.com/l/?uddg=https%3A%2F%2Freal.com%2Fz%3Fa%3D1%26amp%3Bb%3D2'
            '&amp;rut=z">Literal &lt;example&gt; markup</a>'
            '<td class="result__snippet">Use &lt;b&gt; for bold.</td>'
        )
        out = web._parse_ddg_results(html, max_results=5)
        assert "https://real.com/z?a=1&amp;b=2" in out
        assert "**1. Literal <example> markup**" in out
        assert "Use <b> for bold." in out

    def test_no_results(self):
        assert web._parse_ddg_results("<html>nothing here</html>", 5) == "No results found."


def _fake_safe_fetch(status=200, body=b"", content_type="text/html", reason=""):
    """Patch target for ``safe_fetch`` returning a canned response. fetch_url
    now routes through the hardened transport, so these tests exercise the
    caller's response handling with the transport faked (no network)."""
    from src.tools.safe_fetch import SafeFetchResponse

    if isinstance(body, str):
        body = body.encode()

    async def _f(url, **kw):
        return SafeFetchResponse(status, {}, body, content_type, url, reason)

    return _f


def _fake_safe_fetch_raises(exc):
    async def _f(url, **kw):
        raise exc

    return _f


class TestFetchUrl:
    async def test_blocked_url(self):
        from src.tools.safe_fetch import BlockedAddressError

        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch_raises(BlockedAddressError("blocked")),
        ):
            out = await web.fetch_url("http://169.254.169.254/latest/meta-data")
        assert "blocked address" in out

    async def test_html_success_and_json_and_text(self):
        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch(content_type="text/html", body="<p>hi there</p>"),
        ):
            assert "hi there" in await web.fetch_url("http://x")
        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch(content_type="application/json", body='{"a":1}'),
        ):
            assert await web.fetch_url("http://x") == '{"a":1}'
        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch(content_type="text/plain", body="plain text"),
        ):
            assert await web.fetch_url("http://x") == "plain text"

    async def test_non_200_and_truncation(self):
        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch(status=404, reason="Not Found"),
        ):
            assert "Error: HTTP 404: Not Found" in await web.fetch_url("http://x")
        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch(content_type="text/plain", body="z" * 100),
        ):
            out = await web.fetch_url("http://x", max_chars=10)
            assert out.startswith("z" * 10) and "truncated" in out

    async def test_network_and_generic_errors(self):
        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch_raises(aiohttp.ClientError("neterr")),
        ):
            assert "network failure" in await web.fetch_url("http://x")
        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch_raises(RuntimeError("boom")),
        ):
            assert "Error: boom" in await web.fetch_url("http://x")

    @pytest.mark.parametrize("exc", [TimeoutError(), aiohttp.ServerTimeoutError()])
    async def test_a_timeout_says_so(self, exc):
        """#762: a timed-out fetch returned the bare text "Error: "."""
        from src.tools.recovery import classify_error, decide_recovery_action

        with patch("src.tools.safe_fetch.safe_fetch", _fake_safe_fetch_raises(exc)):
            out = await web.fetch_url("http://x")
        assert out == "Error: fetch_url timed out (15-second per-request limit)."
        # Reported, not replayed: no automatic retry and no hint.
        action = decide_recovery_action(tool_name="fetch_url", category=classify_error(out))
        assert action.action == "skip"

    async def test_a_timeout_during_the_plain_agent_retry_says_so_too(self):
        """The 403/406 retry keeps its policy; its own timeout is reported the same way."""
        from src.tools.safe_fetch import SafeFetchResponse

        agents: list[str] = []

        async def refused_then_stalls(url, **kwargs):
            agents.append(kwargs["headers"]["User-Agent"])
            if len(agents) == 1:
                return SafeFetchResponse(403, {}, b"", "text/html", url, "Forbidden")
            raise TimeoutError()

        with patch("src.tools.safe_fetch.safe_fetch", refused_then_stalls):
            out = await web.fetch_url("http://x")
        assert agents == [web.USER_AGENT, web.PLAIN_USER_AGENT]
        assert out == "Error: fetch_url timed out (15-second per-request limit)."

    @pytest.mark.parametrize("exc, expected", [
        (RuntimeError(), "Error: RuntimeError"),
        (ValueError("   "), "Error: ValueError"),
        (aiohttp.ClientError(), "Error: fetch_url network failure: ClientError"),
        (aiohttp.ClientPayloadError("  "), "Error: fetch_url network failure: ClientPayloadError"),
    ])
    async def test_an_exception_with_no_text_is_named(self, exc, expected):
        with patch("src.tools.safe_fetch.safe_fetch", _fake_safe_fetch_raises(exc)):
            assert await web.fetch_url("http://x") == expected

    @pytest.mark.parametrize("reason", [
        "Forbidden", "Blocked", "",
        # Reason phrases that would each match a recovery pattern if they were shown.
        "403 Forbidden", "authentication failed", "Permission denied", "Too Many Requests",
    ])
    async def test_a_403_is_a_refusal_not_an_authentication_failure(self, reason):
        """#762: a public page's 403 got the hint "Verify credentials, refresh
        the token/key ... check ssh_key_path and known_hosts"."""
        from src.tools.recovery import classify_error

        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch(status=403, reason=reason),
        ):
            out = await web.fetch_url("http://x")
        assert out == (
            "Error: the site refused this request (HTTP status 403). It may restrict "
            "access or block automated fetches; browser_read_page may work."
        )
        assert classify_error(out) is None

    async def test_a_401_keeps_its_status_line(self):
        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch(status=401, reason="Unauthorized"),
        ):
            assert await web.fetch_url("http://x") == "Error: HTTP 401: Unauthorized"

    async def test_response_too_large(self):
        from src.tools.safe_fetch import ResponseTooLargeError

        with patch(
            "src.tools.safe_fetch.safe_fetch",
            _fake_safe_fetch_raises(ResponseTooLargeError("big")),
        ):
            assert "too large" in await web.fetch_url("http://x")


class TestWebSearch:
    @pytest.mark.parametrize("exc, expected", [
        (TimeoutError(), "timed out after 10 seconds"),
        (aiohttp.ServerTimeoutError(), "timed out after 10 seconds"),
        (aiohttp.ClientConnectionError("connection lost"), "connection lost"),
        (aiohttp.ClientError(), "ClientError"),
        (RuntimeError(), "RuntimeError"),
        (ValueError("   "), "ValueError"),
    ])
    async def test_actionable_errors(self, exc, expected):
        with _session_patch(_Session(raise_on_get=exc)):
            result = await web.web_search("q")
        assert expected in result
        assert result.strip() != "Error:"

    async def test_success_parses_results(self):
        html = ('<a class="result__a" href="https://r.com">Res</a>'
                '<td class="result__snippet">snip</td>')
        with _session_patch(_Session(_Resp(body=html))):
            out = await web.web_search("query")
        assert "Res" in out and "https://r.com" in out

    @pytest.mark.parametrize("status, exc, expected, attempts", [
        (202, None, "Error: the search engine refused this search with a bot check "
                    "(HTTP status 202). Do not retry immediately.", 1),
        (503, None, "Error: web search failed (HTTP status 503).", 1),
        (None, aiohttp.ClientConnectionError("Connection refused"),
         "Error: web search network failure: Connection refused", 2),
        (None, TimeoutError(), "Error: web search timed out after 10 seconds.", 1),
        (200, None, "No results found.", 1),
    ])
    async def test_executor_settlement_and_requests(self, status, exc, expected, attempts):
        from src.config.schema import ToolsConfig
        from src.tools.executor import ToolExecutor

        session = _Session(_Resp(status=status, reason="Connection refused"), raise_on_get=exc)
        executor = ToolExecutor(config=ToolsConfig())
        with _session_patch(session), patch("src.tools.executor.asyncio.sleep"):
            result = await executor.execute("web_search", {"query": "q"})
        assert result.ok is (status == 200)
        assert result.error == (None if result.ok else expected)
        assert result.output == expected
        assert session.requests == attempts

    async def test_network_and_generic_errors(self):
        with _session_patch(_Session(raise_on_get=aiohttp.ClientError("neterr"))):
            assert await web.web_search("q") == "Error: web search network failure: neterr"
        with _session_patch(_Session(raise_on_get=RuntimeError("boom"))):
            assert "Error: boom" in await web.web_search("q")


PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n" + bytes(range(256)) * 512
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 8
MP3 = b"ID3\x04\x00" + bytes(range(256)) * 8
WAV = (
    b"RIFF\x64\x1f\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
    b"\x40\x1f\x00\x00\x40\x1f\x00\x00\x01\x00\x08\x00data\x40\x1f\x00\x00"
    + b"\x80" * 8000
)
ZIP = b"PK\x03\x04" + bytes(range(256)) * 4096


class TestFetchUrlFiles:
    """#905: a file is named, with the tool that reads it, not returned as raw bytes."""

    async def _fetch(
        self, content_type, body, *, url="https://example.com/file", final=None, **kwargs,
    ):
        from src.tools.safe_fetch import SafeFetchResponse

        async def fetch(url, **_kwargs):
            return SafeFetchResponse(200, {}, body, content_type, final or url, "OK")

        with patch("src.tools.safe_fetch.safe_fetch", fetch):
            return await web.fetch_url(url, **kwargs)

    @pytest.mark.parametrize("content_type, body, expected", [
        ("application/pdf", PDF, "This URL is a PDF (128.0 KB). Read it with analyze_pdf."),
        ("application/octet-stream", PDF,
         "This URL is a PDF (128.0 KB). Read it with analyze_pdf."),
        ("", PDF, "This URL is a PDF (128.0 KB). Read it with analyze_pdf."),
        ("application/pdf", b"%PDF-1.4 all ascii",
         "This URL is a PDF (0.0 KB). Read it with analyze_pdf."),
        ("image/png", PNG,
         "This URL is an image (image/png, 2.0 KB). Look at it with analyze_image."),
        ("audio/mpeg", MP3,
         "This URL is an audio file (audio/mpeg, 2.0 KB). Listen to it with analyze_audio."),
        # Declared a PDF, but its start is damaged.
        ("application/pdf", b"\x00\xff" * 1024,
         "This URL is a PDF (2.0 KB). Read it with analyze_pdf."),
        ("image/webp", b"RIFF\x00\x10\x00\x00WEBPVP8 \xff",
         "This URL is an image (image/webp, 0.0 KB). Look at it with analyze_image."),
        ("", b"RIFF\x00\x10\x00\x00WAVEfmt \xff",
         "This URL is an audio file (no declared type, 0.0 KB). Listen to it with analyze_audio."),
        ("application/zip; q=1", ZIP,
         "This URL is a file (application/zip, 1.0 MB). fetch_url reads only text."),
        ("", ZIP, "This URL is a file (no declared type, 1.0 MB). fetch_url reads only text."),
        ("video/mp4", b"\x00\x00\x00\x18ftypmp42\xff",
         "This URL is a video (video/mp4, 0.0 KB). fetch_url reads only text."),
        # analyze_image refuses these: another format, or a type that is not an image's.
        ("image/tiff", b"II*\x00\xff\xfe\x01",
         "This URL is an image (image/tiff, 0.0 KB). fetch_url reads only text."),
        ("application/octet-stream", PNG,
         "This URL is an image (application/octet-stream, 2.0 KB). fetch_url reads only text."),
    ])
    async def test_a_file_is_named(self, content_type, body, expected):
        assert await self._fetch(content_type, body) == expected

    async def test_an_image_over_the_analyze_image_limit_is_only_named(self):
        big = PNG + b"\x00" * (5 * 1024 * 1024)
        assert await self._fetch("image/png", big) == (
            "This URL is an image (image/png, 5.0 MB). fetch_url reads only text.")

    async def test_the_final_address_is_given_where_the_tool_follows_no_redirect(self):
        final = "https://cdn.example.com/a.png"
        assert (await self._fetch("image/png", PNG, final=final)).endswith(
            "Look at it with analyze_image, at its final address https://cdn.example.com/a.png.")
        assert (await self._fetch("audio/mpeg", MP3, final=final)).endswith(
            f"Listen to it with analyze_audio, at its final address {final}.")
        # analyze_audio reads HTTPS only; analyze_pdf follows redirects itself.
        assert (await self._fetch("audio/mpeg", MP3, final="http://x/a.mp3")).endswith(
            "fetch_url reads only text.")
        assert (await self._fetch("application/pdf", PDF, final=final)).endswith(
            "Read it with analyze_pdf.")

    @pytest.mark.parametrize("final, direct", [
        (None, "https://site.example/audio.wav"),
        ("https://site.example/audio.wav", "https://site.example/audio.wav"),
        ("https://cdn.example/audio%23.wav?key=a%23b#t=0.5",
         "https://cdn.example/audio%23.wav?key=a%23b"),
        ("https://cdn.example/audio.wav#", "https://cdn.example/audio.wav"),
    ])
    async def test_audio_hint_gives_a_fragment_free_final_address(self, final, direct):
        result = await self._fetch(
            "audio/wav", WAV, url="https://site.example/audio.wav#t=0.5", final=final,
        )
        assert result.endswith(f"Listen to it with analyze_audio, at its final address {direct}.")

    @pytest.mark.parametrize("final", [
        "https://site.example/audio file.wav#t=0.5",
        "https://site.example/audio.wav\t",
        "https://user:pass@site.example/audio.wav",
        "https://site.example:0/audio.wav",
        "https://site.example:not-a-port/audio.wav",
        "https:///audio.wav",
        "https://site.example/audio.wav?key=" + "x" * 8192,
    ])
    async def test_audio_hint_is_withheld_for_final_addresses_the_analyzer_rejects(self, final):
        assert await self._fetch("audio/wav", WAV, final=final) == (
            "This URL is an audio file (audio/wav, 7.9 KB). fetch_url reads only text.")

    @pytest.mark.parametrize("content_type, body", [
        ("application/pdf", PDF), ("image/png", PNG), ("audio/mpeg", MP3)])
    async def test_a_tool_this_turn_does_not_have_is_not_named(self, content_type, body):
        result = await self._fetch(content_type, body, can_use=lambda _tool: False)
        assert result.endswith("). fetch_url reads only text.") and "analyze" not in result

    @pytest.mark.parametrize("content_type, body, expected", [
        ("text/csv", "a;ö\n".encode(), "a;ö\n"),
        ("application/xml", b"<a/>", "<a/>"),
        ("text/plain", b"%PDF-1.7 is how a PDF starts", "%PDF-1.7 is how a PDF starts"),
        ("application/octet-stream", b"plain log line\n", "plain log line\n"),
        ("application/octet-stream", "caf\xe9\n".encode("latin-1"), "caf\ufffd\n"),
        ("video/mp2t", b"export const retries = 3;\n", "export const retries = 3;\n"),
        ("audio/mpegurl", b"#EXTM3U\nsong.mp3\n", "#EXTM3U\nsong.mp3\n"),
        ("image/svg+xml", b"<svg/>", "<svg/>"),
        ("application/octet-stream", b"", ""),
        ("Text/HTML; charset=UTF-8", "<p>caf\xe9</p>".encode(), "caf\xe9"),  # any letter case
        ("Application/JSON", b'{"a": 1}', '{"a": 1}'),
    ])
    async def test_text_is_returned_as_before(self, content_type, body, expected):
        assert await self._fetch(content_type, body) == expected

    async def test_through_the_executor_only_available_tools_are_named(self, tmp_path):
        from types import SimpleNamespace

        from src.config.schema import Config, ToolsConfig
        from src.permissions.manager import PermissionManager
        from src.tools.builtin_policy import BuiltinToolPolicy
        from src.tools.executor import ToolExecutor
        from src.tools.safe_fetch import SafeFetchResponse

        async def fetch(url, **_kwargs):
            kind, body = {"a.mp3": ("audio/mpeg", MP3), "a.png": ("image/png", PNG),
                          "a.pdf": ("application/pdf", PDF)}[url.rsplit("/", 1)[1]]
            return SafeFetchResponse(200, {}, body, kind, url, "OK")

        async def ask(name, user_id="1"):
            result = await executor.execute(
                "fetch_url", {"url": f"https://example.com/{name}"}, user_id=user_id)
            assert result.ok
            return result.output

        executor = ToolExecutor(
            ToolsConfig(), memory_path=str(tmp_path / "memory.json"),
            permission_manager=PermissionManager(
                {"1": "admin", "7": "user"}, overrides_path=str(tmp_path / "permissions.json")))
        config = Config(discord={"token": "pin"})
        executor.set_builtin_policy(BuiltinToolPolicy(lambda: config))
        with (
            patch("src.tools.safe_fetch.safe_fetch", fetch),
            patch("src.tools.pdf_library.pdf_library_installed", return_value=False),
        ):
            assert "analyze_image" in await ask("a.png")
            assert "analyze_audio" not in await ask("a.mp3")  # no audio input here
            assert "analyze_pdf" not in await ask("a.pdf")  # PyMuPDF is not installed
            executor._audio_available = lambda: True
            assert "analyze_audio" in await ask("a.mp3")
            for name in ("a.png", "a.mp3"):  # the user tier has fetch_url, but not these
                assert (await ask(name, "7")).endswith("). fetch_url reads only text.")
            config = SimpleNamespace(tools=SimpleNamespace(disabled_tools=["analyze_image"]))
            assert "analyze_image" not in await ask("a.png")
        with (
            patch("src.tools.safe_fetch.safe_fetch", fetch),
            patch("src.tools.pdf_library.pdf_library_installed", return_value=True),
        ):
            assert "analyze_pdf" in await ask("a.pdf")
