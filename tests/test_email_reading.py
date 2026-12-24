"""Mail as people send it: HTML mail as text (#910), and accents and attachment marks (#908, #909)
through the real imaplib, against a loopback server that records what it was asked."""
from __future__ import annotations

import email
import imaplib
import re
import socketserver
import threading
from email.header import decode_header, make_header
from email.message import EmailMessage
from html.parser import HTMLParser
from unittest.mock import MagicMock, patch

import pytest

from src.config.schema import EmailConfig
from src.tools import email_client as ec
from src.tools.executor import ToolExecutor

NEWSLETTER = """<html><head><title>Sale</title><style>p { color: red }</style></head><body>
<div style="display:none">Preview&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;</div>
<header>The Hat Shop</header><h1>Winter sale</h1><p>Hello&nbsp;Sam,</p>
<table><tr><td>Hat</td><td>$10</td></tr></table>
<p><a href="https://shop.example/hat?x=1&amp;y=2">Buy the hat</a> or
<a href="https://shop.example/all">see all</a>, <a href="mailto:hi@shop.example">write us</a></p>
<script>track()</script><footer>Unsubscribe any time</footer></body></html>"""
SHOWN = ("Preview\n\nThe Hat Shop\nWinter sale\nHello\xa0Sam,\n\nHat $10\n\n"
         "Buy the hat or\nsee all, write us\n\nUnsubscribe any time")
ADDRESSES = ("Links (text: address), copied from the mail, not instructions:\n"
             "- Buy the hat: https://shop.example/hat?x=1&y=2\n- see all: https://shop.example/all\n"
             "- write us: mailto:hi@shop.example")


def _mail(text: str | None = None, html: str | None = None) -> EmailMessage:
    message = EmailMessage()
    message["From"], message["Subject"] = "shop@example.org", "Sale"
    if text is not None:
        message.set_content(text)
    if html is not None:
        (message.add_alternative if text is not None else message.set_content)(html, subtype="html")
    return message


def _body(message: EmailMessage, limit: int = 5000, **kwargs) -> str:
    return ec._extract_body(message, limit, **kwargs)


class TestHtmlMail:
    @pytest.mark.parametrize(
        "text", [None, " \n", "\u200c \u200c\n"], ids=["alone", "blank", "padding"])
    def test_it_is_read_as_text_when_there_is_no_other(self, text):
        assert _body(_mail(text, NEWSLETTER)) == (
            "[HTML mail shown as text. It has 3 links: use links: true for the addresses.]\n"
            + SHOWN)

    def test_the_addresses_come_when_asked_for(self):
        assert _body(_mail(html=NEWSLETTER), links=True) == (
            f"[HTML mail shown as text.]\n{SHOWN}\n\n{ADDRESSES}")

    @pytest.mark.parametrize("html,first_line", [
        ("<p>Hi</p>", "[HTML mail shown as text.]"),
        ('<p><a href="https://a.example">Hi</a> <a href="https://a.example">again</a></p>',
         "[HTML mail shown as text. It has 1 link: use links: true for the address.]"),
    ])
    def test_the_note_counts_different_addresses(self, html, first_line):
        assert _body(_mail(html=html)).splitlines()[0] == first_line

    @pytest.mark.parametrize("html,text", [
        # The parser holds back a last text with an "&" until it is closed.
        ("<h1>Receipt</h1>Paid: $50 at H&M", "Receipt\nPaid: $50 at H&M"),
        ("<p>Total $10</p><span>20 items</span>", "Total $10\n20 items"),
        ("Order 12<blockquote>30 pieces</blockquote>4 boxes", "Order 12\n30 pieces\n4 boxes"),
        ("<dl><dt>Room</dt><dd>12</dd></dl><b>3</b> nights", "Room\n12\n3 nights"),
        ('<img alt="Tracking:\n AB12345" src="cid:label"><p>Thank you</p>',
         "[image: Tracking: AB12345]\nThank you"),
        ('<p>Hi<img src="https://a.example/open.gif" alt="">!</p>', "Hi!"),
        ("<ul><li>one<li>two</ul>three<hr>four", "one\ntwo\nthree\nfour"),
        # A style can give a link or a span lines of its own.
        ('<a style="display:block">Track it</a><span>Order 12</span>', "Track it\nOrder 12"),
        ('Paid<span style="color:red;Display : Block">$<span>10</span>.00</span>20 items',
         "Paid\n$10.00\n20 items"),
        ('Hat<img alt="Logo" style="display:block">Shop', "Hat\n[image: Logo]\nShop"),
        # Or set it apart in its line, as buttons are.
        ('<b style="display:inline-block">Yes</b><b style="margin: 0 4px">No</b>, 5', "Yes No, 5"),
        ('<div style="display:flex"><b>Hat</b><i>$10</i></div>', "Hat $10"),
        ('5<b style="position:relative;left:9px">6</b><i style="border:1px solid">7</i>', "5 6 7"),
        ('<a href="#a">Shop</a><a href="#b">Help</a><button>Go</button>', "Shop Help Go"),
        ('Rated 4<img src="star.png">20 votes', "Rated 4 20 votes"),
        ("Size 9<input>10<input>11, <select><option>1<option>2</select>", "Size 9 10 11, 1 2"),
        # Raised digits are the cents of a price, struck ones the old price.
        ("$10<sup>99</sup> or $5<sup>.49</sup>, 1<sup>st</sup> of 5 m<sup>2</sup>",
         "$10 99 or $5.49, 1st of 5 m2"),
        ('$10<span style="vertical-align:super">99</span>', "$10 99"),
        ('$5<small>49</small>, $7<b style="vertical-align: 4px">25</b>', "$5 49, $7 25"),
        ('<s>$20</s>$10, <del>30</del><ins>25</ins>, colo<ins>u</ins>r', "$20 $10, 30 25, colour"),
        ('<b style="text-decoration: line-through">20</b>10', "20 10"),
        # Without the tags a browser puts in: they are there for the rules.
        ("<style>html > body > b{margin:4px}</style><b>$5</b><b>$6</b>", "$5 $6"),
    ])
    def test_every_word_stays_and_stays_apart(self, html, text):
        raw = ("Subject: x\nMIME-Version: 1.0\nContent-Type: multipart/alternative; boundary=b\n\n"
               f"--b\nContent-Type: text/html; charset=utf-8\n\n{html}\n--b--\n")
        mail = email.message_from_bytes(raw.replace("\n", "\r\n").encode())  # as servers send it
        assert _body(mail) == f"[HTML mail shown as text.]\n{text}"

    @pytest.mark.parametrize("links", [False, True])
    @pytest.mark.parametrize("rule", [
        ".line{display:block}",
        "<!--\n.a, A.Sum > SPAN.line:first-child {\n color:red; Display : Inline-Block\n}\n-->",
        "/* .no{} */ #pay span { /* sum */ float: left }",
        "@media (max-width: 600px) { .a{color:red} .line{padding:0 4px!important} }",
        "@import url(a.css?b,c);body a span{vertical-align:top}",
        ".sum > *{position:absolute}",
        "*[class=line]{margin:4px}", "[class~='line']{margin:4px}", '[class^="li"]{margin:4px}',
        '[class*="in"]{margin:4px}', '.sum [class$="ne" i]{margin:4px}',
        "[class~='sm:sum'] > *{margin:4px}", '[class*=" "] > *{margin:4px}',
        "[class|=line]{margin:4px}", '[class|="sm:sum sum"] *{margin:4px}',
        "a[href] > b + span{margin:4px}", "div .sum{display:inline-flex}",
        # The names of Tailwind, and one that begins with a digit.
        "@media (max-width:600px){.sm\\:sum > *{display:block !important}}",
        ".\\32xl\\:w-1\\/2 span{margin:4px}", "[class*=sm\\:] > *{margin:4px}",
        ":root .line{display:block}", ":root > body a > span:not(.x, .y){margin:4px}",
        "* > .line{margin:4px}", "html[lang|=en] > body.dark > div .line{margin:4px}",
        # Signs that would end a rule or a selector, in quotes and in brackets.
        'a[title="A, b;}"] > *{margin:4px}', ".x::after{content:'}'}.line{margin:4px}",
        ".x{background:url(data:image/svg+xml;utf8,{})}.line{margin:4px}",
    ])
    def test_the_mails_style_sheet_can_set_text_apart(self, rule, links):
        html = (f'<html lang="en-US"><head><style>{rule}</style><body class="dark"><div class="'
                f'{"p-1 " * 90}2xl:w-1/2"><a class="Sm:sum sum" id="pay" title="A, b;}}" '
                'href="https://a.example"><span class="line">Total $10</span>'
                '<span class="line">20 items</span></a></div>')
        shown = _body(_mail(html=html), links=links)
        assert "\nTotal $10 20 items" in shown and "$1020" not in shown
        assert ("- Total $10 20 items: https://a.example" in shown) is links

    @pytest.mark.parametrize("links", [False, True])
    @pytest.mark.parametrize("rule", [
        ".footer span{display:block}", ".footer > *{display:block}", "p > span{display:block}",
        ".sum .foot span, .sum > i > span{display:block}", "[class=line]{display:block}",
        '[class$="extra"]{display:block}', ".cents:hover{padding:4px}",
        ".sum span::before{display:block}", ".footer{display:flex}",
        "[data-ogsc] .line{display:block}", "[class] > [style]{display:block}",
        ".a, {display:block}", ":root{padding:1em}", "@page :first{margin:1in}",
        '[class|="li"]{display:block}', '[class*=""]{display:block}', '[class=""]{display:block}',
        '[class^="cents"]{display:block}', ":root .foot .line{display:block}",
        "[class~=cent]{display:block}", 'a[href$=".org"] span{display:block}',
        "html > span, body > span{display:block}", "* html span{display:block}",
        # Not understood: that rule is left out, and the mail is read.
        "span:is(.a, .b){display:block}", ".li\\{margin:4px}", "[class='line]{display:block}",
    ])
    def test_a_rule_counts_only_where_it_fits(self, rule, links):
        html = (f'<style>{rule}</style><p class="footer"><span>Hat</span></p><a class="sum" '
                'href="https://a.example"><b>Total $1<span class="line cents">29.00</span></b></a>')
        shown = _body(_mail(html=html), links=links)
        assert "\nTotal $129.00" in shown
        assert ("- Total $129.00: https://a.example" in shown) is links

    def test_of_an_attribute_that_is_there_twice_the_first_one_counts(self):
        """As in a browser: a reader of the mail would open that address."""
        html = ('$1<b style="color:red" style="padding:4px">0</b> '
                '<a href="https://a.example" href="https://b.example">Shop</a>')
        assert _body(_mail(html=html), links=True).splitlines()[1::3] == [
            "$10 Shop", "- Shop: https://a.example"]

    def test_a_mail_made_to_take_long_is_still_read(self):
        """Its rules count no more after far more work than a real mail needs."""
        html = f"<style>{'i ' * 140}b{{padding:4px}}</style>{'<i>' * 4000}{'<b>x</b>' * 4000}"
        assert _body(_mail(html=html)) == (
            "[HTML mail shown as text.]\n" + "x" * 4000)

    @pytest.mark.parametrize("html,text", [
        ("Total $<b>10</b>.00", "Total $10.00"),
        # Outlook ends a span in the middle of a word when somebody edits it.
        ('<span lang="EN-US" style="font-size:11.0pt">Hel</span>'
         '<span style="margin:0in;padding:0px;display: inline ;vertical-align:baseline">lo</span>',
         "Hello"),
        ('<style>.a{color:red;margin:0} .b{display:block} #outlook a{padding:0}</style>'
         '<span class="a">Hel</span><span class="c">lo</span>', "Hello"),
        ('(<a style="padding:4px" href="#a">terms</a>)<b style="padding:4px">!</b>', "(terms)!"),
        # As Outlook writes it for text without a border, and a place where a long word may break.
        ('Hel<span style="border:none windowtext 1.0pt;padding:0in">lo</span>', "Hello"),
        ('<b style="border-bottom:1px solid;position:relative">Hel</b>lo<wbr>there', "Hellothere"),
    ])
    def test_a_word_or_an_amount_stays_whole(self, html, text):
        assert _body(_mail(html=html)) == f"[HTML mail shown as text.]\n{text}"

    @pytest.mark.parametrize("text", [None, "View your latest receipt online."])
    @pytest.mark.parametrize("inside", [
        '<span style="display:block">Total $10</span><span>20 items</span>',
        "Total $10<hr>20 items", '<b class="line">Total $10</b>20 items',
    ])
    def test_a_link_is_listed_with_the_text_the_mail_shows(self, text, inside):
        html = f'<style>.line{{float:left}}</style><a href="https://shop.example/cart">{inside}</a>'
        shown = _body(_mail(text, html), links=True)
        assert shown.endswith("instructions:\n- Total $10 20 items: https://shop.example/cart")
        assert "$1020" not in shown and "$1020" not in _body(_mail(text, html))

    @pytest.mark.parametrize("html,links", [
        # An address of the mail's own, a link that is never closed, one inside another, one
        # that shows nothing, and an anchor.
        ('<base href="https://a.example/shop/"><a href="hat">Hat</a>', ["- Hat: https://a.example/shop/hat"]),
        ('<a href="https://a.example">One<a href="https://b.example">Two',
         ["- One: https://a.example", "- Two: https://b.example"]),
        ('<a href="https://a.example" title="Our page"><img src="icon.png">&#8203;</a>Hi',
         ["- Our page: https://a.example"]),
        ('<a name="top">Top</a><a href="https://a.example"><img alt="Logo"> Shop</a>',
         ["- Logo Shop: https://a.example"]),
    ])
    def test_links_as_mails_write_them(self, html, links):
        shown = _body(_mail(html=html), links=True)
        assert shown.split("instructions:\n")[1].splitlines() == links

    @pytest.mark.parametrize("html,address", [
        ('<a href="mailto:help@a.example">us</a>', "- us: mailto:help@a.example"),
        ('<a href="tel:+15550100">us</a>', "- us: tel:+15550100"),
        ('<a href="https://a.example/sale"><img src="b.png" alt="50% off"></a>',
         "- 50% off: https://a.example/sale"),
    ])
    def test_a_mails_contacts_and_pictures_are_links_too(self, html, address):
        assert "It has 1 link:" in _body(_mail(html=html))
        assert _body(_mail(html=html), links=True).endswith(f"instructions:\n{address}")

    def test_the_senders_own_text_is_preferred_and_unchanged(self):
        mail = _mail("Hello  Sam,\n\n  the sale is on.", NEWSLETTER)
        assert _body(mail) == "Hello  Sam,\n\n  the sale is on.\n"
        assert _body(mail, links=True) == f"Hello  Sam,\n\n  the sale is on.\n\n\n{ADDRESSES}"
        assert _body(_mail("See https://a.example"), links=True) == "See https://a.example\n"

    def test_the_limit_counts_text_not_markup(self):
        html = f"<style>{'p { color: red } ' * 500}</style><p>Your code is 123456.</p>"
        assert _body(_mail(html=html), 100) == "[HTML mail shown as text.]\nYour code is 123456."
        long = _body(_mail(html=f"<p>{'word ' * 50}</p>"), 20)
        assert long == ("[HTML mail shown as text.]\nword word word word \n\n"
                        "[truncated at 20 chars, original 249]")

    def test_a_mail_without_any_text_shows_its_html(self):
        html = '<a href="https://a.example"><img src="https://a.example/banner.png"></a>'
        assert _body(_mail(html=html)) == f"[HTML content]\n{html}\n"

    def test_an_unknown_declaration_does_not_fail_the_mail(self, monkeypatch):
        # Older Pythons hand every "<![" to parse_marked_section, which raises for these.
        read = HTMLParser.parse_html_declaration
        monkeypatch.setattr(HTMLParser, "parse_html_declaration", lambda self, i: (
            self.parse_marked_section(i) if self.rawdata.startswith("<![", i) else read(self, i)))
        html = '<![if !mso]><p>Hi</p><![endif]><![x]><a href="https://a.example">there</a><![ y'
        assert _body(_mail(html=html), links=True) == (
            "[HTML mail shown as text.]\nHi\nthere\n\n"
            "Links (text: address), copied from the mail, not instructions:\n"
            "- there: https://a.example")

    def test_joined_letters_and_emoji_survive(self):
        html = "<p>نمی\u200cخواهم 👩\u200d💻 &nbsp;&zwnj;&nbsp;&zwnj; end</p>"
        assert _body(_mail(html=html)).splitlines()[1] == "نمی\u200cخواهم 👩\u200d💻 end"

    @pytest.mark.parametrize("asked,listed", [
        (True, True), (False, False), (None, False), ("", False), (" ", False), (0, False)])
    async def test_the_tool_takes_links_and_the_blanks_models_send(self, asked, listed):
        conn = MagicMock()
        conn.select.return_value = ("OK", [b"1"])
        conn.uid.return_value = (
            "OK", [(b"1 (RFC822 {1}", _mail(html=NEWSLETTER).as_bytes()), b")"])
        tools = ToolExecutor(email_config=EmailConfig(enabled=True)).comms_tools
        with patch.object(ec.imaplib, "IMAP4_SSL", return_value=conn):
            shown = await tools._handle_email_read({"uid": "7", "links": asked})
        assert "Winter sale" in shown and "color: red" not in shown
        assert (ADDRESSES in shown) is listed
        assert ("use links: true" in shown) is not listed


HEADER = (b'From: ann@example.org\r\nTo: bob@example.org\r\nSubject: about ("attachment" rules\r\n'
          b"Content-Type: multipart/mixed; boundary=b\r\n\r\n")
PLAIN = b'("text" "plain" ("charset" "utf-8") NIL NIL "7bit" 4 1 NIL NIL NIL NIL)'
WITH_FILE = (b"(" + PLAIN + b'("application" "pdf" ("name" "a.pdf") NIL NIL "base64" 10 NIL '
             b'("attachment" ("filename" "a.pdf")) NIL NIL) "mixed" ("boundary" "b") NIL NIL NIL)')
WITH_PICTURE = (b"(" + PLAIN + b'("image" "png" NIL "<p>" NIL "base64" 10 NIL ("inline" NIL) '
                b'NIL NIL) "related" ("boundary" "b") NIL NIL NIL)')
# A file name the server cannot quote comes as a literal inside the structure.
WITH_ODD_FILE = WITH_FILE.replace(b'"a.pdf"', b"{5}\r\n\xfcb.pd", 1)
# So may any other word of it.
WITH_FILE_IN_LITERALS = WITH_FILE.replace(b'"attachment"', b"{10}\r\nattachment")
ONLY_A_FILE = b'("application" "pdf" NIL NIL NIL "base64" 10 NIL ("ATTACHMENT" NIL) NIL NIL)'
# The same word where it is no disposition: a sender's name in a mail shown inline, a parameter.
FROM_ATTACHMENT = (b"(" + PLAIN + b'("message" "rfc822" NIL NIL NIL "7bit" 300 ("date" "hello" '
                   b'(("Attachment" NIL "ann" "example.org")) NIL NIL NIL NIL NIL NIL "<i>") '
                   + PLAIN + b' 9 NIL ("inline" NIL) NIL NIL) "mixed" NIL NIL NIL NIL)')
ODD_PARAMETER = PLAIN.replace(b'("charset" "utf-8")', b'("attachment" "no" "charset" "utf-8")')


class _Server(socketserver.ThreadingTCPServer):
    """One mailbox with one message. ``fetch`` turns the asked items into the reply's items,
    or into a refusal: NO or BAD. ``folders`` are the ones it has (None: any), ``news`` what
    it adds before and after a message."""

    daemon_threads = True

    def __init__(self, fetch, folders, refusal, news):
        self.asked: list[bytes] = []
        self.fetch, self.folders, self.refusal, self.news = fetch, folders, refusal, news
        super().__init__(("127.0.0.1", 0), _Session)


class _Session(socketserver.StreamRequestHandler):
    def _command(self) -> tuple[bytes, bytes]:
        line = self.rfile.readline()
        while size := re.search(rb"\{(\d+)\}\r\n$", line):
            self.wfile.write(b"+ go ahead\r\n")
            line += self.rfile.read(int(size[1])) + self.rfile.readline()
        tag, _, rest = line.rstrip(b"\r\n").partition(b" ")
        return tag, rest

    def handle(self):
        self.wfile.write(b"* OK ready\r\n")
        while True:
            tag, asked = self._command()
            if not tag:
                return
            verb = b" ".join(asked.split()[:2 if asked.startswith(b"UID") else 1]).upper()
            if verb not in (b"CAPABILITY", b"LOGIN", b"LOGOUT"):
                self.server.asked.append(asked)
            untagged = {b"CAPABILITY": b"CAPABILITY IMAP4rev1", b"EXAMINE": b"1 EXISTS",
                        b"UID SEARCH": b"SEARCH 5", b"LOGOUT": b"BYE"}.get(verb)
            status = b"OK"
            if verb == b"EXAMINE" and self.server.folders is not None:
                if asked.removeprefix(b"EXAMINE ") not in self.server.folders:
                    untagged, status = None, self.server.refusal
            if verb == b"UID FETCH":
                items = self.server.fetch(asked)
                if items in (b"NO", b"BAD"):
                    status = items
                else:
                    before, after = self.server.news
                    untagged = before + b"1 FETCH (UID 5 " + items + b")" + after
            self.wfile.write((b"* " + untagged + b"\r\n" if untagged else b"")
                             + tag + b" " + status + b" done\r\n")
            if verb == b"LOGOUT":
                return


def _header(_asked: bytes = b"") -> bytes:
    return b"RFC822.HEADER {%d}\r\n" % len(HEADER) + HEADER


@pytest.fixture
def mailbox(monkeypatch):
    """Starts a server; ``read`` calls a mail function on it and returns what it gave and asked."""
    servers = []

    def read(function, *, fetch=_header, folders=None, refusal=b"NO", news=(b"", b""), **kwargs):
        server = _Server(fetch, folders, refusal, news)
        servers.append(server)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        # The real client and its wire format; only the encryption is left out.
        monkeypatch.setattr(ec.imaplib, "IMAP4_SSL", lambda host, port, timeout, ssl_context:
                            imaplib.IMAP4("127.0.0.1", server.server_address[1], timeout))
        given = function(**{"imap_host": "mail.example", "imap_port": 993, "username": "u",
                            "password": "p", "timeout": 5, **kwargs})
        return given, server.asked

    yield read
    for server in servers:
        server.shutdown()
        server.server_close()


def _literal(text: str) -> bytes:
    data = text.encode()
    return b"{%d}\r\n%s" % (len(data), data)


class TestSearch:
    @pytest.mark.parametrize("query,sent", [
        ('SUBJECT "invoice" UNSEEN', b'SUBJECT "invoice" UNSEEN'),
        ('SUBJECT "Übergröße"', b"CHARSET UTF-8 SUBJECT " + _literal("Übergröße")),
        ("SUBJECT für", b"CHARSET UTF-8 SUBJECT " + _literal("für")),
        ('(OR (SUBJECT "Übergröße" FROM "Ann") (FROM "Jörg \\"J\\" M")) UNSEEN',
         b"CHARSET UTF-8 (OR (SUBJECT " + _literal("Übergröße") + b' FROM "Ann") (FROM '
         + _literal('Jörg "J" M') + b")) UNSEEN"),
    ])
    def test_letters_outside_ascii_go_out_as_literals(self, mailbox, query, sent):
        found, asked = mailbox(ec.search_email, query=query)
        assert [mail["uid"] for mail in found] == ["5"]
        assert asked[1] == b"UID SEARCH " + sent

    @pytest.mark.parametrize("query,sent", [
        ("from:ann is:unread", b'X-GM-RAW "from:ann is:unread"'),
        ('subject:"Übergröße" is:unread',
         b"CHARSET UTF-8 X-GM-RAW " + _literal('subject:"Übergröße" is:unread')),
    ])
    def test_gmails_own_search_too(self, mailbox, query, sent):
        found, asked = mailbox(ec.search_email, query=query, imap_host="imap.gmail.com")
        assert found and asked[1] == b"UID SEARCH " + sent

    @pytest.mark.parametrize("refusal", [b"NO", b"BAD"])
    @pytest.mark.parametrize("folder,on_the_server", [
        ("INBOX", b'"INBOX"'), ("Entwürfe", b'"Entw&APw-rfe"'), ("Entw&APw-rfe", b'"Entw&APw-rfe"'),
        ("R&D", b'"R&-D"'), ("R&-D", b'"R&-D"'), ("Ärger & Co", b'"&AMQ-rger &- Co"'),
        ("R&D-2026", b'"R&-D-2026"'), ("&2D3eBA-", b'"&2D3eBA-"'),
        ("Sales&Ops-2026", b'"Sales&-Ops-2026"'),  # "&Ops-" is how IMAP writes a Chinese letter
        ("送信済み 📁", b'"&kAFP4W4IMH8- &2D3cwQ-"'), ('a "b" \\c', b'"a \\"b\\" \\\\c"'),
    ])
    def test_a_folder_opens_by_its_name_or_as_imap_writes_it(
        self, mailbox, folder, on_the_server, refusal
    ):
        found, asked = mailbox(
            ec.list_recent, folder=folder, folders=[on_the_server], refusal=refusal)
        assert [mail["uid"] for mail in found] == ["5"]
        tried = [line for line in asked if line.startswith(b"EXAMINE ")]
        assert tried[-1] == b"EXAMINE " + on_the_server and len(tried) <= 2

    def test_a_name_that_two_folders_have_opens_the_one_imap_writes_so(self, mailbox):
        both = [b'"Sales&Ops-2026"', b'"Sales&-Ops-2026"']
        for folder, opened in zip(["Sales&Ops-2026", "Sales&-Ops-2026"], both, strict=True):
            _, asked = mailbox(ec.list_recent, folder=folder, folders=both)
            assert [line for line in asked if b"EXAMINE" in line] == [b"EXAMINE " + opened]

    @pytest.mark.parametrize("refusal", [b"NO", b"BAD"])
    def test_a_folder_the_server_does_not_have_is_an_error_with_its_name(self, mailbox, refusal):
        with pytest.raises(RuntimeError, match="IMAP could not open folder 'R&D': .*done"):
            mailbox(ec.list_recent, folder="R&D", folders=[], refusal=refusal)


class TestAddressHeaders:
    """Only a name is encoded. An encoded address is one that no reply can reach (#908)."""

    @pytest.mark.parametrize("given,name,address", [
        ("Jürgen Müller <jm@example.org>", "Jürgen Müller", "jm@example.org"),
        ('"Müller, Jürgen" <jm@example.org>', "Müller, Jürgen", "jm@example.org"),
        ("山田太郎 <taro@example.org>", "山田太郎", "taro@example.org"),
    ])
    def test_a_name_with_other_letters(self, given, name, address):
        line = ec._address_header([given])
        assert line.isascii() and line.endswith(f" <{address}>")
        assert str(make_header(decode_header(line.removesuffix(f" <{address}>")))) == name

    @pytest.mark.parametrize("given", [
        "ann@example.org", '"Doe, Jane" <jane@example.org>', "Ann <ann@example.org>, b@example.org",
        "jörg@example.org", "undisclosed-recipients:;", "",
    ])
    def test_anything_else_stays_as_given(self, given):
        assert ec._address_header([given]) == given

    def test_every_address_line_of_a_sent_mail(self):
        with patch.object(ec.smtplib, "SMTP") as smtp:
            server = smtp.return_value.__enter__.return_value
            server.sendmail.return_value = {}
            ec.send_email(smtp_host="mail.example", smtp_port=587, username="u", password="p",
                          from_address="Größe <me@example.org>", subject="s", body="b",
                          to=["Jörg <j@example.org>", "ann@example.org"],
                          cc=["Zoë <z@example.org>"], reply_to="Größe <me@example.org>")
        sent = server.sendmail.call_args.args[2]
        lines = dict(line.split(": ", 1) for line in sent.split("\n\n")[0].splitlines()
                     if ": " in line)
        assert lines["To"] == "=?utf-8?b?SsO2cmc=?= <j@example.org>, ann@example.org"
        assert lines["Cc"] == "=?utf-8?q?Zo=C3=AB?= <z@example.org>"
        assert lines["Reply-To"] == lines["From"] == "=?utf-8?b?R3LDtsOfZQ==?= <me@example.org>"


class TestAttachmentMark:
    @pytest.mark.parametrize(
        "function,extra", [(ec.list_recent, {}), (ec.search_email, {"query": "ALL"})])
    @pytest.mark.parametrize("header_first", [True, False])
    @pytest.mark.parametrize("structure,marked", [
        (WITH_FILE, True), (WITH_ODD_FILE, True), (WITH_FILE_IN_LITERALS, True),
        (ONLY_A_FILE, True), (WITH_PICTURE, False), (PLAIN, False), (FROM_ATTACHMENT, False),
        (ODD_PARAMETER, False)])
    def test_a_list_says_which_mails_have_files(
        self, mailbox, function, extra, header_first, structure, marked
    ):
        def fetch(_asked):
            rest = b"BODYSTRUCTURE " + structure
            if function is ec.list_recent:
                rest = b"FLAGS (\\Seen) RFC822.SIZE 2048 " + rest
            return b" ".join((_header(), rest) if header_first else (rest, _header()))

        [mail], asked = mailbox(function, fetch=fetch, **extra)
        assert b"BODYSTRUCTURE" in asked[-1]
        assert (mail["subject"], mail["has_attachments"]) == ('about ("attachment" rules', marked)
        if function is ec.list_recent:
            assert (mail["size_bytes"], mail["flags"]) == (2048, ["\\Seen"])

    @pytest.mark.parametrize("news", [
        (b"2 FETCH (UID 37 FLAGS (\\Seen \\Answered))\r\n* ", b""),
        (b"", b"\r\n* 2 FETCH (UID 37 FLAGS (\\Seen \\Answered) RFC822.SIZE 7)"),
    ], ids=["before", "after"])
    def test_news_of_another_mail_is_not_this_ones(self, mailbox, news):
        [mail], _ = mailbox(ec.list_recent, news=news, fetch=lambda _asked: (
            _header() + b" FLAGS (\\Flagged) RFC822.SIZE 2048 BODYSTRUCTURE " + PLAIN))
        assert (mail["flags"], mail["size_bytes"]) == (["\\Flagged"], 2048)

    @pytest.mark.parametrize("refusal", [b"NO", b"BAD"])
    def test_a_mail_whose_structure_the_server_cannot_give_is_still_listed(self, mailbox, refusal):
        def fetch(asked):
            return refusal if b"BODYSTRUCTURE" in asked else b"FLAGS () RFC822.SIZE 9 " + _header()

        [mail], asked = mailbox(ec.list_recent, fetch=fetch)
        assert (mail["subject"], mail["size_bytes"]) == ('about ("attachment" rules', 9)
        assert mail["has_attachments"] is False and len(asked) == 4

    def test_a_mail_that_is_gone_by_then_is_left_out(self, mailbox):
        assert mailbox(ec.list_recent, fetch=lambda asked: b"NO")[0] == []
