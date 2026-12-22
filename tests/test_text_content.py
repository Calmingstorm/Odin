"""Whether bytes are text, and in which encoding (#889, #890, #904, #905, #915)."""
from __future__ import annotations

import random

import pytest

from src.tools.text_content import (
    decode_text_file,
    html_encoding,
    is_binary,
    usable_encoding,
)

GERMAN = "Kunde;Straße\nMüller;Königsallee 5 €\n"
RUSSIAN = "Привет, мир"
JAPANESE = "天気予報は晴れです"
RANDOM_BYTES = random.Random(7).randbytes(4096)


class TestDecodeTextFile:
    @pytest.mark.parametrize("data, content_type, expected", [
        (GERMAN.encode("utf-8"), "text/csv", (GERMAN, "")),
        (b"plain ascii\n", None, ("plain ascii\n", "")),
        (b"", "text/plain", ("", "")),
        # A byte-order mark decides before anything declared.
        (GERMAN.encode("utf-16"), "text/plain", (GERMAN, "UTF-16")),
        ("\ufeff".encode("utf-16-be") + GERMAN.encode("utf-16-be"), None, (GERMAN, "UTF-16")),
        (GERMAN.encode("utf-32"), "text/plain; charset=utf-8", (GERMAN, "UTF-32")),
        (GERMAN.encode("utf-8-sig"), "text/csv", (GERMAN, "")),
        # Then the declared charset, then Windows-1252.
        (GERMAN.encode("cp1252"), "text/csv", (GERMAN, "Windows-1252")),
        (b"caf\xe9", "text/plain", ("café", "Windows-1252")),
        (GERMAN.encode("cp1252"), "text/csv; charset=ISO-8859-1", (GERMAN, "Windows-1252")),
        (GERMAN.encode("cp1252"), "text/csv; charset=utf-8", (GERMAN, "Windows-1252")),
        (GERMAN.encode("cp1252"), "text/csv; charset=nonsense", (GERMAN, "Windows-1252")),
        (RUSSIAN.encode("cp1251"), 'text/plain; charset="windows-1251"',
         (RUSSIAN, "Windows-1251")),
        (RUSSIAN.encode("koi8-r"), "text/plain; charset=KOI8-R", (RUSSIAN, "KOI8-R")),
        (JAPANESE.encode("euc_jp"), "text/plain; charset=euc-jp", (JAPANESE, "EUC-JP")),
        # A declared charset that cannot read the file is not used.
        (b"caf\xe9 \x80", "text/plain; charset=shift_jis", ("café €", "Windows-1252")),
    ])
    def test_the_encoding_is_found_and_named(self, data, content_type, expected):
        assert decode_text_file(data, content_type) == expected

    @pytest.mark.parametrize("cut", [slice(1, None), slice(None, -2)])
    def test_utf8_cut_in_the_middle_of_a_character_stays_utf8(self, cut):
        whole = "größer, Übung, naïve".encode()
        text = "é".encode() + whole + "é\n".encode()
        decoded, encoding = decode_text_file(text[cut], "text/plain; charset=iso-8859-1")
        assert encoding == "" and "größer, Übung, naïve" in decoded


class TestHtmlEncoding:
    @pytest.mark.parametrize("head, text, codec, expected", [
        ('<meta charset="shift_jis">', JAPANESE, "shift_jis", "cp932"),
        ("<META CHARSET=windows-1251>", RUSSIAN, "cp1251", "cp1251"),
        ('<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1">',
         "Café", "latin-1", "cp1252"),
        ('<!-- <meta charset="shift_jis"> --><meta charset="windows-1251">',
         RUSSIAN, "cp1251", "cp1251"),
        ('<meta charset="iso-2022-jp">', JAPANESE, "iso2022_jp", "iso2022_jp"),
        # UTF-8 pages stay UTF-8, whatever they declare.
        ('<meta charset="iso-8859-1">', "Café", "utf-8", ""),
        ('<meta charset="utf-8">', "Café", "utf-8", ""),
        # Nothing usable declared.
        ("<title>no charset</title>", "Café", "latin-1", ""),
        ('<meta charset="utf-16">', "Café", "latin-1", ""),
        ('<meta charset="idna">', "Café", "latin-1", ""),
        ('<meta name="charset" content="x">', "Café", "latin-1", ""),
    ])
    def test_only_a_usable_declaration_counts(self, head, text, codec, expected):
        assert html_encoding(head.encode() + text.encode(codec)) == expected

    def test_a_declaration_past_the_first_1024_bytes_is_too_late(self):
        page = b" " * 1024 + b'<meta charset="windows-1251">' + RUSSIAN.encode("cp1251")
        assert html_encoding(page) == ""


@pytest.mark.parametrize("label, codec", [
    ("latin1", "cp1252"), ("us-ascii", "cp1252"), ("gb2312", "gb18030"), ("x-sjis", "cp932"),
    ("euc-kr", "cp949"), ("utf-8", "utf-8"), ("hex", ""), ("idna", ""), ("no-such", ""), ("", ""),
])
def test_labels_are_read_as_browsers_read_them(label, codec):
    assert usable_encoding(label) == codec


class TestIsBinary:
    @pytest.mark.parametrize("content_type, data", [
        ("application/pdf", b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\nstream\n\x00\x9c\xff"),
        ("application/octet-stream", b"  %PDF-1.4\n%%EOF"),
        (None, b"%PDF-1.7\n%%EOF"),
        ("application/sql; charset=UTF-16LE", b"\x00\x00\x00"),
        ("application/sql; charset=UTF-16LE", b"\x00" * 16),
        ("application/zip", b"PK\x03\x04\x14\x00\xff"),
        ("audio/mpeg", b"ID3\x04\x00\xff\xfb\x90"),
        ("image/png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"),
        pytest.param("application/octet-stream", RANDOM_BYTES, id="random bytes"),
        pytest.param("", RANDOM_BYTES, id="random bytes without a type"),
        # Its name contains "xml", but it is a ZIP file.
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         b"PK\x03\x04\x14\x00\xff"),
        # Valid UTF-8, all of them: an empty ZIP, a second of silence, a TAR's first name.
        ("application/zip", b"PK\x05\x06" + b"\x00" * 18),
        ("audio/wav", b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64),
        ("application/x-tar", b"notes.txt" + b"\x00" * 91 + b"0000644\x00"),
        # A transport stream: 188-byte packets that start with 0x47.
        ("video/mp2t", (b"\x47\x40\x00\x10\x00\x00\xb0\x0d" + b"\xff" * 180) * 3),
    ])
    def test_files_are(self, content_type, data):
        assert is_binary(content_type, data)

    @pytest.mark.parametrize("content_type, data", [
        ("text/html; charset=utf-8", b"\x00\xff"),  # a type that names text is believed
        ("Text/Plain; charset=utf-8", b"%PDF-1.7 is an example header"),
        ("", b"A PDF begins with %PDF-"),
        ('application/x-subrip; charset="utf-16be"', "1\r\nSubtitle".encode("utf-16be")),
        ("application/json", b"\x00\xff"),
        ("application/ld+json", b"\x00\xff"),
        ("image/svg+xml", b"\x00\xff"),
        ("video/mp2t", b"export const retries = 3;\n"),
        ("audio/mpegurl", b"#EXTM3U\n#EXTINF:123,Song\nsong.mp3\n"),
        ("application/octet-stream", GERMAN.encode()),
        ("application/octet-stream", GERMAN.encode("cp1252")),
        ("application/octet-stream", GERMAN.encode("utf-16")),
        ("application/x-sh", b"\x1b[31mred\x1b[0m caf\xe9"),
        # A log that a crash left zero bytes in.
        pytest.param("application/octet-stream", b"job started\n" * 1000 + b"\x00" * 9, id="log"),
        ("", b""),
    ])
    def test_text_is_not(self, content_type, data):
        assert not is_binary(content_type, data)
