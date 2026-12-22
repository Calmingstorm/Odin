"""Built-in web search and URL fetching tools.

Replaces the fragile fetch_url and search_news skills with proper built-in tools.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from html import unescape
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import quote_plus

import aiohttp

from ..odin_log import get_logger
from .page_links import html_links, link_list
from .result_capture import capture_active
from .text_content import has_pdf_header, is_binary, media_type

if TYPE_CHECKING:
    from .safe_fetch import SafeFetchResponse

log = get_logger("tools.web")

MAX_CONTENT_CHARS = 16_000
FETCH_TIMEOUT = aiohttp.ClientTimeout(total=15)
SEARCH_TIMEOUT = aiohttp.ClientTimeout(total=10)

# User-Agent to avoid bot blocking
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
PLAIN_USER_AGENT = "Mozilla/5.0"


class _HTMLToText(HTMLParser):
    """Minimal HTML to text converter — strips tags, keeps structure."""

    _BLOCK_TAGS = frozenset({"br", "p", "div", "h1", "h2", "h3", "h4", "li", "tr"})
    # Contents never shown, anywhere on the page.
    _SKIP_TAGS = frozenset({"script", "style", "noscript", "nav", "footer", "header"})
    # Contents of these elements are not shown when they sit in the head.
    _HEAD_SKIP_TAGS = frozenset({"title", "template", "noframes"})
    # Empty elements that may sit in the head without ending it.
    _HEAD_VOID_TAGS = frozenset({"base", "basefont", "bgsound", "link", "meta"})

    def __init__(self):
        super().__init__()
        self._text: list[str] = []
        self._in_head = False
        # Open elements whose contents are hidden, innermost last. An end tag closes its
        # own element (and anything left open inside it), whatever the head state is.
        self._skipping: list[str] = []
        # A separator owed before the next visible text: " " after a table cell
        # boundary, "\n" after a table. A line break or whitespace that arrives
        # first already separates, so nothing is added then.
        self._pending_gap = ""

    def _skip_contents(self, tag: str) -> bool:
        return tag in self._SKIP_TAGS or (self._in_head and tag in self._HEAD_SKIP_TAGS)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        # A block still separates adjacent text when its contents are hidden.
        if tag in self._BLOCK_TAGS:
            self._text.append("\n")
            self._pending_gap = ""
        if self._skip_contents(tag):
            self._skipping.append(tag)
        if self._skipping:
            return
        if tag == "head":
            self._in_head = True
            return
        if self._in_head and tag in self._HEAD_VOID_TAGS:
            return
        # HTML permits omitting both </head> and the opening <body>.
        self._in_head = False
        if tag in ("td", "th") and self._text and not self._text[-1].endswith("\n"):
            self._pending_gap = self._pending_gap or " "

    def handle_endtag(self, tag: str):
        if tag in self._skipping:
            del self._skipping[len(self._skipping) - 1 - self._skipping[::-1].index(tag):]
            return
        if self._skipping:
            return
        if tag == "head":
            self._in_head = False
        elif tag == "table":
            # Text after a table, or after a nested table's last cell, starts a new line.
            self._pending_gap = "\n"

    def handle_data(self, data: str):
        if self._skipping or (self._in_head and not data.strip()):
            return
        self._in_head = False
        if self._pending_gap and not data.strip():
            # Whitespace already separates: any for a cell, a line break after a table.
            if self._pending_gap == " " or "\n" in data or "\r" in data:
                self._pending_gap = ""
        elif self._pending_gap:
            last = self._text[-1][-1:] if self._text else "\n"
            if self._pending_gap == "\n":
                if last != "\n" and not data.startswith(("\n", "\r")):
                    self._text.append("\n")
            elif not last.isspace() and not data[:1].isspace():
                self._text.append(" ")
            self._pending_gap = ""
        self._text.append(data)

    def get_text(self) -> str:
        text = "".join(self._text)
        # Collapse excessive whitespace
        text = re.sub(r"\n{3,}", "\n\n", text)
        text = re.sub(r"[ \t]+", " ", text)
        return text.strip()


def _html_to_text(html: str) -> str:
    parser = _HTMLToText()
    parser.feed(html)
    return parser.get_text()


# The formats analyze_image reads, and the sound files it is worth naming.
_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image"), (b"\xff\xd8\xff", "image"), (b"GIF8", "image"),
    (b"ID3", "audio"), (b"fLaC", "audio"), (b"OggS", "audio"),
)
_RIFF_KINDS = {b"WEBP": "image", b"WAVE": "audio", b"AVI ": "video"}
_ANALYZE_IMAGE_LIMIT = 5 * 1024 * 1024


def _signature(body: bytes) -> str:
    """The kind of file its first bytes name, or ""."""
    if body.startswith(b"RIFF"):
        return _RIFF_KINDS.get(body[8:12], "")
    return next((kind for mark, kind in _SIGNATURES if body.startswith(mark)), "")


def _file_kind(resp: SafeFetchResponse) -> str:
    """What a response holds when it is not text ("PDF", "image", "audio",
    "video" or "file"), or "" for text."""
    declared = media_type(resp.content_type)
    if not is_binary(resp.content_type, resp.body):
        return ""
    if "pdf" in declared or has_pdf_header(resp.body):
        return "PDF"
    family = declared.partition("/")[0]
    if family in ("image", "audio", "video"):
        return family
    return _signature(resp.body) or "file"


def _describe_file(
    kind: str, url: str, resp: SafeFetchResponse, can_use: Callable[[str], bool],
) -> str:
    """One line naming the file, and the tool that can read this URL."""
    declared = media_type(resp.content_type) or "no declared type"
    size = len(resp.body)
    shown = f"{size / 1024 / 1024:.1f} MB" if size >= 1024 * 1024 else f"{size / 1024:.1f} KB"
    article = "an" if kind in ("image", "audio") else "a"
    name = f"{article} {kind}" + (" file" if kind == "audio" else "")
    detail = shown if kind == "PDF" else f"{declared}, {shown}"
    line = f"This URL is {name} ({detail})."
    if kind == "PDF" and can_use("analyze_pdf"):
        return f"{line} Read it with analyze_pdf."
    # These two take a direct link only, and analyze_image checks the declared type.
    if (
        kind == "image" and declared.startswith("image/") and _signature(resp.body) == "image"
        and size <= _ANALYZE_IMAGE_LIMIT and can_use("analyze_image")
    ):
        direct = "" if resp.url == url else f", at its final address {resp.url}"
        return f"{line} Look at it with analyze_image{direct}."
    if kind == "audio" and can_use("analyze_audio"):
        from .handlers.audio_source import validate_audio_args

        # Fragments do not reach the server; leave the actual path and query untouched.
        audio_url = resp.url.partition("#")[0]
        try:
            validate_audio_args({"url": audio_url})
        except ValueError:
            pass
        else:
            direct = "" if audio_url == url else f", at its final address {audio_url}"
            return f"{line} Listen to it with analyze_audio{direct}."
    return f"{line} fetch_url reads only text."


async def fetch_url(
    url: str,
    max_chars: int = MAX_CONTENT_CHARS,
    *,
    can_use: Callable[[str], bool] = lambda _tool: True,
    links: bool = False,
) -> str:
    """Fetch a URL and return its content as text.

    Handles HTML (converts to markdown-like text), JSON (returns raw),
    and plain text. Truncates to max_chars. ``links`` adds the list of an HTML
    page's links after its text. For a file that is not text it says
    what the file is and which tool reads it; ``can_use`` tells whether a tool
    is available to this turn. Routes through the hardened
    ``safe_fetch`` transport: every redirect hop is validated (no SSRF via
    redirect), the connection IP is pinned to the validated address, and TLS
    certificates are verified.
    """
    from .safe_fetch import BlockedAddressError, ResponseTooLargeError, safe_fetch

    fetch_seconds = float(FETCH_TIMEOUT.total or 15)
    try:
        resp = await safe_fetch(
            url,
            headers={"User-Agent": USER_AGENT},
            timeout=fetch_seconds,
        )
        # Some sites reject the browser-shaped agent. Retry only these status
        # codes, once, through the same hardened transport and original URL.
        if resp.status in (403, 406):
            resp = await safe_fetch(
                url,
                headers={"User-Agent": PLAIN_USER_AGENT},
                timeout=fetch_seconds,
            )
    except BlockedAddressError:
        return "Error: URL targets a blocked address (localhost, private IP, or metadata endpoint)"
    except ResponseTooLargeError:
        return "Error: fetch_url response too large"
    except TimeoutError:
        # Before aiohttp.ClientError: aiohttp's own timeouts belong to both
        # families. str(TimeoutError()) is empty, so the result used to be a
        # bare "Error: ". The limit is per request: the plain-agent retry
        # above gets its own.
        return f"Error: fetch_url timed out ({fetch_seconds:g}-second per-request limit)."
    except aiohttp.ClientError as e:
        # Use the standard "Error:" prefix so classify_error can tag
        # connection/timeout/dns failures into their recovery categories.
        return f"Error: fetch_url network failure: {str(e).strip() or type(e).__name__}"
    except Exception as e:
        log.error("fetch_url failed for %s: %s", url, e)
        return f"Error: {str(e).strip() or type(e).__name__}"

    if resp.status == 403:
        # A fixed text that no recovery pattern matches: this tool sends no
        # credentials, so "verify credentials, refresh the token/key" was
        # never the next step for a public page. The server's reason phrase
        # is left out on purpose; it is arbitrary text and could match one.
        return (
            "Error: the site refused this request (HTTP status 403). It may restrict "
            "access or block automated fetches; browser_read_page may work."
        )
    if resp.status != 200:
        # Prefix with "Error:" so the recovery classifier sees a known error
        # shape and can attach a hint (e.g. 404 → NOT_FOUND, 401 →
        # AUTH_FAILURE). Without the prefix, classify_error returns None and
        # operators get a bare status line with no recovery guidance.
        return f"Error: HTTP {resp.status}: {resp.reason}"

    kind = _file_kind(resp)
    if kind:
        return _describe_file(kind, url, resp, can_use)

    content_type = media_type(resp.content_type)
    body = resp.text(errors="replace")
    after = ""
    if "json" in content_type:
        result = body
    elif "html" in content_type:
        result = _html_to_text(body)
        if not result.strip():
            # Nothing readable was extracted (the extractor also drops header, nav,
            # footer and noscript); an empty success would read as an empty page.
            result = (
                "(No readable text was extracted from this HTML page; it may require "
                "JavaScript. Try browser_read_page.)"
            )
        if links:
            after = "\n\n" + link_list(html_links(body, resp.url))
    else:
        result = body

    if not capture_active() and len(result) > max_chars:
        result = result[:max_chars] + "\n\n... (content truncated)"
    return result + after


async def web_search(query: str, max_results: int = 5) -> str:
    """Search the web using DuckDuckGo HTML and return results.

    Returns a formatted list of results with titles, URLs, and snippets.
    """
    search_url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
    try:
        async with aiohttp.ClientSession(timeout=SEARCH_TIMEOUT) as session:
            async with session.get(
                search_url,
                headers={"User-Agent": USER_AGENT},
                allow_redirects=True,
            ) as resp:
                if resp.status == 202:
                    return (
                        "Error: the search engine refused this search with a bot check "
                        "(HTTP status 202). Do not retry immediately."
                    )
                if resp.status != 200:
                    return f"Error: web search failed (HTTP status {resp.status})."

                html = await resp.text(errors="replace")
                return _parse_ddg_results(html, max_results)

    except TimeoutError:
        return f"Error: web search timed out after {SEARCH_TIMEOUT.total:g} seconds."
    except aiohttp.ClientError as e:
        return f"Error: web search network failure: {str(e).strip() or type(e).__name__}"
    except Exception as e:
        log.error("web_search failed for %s: %s", query, e)
        return f"Error: {str(e).strip() or type(e).__name__}"


def _parse_ddg_results(html: str, max_results: int) -> str:
    """Parse DuckDuckGo HTML search results into a readable format."""
    results: list[str] = []

    # DuckDuckGo HTML results use class="result__a" for links
    # and class="result__snippet" for snippets
    link_pattern = re.compile(
        r'class="result__a"[^>]*href="([^"]*)"[^>]*>(.*?)</a>',
        re.DOTALL,
    )
    snippet_pattern = re.compile(
        r'class="result__snippet"[^>]*>(.*?)</(?:td|span|div)',
        re.DOTALL,
    )

    links = link_pattern.findall(html)
    snippets = snippet_pattern.findall(html)

    for i, (url, title) in enumerate(links[:max_results]):
        # Clean HTML from title and snippet: tags out first, then entities,
        # so "&lt;b&gt;" in a title stays text ("AT&amp;T" reads "AT&T").
        clean_title = unescape(re.sub(r"<[^>]+>", "", title)).strip()
        clean_snippet = ""
        if i < len(snippets):
            clean_snippet = unescape(re.sub(r"<[^>]+>", "", snippets[i])).strip()
        # The link is an HTML attribute value: "&amp;" separates its parameters.
        url = unescape(url)

        # DuckDuckGo wraps URLs in a redirect — extract the actual URL
        if "uddg=" in url:
            actual = re.search(r"uddg=([^&]+)", url)
            if actual:
                from urllib.parse import unquote

                url = unquote(actual.group(1))

        result = f"**{i + 1}. {clean_title}**\n{url}"
        if clean_snippet:
            result += f"\n{clean_snippet}"
        results.append(result)

    if not results:
        return "No results found."

    return "\n\n".join(results)
