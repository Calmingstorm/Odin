"""SMTP/IMAP email client for Odin's email tools.

Sends via SMTP (STARTTLS, or TLS from the start on port 465) and reads via
IMAP (SSL).  Designed for Gmail
with App Passwords but works with any standard provider.  Connections are
short-lived (created per call, closed after) — no pool, no persistent
state.  Gmail's X-GM-RAW search extension is auto-detected from the IMAP
host and used transparently when available.
"""

from __future__ import annotations

import base64
import email as email_lib
import email.encoders
import email.mime.base
import email.mime.multipart
import email.mime.text
import imaplib
import mimetypes
import os
import re
import smtplib
import ssl
from email.header import decode_header
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr
from pathlib import Path

from ..odin_log import get_logger
from .page_links import count_links, html_links, link_list
from .web import _HTMLToText

log = get_logger("email")

_GMAIL_HOST_MARKER = "gmail.com"
_IMPLICIT_TLS_PORT = 465


def _tls_context(verify: bool) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _safe_error(exc: Exception, password: str | None) -> str:
    msg = str(exc)
    if password and password in msg:
        msg = msg.replace(password, "[REDACTED]")
    return msg


def _decode_bytes(data: bytes, charset: str | None) -> str:
    """Decode with the declared charset; an unknown label (``unknown-8bit``,
    an obsolete name) falls back to UTF-8 instead of failing the message."""
    try:
        return data.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def _decode_header_value(raw: str | None) -> str:
    if not raw:
        return ""
    parts = decode_header(raw)
    decoded = []
    for data, charset in parts:
        if isinstance(data, bytes):
            decoded.append(_decode_bytes(data, charset))
        else:
            decoded.append(data)
    return " ".join(decoded)


def _is_attachment(part: email_lib.message.Message) -> bool:
    return part.get_content_disposition() == "attachment"


def _body_parts(msg: email_lib.message.Message):
    """Yield body leaves, never text nested within an attached message."""

    def walk(part: email_lib.message.Message, inside_attachment: bool):
        inside_attachment |= _is_attachment(part)
        if part.is_multipart():
            children = part.get_payload()
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, email_lib.message.Message):
                        yield from walk(child, inside_attachment)
        elif not inside_attachment:
            yield part

    yield from walk(msg, False)


def _part_text(part: email_lib.message.Message) -> str:
    payload = part.get_payload(decode=True)
    if not payload:
        return ""
    return _decode_bytes(payload, part.get_content_charset() or "utf-8")  # type: ignore[arg-type]  # get_payload(decode=True) never returns Message


def _clip(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n\n[truncated at {max_chars} chars, original {len(text)}]"


# Characters without any width. Newsletters pad the line shown in a mailbox's
# list with long runs of them; a single one is part of a word or an emoji.
_NO_WIDTH = "\u00ad\u034f\u200b-\u200f\u2060\ufeff"
_PADDING = re.compile(rf"(?:[^\S\n]|[{_NO_WIDTH}]){{3,}}")
_INVISIBLE = re.compile(rf"[\s{_NO_WIDTH}]+")
_BLOCK_STYLE = re.compile(r"(?:^|;)\s*display\s*:\s*(?:block|flex|grid|table|list-item)\b", re.I)


class _MailText(_HTMLToText):
    """A mail has no menus to leave out, so only code is skipped.

    Its text can be all there is of a receipt or an order: words of two blocks stay
    apart, and a picture's own text stands in its place.
    """

    _SKIP_TAGS = frozenset({"script", "style"})
    _BLOCK_TAGS = _HTMLToText._BLOCK_TAGS | {
        "address", "article", "aside", "blockquote", "caption", "center", "dd", "details", "dl",
        "dt", "fieldset", "figcaption", "figure", "footer", "form", "h5", "h6", "header", "hr",
        "legend", "main", "nav", "ol", "pre", "section", "summary", "table", "ul",
    }

    def __init__(self) -> None:
        super().__init__()
        # For each tag, whether its open elements are blocks by their own style.
        self._styled: dict[str, list[bool]] = {}

    def _end_line(self) -> None:
        if not self._skipping:
            self._pending_gap = "\n"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        values = dict(attrs)
        block = bool(_BLOCK_STYLE.search(values.get("style") or ""))
        self._styled.setdefault(tag, []).append(block)
        if block:
            self._end_line()
        alt = " ".join((values.get("alt") or "").split()) if tag == "img" else ""
        if alt:
            self.handle_data(f"[image: {alt}]")
            if block:
                self._end_line()

    def handle_endtag(self, tag: str) -> None:
        super().handle_endtag(tag)
        styled = self._styled.get(tag)
        if (styled and styled.pop()) or (tag in self._BLOCK_TAGS and tag != "br"):
            self._end_line()


def _html_mail_text(html: str) -> str:
    parser = _MailText()
    parser.feed(html)
    parser.close()  # it holds back a last text with an "&"
    text = _PADDING.sub(" ", parser.get_text())
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text if _INVISIBLE.sub("", text) else ""


def _html_body(html: str, max_chars: int, links: bool) -> str:
    """An HTML mail as readable text (#910); the HTML itself when it holds no text."""
    found = html_links(html, "")
    text = _html_mail_text(html)
    if not text:
        body = "[HTML content]\n" + _clip(html, max_chars)
    else:
        note = ""
        count = count_links(found, source="mail")
        if count and not links:
            # The text of a link stays, its address does not.
            note = (
                f" It has {count} link{'s' if count != 1 else ''}: "
                "use links: true for the address" + ("es." if count != 1 else ".")
            )
        body = f"[HTML mail shown as text.{note}]\n" + _clip(text, max_chars)
    return body + "\n\n" + link_list(found, source="mail") if links else body


def _extract_body(
    msg: email_lib.message.Message, max_chars: int, *, links: bool = False,
) -> str:
    """The mail's text part, or its HTML part as text when the text part shows nothing.

    ``links`` adds the addresses behind the HTML part's links after the body.
    """
    if not msg.is_multipart():
        text = _part_text(msg)
        if not text:
            return "[empty message]"
        if msg.get_content_type() == "text/html":
            return _html_body(text, max_chars, links)
        return _clip(text, max_chars)
    parts = [  # without the pictures in the mail
        (part.get_content_subtype(), _part_text(part))
        for part in _body_parts(msg)
        if part.get_content_type() in ("text/plain", "text/html")
    ]
    plain = [text for kind, text in parts if kind == "plain" and text]
    html = next((text for kind, text in parts if kind == "html" and text), "")
    readable = next((text for text in plain if _INVISIBLE.sub("", text)), "")
    if readable:
        body = _clip(readable, max_chars)
        return body + "\n\n" + link_list(html_links(html, ""), source="mail") if (
            links and html) else body
    if html:
        return _html_body(html, max_chars, links)
    return _clip(plain[0], max_chars) if plain else "[no text body found]"


def _attachment_metadata(msg: email_lib.message.Message) -> list[dict]:
    attachments = []
    for part in msg.walk():
        if _is_attachment(part):
            filename = part.get_filename() or "(unnamed)"
            filename = _decode_header_value(filename)
            size = len(part.get_payload(decode=True) or b"")
            attachments.append(
                {
                    "filename": filename,
                    "content_type": part.get_content_type(),
                    "size_bytes": size,
                }
            )
    return attachments


def _message_summary(msg: email_lib.message.Message, uid: str = "") -> dict:
    return {
        "uid": uid,
        "from": _decode_header_value(msg.get("From")),
        "to": _decode_header_value(msg.get("To")),
        "subject": _decode_header_value(msg.get("Subject")),
        "date": msg.get("Date", ""),
        "message_id": msg.get("Message-ID", ""),
        "has_attachments": any(_is_attachment(p) for p in msg.walk()),
    }


def _address_header(values: list[str]) -> str:
    """Addresses for a header: only a name is encoded, never the address (#908).

    An ASCII value stays as given, and so does one that does not read as addresses.
    """
    shown = []
    for value in values:
        pairs = [] if value.isascii() else getaddresses([value])
        try:
            if pairs and all(address for _, address in pairs):
                value = ", ".join(formataddr(pair) for pair in pairs)
        except UnicodeEncodeError:  # the address itself is not ASCII
            pass
        shown.append(value)
    return ", ".join(shown)


def send_email(
    *,
    smtp_host: str,
    smtp_port: int,
    username: str,
    password: str,
    from_address: str,
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    reply_to: str | None = None,
    attachments: list[str] | None = None,
    allowed_dirs: list[str] | None = None,
    max_attachment_bytes: int = 10 * 1024 * 1024,
    timeout: int = 30,
    tls_verify: bool = True,
) -> dict:
    all_recipients = list(to)
    if cc:
        all_recipients.extend(cc)
    if bcc:
        all_recipients.extend(bcc)

    if not all_recipients:
        raise ValueError("No recipients specified")

    msg = email_lib.mime.multipart.MIMEMultipart()
    msg["From"] = formataddr(parseaddr(from_address))
    msg["To"] = _address_header(to)
    if cc:
        msg["Cc"] = _address_header(cc)
    if reply_to:
        msg["Reply-To"] = _address_header([reply_to])
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()

    msg.attach(email_lib.mime.text.MIMEText(body, "plain", "utf-8"))

    if attachments:
        if not allowed_dirs:
            raise ValueError("Attachments require allowed_attachment_dirs to be configured")
        resolved_allowed = [os.path.realpath(d) for d in allowed_dirs]
        for filepath in attachments:
            real = os.path.realpath(filepath)
            if not any(real.startswith(d + os.sep) or real == d for d in resolved_allowed):
                raise ValueError(f"Attachment path '{filepath}' is outside allowed directories")
            if not os.path.isfile(real):
                raise ValueError(f"Attachment '{filepath}' is not a file")
            size = os.path.getsize(real)
            if size > max_attachment_bytes:
                raise ValueError(
                    f"Attachment '{filepath}' is {size} bytes (limit {max_attachment_bytes})"
                )
            ctype, _ = mimetypes.guess_type(real)
            if ctype is None:
                ctype = "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
            with open(real, "rb") as f:
                att = email_lib.mime.base.MIMEBase(maintype, subtype)
                att.set_payload(f.read())
            email_lib.encoders.encode_base64(att)
            att.add_header(
                "Content-Disposition",
                "attachment",
                filename=Path(real).name,
            )
            msg.attach(att)

    refused_map = None
    cleanup_warning = ""
    try:
        context = _tls_context(tls_verify)
        connection: smtplib.SMTP
        if smtp_port == _IMPLICIT_TLS_PORT:
            # This port speaks TLS from the first byte. A plain connection waits
            # there for a greeting that never comes (#911).
            connection = smtplib.SMTP_SSL(
                smtp_host, smtp_port, timeout=timeout, context=context)
        else:
            connection = smtplib.SMTP(smtp_host, smtp_port, timeout=timeout)
        with connection as server:
            if smtp_port != _IMPLICIT_TLS_PORT:
                server.starttls(context=context)
            server.login(username, password)
            refused_map = server.sendmail(from_address, all_recipients, msg.as_string())
    except Exception as e:
        if refused_map is None:
            if isinstance(e, smtplib.SMTPRecipientsRefused):
                refusals = _refusals(e.recipients, to, cc, bcc, password)
                raise RuntimeError(
                    f"SMTP send failed: no message was sent. Refused: {_format_refusals(refusals)}"
                ) from None
            raise RuntimeError(f"SMTP send failed: {_safe_error(e, password)}") from None
        # DATA was accepted before __exit__/QUIT failed. Never invite a resend.
        cleanup_warning = f"SMTP cleanup failed after acceptance: {_safe_error(e, password)}"
        log.warning("%s", cleanup_warning)

    refusals = _refusals(refused_map, to, cc, bcc, password)
    accepted = [address for address in dict.fromkeys(all_recipients) if address not in refused_map]
    log.info(
        "Email accepted by SMTP for %s, refused for %s, subject=%r, message_id=%s",
        accepted,
        [entry["address"] for entry in refusals],
        subject,
        msg["Message-ID"],
    )

    return {
        "status": "partial" if refusals else "sent",
        "message_id": msg["Message-ID"],
        "to": to,
        "cc": cc or [],
        "subject": subject,
        "attachments": [Path(p).name for p in (attachments or [])],
        "accepted_count": len(accepted),
        "refused": refusals,
        "cleanup_warning": cleanup_warning,
    }


def _refusals(
    refused_map: dict,
    to: list[str],
    cc: list[str] | None,
    bcc: list[str] | None,
    password: str | None,
) -> list[dict]:
    """Label and sanitize SMTP refusals, including addresses hidden in BCC."""
    result: list[dict] = []
    seen: set[str] = set()
    for field, addresses in (("To", to), ("CC", cc or []), ("BCC", bcc or [])):
        for address in addresses:
            if address in seen or address not in refused_map:
                continue
            seen.add(address)
            code, response = refused_map[address]
            text = (
                response.decode("utf-8", "replace")
                if isinstance(response, bytes)
                else str(response)
            )
            reason = " ".join(text.split())
            if password and password in reason:
                reason = reason.replace(password, "[REDACTED]")
            result.append(
                {"address": address, "field": field, "code": int(code), "reason": reason[:200]}
            )
    return result


def _format_refusals(refusals: list[dict]) -> str:
    return "; ".join(
        f"{entry['address']} ({entry['field']}): {entry['code']} {entry['reason']}".rstrip()
        for entry in refusals
    )


def _utf7_encoded(name: str) -> str:
    """A folder name in IMAP's modified UTF-7 (RFC 3501, 5.1.3)."""

    def run(match: re.Match) -> str:
        data = base64.b64encode(match.group().encode("utf-16-be")).decode("ascii")
        return "&" + data.rstrip("=").replace("/", ",") + "-"

    return re.sub(r"[^\x20-\x7e]+", run, name.replace("&", "&-"))


def _select_folder(conn, folder: str, password: str | None) -> None:
    """SELECT a mailbox read-only, quoted for IMAP, and refuse what the server refuses.

    An unselected mailbox used to surface only as a later SEARCH or FETCH error
    ("illegal in state AUTH"), which never named the folder (#867).
    """
    if any(ch in folder for ch in "\r\n\0"):
        raise RuntimeError("IMAP folder name must not contain line breaks")
    # An ASCII name can already be as IMAP writes it ("Entw&APw-rfe"), or be a plain one
    # ("R&D-2026"). Nothing in it tells which, so the plain one is tried second.
    names = [folder] if folder.isascii() else []
    names += [name for name in [_utf7_encoded(folder)] if name not in names]
    for name in names:
        quoted = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
        try:
            status, data = conn.select(quoted, readonly=True)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error as e:  # the server calls the name malformed
            status, data = "BAD", [str(e)]
        if status == "OK":
            return
    detail = " ".join(
        item.decode("utf-8", "replace") if isinstance(item, bytes) else str(item)
        for item in (data or []) if item is not None
    ).strip()
    # Redact before clipping, as for every other IMAP error the tools report.
    detail = _safe_error(RuntimeError(detail), password)
    raise RuntimeError(f"IMAP could not open folder '{folder}': {detail[:200] or status}")


# A quoted string, or a run without spaces, quotes or parentheses.
_SEARCH_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|[^\s"()]+', re.ASCII)


class _Literals:
    """Hands imaplib the rest of a command, one piece per "go ahead" of the server."""

    def __init__(self, pieces: list[bytes]) -> None:
        self._pieces = iter(pieces)

    def send(self, _continuation: bytes) -> bytes:
        return next(self._pieces, b"")


def _search(conn, *criteria: str):
    """UID SEARCH, in UTF-8 when the criteria are not ASCII (#908).

    IMAP allows only ASCII in a quoted string, so each string with other letters
    goes out as a literal: its length first, then its bytes.
    """
    query = " ".join(criteria)
    if query.isascii():
        return conn.uid("SEARCH", None, *criteria)
    pieces = [b""]
    done = 0
    for token in _SEARCH_TOKEN.finditer(query):
        text = token.group()
        if text.isascii():
            continue
        if text.startswith('"'):
            text = re.sub(r"\\(.)", r"\1", text[1:-1])
        data = text.encode("utf-8")
        pieces[-1] += query[done:token.start()].encode("ascii") + b"{%d}" % len(data)
        pieces.append(data)
        done = token.end()
    pieces[-1] += query[done:].encode("ascii")
    conn.literal = _Literals(pieces[1:]).send
    return conn.uid("SEARCH", "CHARSET", "UTF-8", pieces[0])


_QUOTED = re.compile(rb'"(?:\\.|[^"\\])*"')


def _header_and_items(reply) -> tuple[bytes, bytes] | None:
    """The header in a FETCH reply, and the record it came in as one line of text.

    The server may add news of other messages to the reply ("37 (FLAGS ...)"):
    only the record that was asked for has a header. Its other literals, such as
    a file name with odd letters, become quoted strings.
    """
    records: list[list[tuple[bytes, bytes | None]]] = []
    for item in reply or []:
        said, data = item if isinstance(item, tuple) else (item or b"", None)
        if not records or re.match(rb"\d+ \(", said):
            records.append([])
        records[-1].append((said, data))
    for record in records:
        literals = [(said, data) for said, data in record if data is not None]
        if not literals:
            continue
        header = next(
            (data for said, data in literals if re.search(rb"RFC822\.HEADER \{\d+\}$", said, re.I)),
            literals[0][1],
        )
        line = b""
        for said, data in record:
            line += said
            if data is not None:
                text = b"" if data is header else re.sub(rb'(["\\])', rb"\\\1", data)
                line = re.sub(rb"\{\d+\}$", b"", line) + b'"' + text + b'"'
        return header, line
    return None


def _fetch_summary(conn, uid: bytes, items: str) -> tuple[dict, str] | None:
    """One listed message's summary, and what the reply says besides its header.

    The header alone never shows an attachment, so the server is asked for the
    message's structure as well (#909). A server that cannot give it for a
    damaged message still lists that message.
    """
    try:
        status, reply = conn.uid("FETCH", uid, f"({items} BODYSTRUCTURE)")
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error:
        status, reply = "BAD", None
    if status != "OK":
        status, reply = conn.uid("FETCH", uid, f"({items})")
    found = _header_and_items(reply) if status == "OK" else None
    if found is None:
        return None
    header, said = found
    summary = _message_summary(
        email_lib.message_from_bytes(header), uid.decode() if isinstance(uid, bytes) else str(uid))
    # Only a disposition has this shape: ("attachment" ("filename" "a.pdf")) or
    # ("attachment" NIL). A sender's name or a parameter goes on with a string.
    if re.search(rb'\("attachment" (?:\(|NIL\))', said, re.I):
        summary["has_attachments"] = True
    # Without quoted strings: a file name can hold any text.
    return summary, _QUOTED.sub(b'""', said).decode("ascii", "replace")


def search_email(
    *,
    imap_host: str,
    imap_port: int,
    username: str,
    password: str,
    query: str,
    folder: str = "INBOX",
    limit: int = 20,
    timeout: int = 30,
    tls_verify: bool = True,
) -> list[dict]:
    try:
        conn = imaplib.IMAP4_SSL(imap_host, imap_port, timeout=timeout,
                                 ssl_context=_tls_context(tls_verify))
    except Exception as e:
        raise RuntimeError(f"IMAP connect failed: {_safe_error(e, password)}") from None

    try:
        conn.login(username, password)
        _select_folder(conn, folder, password)

        if _GMAIL_HOST_MARKER in imap_host.lower():
            escaped = query.replace("\\", "\\\\").replace('"', '\\"')
            status, data = _search(conn, "X-GM-RAW", f'"{escaped}"')
        else:
            status, data = _search(conn, query)

        if status != "OK":
            raise RuntimeError(f"IMAP search failed: SEARCH returned {status}")

        uids = data[0].split() if data[0] else []
        uids = uids[-limit:]
        uids.reverse()

        results = []
        for uid in uids:
            fetched = _fetch_summary(conn, uid, "RFC822.HEADER")
            if fetched is not None:
                results.append(fetched[0])

        return results
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"IMAP search failed: {_safe_error(e, password)}") from None
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def read_email(
    *,
    imap_host: str,
    imap_port: int,
    username: str,
    password: str,
    uid: str,
    folder: str = "INBOX",
    max_body_chars: int = 50_000,
    timeout: int = 30,
    tls_verify: bool = True,
    links: bool = False,
) -> dict:
    try:
        conn = imaplib.IMAP4_SSL(imap_host, imap_port, timeout=timeout,
                                 ssl_context=_tls_context(tls_verify))
    except Exception as e:
        raise RuntimeError(f"IMAP connect failed: {_safe_error(e, password)}") from None

    try:
        conn.login(username, password)
        _select_folder(conn, folder, password)

        status, msg_data = conn.uid("FETCH", uid, "(RFC822)")
        if status != "OK" or not msg_data or not msg_data[0]:
            raise ValueError(f"Message UID {uid} not found in {folder}")

        raw = msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
        msg = email_lib.message_from_bytes(raw)

        summary = _message_summary(msg, uid)
        summary["body"] = _extract_body(msg, max_body_chars, links=links)
        summary["attachments"] = _attachment_metadata(msg)
        return summary
    except (RuntimeError, ValueError):
        raise
    except Exception as e:
        raise RuntimeError(f"IMAP read failed: {_safe_error(e, password)}") from None
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def list_recent(
    *,
    imap_host: str,
    imap_port: int,
    username: str,
    password: str,
    folder: str = "INBOX",
    limit: int = 10,
    timeout: int = 30,
    tls_verify: bool = True,
) -> list[dict]:
    try:
        conn = imaplib.IMAP4_SSL(imap_host, imap_port, timeout=timeout,
                                 ssl_context=_tls_context(tls_verify))
    except Exception as e:
        raise RuntimeError(f"IMAP connect failed: {_safe_error(e, password)}") from None

    try:
        conn.login(username, password)
        _select_folder(conn, folder, password)

        status, data = conn.uid("SEARCH", None, "ALL")  # type: ignore[arg-type]  # stdlib None-charset idiom; IMAP4._command skips None
        if status != "OK":
            raise RuntimeError(f"IMAP list failed: SEARCH returned {status}")
        if not data[0]:
            return []

        uids = data[0].split()
        uids = uids[-limit:]
        uids.reverse()

        results = []
        for uid in uids:
            fetched = _fetch_summary(conn, uid, "RFC822.HEADER FLAGS RFC822.SIZE")
            if fetched is None:
                continue
            summary, said = fetched
            m = re.search(r"RFC822\.SIZE\s+(\d+)", said)
            if m:
                summary["size_bytes"] = int(m.group(1))
            m = re.search(r"FLAGS\s*\(([^)]*)\)", said)
            if m:
                summary["flags"] = m.group(1).split()
            results.append(summary)

        return results
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"IMAP list failed: {_safe_error(e, password)}") from None
    finally:
        try:
            conn.logout()
        except Exception:
            pass
