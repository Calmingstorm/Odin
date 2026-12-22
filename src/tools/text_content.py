"""Whether some bytes are text, and in which encoding.

Shared by attached files, fetched pages and skill downloads. Windows programs
still write UTF-16 and Windows-1252, and older pages declare their encoding
only in their own HTML. Reading any of them as UTF-8 destroys the characters
beyond ASCII, and reading a file as text destroys the file.
"""

from __future__ import annotations

import codecs
import re

# UTF-32 before UTF-16: its little-endian mark starts with UTF-16's.
_BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)

# Text that names the first encoding is usually written in the wider one, which
# is how browsers read it. The names are Python's own for each codec.
_WIDER_ENCODING = {
    "ascii": "cp1252", "iso8859-1": "cp1252", "iso8859-9": "cp1254",
    "gb2312": "gb18030", "gbk": "gb18030", "shift_jis": "cp932", "euc_kr": "cp949",
}

_META_CHARSET = re.compile(rb"<meta\b[^>]*?\bcharset\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)
_HTML_COMMENT = re.compile(rb"<!--.*?(?:-->|\Z)", re.DOTALL)
_META_PRESCAN_BYTES = 1024

# Control characters that no text uses: the bytes browsers take as proof that
# unlabelled content is binary (https://mimesniff.spec.whatwg.org/#binary-data-byte).
_NEVER_IN_TEXT = bytes([*range(0x00, 0x09), 0x0B, *range(0x0E, 0x1B), *range(0x1C, 0x20)])

# Text types outside text/*, besides everything named JSON or +xml.
_TEXT_SUBTYPES = frozenset({
    "xml", "javascript", "x-javascript", "ecmascript", "yaml", "x-yaml", "csv",
    "x-www-form-urlencoded",
})


def media_type(content_type: str | None) -> str:
    """``text/html`` of ``Text/HTML; charset=utf-8``."""
    return (content_type or "").partition(";")[0].strip().lower()


def declared_charset(content_type: str | None) -> str:
    """The charset a Content-Type names, or ""."""
    _, found, value = (content_type or "").lower().partition("charset=")
    return value.partition(";")[0].strip().strip("\"'") if found else ""


def bom_encoding(data: bytes) -> str:
    """The encoding a byte-order mark names, or ""."""
    return next((name for mark, name in _BYTE_ORDER_MARKS if data.startswith(mark)), "")


def usable_encoding(label: str) -> str:
    """The Python codec that reads a declared charset, or "" when none does."""
    try:
        name = codecs.lookup(label.removeprefix("x-")).name
        b"a".decode(name, errors="replace")  # refuses codecs that are not for text
    except (LookupError, TypeError, ValueError):
        return ""
    return _WIDER_ENCODING.get(name, name)


def is_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def html_encoding(data: bytes) -> str:
    """The encoding an HTML page declares near its start, or "" for UTF-8.

    A page that is valid UTF-8 is read as UTF-8 whatever it declares, except
    for ISO-2022, whose bytes are all ASCII.
    """
    match = _META_CHARSET.search(_HTML_COMMENT.sub(b"", data[:_META_PRESCAN_BYTES]))
    name = usable_encoding(match[1].decode("ascii", "replace").lower()) if match else ""
    if name.startswith(("utf-16", "utf-32")):
        return ""  # the declaration could not have been read
    # Genuine ISO-2022 is seven-bit and uses escape sequences to shift sets.
    # A stale declaration cannot explain non-ASCII UTF-8 characters.
    if name.startswith("iso2022") and data.isascii() and b"\x1b" in data:
        return name
    return "" if is_utf8(data) else name


def decode_text_file(data: bytes, content_type: str | None = None) -> tuple[str, str]:
    """A text file's text, and the encoding to name when it is not UTF-8.

    A byte-order mark decides first, then valid UTF-8, then the declared
    charset, then Windows-1252. UTF-8 with a few damaged bytes, such as a log
    cut in the middle of a character, stays UTF-8.
    """
    marked = bom_encoding(data)
    if marked:
        text = data.decode(marked, errors="replace")
        return text, "" if marked == "utf-8-sig" else marked.upper()
    try:
        return data.decode("utf-8"), ""
    except UnicodeDecodeError as error:
        # A cut-off last character does not invalidate complete UTF-8 earlier
        # in the log. An ASCII-only prefix is not evidence against Windows-1252.
        if error.reason == "unexpected end of data" and not data[:error.start].isascii():
            return data.decode("utf-8", errors="replace"), ""
    text = data.decode("utf-8", errors="replace")
    damaged = text.count("\ufffd")
    if len(text) - len(text.encode("ascii", "ignore")) > 2 * damaged:
        return text, ""  # more whole characters beyond ASCII than damaged ones
    declared = usable_encoding(declared_charset(content_type))
    if declared and declared != "utf-8":
        try:
            return data.decode(declared), _encoding_label(declared)
        except UnicodeDecodeError:
            pass
    return data.decode("cp1252", errors="replace"), _encoding_label("cp1252")


def _encoding_label(codec: str) -> str:
    if codec.startswith("cp125"):
        return codec.replace("cp", "Windows-")
    return codec.upper().replace("_", "-")


def is_text_type(content_type: str | None) -> bool:
    kind = media_type(content_type)
    subtype = kind.partition("/")[2]
    return (
        kind.startswith("text/") or "json" in subtype or subtype.endswith("+xml")
        or subtype in _TEXT_SUBTYPES
    )


def has_pdf_header(data: bytes) -> bool:
    """Even a PDF made entirely of ASCII is a file, not plain text."""
    return data[:1024].lstrip().startswith(b"%PDF-")


def is_binary(content_type: str | None, data: bytes) -> bool:
    """Whether reading this content as text would damage it.

    A type that names text is believed. Any other is checked against the bytes:
    servers send source code as video/mp2t and playlists as audio/mpegurl.
    A zero byte near the start settles it, as in git: silence as WAV, an empty ZIP
    and a TAR of text files are all valid UTF-8.
    """
    if is_text_type(content_type) or bom_encoding(data):
        return False
    if has_pdf_header(data):
        return True
    # A declared wide encoding can explain zero bytes even without a BOM
    # (e.g. application/sql; charset=UTF-16LE). Don't trust it on bad data.
    charset = declared_charset(content_type)
    if charset and usable_encoding(charset).startswith(("utf-16", "utf-32")):
        try:
            text = data.decode(charset)
        except (UnicodeError, LookupError):
            pass
        else:
            return "\0" in text[:8000]
    if b"\0" in data[:8000]:
        return True
    return len(data.translate(None, _NEVER_IN_TEXT)) < len(data) and not is_utf8(data)
