"""Coverage for src/tools/email_client.py body-extraction + IMAP/SMTP paths
(RFC-006 P16, safe).

Pure MIME parsing (``_extract_body`` every branch, ``_decode_header_value``) plus
the SMTP send and IMAP search/read/list flows with ``smtplib.SMTP`` /
``imaplib.IMAP4_SSL`` faked — including the connect-fail, non-OK, and not-found
error arms. SAFE: no real SMTP/IMAP connection, no network; only constructed
in-memory email messages and faked transport objects.
"""
from __future__ import annotations

import email as email_lib
from unittest.mock import patch

import pytest

from src.tools import email_client as ec

_HDR = b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: Hi there\r\n\r\n"


class TestPureHelpers:
    def test_decode_header_value(self):
        assert ec._decode_header_value(None) == ""            # empty guard
        assert ec._decode_header_value("plain subject") == "plain subject"
        assert ec._decode_header_value("=?utf-8?q?caf=C3=A9?=") == "café"  # bytes branch

    def test_unknown_charset_labels_fall_back_instead_of_failing(self):
        # errors="replace" covers bad bytes, not an unknown codec name; a real
        # label such as unknown-8bit must not fail the read or the listing.
        assert ec._decode_header_value("=?unknown-8bit?b?SGVsbG8=?=") == "Hello"
        single = email_lib.message_from_string(
            "Content-Type: text/plain; charset=x-obsolete-encoding\r\n\r\nplain ascii body")
        assert ec._extract_body(single, 5000) == "plain ascii body"
        for subtype, expected in (
            ("plain", "part body"), ("html", "[HTML mail shown as text.]\npart body")
        ):
            multi = email_lib.message_from_string(
                "Content-Type: multipart/alternative; boundary=b\r\n\r\n"
                f"--b\r\nContent-Type: text/{subtype}; charset=unknown-8bit\r\n\r\n"
                "part body\r\n--b--\r\n")
            assert ec._extract_body(multi, 5000) == expected

    def test_extract_body_multipart_plain(self):
        msg = email_lib.message_from_string(
            "Content-Type: multipart/alternative; boundary=b\r\n\r\n"
            "--b\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nplain part\r\n--b--\r\n")
        assert ec._extract_body(msg, 5000) == "plain part"

    def test_extract_body_multipart_html_only(self):
        msg = email_lib.message_from_string(
            "Content-Type: multipart/alternative; boundary=b\r\n\r\n"
            "--b\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>hi</p>\r\n--b--\r\n")
        assert ec._extract_body(msg, 5000) == "[HTML mail shown as text.]\nhi"

    def test_extract_body_multipart_none(self):
        msg = email_lib.message_from_string(
            "Content-Type: multipart/mixed; boundary=b\r\n\r\n"
            "--b\r\nContent-Type: image/png\r\n"
            "Content-Disposition: attachment; filename=x.png\r\n\r\nBLOB\r\n--b--\r\n")
        assert ec._extract_body(msg, 5000) == "[no text body found]"

    def test_extract_body_singlepart_and_empty(self):
        body = email_lib.message_from_string("Content-Type: text/plain\r\n\r\nhello world")
        assert ec._extract_body(body, 5000) == "hello world"
        empty = email_lib.message_from_string("Subject: x\r\n\r\n")
        assert ec._extract_body(empty, 5000) == "[empty message]"

    def test_extract_body_truncation(self):
        big = email_lib.message_from_string("Content-Type: text/plain\r\n\r\n" + "z" * 100)
        out = ec._extract_body(big, 10)
        assert out.startswith("z" * 10) and "truncated at 10 chars" in out

    def test_parameterised_text_attachment_before_body_is_not_the_body(self):
        msg = email_lib.mime.multipart.MIMEMultipart()
        attachment = email_lib.mime.text.MIMEText("ATTACHMENT TEXT", "plain")
        attachment.add_header("Content-Disposition", "attachment", filename="notes.txt")
        msg.attach(attachment)
        msg.attach(email_lib.mime.text.MIMEText("REAL BODY", "plain"))
        assert ec._extract_body(msg, 1000) == "REAL BODY"

    def test_html_only_body_with_text_attachment_returns_the_html_part(self):
        msg = email_lib.mime.multipart.MIMEMultipart()
        msg.attach(email_lib.mime.text.MIMEText("<p>REAL HTML</p>", "html"))
        attachment = email_lib.mime.text.MIMEText("ATTACHMENT TEXT", "plain")
        attachment.add_header("Content-Disposition", "attachment", filename="notes.txt")
        msg.attach(attachment)
        assert ec._extract_body(msg, 1000) == "[HTML mail shown as text.]\nREAL HTML"

    def test_forwarded_message_attachment_is_not_the_body(self):
        msg = email_lib.mime.multipart.MIMEMultipart()
        forwarded = email_lib.mime.base.MIMEBase("message", "rfc822")
        inner = email_lib.mime.multipart.MIMEMultipart()
        inner.attach(email_lib.mime.text.MIMEText("FORWARDED BODY", "plain"))
        forwarded.set_payload([inner])
        forwarded.add_header("Content-Disposition", "attachment", filename="forwarded.eml")
        msg.attach(forwarded)
        msg.attach(email_lib.mime.text.MIMEText("REAL BODY", "plain"))
        assert ec._extract_body(msg, 1000) == "REAL BODY"

    def test_capitalised_attachment_disposition_is_an_attachment(self):
        msg = email_lib.mime.multipart.MIMEMultipart()
        attachment = email_lib.mime.text.MIMEText("ATTACHMENT", "plain")
        attachment["Content-Disposition"] = 'Attachment; filename="report.txt"'
        msg.attach(attachment)
        assert ec._extract_body(msg, 1000) == "[no text body found]"
        assert ec._attachment_metadata(msg)[0]["filename"] == "report.txt"

    def test_attachment_list_uses_disposition_type_not_substring(self):
        msg = email_lib.mime.multipart.MIMEMultipart()
        inline = email_lib.mime.text.MIMEText("REAL BODY", "plain")
        inline.add_header("Content-Disposition", "inline", filename="attachment-notes.txt")
        msg.attach(inline)
        attachment = email_lib.mime.text.MIMEText("ATTACHMENT", "plain")
        attachment["Content-Disposition"] = 'Attachment; filename="report.txt"'
        msg.attach(attachment)
        assert ec._extract_body(msg, 1000) == "REAL BODY"
        assert [item["filename"] for item in ec._attachment_metadata(msg)] == ["report.txt"]

    def test_has_attachments_uses_disposition_type(self):
        msg = email_lib.mime.multipart.MIMEMultipart()
        inline = email_lib.mime.text.MIMEText("REAL BODY", "plain")
        inline.add_header("Content-Disposition", "inline", filename="attachment.txt")
        msg.attach(inline)
        assert ec._message_summary(msg)["has_attachments"] is False
        attachment = email_lib.mime.text.MIMEText("ATTACHMENT", "plain")
        attachment["Content-Disposition"] = 'Attachment; filename="report.txt"'
        msg.attach(attachment)
        assert ec._message_summary(msg)["has_attachments"] is True


class _FakeIMAP:
    """Minimal imaplib.IMAP4_SSL stand-in — no socket, records logout."""

    def __init__(self, *, search=("OK", [b""]), fetch_map=None):
        self._search = search
        self._fetch_map = fetch_map or {}
        self.logged_out = False

    def login(self, user, password):
        return ("OK", [b"ok"])

    def select(self, folder, readonly=False):
        return ("OK", [b"1"])

    def uid(self, command, *args):
        if command == "SEARCH":
            return self._search
        # FETCH
        uid = args[0]
        return self._fetch_map.get(uid, ("NO", [None]))

    def logout(self):
        self.logged_out = True


def _imap_patch(fake):
    return patch("imaplib.IMAP4_SSL", return_value=fake)


class TestSearchEmail:
    def test_returns_summaries(self):
        fake = _FakeIMAP(search=("OK", [b"1"]),
                         fetch_map={b"1": ("OK", [(b"1 (RFC822.HEADER", _HDR)])})
        with _imap_patch(fake):
            out = ec.search_email(imap_host="imap.example.com", imap_port=993,
                                  username="u", password="p", query="hi")
        assert out[0]["subject"] == "Hi there" and fake.logged_out

    def test_gmail_uses_xgmraw(self):
        fake = _FakeIMAP(search=("OK", [b"1"]),
                         fetch_map={b"1": ("OK", [(b"1 (RFC822.HEADER", _HDR)])})
        with _imap_patch(fake), patch.object(fake, "uid", wraps=fake.uid) as spy:
            ec.search_email(imap_host="imap.gmail.com", imap_port=993,
                            username="u", password="p", query='is:unread')
        assert any("X-GM-RAW" in str(c.args) for c in spy.call_args_list)

    def test_non_ok_search_raises(self):
        with _imap_patch(_FakeIMAP(search=("NO", [b""]))):
            with pytest.raises(RuntimeError, match="SEARCH returned NO"):
                ec.search_email(imap_host="imap.example.com", imap_port=993,
                                   username="u", password="p", query="x") == []

    def test_connect_failure_raises_redacted(self):
        with patch("imaplib.IMAP4_SSL", side_effect=OSError("bad secret-pw here")):
            with pytest.raises(RuntimeError, match="IMAP connect failed"):
                ec.search_email(imap_host="h", imap_port=1, username="u",
                                password="secret-pw", query="x")


class TestReadEmail:
    def test_reads_full_message(self):
        raw = _HDR + b"body here"
        fake = _FakeIMAP(fetch_map={"7": ("OK", [(b"7 (RFC822", raw)])})
        with _imap_patch(fake):
            out = ec.read_email(imap_host="imap.example.com", imap_port=993,
                                username="u", password="p", uid="7")
        assert out["subject"] == "Hi there" and "body" in out and fake.logged_out

    def test_uid_not_found_raises(self):
        with _imap_patch(_FakeIMAP(fetch_map={})):  # FETCH returns ("NO", [None])
            with pytest.raises(ValueError, match="not found"):
                ec.read_email(imap_host="imap.example.com", imap_port=993,
                              username="u", password="p", uid="404")

    def test_connect_failure_raises(self):
        with patch("imaplib.IMAP4_SSL", side_effect=OSError("nope")):
            with pytest.raises(RuntimeError, match="IMAP connect failed"):
                ec.read_email(imap_host="h", imap_port=1, username="u",
                              password="p", uid="1")


class TestListRecent:
    def test_lists_with_flags_and_size(self):
        raw = _HDR
        meta = b"1 (RFC822.SIZE 2048 FLAGS (\\Seen))"
        fake = _FakeIMAP(search=("OK", [b"1"]), fetch_map={b"1": ("OK", [(meta, raw)])})
        with _imap_patch(fake):
            out = ec.list_recent(imap_host="imap.example.com", imap_port=993,
                                 username="u", password="p")
        assert out[0]["size_bytes"] == 2048
        assert out[0]["flags"] == ["\\Seen"]

    def test_non_ok_raises(self):
        with _imap_patch(_FakeIMAP(search=("NO", [b""]))):
            with pytest.raises(RuntimeError, match="SEARCH returned NO"):
                ec.list_recent(imap_host="imap.example.com", imap_port=993,
                                  username="u", password="p") == []

    def test_connect_failure_raises(self):
        with patch("imaplib.IMAP4_SSL", side_effect=OSError("nope")):
            with pytest.raises(RuntimeError, match="IMAP connect failed"):
                ec.list_recent(imap_host="h", imap_port=1, username="u", password="p")


class _FakeSMTP:
    """smtplib.SMTP stand-in used as a context manager — records the send."""

    def __init__(self, *a, **kw):
        self.sent = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, *, context=None):
        self.tls_context = context

    def login(self, user, password):
        pass

    def sendmail(self, from_addr, recipients, body):
        self.sent = (from_addr, recipients, body)
        return {}


class TestSendEmail:
    def test_sends_with_reply_to(self):
        fake = _FakeSMTP()
        with patch("smtplib.SMTP", return_value=fake):
            out = ec.send_email(smtp_host="smtp.example.com", smtp_port=587,
                                username="u", password="p", from_address="me@example.com",
                                to=["you@example.com"], cc=["c@example.com"],
                                reply_to="reply@example.com", subject="Hi", body="hello")
        assert out["status"] == "sent" and out["cc"] == ["c@example.com"]
        assert fake.sent is not None and "reply@example.com" in fake.sent[2]

    def test_no_recipients_raises(self):
        with pytest.raises(ValueError, match="No recipients"):
            ec.send_email(smtp_host="h", smtp_port=1, username="u", password="p",
                          from_address="me@example.com", to=[], subject="s", body="b")

    def test_smtp_failure_redacts_password(self):
        with patch("smtplib.SMTP", side_effect=OSError("auth failed for topsecret")):
            with pytest.raises(RuntimeError) as ei:
                ec.send_email(smtp_host="h", smtp_port=1, username="u",
                              password="topsecret", from_address="me@example.com",
                              to=["you@example.com"], subject="s", body="b")
        assert "topsecret" not in str(ei.value) and "[REDACTED]" in str(ei.value)

    def test_attachment_outside_allowed_dir_raises(self, tmp_path):
        f = tmp_path / "doc.txt"
        f.write_text("data")
        with patch("smtplib.SMTP", return_value=_FakeSMTP()):
            with pytest.raises(ValueError, match="outside allowed"):
                ec.send_email(smtp_host="h", smtp_port=1, username="u", password="p",
                              from_address="me@example.com", to=["you@example.com"],
                              subject="s", body="b", attachments=[str(f)],
                              allowed_dirs=["/some/other/dir"])

    def test_attachment_not_a_file_raises(self, tmp_path):
        with patch("smtplib.SMTP", return_value=_FakeSMTP()):
            with pytest.raises(ValueError, match="not a file"):
                ec.send_email(smtp_host="h", smtp_port=1, username="u", password="p",
                              from_address="me@example.com", to=["you@example.com"],
                              subject="s", body="b",
                              attachments=[str(tmp_path / "missing.txt")],
                              allowed_dirs=[str(tmp_path)])


class _RefusingIMAP(_FakeIMAP):
    """A server that refuses the folder: imaplib returns ("NO", [...]) from SELECT."""

    def __init__(self, reply=(b"[NONEXISTENT] Unknown Mailbox: Sent (Failure)",)):
        super().__init__()
        self.reply = list(reply)
        self.selected = []
        self.uid_calls = 0

    def select(self, folder, readonly=False):
        self.selected.append((folder, readonly))
        return ("NO", self.reply)

    def uid(self, command, *args):
        self.uid_calls += 1
        return ("BAD", [b"Command received in Invalid state"])


_CONN = dict(imap_host="imap.example.com", imap_port=993, username="u", password="p")


class TestFolderSelection:
    """#867: a refused SELECT names the folder; folder names are quoted for IMAP."""

    @pytest.mark.parametrize("call", [
        lambda: ec.search_email(query="ALL", folder="Sent", **_CONN),
        lambda: ec.read_email(uid="1", folder="Sent", **_CONN),
        lambda: ec.list_recent(folder="Sent", **_CONN),
    ])
    def test_refused_folder_is_reported_before_any_search_or_fetch(self, call):
        fake = _RefusingIMAP()
        with _imap_patch(fake), pytest.raises(RuntimeError) as raised:
            call()
        assert str(raised.value) == (
            "IMAP could not open folder 'Sent': [NONEXISTENT] Unknown Mailbox: Sent (Failure)")
        assert fake.uid_calls == 0 and fake.logged_out
        assert fake.selected == [('"Sent"', True)]

    def test_folder_quotes_and_backslashes_are_escaped(self):
        fake = _FakeIMAP()
        with _imap_patch(fake), patch.object(fake, "select", wraps=fake.select) as spy:
            ec.list_recent(folder='Projects/"Q4" \\ archive', **_CONN)
        spy.assert_called_once_with('"Projects/\\"Q4\\" \\\\ archive"', readonly=True)

    @pytest.mark.parametrize("folder", ["INBOX\r\nA1 LOGOUT", "Sent\n", "Sent\x00"])
    def test_line_breaks_in_a_folder_name_are_refused(self, folder):
        fake = _RefusingIMAP()
        with _imap_patch(fake), pytest.raises(RuntimeError, match="line breaks"):
            ec.list_recent(folder=folder, **_CONN)
        assert fake.selected == []

    def test_a_server_reply_that_echoes_the_password_is_redacted(self):
        fake = _RefusingIMAP(reply=(b"Mailbox unavailable for user u / p4ss-word-123",))
        with _imap_patch(fake), pytest.raises(RuntimeError) as raised:
            ec.list_recent(folder="Sent", **{**_CONN, "password": "p4ss-word-123"})
        assert "p4ss-word-123" not in str(raised.value)
        assert "[REDACTED]" in str(raised.value)
