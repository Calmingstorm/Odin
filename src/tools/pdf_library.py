"""PyMuPDF, under the name the installed version has.

It was imported as ``fitz`` until 1.24.3 added ``pymupdf``. The old name is
deprecated, and a later release removes it.
"""

from __future__ import annotations

import importlib.util
from typing import Any


def load_pdf_library() -> Any:
    """Import PyMuPDF. Raises ImportError when it is missing or cannot load."""
    try:
        import pymupdf
    except ModuleNotFoundError as error:
        if error.name != "pymupdf":
            raise
        import fitz as pymupdf
    return pymupdf


def pdf_library_installed() -> bool:
    """Whether PyMuPDF can be found. Loading it can still fail."""
    return any(importlib.util.find_spec(name) is not None for name in ("pymupdf", "fitz"))
