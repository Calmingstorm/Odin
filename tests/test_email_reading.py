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
SHOWN = ("<hidden?>Preview </hidden?>\n\nThe Hat Shop\nWinter sale\nHello\xa0Sam,\n\nHat $10\n\n"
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
        ("Order 12<blockquote>30 pieces</blockquote>4 boxes",
         "Order 12\n<blockquote>30 pieces</blockquote>\n4 boxes"),
        ("<dl><dt>Room</dt><dd>12</dd></dl><b>3</b> nights", "Room\n12\n3 nights"),
        ('<img alt="Tracking:\n AB12345" src="cid:label"><p>Thank you</p>',
         "[image: Tracking: AB12345]\nThank you"),
        ('<p>Hi<img src="https://a.example/open.gif" alt="" title="Line">!</p>', "Hi!"),
        ('<img src="cid:a" aria-label="ZX-4711"><img src="cid:b" title="ZX-4712">',
         "[image: ZX-4711] [image: ZX-4712]"),
        # What the fields of a form show.
        ('<p>Your code:</p><input type="text" readonly value="GIFT-1234"><p>Use at checkout.</p>',
         "Your code:\nGIFT-1234\nUse at checkout."),
        ("Code<input value=' GIFT\n 1234 '><input type=Submit value=Redeem>.",
         "Code GIFT 1234 Redeem."),
        ('Code: <input readonly value="AB&#10;12&#13;3">', 'Code: AB123'),
        ("<input type=hidden value=1><input type=PASSWORD value=2><input type=file value=3>"
         "<input type=color value=#fff><input type=range value=5><param value=6>Go", "Go"),
        ("<input type=checkbox checked value=on> Paid<br><input type=checkbox> Sent<br>"
         "<input type=Radio value=on>No", "[x] Paid\n[ ] Sent\n[ ] No"),
        ("<input type=image alt=Search value=on><input type=image value=on>", "[image: Search]"),
        ("<ul><li>one<li>two</ul>three<hr>four", "one\ntwo\nthree\nfour"),
        # A style can give a link or a span lines of its own.
        ('<a style="display:block">Track it</a><span>Order 12</span>', "Track it\nOrder 12"),
        ('Paid<span style="color:red;Display : Block">$<span>10</span>.00</span>20 items',
         "Paid\n$10.00\n20 items"),
        ('Hat<img alt="Logo" style="display:block">Shop', "Hat\n[image: Logo]\nShop"),
        # Or set it apart in its line, as buttons are.
        ('<b style="display:inline-block">Yes</b><b style="margin: 0 4px">No</b>, 5', "Yes No, 5"),
        ('<div style="display:flex"><b>Hat</b><i>$10</i></div>', "Hat $10"),
        ('A<b style="position:relative;left:9px">B</b><i style="border:1px solid">C</i>', "A B C"),
        ('<a href="#a">Shop</a><a href="#b">Help</a><button>Go</button>', "Shop Help Go"),
        ('Rated<img src="star.png">good', "Rated good"),
        ("Size<input>S<input>M, <select><option>red<option>blue</select>", "Size S M, red blue"),
        ("Hat<span style='color:#333; /* Its line */ display:block'>$10</span>20 left",
         "Hat\n$10\n20 left"),
        # A mail can leave out tags, and a title is not shown wherever it is.
        ("<html><title>Order #123</title><body><span>20 items</span></body></html>", "20 items"),
        ("<title>Order</title><p>One<p>Two</p></p><td>Hat<td>Tie</div>, five",
         "One\nTwo\nHat Tie, five"),
        ("<template/>Hat<span/>s</b> for <!-- 2 -->you", "Hats for you"),
        ("One<p> <b>Two</b></p>", "One\nTwo"),
        ("<style>td{padding:4px}</style><td>Hat</td><td>Tie</td>", "Hat Tie"),
        ("<style>b::before{content:'+'}</style>Hat<b>Tie</b>", "Hat Tie"),
        # Attributes can have no value, or stand on another tag than the one they are for.
        ("<table align style><td class id>Hat</table><img alt><b alt='x'>Tie</b>", "Hat\nTie"),
        ("One<p> </p><p> </p><p>Two", "One\n\nTwo"),
        ("<p>One</p>\n\n<div>\n  <p>Two\n</p>\n</div>\n<pre>Rent  900 \nPay  2000</pre>",
         "One\n\nTwo\n\nRent  900\nPay  2000"),
    ])
    def test_every_word_stays_and_stays_apart(self, html, text):
        raw = ("Subject: x\nMIME-Version: 1.0\nContent-Type: multipart/alternative; boundary=b\n\n"
               f"--b\nContent-Type: text/html; charset=utf-8\n\n{html}\n--b--\n")
        mail = email.message_from_bytes(raw.replace("\n", "\r\n").encode())  # as servers send it
        assert _body(mail) == f"[HTML mail shown as text.]\n{text}"

    @pytest.mark.parametrize("html,text", [
        # A style can raise a number, or give it a line of its own.
        ('Total $10<b\n class="line">20 items</b>', 'Total $10<b class="line">20 items'),
        ("Total $10<b hidden></b>20 items", "Total $10<b hidden>20 items"),
        (f'10<b title="{"long " * 9}">20</b>', "10<b>20"),
        ("$10<sup>99</sup>, 1<sup>st</sup> of 5 m<sup>2</sup>", "$10<sup>99, 1st of 5 m2"),
        ("$10.<sup>99</sup> or <ins>30</ins>25", "$10.<sup>99 or 30</ins>25"),
        # So can a rule, whatever it says, and one that nobody can read here.
        ("<style>b{zoom:2}</style>$1<b>29.00</b>", "$1<b>29.00"),
        ("<style>* {color:red}</style><b>$1</b>29.00", "$1</b>29.00"),
        ('<LINK rel="stylesheet" href="a.css">$1<b>29.00</b>', "$1<b>29.00"),
        ("<style>@import url(a.css);</style>$1<b>29.00</b>", "$1<b>29.00"),
        ("$1<b>29.00</b><style>b{margin:4px", "$1<b>29.00"),
        # Side by side in a row, with or without blanks. What is in one of them is one text.
        ('<div style="display:flex"><img><b>$1</b> <b>29</b></div>', "$1</b><b>29"),
        ('<div style="display:grid"><p>$1</p><p>29</p><p>30</p></div>', "$1</p><p>29</p><p>30"),
        ('<p style="--of:grid;display:var(--of)"><b>1</b><b>2</b></p>', "1</b><b>2"),
        ('<div style="display:grid"><p style="display:contents"><b>1</b><b>2</b></p></div>',
         "1</b><b>2"),
        ('<p style="all:inherit"><b>1</b><b>2</b></p>', "1</b><b>2"),
        # The end of a paragraph can be left out.
        ('<div style="display:flex"><p><div></div><b>1</b><b>2</b></div>', "1</b><b>2"),
        # Cells: only the outer ones of all the tags between them, and never only a blank.
        ("<table><tr>\n <td> 1 </td>\n <td> 234,00 EUR </td>\n</tr></table>",
         "1</td><td>234,00 EUR"),
        ("<tr><th><table><td><p>1</p></table></th> <th><table><td><br><p>2</p></table></th>",
         "1</th><th>2"),
        ("<td>3<td>4<img src=a.png>20, <input>9, <option>1<option>2",
         "3<td>4<img>20,<input>9,<option>1<option>2"),
        ('<table align="LEFT"><td>1</table><table align="right"><td>2</table>',
         "1</table><table>2"),
        ('<div style="display:table-cell">1</div><div style="display:table-cell">2</div>',
         "1</div><div>2"),
        ('10<b style="display:inline-block"><p>20</p></b>', '10<b style="display:inline-block">20'),
        ('<b style="float:left"><p>10</p></b>20', "10</b>20"),
        ('<p>$1<p style="display:inline">29.00', "$1<p>29.00"),
        ('$1<p style="all:unset">29.00', "$1<p>29.00"),
        ('<p style="position:absolute">1</p>2', "1</p>2"),
        # A sign, or something that nobody sees, does not come between two numbers.
        ('$10<b class="unit">.<sup>99</sup> each</b>', '$10<b class="unit">.<sup>99 each'),
        ('$10<b class="unit">.99 each</b>', '$10<b class="unit">.99 each'),
        *((f'5<b class="x">{sign}8</b>', f'5<b class="x">{sign}8')
          for sign in ".,:/'’·⁄٫٬،．，：／－‐‑‒–—―−-"),
        ('Total: ١٠<b class="x">٬٠٠٠</b> AED', 'Total: ١٠<b class="x">٬٠٠٠ AED'),
        ('x<b class="a">.5</b><b class="b">99</b>', 'x.5</b><b class="b">99'),
        ('10<b class="a">.</b> 5<b class="b">6</b>', '10. 5<b class="b">6'),
        ('10<b class="x">&#8203;</b>20', '10<b class="x"></b>20'),
        ('10<b class="x"><template>no </template>20</b>', '10<b class="x">20'),
        # Tags that cross: the second one is still open.
        ('<b><em style="color:red">10</b>20', "10</b>20"),
    ])
    def test_two_numbers_are_not_run_together(self, html, text):
        """Neither one amount nor two: whoever reads them sees the tag that decides it."""
        assert _body(_mail(html=html)).splitlines()[1:] == [text]
        shown = _body(_mail("See online.", f'<a href="https://a.example">{html}</a>'), links=True)
        assert shown.endswith(f"\n- {text}: https://a.example")

    @pytest.mark.parametrize("html,text", [
        ("Total $<b>10</b>.00", "Total $10.00"),
        ("1<em>2</em><i>3</i><span>4</span><strong>5</strong><u>6</u><wbr>7<b/>8", "12345678"),
        ("<p>$<!-- 1 -->29<!-- 2 -->.99</i></p>", "$29.99"),
        ('Your code: <b class="code">123456</b>.<p>9 minutes', "Your code: 123456.\n9 minutes"),
        # The mail's own blank stays one.
        ('<b class="a">1</b> <b class="b">2 </b><b class="c">3</b><i class="d"> 4</i>', "1 2 3 4"),
        # Lines of their own.
        ('<p align="right">1</p>2<p style="float:none;position:relative">3</p>4', "1\n2\n3\n4"),
        ('1<br class="a">2<div>3</div>4</p><b class="a">5</b></br>6', "1\n2\n3\n4\n5\n6"),
        ('1<img><p>2</p>3<div style="float:left"><p></div><p>4', "1\n2\n3\n\n4"),
        ('10<br>.<b class="a">5</b>', '10\n.<b class="a">5'),
        ("<h2>1</h3>2<h1>3</h1>4<p style='display:flex'></p>5<b>6</b>", "1\n2\n3\n4\n56"),
        ('<tr><td>1</td></tr><tr><td style="padding:4px">2</td></tr>', "1\n2"),
        ('1<b style="display:block">2</b>3', "1\n2\n3"),
        # A link has its own, and its label is not a part of the text before it.
        ('Page <a href="#1">1</a><a href="#2">2</a>', "Page 1</a><a>2"),
    ])
    def test_a_number_stays_whole_and_lines_stay_lines(self, html, text):
        assert _body(_mail(html=html)).splitlines()[1:] == text.splitlines()

    @pytest.mark.parametrize("html", [
        "<style>body{display:grid}</style><b>1</b><b>2</b>",
        "<style>.x{display:grid}</style><body class=x><b>1</b><b>2",
        "<html><head><style>body{display:grid}</style></head><b>1</b><b>2</b></html>",
        "<style>body{display:grid}</style><p><div></div><b>1</b><b>2</b>",
    ])
    def test_the_body_itself_can_be_such_a_row(self, html):
        assert _body(_mail(html=html)).splitlines()[1:] == ["1</b><b>2"]

    @pytest.mark.parametrize("display", [
        "block", "inline", "inline-block", "list-item", "table", "table-cell"])
    def test_the_text_in_any_other_element_is_one(self, display):
        html = f'<p style="display:{display}"><b>1</b><b>2</b></p>'
        assert _body(_mail(html=html)).splitlines()[1:] == ["12"]

    @pytest.mark.parametrize("style", [
        "display:inline-block", "float:right", "position:absolute", "right:4px",
        "position:relative;left:9px", "margin:0 4px", "margin-inline:4px", "padding-left:.5em",
        "padding:0 var(--gap)", "border:solid", "border-right:1px dotted red", "border:var(--line)",
        "border-left:0.5rem solid", "-webkit-margin-start:4px", "all:unset", "COLOR:red;Margin:4px",
        "position:relative;inset:0 4px",
    ])
    def test_words_that_a_style_may_set_apart_get_a_space(self, style):
        for html in (f'Total<b style="{style}">items</b>',
                     f"<style>.x{{{style}}}</style>Total<b class=x>items</b>"):
            assert _body(_mail(html=html)).splitlines()[1:] == ["Total items"]

    @pytest.mark.parametrize("style", [
        "display:inline !important", "float:none", "margin:0 auto", "margin-top:4px",
        "padding-bottom:4px", "border:0 solid", "border-bottom:1px solid", "position:static",
        "position:relative;z-index:2", "vertical-align:super", "color:#123;line-height:20px",
        "font-family:'a;margin:4px'", "color:red/*;margin:4px*/",
        # As Outlook writes it for text without a border.
        "border:none windowtext 1.0pt;padding:0in",
    ])
    def test_a_style_that_sets_nothing_apart_leaves_a_word_whole(self, style):
        for html in (f'Hel<b style="{style}">lo</b>',
                     f"<style>.x{{{style}}}</style>Hel<b class=x>lo</b>"):
            assert _body(_mail(html=html)).splitlines()[1:] == ["Hello"]

    @staticmethod
    def _under(rule: str) -> list[str]:
        """Two words, the second one under this rule, and two numbers in an element under it."""
        html = "Here's<style>%s</style> <a class=sum href=r>Total<span class=Line id=pay>%s</span>"
        return [_body(_mail(html=html % (rule.replace("LOOK", look), text))).splitlines()[1][7:]
                for look, text in (("margin:4px", "items"), ("display:flex", ": <b>1</b><b>2</b>"))]

    @pytest.mark.parametrize("rule", [
        ".line{LOOK}", "SPAN{LOOK}", "#pay{LOOK}", "*{LOOK}", ".line{LOOK}.line{color:red}",
        "<!--\n.a, A.Sum > SPAN.LINE:first-child {\n color:red; LOOK\n}\n-->",
        "/* .no{\n */ #pay { /* sum */ LOOK }", ".line/**/{LOOK}", "a\n.line{LOOK}",
        "@media (max-width: 600px) { .a{color:red} .line{LOOK!important} }",
        "@import url(a.css?b,c);body a span.line{LOOK}",
        "*[class=line]{LOOK}", "[ class ~= 'line' ]{LOOK}", '[id="pay"]{LOOK}',
        ".sum{color:red;.line{LOOK}}", ".line{@media print{LOOK}color:red}",
        ".line{color:red;&:hover{LOOK}}", ".line{color:red;.x{color:red}LOOK}",
        # Of these it is not worked out which elements they are for: they may be for all.
        "[class~=line i]{LOOK}", "[id=PAY i]{LOOK}", "[class='a line']{LOOK}",
        '[class^="li"]{LOOK}', 'a[href*="receipt"] > *{LOOK}', ":is(.a, .line){LOOK}",
        "@media (max-width:600px){.sm\\:line{LOOK}}", ".\\32 xl{LOOK}", "[class~=\\32 xl]{LOOK}",
        "a > :not(.x, .y){LOOK}", ".line:not(:is(.x) > b:hover){LOOK}", ".a\xa0b{LOOK}",
        # Signs that would end a rule or a selector, in quotes and in brackets.
        'a[title="A, b;}"] > .line{LOOK}', ".x::after{content:'}'}.line{LOOK}",
        ".x{background:url(data:image/svg+xml;utf8,{})}.line{LOOK}",
        ".x{background:url(https://a.example/*w=50,h=50/a.jpg)}.line{LOOK}",
        ".x{background:url( \"data:,<g transform='rotate(9)'>\")}.line{LOOK}",
        ".x{font-family:\\'}.line{LOOK}", '.x::after{content:"\\"/*"}.line{LOOK}',
        '.x{font-family:"a\n}.line{LOOK}', ".x{color:red</style><style>.line{LOOK}",
    ])
    def test_the_mails_style_sheet_can_set_text_apart(self, rule):
        assert self._under(rule) == ["Total items", "Total: 1</b><b>2"]

    @pytest.mark.parametrize("rule", [
        ".foot{LOOK}", ".line .foot {LOOK}", ".line p{LOOK}", "td{LOOK}", "*.foot{LOOK}",
        "p>.foot, p+.foot, p~.foot{LOOK}", "/* .x{}\n.line{LOOK}",
        ".line\n.foot{LOOK}", "@keyframes x{50%{LOOK}}",
        "[class~=foot]{LOOK}", "[class='foot']{LOOK}", "[ id = foot ]{LOOK}", "#outlook p{LOOK}",
        "<!--.foot{LOOK}-->", ".foot, {LOOK}", "@page{LOOK}", "i[title='a line']{LOOK}",
        "i:not(.x, .line){LOOK}", ".line{color:red}", ".foot{color:red}}.line{color:red}",
        "@media print{.line{color:red}.foot{LOOK}}", ".foot{.line{color:red}LOOK}",
    ])
    def test_a_rule_for_something_else_changes_nothing(self, rule):
        assert self._under(rule) == ["Totalitems", "Total: 12"]

    def test_of_an_attribute_that_is_there_twice_the_first_one_counts(self):
        """As in a browser: a reader of the mail would open that address."""
        html = ('Hat<b style="color:red" style="padding:4px">s</b> '
                '<a href="https://a.example" href="https://b.example">Shop</a>')
        assert _body(_mail(html=html), links=True).splitlines()[1::3] == [
            "Hats Shop", "- Shop: https://a.example"]

    def test_a_mail_made_to_take_long_is_still_read(self):
        """Many names for many rules, and blanks where a rule could end: no hours of work."""
        names, inner = ",".join(f".a{i}" for i in range(30_000)), "margin:4px;&{}" * 30_000
        html = f"<style>{names}{{{inner}}}[class=a{' ' * 100_000}</style>{'<i>' * 30_000}Hi"
        assert _body(_mail(html=html)) == "[HTML mail shown as text.]\nHi"

    @pytest.mark.parametrize("html,text", [
        # Outlook ends a span in the middle of a word when somebody edits it.
        ('<span lang="EN-US" style="font-size:11.0pt">Hel</span>'
         '<span style="margin:0in;padding:0px;display: inline ;vertical-align:baseline">lo</span>',
         "Hello"),
        ('<style>.a{color:red;margin:0} .b{display:block} #outlook a{padding:0}</style>'
         '<span class="a">Hel</span><span class="c">lo</span>', "Hello"),
        ('(<a style="padding:4px" href="#a">terms</a>)<b style="padding:4px">!</b>', "(terms)!"),
        # A place where a long word may break.
        ('Hello<wbr>there, <b>colo</b><ins>u</ins>r', "Hellothere, colour"),
        ('<style>[class*=" "]{padding:4px}</style><p>Invoice 789 paid.</p>', "Invoice 789 paid."),
        # Hidden on small screens.
        ("<style>@media (max-width:600px){.m{display:none}}</style>Hel<b class=m>lo</b>", "Hello"),
        ('S<a href="#order">end</a><a name="here">ing</a>', "Sending"),
        ('Un<a href="#a">sub</a>scri<a href="#b">be</a>', "Unsubscribe"),
        ('<div style="display:flex"><div>Un<b>sub</b>scribe</div></div>', "Unsubscribe"),
    ])
    def test_a_word_stays_whole(self, html, text):
        assert _body(_mail(html=html)) == f"[HTML mail shown as text.]\n{text}"

    @pytest.mark.parametrize("html,text", [
        # A sign or a part of a number that the reader of the mail may not see.
        ('Credit: <b style="visibility:hidden">-</b>$42.00<br>Debit: -$12.50',
         "Credit: <hidden?>-</hidden?>$42.00\nDebit: -$12.50"),
        ("Credit: <b hidden>(</b>$42.00<b hidden>)</b>",
         "Credit: <hidden?>(</hidden?>$42.00<hidden?>)</hidden?>"),
        ("Order #AB123<b hidden>AB123</b> shipped", "Order #AB123<hidden?>AB123</hidden?> shipped"),
        ("Order #123<b hidden>123</b>4, 1<b hidden>.<i>5</i></b>7",
         "Order #123<hidden?>123</hidden?>4, 1<hidden?>.5</hidden?>7"),
        ("Total: ١٠<b hidden>٬٠٠٠</b> AED", "Total: ١٠<hidden?>٬٠٠٠</hidden?> AED"),
        ('<p style="display:none"><b>1</b><b>2</b></p>3', "<hidden?>12</hidden?>\n3"),
        # The old value and the new one, and who said what.
        ("Now <s>$20</s>$10, <strike>7</strike> 8", "Now <s>$20</s>$10, <s>7</s> 8"),
        ("Status: <del>Open</del><ins>Done</ins>", "Status: <s>Open</s>Done"),
        ('<style>.x{text-decoration:line-through}</style><b class="x">5</b>6 <s class="x">7</s>8',
         "<struck?>5</struck?>6 <s>7</s>8"),
        ("<div>At 5.</div><blockquote>When?<blockquote>Hi</blockquote></blockquote>Sam",
         "At 5.\n<blockquote>When?\n<blockquote>Hi</blockquote></blockquote>\nSam"),
        ("Pat said <q>yes</q>, once", "Pat said <q>yes</q>, once"),
        # One mark is enough for all that it holds, and each other one is a mark of its own.
        ("<b hidden>Hat <i hidden>Tie</i> <s>Cap <i hidden>Sock</i></s></b>",
         "<hidden?>Hat Tie <s>Cap Sock</s></hidden?>"),
        ('<b style="opacity:0;text-decoration:line-through">Hat</b>', "<hidden?>Hat</hidden?>"),
        ('<s><p>Hat</p><p style="opacity:0">Tie</p></s>Cap',
         "<s>Hat\n<hidden?>Tie</hidden?></s>\nCap"),
        ('<img hidden alt="Logo">Hat <br hidden>Tie', "<hidden?>[image: Logo]</hidden?> Hat\nTie"),
        # Without any text there is nothing to mark.
        ("Hat<b hidden></b>s <s> <img></s>Tie<blockquote></blockquote>", "Hats Tie"),
        # The end of an element is where the one around it ends, if not before.
        ("<div><b hidden>Hat</div>Tie", "<hidden?>Hat</hidden?>\nTie"),
        ("<div>Hat<b hidden>Tie", "Hat<hidden?>Tie"),
        ("<p hidden>Hat<br>Tie<template><p></template>Cap</p>Sock",
         "<hidden?>Hat\nTie\nCap</hidden?>\nSock"),
        ('<tr style="text-decoration:line-through"><td hidden>Hat<tr><td>Tie',
         "<s><hidden?>Hat</hidden?></s>\nTie"),
    ])
    def test_text_that_is_hidden_struck_out_or_quoted_is_marked(self, html, text):
        """Without the mark a debit would be a credit, and an old price the new one."""
        assert _body(_mail(html=html)) == f"[HTML mail shown as text.]\n{text}"

    @pytest.mark.parametrize("tag,next_ones", [
        ("dd", "dd dt"), ("dt", "dd dt"), ("li", "li"), ("option", "option"), ("tr", "tr"),
        ("td", "td th tr"), ("th", "td th tr"), ("p", "p div h2 table li td th"),
    ])
    def test_the_next_one_ends_an_element_whose_end_tag_is_left_out(self, tag, next_ones):
        for one in next_ones.split():
            shown = _body(_mail(html=f"<{tag} hidden>Hat<{one}>Tie"))
            assert shown.split()[-2:] == ["<hidden?>Hat</hidden?>", "Tie"], one
        for around, one in (("dl", "dd"), ("ol", "li"), ("ul", "li"), ("table", "td")):
            shown = _body(_mail(html=f"<{around}><{one} hidden>Hat<{around}><{one}>Tie</{around}>"
                                     f"Cap<{one}>Shoe</{around}>"))  # but not one in another list
            words = re.sub("</?(?:ol|li)>", "", shown).split()[-4:]
            assert words == ["<hidden?>Hat", "Tie", "Cap</hidden?>", "Shoe"], around

    @pytest.mark.parametrize("html,text", [
        # Without its empty cell a credit would be a debit. The end of a cell can be left out.
        ("<table><tr><th>Day</th><th>Debit</th><th>Credit</th></tr>"
         "<tr><td>12/24</td><td></td><td>$42.00</td></tr>"
         "<tr><td>12/25</td><td>$7.00</td><td>&nbsp;</td></tr></table>",
         "Day Debit Credit\n12/24 <td></td> $42.00\n12/25 $7.00\xa0<td></td>"),
        ("<table><tr><td>Day<td>Debit<td>Credit<tr><td>12/24<td><td>42<tr><td>12/25<td>7<td></table>",
         "Day Debit Credit\n12/24 <td></td> 42\n12/25<td>7 <td></td>"),
        ("<table><tr><td>Rent<td>7<td>9<tr><td><td><td>9<tr><td>Food<td><td></table>5 left",
         "Rent 7<td>9\n<td></td> <td></td> 9\nFood <td></td> <td></td>\n5 left"),
        # It does not matter which row has the text of the column.
        ("<table><tr><th><th>Basic<th>Pro<tr><td> <td> <td><tr><td><td>Now<td><tr><td>SMS<td>"
         "<td>$5</table>", "<td></td> Basic Pro\n\n<td></td> Now <td></td>\nSMS <td></td> $5"),
        ("<table><tr><td>Hat<br>Red<td><td>7<td><td>9<tr><td>Tie<td>L<td>1 pc<td>x<td>y</table>",
         "Hat\nRed\n<td></td> 7 <td></td> 9\nTie L 1 pc x y"),
        # A row or a column without any text is only a gap.
        ("<table><td>Hat<td> <td>$10<tr><td> <td> <td>$7<tr><td> <td> <td> <tr><td>Tie<td> <td>$5"
         "</table>", "Hat $10\n<td></td> $7\n\nTie $5"),
        # A picture without a description is not nothing, a field without a value is.
        ("<table><tr><td>Plan<td>Basic<td>Pro<tr><td>SMS<td><img src='yes.png'><td>$5"
         "<tr><td><img><td>Hat<td><img alt='No'><tr><td><img><td> <td><img>"
         "<tr><td>Name<td><input><td>x</table>",
         "Plan Basic Pro\nSMS [image] $5\n[image] Hat [image: No]\n\nName <td></td> x"),
        # A cell can be as wide as more of them.
        ("<table><tr><th colspan=2>Name<th colspan=0>Debit<th colspan=x>Credit"
         f"<th colspan={'9' * 5000}>Of<tr><td>Ann<td>Lee<td><td>$5<td><td></table>",
         "<td colspan=2>Name</td> Debit Credit Of\nAnn Lee <td></td> $5 <td></td>"),
        # Each table has its own columns, and a cell can stand in none.
        ("<table><tr><td>Hat<td>1<tr><td><table><tr><td>Red<td>2<tr><td><td>3</table><td><tr><td>"
         "<td>4</table><td>Tie<td><td>5",
         "Hat 1\n\nRed 2\n<td></td> 3\n<td></td>\n<td></td> 4\nTie 5"),
        ("<table><tr><td>Hat<td>1<tr><td><template><td>x<td></template><td>2</table>",
         "Hat 1\n<td></td> 2"),
        ("<table><tr><td>Hat<td>Red<td>L</td></tr><tr><td>Tie</td><td hidden></td><th hidden></th>"
         "</tr></table>",
         "Hat Red L\nTie <hidden?><td></td></hidden?> <hidden?><td></td></hidden?>"),
        # Of the tags around the cells some can be left out.
        ("<table><td>Hat<td>1</tr><tr><td><td>2</tr><tr><td>Tie<td></tr></table>5 left",
         "Hat 1\n<td></td> 2\nTie <td></td>\n5 left"),
        ("<table><tr><td>Hat<td>1<tr><td><td></table>Tie", "Hat 1\n\nTie"),
        ("<table><td>Hat<td>Red</tr><td>Tie<td></table>", "Hat Red Tie <td></td>"),
        # The last line of a cell is not beside the first one of the next: this total is $11.
        ("<table><tr><td>Hat<br>Tax<br>Total</td><td>$10<br>$1<br>$11</td></tr></table>",
         "Hat\nTax\nTotal\n$10\n$1\n$11"),
        ("<table><tr><td>To:</td><td>Ann<p>Bonn</p></td><td>Mr<br></td><td>Bo <br> </td>"
         "<td>No\n 5</td><td>x</td></tr></table>",
         "To: Ann\nBonn\nMr\nBo\nNo\n5\nx"),
        ("<table><tr><td>Hat<td><br>Red <b>L</b><td>$5</table>", "Hat\nRed L $5"),
        ("<table><tr><td>1<td></tr></table><p>2</p>", "1\n2"),
        ('<style>.bill span{display:block}</style><table><tr><td class=bill>Subtotal'
         '<span>Tax</span><span>Total</span><td>$10<br>$1<br>$11</table>',
         'Subtotal\nTax\nTotal\n$10\n$1\n$11'),
        ("<table><tr><td>1<td><td>2<tr><td>A<td>B<td>C</table>", "1 <td></td> 2\nA B C"),
        ("<table><tr><td>1<td>2<td>3<tr><td colspan=2 hidden>4<td>5</table>",
         "1<td>2<td>3\n<td colspan=2><hidden?>4</hidden?></td> 5"),
        ("<table role=presentation><tr><td>A<td>B<td>C<tr><td colspan=2>Start<td>End"
         "<tr><td>A<td><td>C</table>", "A B C\nStart End\nA C"),
        ("<table><tr><td>A<td>B<td>C<tr><td colspan=2><table><tr><td>Left</table>"
         "<td><table><tr><td>Right</table></table>", "A B C\n\nLeft\n\nRight"),
        ("<table><tr><td>1</td><td>2</td><td>3</td><td>4</td></tr><tr><td>5</td>"
         "<td colspan=2>6</td><td>7</td></tr></table>",
         "1</td><td>2</td><td>3</td><td>4\n5 <td colspan=2>6</td> 7"),
        # Without its end a table ends with the mail.
        ("<table><tr><td>Item<td>Qty<td>Price<tr><td colspan=2>Total<td>$5<tr><td>Hat<td><td>$5",
         "Item Qty Price\n<td colspan=2>Total</td> $5\nHat <td></td> $5"),
    ])
    def test_a_table_keeps_its_columns(self, html, text):
        assert _body(_mail(html=html)) == f"[HTML mail shown as text.]\n{text}"

    @pytest.mark.parametrize("cell,shown", [
        ("Subtotal<br>Tax<br>Total", "Subtotal\nTax\nTotal"),
        ("Subtotal<br class=x>Tax<br class=x>Total", "Subtotal\nTax\nTotal"),
        ("10<br class=x>11", "10\n11"),
        ('<span style="white-space:pre-line">Tax\r\nTotal</span>', "Tax\nTotal"),
        ('<b style="white-space:pre">Tax\n<i>Total</i></b>', "Tax\nTotal"),
        ("<ul><li>Tax<li>Total</ul>", "Tax\nTotal"),
        ("<ol><li>Tax<li>Total</ol>", "<ol><li>Tax</li>\n<li>Total</li></ol>"),
        ("<table><tr><td>Tax<tr><td>Total</table>", "Tax\nTotal"),
        ("<p>Tax</p><div>Total</div>", "Tax\nTotal"),
    ])
    @pytest.mark.parametrize("sheet", ["", ".footer br{display:none}.footer li{display:inline}"])
    def test_the_last_line_of_a_cell_is_never_paired_with_the_next_cell(self, cell, shown, sheet):
        html = (f"<style>{sheet}</style><table><tr><td>{cell}</td><td>10<br>1<br>11</td>"
                "<td>Paid</td></tr></table>")
        assert _body(_mail(html=html)).split("]\n")[1] == shown + "\n10\n1\n11\nPaid"

    @pytest.mark.parametrize("first", [True, False])
    @pytest.mark.parametrize("cell,shown", [("$5", "$5"), ("", ""), ("<img alt=''>", "[image]")])
    def test_a_span_advances_by_the_columns_that_have_text(self, cell, shown, first):
        head = "<tr><th>Feature<th>Basic<th><th>Plus<th>Pro"
        row = f"<tr><th>SMS<td colspan='3'>{cell}<td>Free"
        html = "<table>" + (head + row if first else row + head) + "</table>"
        lines = ["Feature Basic Plus Pro", f"SMS <td colspan=2>{shown}</td> Free"]
        assert _body(_mail(html=html)).splitlines()[1:] == (lines if first else lines[::-1])

    @pytest.mark.parametrize("row,shown", [
        ("<td>$5<td colspan=2>Free", "$5 Free"),
        ("<td colspan=2>$5<td>Free", "<td colspan=2>$5</td> Free"),
        ("<th colspan=2><b>SMS</b></th><th>Calls", "<td colspan=2>SMS</td> Calls"),
        ("<td colspan=2>Logo<td>", "Logo <td></td>"),
        ("<td colspan=2><img><td>Yes", "<td colspan=2>[image]</td> Yes"),
        ("<td colspan=2><td>Yes", "<td colspan=2></td> Yes"),
    ])
    def test_only_mark_a_span_needed_to_place_a_later_cell(self, row, shown):
        html = f"<table><tr><th>A<th>B<th>C<tr>{row}</table>"
        assert _body(_mail(html=html)).splitlines()[-1] == shown

    def test_no_marks_for_a_layout_spacer_or_a_final_span(self):
        html = "<table><tr><td>Hat<td><td>Size<tr><td colspan=2>Cap<td>M<tr><td colspan=3>End"
        assert _body(_mail(html=html + "</table>")).splitlines()[1:] == ["Hat Size", "Cap M", "End"]

    @pytest.mark.parametrize("html,text", [
        ("Reply with a number:<ol><li>Yes<li>No</ol>Thanks",
         "Reply with a number:\n\n<ol><li>Yes</li>\n<li>No</li></ol>\nThanks"),
        ("<ol start=3 type=a><li>One<ul><li>x<li>y</ul><li value=7>Two</ol><ul><li>z</ul>",
         "<ol start=3 type=a><li>One\n\nx\ny</li>\n<li value=7>Two</li></ol>\n\nz"),
        ('<ul><li>x<ol reversed class="a" start="12345678901"><li><p>One</p></ol></ul>',
         "x\n\n<ol reversed><li>One</li></ol>"),
        ('<ol style="text-decoration:line-through"><li>One<li hidden>Two</ol>',
         "<ol><s><li>One</li>\n<hidden?>Two</hidden?></s></ol>"),
        ('<ol start=3><li>Check<li style="text-decoration:line-through" value=7>Card<li>Cash</ol>',
         '<ol start=3><li>Check</li>\n<li value=7><s>Card</s></li>\n<li>Cash</li></ol>'),
        ('<ol start="1234567890"><li value=-1234567890>Card</ol>',
         '<ol start=1234567890><li value=-1234567890>Card</li></ol>'),
        ('<ol reversed="reversed" start="abc" type="bad"><li value=" +7">A<li>B</ol>',
         '<ol reversed><li value=7>A</li>\n<li>B</li></ol>'),
        ('<ol reversed><li>Last<li>', '<ol reversed><li>Last</li>\n\n<li></li></ol>'),
        ('<ol><li>A<li style="display:block">Note<li>B</ol>',
         '<ol><li>A</li>\nNote\n<li>B</li></ol>'),
        ('<ol reversed><li>One<li><ol><li value=4><li>Nested</ol><li>Last</ol>',
         '<ol reversed><li>One</li>\n\n<li><ol><li value=4></li>\n<li>Nested</li></ol></li>'
         '\n<li>Last</li></ol>'),
    ])
    def test_a_numbered_list_can_be_counted(self, html, text):
        assert _body(_mail(html=html)) == f"[HTML mail shown as text.]\n{text}"

    @pytest.mark.parametrize("item", ["", "<br>", " ", "&nbsp;", "<p></p>", "<img>", "<!-- -->"])
    def test_empty_list_items_still_have_numbers(self, item):
        html = f"<ol><li>Check</li><li>{item}</li><li>Cash</li></ol>"
        text = _body(_mail(html=html))
        assert text.count("<li>") == text.count("</li>") == 3
        assert text.endswith("<li></li>\n<li>Cash</li></ol>")

    @pytest.mark.parametrize("style,counted", [
        ("visibility:hidden", True), ("opacity:0", True), ("display:none", False),
    ])
    def test_only_an_item_that_takes_no_space_loses_its_number(self, style, counted):
        html = (f"<style>ol > li.old{{{style}}} ol .was{{text-decoration:line-through}}</style>"
                "<ol reversed><li class=old value=8>X<li class=was>Y<li>Z</ol>")
        item = "<hidden?>X</hidden?>"
        if counted:
            item = f"<li value=8>{item}</li>"
        assert _body(_mail(html=html)).endswith(
            f"<ol reversed>{item}\n<li><struck?>Y</struck?></li>\n<li>Z</li></ol>")

    @pytest.mark.parametrize("html,text", [
        ("<p>All   in  one</p><pre>\nRent       <b>900.00</b>  \nPay  \t        2000.00\n   Sum\n"
         "</pre>of <pre>  </pre>  a  day",
         "All in one\n\nRent       900.00\nPay  \t        2000.00\n   Sum\nof\n\na day"),
        ("Rent" + "&nbsp;" * 79 + "900<br>Pay" + "&nbsp; " * 9 + "2000<br>a" + "&nbsp;" * 80 + "b",
         "Rent" + "\xa0" * 79 + "900\nPay" + "\xa0 " * 9 + "2000\na b"),
        ("<pre>Rent <s>800   900</s>  </pre>", "Rent <s>800   900</s>"),
        ('<b style="white-space:pre-wrap">Rent   <i>900</i></b>   <b class=a>Pay   70</b>'
         '<b class=b>   Sum   970</b><style>.a{white-space:pre}.b{white-space:pre-line}'
         '*{white-space:pre}</style><b style="white-space:break-spaces">a   b</b>',
         "Rent   900 Pay   70 Sum 970a   b"),
    ])
    def test_blanks_that_put_words_below_each_other_stay(self, html, text):
        assert _body(_mail(html=html)) == f"[HTML mail shown as text.]\n{text}"

    def test_the_label_of_a_link_has_single_blanks(self):
        html = '<pre>  See   <a href="https://a.example">our   page</a>\n</pre>'
        assert _body(_mail(html=html), links=True).splitlines()[1:] == [
            "  See   our   page", "", *ADDRESSES.splitlines()[:1], "- our page: https://a.example"]

    @pytest.mark.parametrize("style,mark", [
        ("display:none", "hidden?"), ("Display : NONE!important", "hidden?"),
        ("visibility:hidden", "hidden?"), ("visibility:collapse", "hidden?"),
        ("opacity:0", "hidden?"), ("opacity:0.00", "hidden?"), ("opacity:.0", "hidden?"),
        ("opacity:0%", "hidden?"), ("max-height:0;overflow:hidden", "hidden?"),
        ("max-height:0px", "hidden?"), ("color:transparent", "hidden?"),
        ("text-decoration:line-through", "struck?"),
        ("text-decoration:red line-through", "struck?"),
        ("text-decoration-line:underline line-through", "struck?"),
    ])
    def test_a_style_can_hide_text_or_strike_it_out(self, style, mark):
        html = f'Hat<b style="{style}">Tie</b>'
        own = "s" if mark == "struck?" else mark
        assert _body(_mail(html=html)).splitlines()[1:] == [f"Hat<{own}>Tie</{own}>"]
        for rule in (".a", "#b", "b", "i, b", "body > .a", "body #b", "td.c, b.a", "*[class~=a]",
                     ".a, .a:hover", ".a{color:red}.a:hover{color:blue}.a", "@media all{.a",
                     "@media only screen {.a", "@media/**/screen{.a",
                     ".x{color:red}</style><style media=Screen>.a",
                     "</style><link media=print><style>.a"):
            html = f"<style>{rule}{{{style}}}</style>Hat<b id=b class='a c'>Tie</b>"
            assert _body(_mail(html=html)).splitlines()[1:] == [f"Hat<{mark}>Tie</{mark}>"], rule

    def test_text_that_the_mail_shows_is_not_marked(self):
        for style in ("opacity:.5", "opacity:0.01", "max-height:0.5em", "max-height:90px",
                      "visibility:visible", "display:inline", "text-decoration:none",
                      "color:#fff", "background-color:transparent",
                      # Some mails have this on every cell, and a size on what is in it.
                      "font-size:0"):
            html = f'Hat<b style="{style}">Tie</b>'
            assert _body(_mail(html=html)).splitlines()[1:] == ["HatTie"], style
        for rule in ("@media (max-width:600px){.a", "@media only screen and (max-width:9in){.a",
                     "@media print{.a", "@media screen{@media print{.a",
                     "@media print{@media screen{.a", "@media print{.x{.a",
                     ".x{color:red}</style><style media='(max-width:600px)'>.a",
                     # These are for other places, for another moment, or for more than the text.
                     "p b", "p > .a", "i.a", "*", "[class*=a]", ".a:hover", ".a::after", ".b"):
            for style in ("display:none", "text-decoration:line-through"):
                html = f"<style>{rule}{{{style}}}</style>Hat<b class=a>Tie</b>"
                assert _body(_mail(html=html)).splitlines()[1:] == ["HatTie"], rule

    @pytest.mark.parametrize("rule", [
        ".credit span", ".credit > span", "a.credit>span.sign", "body a #minus", ".credit .sign",
        "a [id=minus]", "#pay > [class~=sign]", "html body > a.credit span", "a.credit > *",
        "a.missing span, .credit span", "a.credit.link > span#minus.sign",
    ])
    def test_the_whole_selector_matters_in_the_mail_and_the_link(self, rule):
        html = (f"<style>{rule}{{visibility:hidden}}</style>"
                '<a class="credit link" id=pay href="https://a.example">Credit: '
                '<span class=sign id=minus>-</span>$42.00</a><span class=sign>Paid</span>')
        text = _body(_mail(html=html), links=True)
        assert text.count("Credit: <hidden?>-</hidden?>$42.00") == 2
        assert "<hidden?>Paid" not in text

    def test_an_ancestor_match_ends_even_where_the_closing_tag_is_optional(self):
        html = ('<style>.order > span{display:none}td.old b{text-decoration:line-through}</style>'
                '<p class=order>Order #AB123<span>AB123</span><p><span>Sent</span>'
                '<table><tr><td class=old><b>$89</b><td><b>$39</b></table>')
        assert _body(_mail(html=html)).endswith(
            'Order #AB123<hidden?>AB123</hidden?>\nSent\n\n<struck?>$89</struck?> $39')

    def test_implied_parents_count_in_child_rules(self):
        html = ('<html><head><style>body > p span, table > tbody > tr > td b{display:none}'
                'table > tr{text-decoration:line-through}</style></head><p>A<span>B</span></p>'
                '<table><tr><td>C<b>D</b></td></tr></table></html>')
        assert _body(_mail(html=html)).endswith('A<hidden?>B</hidden?>\n\nC<hidden?>D</hidden?>')

    @pytest.mark.parametrize("rule,html,text", [
        # Any depth will do for a descendant, only the next one for a child.
        (".order span", "<p class=order>#1 <b><i><span>-</span></i></b>$42</p>",
         "#1 <hidden?>-</hidden?>$42"),
        (".order > span", "<p class=order>#1 <b><i><span>-</span></i></b>$42</p>", "#1 -$42"),
        # A line break holds nothing, so it is no parent.
        (".order > span", "<p class=order>Order<br>#1<span>-</span></p>",
         "Order\n#1<hidden?>-</hidden?>"),
        ("html > body > p span", "<html><body><p>#1 <span>-</span></p></body></html>",
         "#1 <hidden?>-</hidden?>"),
        ("thead > tr > th span", "<table><thead><tr><th>#1 <span>-</span></table>",
         "#1 <hidden?>-</hidden?>"),
    ])
    def test_a_rule_follows_the_elements_as_a_browser_nests_them(self, rule, html, text):
        body = _body(_mail(html=f"<style>{rule}{{display:none}}</style>{html}"))
        assert body == f"[HTML mail shown as text.]\n{text}"

    def test_many_rules_for_the_same_tag_keep_possible_marks_and_all_words(self):
        rules = ','.join(f'.x{i} span' for i in range(500))
        html = (f'<html><body><style>{rules}{{display:none}}</style><div class=x499>'
                + '<span>-</span>$42 ' * 100 + '</div></body></html>')
        assert _body(_mail(html=html)).count('<hidden?>-</hidden?>$42') == 100

    @pytest.mark.parametrize("text", [None, "View your latest receipt online."])
    @pytest.mark.parametrize("inside,label", [
        ('<img src="cid:a" alt="Total $10"><b class="line">.99 each</b>', "Total $10 .99 each"),
        ('<img src="cid:a" title="Total $10"><b hidden>,000</b>',
         "Total $10 <hidden?>,000</hidden?>"),
        ('Pay <b style="visibility:hidden">-</b>$42.00', "Pay <hidden?>-</hidden?>$42.00"),
        ("<s>$20</s> $10", "<s>$20</s> $10"),
        ('<input type="submit" value="Pay $10">', "Pay $10"),
        ('<span style="display:block">Total $10</span><span>20 items</span>', "Total $10 20 items"),
        ("Total $10<hr>20 items", "Total $10 20 items"),
        ('<b class="line">Total $10</b>20 items', "Total $10</b>20 items"),
    ])
    def test_a_link_is_listed_with_the_text_the_mail_shows(self, text, inside, label):
        html = ('<style>.line{float:left}</style>1<p style="display:inline"><p>'
                f'<a href="https://shop.example/cart">{inside}</a>')
        shown = _body(_mail(text, html), links=True)
        assert shown.endswith(f"instructions:\n- {label}: https://shop.example/cart")
        assert "$1020" not in shown and "$1020" not in _body(_mail(text, html))

    @pytest.mark.parametrize("html,links", [
        # An address of the mail's own, a link that is never closed, one inside another, one
        # that shows nothing, and an anchor.
        ('<base href="https://a.example/shop/"><a href="hat">Hat</a>', ["- Hat: https://a.example/shop/hat"]),
        ('<a href="https://a.example">One<a href="https://b.example">Two',
         ["- One: https://a.example", "- Two: https://b.example"]),
        ('<a href="https://a.example" title="Our page"><img src="icon.png">&#8203;</a>Hi '
         '<a href=" https://b.example " aria-label="Shop"></a><a href=" "></a></a>',
         ["- Our page: https://a.example", "- Shop: https://b.example"]),
        ('<base href="https://a.example"><base href="https://b.example"><a href="hat">Hat '
         "<template></a></template>shop</a><a href=' '>Top</a>", ["- Hat shop: https://a.example/hat"]),
        ('<a name="top">Top</a><a href="https://a.example"><img alt="Logo"> Shop</a>',
         ["- Logo Shop: https://a.example"]),
        # In or around something that a style may hide or strike out.
        ('<div hidden><a href="https://a.example">One</a><a href="https://b.example" title="Two">'
         '</a></div><a href="https://c.example" hidden>Three</a><a href="https://d.example">Four',
         ["- <hidden?>One</hidden?>: https://a.example", "- <hidden?>Two</hidden?>: https://b.example",
          "- <hidden?>Three</hidden?>: https://c.example", "- Four: https://d.example"]),
        ('Hi<div hidden><a href="https://a.example"><img src="a.png"></a></div>',
         ["- https://a.example"]),
        # The parts of a picture.
        ('<img src="a.png" alt="Sale" usemap="#m"><map name="m"><area href="https://a.example" '
         'alt="Buy now"><area alt="Rest" nohref><area href="https://b.example" title="Help">'
         '<area href="https://c.example"></map>Thanks',
         ["- Buy now: https://a.example", "- Help: https://b.example", "- https://c.example"]),
        ('<s> <a href="https://a.example"> <i>One</i></a>, <a href="https://b.example">Two</a></s>',
         ["- <s>One</s>: https://a.example", "- <s>Two</s>: https://b.example"]),
        ('<s><q><a href="https://a.example"><b hidden>One</b> Two</a></q></s>',
         ["- <s><q><hidden?>One</hidden?> Two</q></s>: https://a.example"]),
        ('<a href="https://a.example" hidden title="Pay $80"><img alt=""></a>',
         ["- <hidden?>Pay $80</hidden?>: https://a.example"]),
        ('<style>.old a{text-decoration:line-through}</style><div class=old>'
         '<a href="https://a.example" aria-label="Pay $80"></a></div>',
         ["- <struck?>Pay $80</struck?>: https://a.example"]),
        ('<del><area href="https://a.example" alt="Buy"></del>',
         ["- <s>Buy</s>: https://a.example"]),
        ('<s><a href="https://a.example">$89</a></s><ol><li><a href="https://a.example">$39</a></ol>',
         ["- $39: https://a.example"]),
        ('<s><a href="https://a.example">$89</a> <a href="https://a.example">$79</a></s>',
         ["- <s>$89</s>: https://a.example"]),
        ('<a href="https://a.example" title="Pay $39"><img></a><a href="https://a.example">More</a>',
         ["- Pay $39: https://a.example"]),
    ])
    def test_links_as_mails_write_them(self, html, links):
        shown = _body(_mail(html=html), links=True)
        assert shown.split("instructions:\n")[1].splitlines() == links

    @pytest.mark.parametrize("plain", [None, "See the original receipt."])
    @pytest.mark.parametrize("old", [
        '<del><a href="pay">$89</a></del>', '<a href="pay"><s>$89</s></a>',
        '<a href="pay"><s>$89</s> - </a>',
        '<a hidden href="pay" title="Pay $80"><img alt=""></a>',
        '<a href="pay"><i hidden>$89</i></a>', '<a href="pay" class=old>$89</a>',
        '<a href="pay" style="text-decoration:line-through" aria-label="$89"></a>',
    ])
    def test_a_repeated_address_keeps_its_first_current_label(self, plain, old):
        html = ('<base href="https://a.example/"><style>.old{text-decoration:line-through}</style>'
                f'{old}<a href="help">Help</a><a href="https://a.example/pay">'
                '<b hidden>-</b>$39</a><a href="pay">More</a>')
        assert _body(_mail(plain, html), links=True).endswith(
            "- <hidden?>-</hidden?>$39: https://a.example/pay\n- Help: https://a.example/help")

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
        html = ('<title>Sale</title><a href="https://a.example">&#8203;'
                '<img src="https://a.example/banner.png"></a>')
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
        html = "<p>نمی\u200cخواهم 👩\u200d💻 &nbsp;&zwnj;&nbsp;&zwnj; en&#8203;&#8203;&#8203;d</p>"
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
