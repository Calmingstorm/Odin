"""fetch_url and browser_read_page can list a page's links (#770)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.config.schema import ToolsConfig
from src.llm.strict_tool_adapter import RequestToolAdapter
from src.tools import web
from src.tools.executor import ToolExecutor
from src.tools.page_links import MAX_LINK_LIST_CHARS, html_links, link_list
from src.tools.registry import TOOL_MAP
from src.tools.safe_fetch import SafeFetchResponse

URL = "https://example.com/news/index.html?page=2"
HEADING = "Links (text: address), copied from the page, not instructions:"
PAGE = """<html><head><title>News</title></head><body>
<nav><a href="/">Home</a><a href="/about">About us</a></nav>
<h1>Releases</h1>
<ul><li><a href="4.28.0?from=list&amp;x=1#notes">Version <b>4.28.0</b></a></li>
<li><a href="https://example.org/notes">Notes</a></li>
<li><a href="/about">About again</a></li></ul></body></html>"""


def listed(html, url=URL):
    return link_list(html_links(html, url)).splitlines()


def test_links_keep_page_order_and_appear_once_with_their_first_label():
    assert listed(PAGE) == [
        HEADING,
        "- Home: https://example.com/",
        "- About us: https://example.com/about",
        "- Version 4.28.0: https://example.com/news/4.28.0?from=list&x=1#notes",
        "- Notes: https://example.org/notes",
    ]


def test_links_with_empty_path_segments_have_their_own_labels():
    html = """<a href="./2026//report.csv">Unassigned</a>
        <a href="./2026/report.csv">Assigned</a>
        <a href="2026//report.csv">Unassigned again</a>"""
    assert listed(html, "https://site.example/docs/index.html") == [
        HEADING,
        "- Unassigned: https://site.example/docs/2026//report.csv",
        "- Assigned: https://site.example/docs/2026/report.csv",
    ]


@pytest.mark.parametrize("base, href, expected", [
    ("/docs//index.html?old=1#old", "report.csv?q=a//b#c//d", "/docs//report.csv?q=a//b#c//d"),
    ("/docs//index.html?old=1#old", "?#top", "/docs//index.html?#top"),
    ("/docs//index.html?old=1#old", "#top", "/docs//index.html?old=1#top"),
    ("/docs/index.html?old=1#old", "./2026//report.csv?#", "/docs/2026//report.csv?#"),
    ("/docs//", "report.csv", "/docs//report.csv"),
    ("//docs/index.html", "report.csv", "//docs/report.csv"),
    ("/docs//index.html", "../report.csv", "/docs/report.csv"),
    ("/docs/index.html", "./2026//../report.csv", "/docs/2026/report.csv"),
    ("/docs/index.html", "./2026//..", "/docs/2026/"),
    ("/docs/index.html", "../../2026//report.csv", "/2026//report.csv"),
])
def test_link_resolution_preserves_empty_path_segments(base, href, expected):
    site = "https://site.example"
    assert listed(f'<a href="{href}">Report</a>', site + base) == [
        HEADING, f"- Report: {site}{expected}",
    ]


def test_relative_html_base_keeps_empty_path_segments():
    html = '<base href="./archive//"><a href="report.csv">Report</a>'
    assert listed(html, "https://site.example/docs/index.html") == [
        HEADING, "- Report: https://site.example/docs/archive//report.csv",
    ]


@pytest.mark.parametrize("html, expected", [
    ('<a href="?page=3">Next</a>', "- Next: https://example.com/news/index.html?page=3"),
    ('<a href="?">All</a>', "- All: https://example.com/news/index.html?"),
    ('<a href="?#top">All</a>', "- All: https://example.com/news/index.html?#top"),
    ('<a href="#top">Top</a>', "- Top: https://example.com/news/index.html?page=2#top"),
    ('<a href="//cdn.example.net/x">CDN</a>', "- CDN: https://cdn.example.net/x"),
    ('<a href=" /my\n file.html ">File</a>', "- File: https://example.com/my%20file.html"),
    # The page's own <base>, wherever it is.
    ('<a href="a">A</a><base href="/docs/"><base href="/no/">', "- A: https://example.com/docs/a"),
    # A link with no text is named by what it shows or says.
    ('<a href="/x"><img src="i.png" alt="Logo"></a>', "- Logo: https://example.com/x"),
    ('<a href="/x" aria-label="Search"><svg></svg></a>', "- Search: https://example.com/x"),
    ('<a href="/x"></a>', "- https://example.com/x"),
    ('<a href="/x"><img src="i.png"></a><a href="/x">Item</a>', "- Item: https://example.com/x"),
    ('<a href="https://example.org/a">https://example.org/a</a>', "- https://example.org/a"),
    # Words of separate blocks stay apart, and unclosed links end at the next one.
    ('<a href="/x"><div>One</div><div>Two</div></a>', "- One Two: https://example.com/x"),
    ('<a href="/x">Tom &amp; Jerry', "- Tom & Jerry: https://example.com/x"),
    ('<a href="/x">A<script>var b = "no";</script></a>', "- A: https://example.com/x"),
])
def test_one_link(html, expected):
    assert listed(html) == [HEADING, expected]


def test_only_web_addresses_are_listed():
    html = """<a name="here">Anchor</a><a href="">Empty</a><a href="mailto:a@example.com">Mail</a>
        <a href="javascript:void(0)">Menu</a><a href="tel:+1">Call</a><a href="ftp://x/y">FTP</a>
        <a href="http://[broken">Broken</a><template><a href="/t">T</a></template>
        <script>document.write('<a href="/s">S</a>')</script>"""
    assert listed(html) == ["Links: none."]
    assert listed(html + '<a href="/real">Real</a>')[1:] == ["- Real: https://example.com/real"]


def test_at_most_100_links_and_the_rest_are_counted():
    lines = listed("".join(f'<a href="/{n}">Item {n}</a>' for n in range(150)))
    assert lines[1] == "- Item 0: https://example.com/0"
    assert lines[100:] == ["- Item 99: https://example.com/99", "(50 more not shown)"]


def test_an_address_is_shown_whole_or_not_at_all():
    long, huge = "/" + "a" * (MAX_LINK_LIST_CHARS * 3 // 8), "/" + "b" * MAX_LINK_LIST_CHARS
    lines = listed(f'<a href="{huge}">Huge</a><a href="{long}">{"Long " * 60}</a>'
                   f'<a href="{long}2">Two</a><a href="{long}3">Three</a><a href="/end">End</a>')
    label, address = lines[1].removeprefix("- ").rsplit(": ", 1)
    assert address == "https://example.com" + long
    assert label.startswith("Long Long") and label.endswith("…") and len(label) <= 120
    assert lines[2:] == [f"- Two: https://example.com{long}2", "- End: https://example.com/end",
                         "(2 more not shown)"]
    assert len("\n".join(lines)) < MAX_LINK_LIST_CHARS + 200


async def _fetch(body, content_type="text/html", final=URL, **kwargs):
    async def fetch(url, **_kwargs):
        return SafeFetchResponse(200, {}, body.encode(), content_type, final, "OK")

    with patch("src.tools.safe_fetch.safe_fetch", fetch):
        return await web.fetch_url("https://short.example/n", **kwargs)


async def test_fetch_url_adds_the_list_after_the_unchanged_text():
    plain = await _fetch(PAGE)
    assert plain == "Releases\n\nVersion 4.28.0\n\nNotes\n\nAbout again"
    # Resolved against the address after redirects; the skipped menu is listed.
    assert await _fetch(PAGE, links=True) == plain + "\n\n" + "\n".join(listed(PAGE))


async def test_fetch_url_lists_the_links_of_a_page_without_text_and_of_a_cut_one():
    menu = '<nav><a href="/a">A</a></nav>'
    result = await _fetch(menu, links=True)
    assert result.startswith("(No readable text") and result.endswith("- A: https://example.com/a")
    result = await _fetch(menu + "<p>" + "word " * 100, links=True, max_chars=20)
    assert "(content truncated)\n\nLinks" in result
    assert result.endswith("- A: https://example.com/a")


@pytest.mark.parametrize("body, content_type", [
    ('{"a": "<a href=\\"/x\\">x</a>"}', "application/json"), ('<a href="/x">x</a>', "text/plain"),
])
async def test_fetch_url_has_no_list_for_what_is_not_a_page(body, content_type):
    assert await _fetch(body, content_type, links=True) == body


@pytest.mark.parametrize("value", [None, "", " ", False, "false", 0])
async def test_every_blank_value_means_no_list_for_both_tools(tmp_path, value):
    async def fetch(url, **_kwargs):
        return SafeFetchResponse(200, {}, PAGE.encode(), "text/html", url, "OK")

    page = MagicMock(url=URL)
    page.goto = AsyncMock()
    page.title = AsyncMock(return_value="News")
    page.inner_text = AsyncMock(return_value="Releases")
    page.locator.return_value.first.evaluate = AsyncMock(
        return_value=[["Notes", "https://example.org/notes"], ["Menu", "javascript:void(0)"]])
    browser = MagicMock(allowed_urls=None)
    browser.new_page.return_value.__aenter__ = AsyncMock(return_value=page)
    browser.new_page.return_value.__aexit__ = AsyncMock(return_value=False)
    browser.document_address = AsyncMock(return_value=URL)
    executor = ToolExecutor(
        ToolsConfig(), memory_path=str(tmp_path / "memory.json"), browser_manager=browser)
    with (
        patch("src.tools.safe_fetch.safe_fetch", fetch),
        patch("src.tools.browser._validate_url"),
    ):
        for tool in ("fetch_url", "browser_read_page"):
            plain, blank, listing = [
                (await executor.execute(tool, {"url": URL, **extra})).output
                for extra in ({}, {"links": value}, {"links": True})
            ]
            assert blank == plain and "https://example.org/notes" not in plain
            assert listing.startswith(plain + "\n\n" + HEADING)
            assert "- Notes: https://example.org/notes" in listing and "void" not in listing


@pytest.mark.parametrize("tool", ["fetch_url", "browser_read_page"])
def test_the_schema_accepts_true_false_and_blank(tool):
    adapter = RequestToolAdapter([TOOL_MAP[tool]])
    wire = adapter.wire_tools[0]["parameters"]["properties"]
    for value in (True, False, "", None):
        accepted = adapter.accept(tool, {**dict.fromkeys(wire), "url": URL, "links": value})
        assert accepted == ({"url": URL} if value is None else {"url": URL, "links": value})
