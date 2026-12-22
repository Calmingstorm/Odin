"""PyMuPDF is used under the name the installed version has (#898)."""
from __future__ import annotations

import importlib.util
import sys
from types import SimpleNamespace

import pytest

from src.discord.attachments import AttachmentProcessor
from src.discord.tool_catalog import ToolCatalog
from src.knowledge.importer import BulkImporter
from src.tools import safe_fetch
from src.tools.handlers.files_docs import FilesDocsTools
from src.tools.pdf_library import load_pdf_library, pdf_library_installed


class _Document:
    page_count = 1

    def __iter__(self):
        return iter([self[0]])

    def __getitem__(self, _index):
        return SimpleNamespace(get_text=lambda: "Invoice total: 42 EUR")

    def close(self):
        pass


@pytest.fixture(params=["pymupdf", "fitz"])
def only_name(request, monkeypatch):
    """An install that has PyMuPDF under one of its names only."""
    other = {"pymupdf": "fitz", "fitz": "pymupdf"}[request.param]
    library = SimpleNamespace(open=lambda **_kwargs: _Document())
    monkeypatch.setitem(sys.modules, request.param, library)
    monkeypatch.setitem(sys.modules, other, None)  # importing it raises ModuleNotFoundError
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *args: (
        object() if name == request.param else None if name == other else real(name, *args)))
    return library


def test_either_name_is_found_and_loaded(only_name):
    assert pdf_library_installed()
    assert load_pdf_library() is only_name


def test_analyze_pdf_is_offered_with_either_name(only_name):
    from src.config.schema import Config

    config = Config(discord={"token": "pin"})
    catalog = ToolCatalog(get_config=lambda: config,
                          skill_manager=SimpleNamespace(get_tool_definitions=lambda: []))
    assert "analyze_pdf" not in catalog.backend_hidden_names()


async def test_all_three_readers_use_it(only_name, monkeypatch, tmp_path):
    async def fetch(url, **_kwargs):
        return safe_fetch.SafeFetchResponse(200, {}, b"%PDF-1.7", "application/pdf", url)

    async def ingest(content, *_args, **_kwargs):
        ingested.append(content)
        return 1

    async def read():
        return b"%PDF-1.7"

    ingested: list[str] = []
    monkeypatch.setattr(safe_fetch, "safe_fetch", fetch)
    monkeypatch.setattr("src.tools.url_safety.is_url_blocked", lambda *_a, **_k: False)

    upload = SimpleNamespace(filename="invoice.pdf", size=8, content_type="application/pdf",
                             read=read)
    attached = await AttachmentProcessor(temp_dir=str(tmp_path)).process([upload], "1", "2")
    assert "42 EUR" in attached.inline_text

    analyzed = await FilesDocsTools.__new__(FilesDocsTools)._handle_analyze_pdf(
        {"url": "https://example.com/invoice.pdf"})
    assert "42 EUR" in analyzed

    importer = BulkImporter(SimpleNamespace(ingest=ingest))
    result = await importer.import_pdf_url("https://example.com/invoice.pdf", source="invoice")
    assert result.status != "error", result.error
    assert "42 EUR" in ingested[0]


def test_a_broken_install_is_not_mistaken_for_the_old_name(monkeypatch):
    # pymupdf is there but one of its own imports is missing: report that one.
    def broken(name, *args, **kwargs):
        if name == "pymupdf":
            raise ModuleNotFoundError("No module named 'pymupdf.mupdf'", name="pymupdf.mupdf")
        if name == "fitz":
            pytest.fail("the old name was tried")
        return real(name, *args, **kwargs)

    import builtins

    real = builtins.__import__
    monkeypatch.setattr(builtins, "__import__", broken)
    with pytest.raises(ModuleNotFoundError, match="pymupdf.mupdf"):
        load_pdf_library()


def test_neither_name(monkeypatch):
    monkeypatch.setitem(sys.modules, "pymupdf", None)
    monkeypatch.setitem(sys.modules, "fitz", None)
    monkeypatch.setattr(importlib.util, "find_spec", lambda *_args: None)
    assert not pdf_library_installed()
    with pytest.raises(ImportError):
        load_pdf_library()
