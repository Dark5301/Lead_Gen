"""LG-016 B2: homepage HTML to text and links, and the homepage as evidence."""

import time

import pytest

from leadgen.clients.probe import ProbeResult
from leadgen.config.settings import ResearchConfig
from leadgen.services.research import read_homepage
from leadgen.utils.html_text import read_html
from leadgen.utils.parking import PARKING_CHECK_BYTES

_URL = "https://www.acme.com/en/index.html"


def _links(html: str, url: str = _URL) -> list[tuple[str, str]]:
    return [(link.url, link.label) for link in read_html(html, url).links]


def test_text_drops_code_and_decodes_entities() -> None:
    page = read_html(
        """<!doctype html><html><head><title>Acme &amp; Sons</title>
        <style>p{color:red}</style><meta name="description" content="hidden">
        </head><body><script>var a = "<p>no</p>";</script>
        <h1>Bolts&nbsp;&amp;   nuts</h1><p>Fax your
        purchase order.</p><noscript>Enable JS</noscript>
        <svg><title>Icon</title><text>vector</text></svg>
        <template><p>later</p></template><ul><li>One</li><li>Two</li></ul>
        <table><tr><td>A</td><td>B</td></tr></table></body></html>""",
        _URL,
    )

    assert page.title == "Acme & Sons"
    assert page.text.split("\n") == [
        "Bolts & nuts",
        "Fax your purchase order.",
        "One",
        "Two",
        "A B",
    ]


@pytest.mark.parametrize(
    "html",
    [
        "<head><title>T</title><meta charset=utf-8><div>Visible</div>",
        "<head><noscript><img src=x><body><p>Visible</p>",
        "<body><noscript><p>Visible</p>",
        "<body><svg><path><div>Visible</div>",
        "<body><template><template><p>Visible</p>",
        "<p>Visible</p><script>var cut = '<p>",
        "Visible",
    ],
)
def test_broken_markup_does_not_swallow_the_page(html: str) -> None:
    assert "Visible" in read_html(html, _URL).text


def test_one_unclosed_element_does_not_reveal_the_closed_ones() -> None:
    html = "<svg><text>icon</text></svg><noscript>no js</noscript><svg><p>Shown</p>"

    assert read_html(html, _URL).text == "Shown"


def test_links_are_resolved_against_the_page_that_served_them() -> None:
    html = """<a href="quote">Quote</a><a href="/terms#top">Terms</a>
    <a href="//shop.acme.com/x">Shop</a><a href="https://other.com/">Other</a>"""

    assert _links(html) == [
        ("https://www.acme.com/en/quote", "Quote"),
        ("https://www.acme.com/terms", "Terms"),
        ("https://shop.acme.com/x", "Shop"),
        ("https://other.com/", "Other"),
    ]


def test_a_base_element_moves_relative_links() -> None:
    html = '<head><base href="/shop/"></head><a href="rfq">RFQ</a>'
    assert _links(html) == [("https://www.acme.com/shop/rfq", "RFQ")]


@pytest.mark.parametrize(
    "href",
    [
        "mailto:a@acme.com",
        "tel:+1330",
        "javascript:void(0)",
        "JavaScript:go()",
        "#quote",
        "ftp://acme.com/x",
        "data:text/html,hi",
        "",
        "http://[bad",
    ],
)
def test_links_that_are_not_pages_are_dropped(href: str) -> None:
    assert _links(f'<a href="{href}">x</a>') == []


@pytest.mark.parametrize(
    ("anchor", "label"),
    [
        ('<a href="/q" title="T">Text</a>', "Text"),
        ('<a href="/q" title="T" aria-label="A"><img alt="I"></a>', "T"),
        ('<a href="/q" aria-label="A"><img alt="I"></a>', "A"),
        ('<a href="/q"><img alt=" I &amp; J "></a>', "I & J"),
        ('<a href="/q"><svg><title>icon</title></svg></a>', ""),
        ('<a href="/q"><div>Request</div><div>a  quote</div></a>', "Request a quote"),
    ],
)
def test_label_fallbacks(anchor: str, label: str) -> None:
    assert _links(anchor) == [("https://www.acme.com/q", label)]


def test_duplicates_are_removed_and_keep_the_useful_label() -> None:
    html = """<a href="/q"></a><a href="http://acme.com/q/#form">Quote</a>
    <a href="/q?utm_source=nav">Again</a>"""

    assert _links(html) == [("https://www.acme.com/q", "Quote")]


def test_an_unclosed_anchor_ends_at_the_next_one() -> None:
    html = '<a href="/a">A<a href="/b">B</a>'
    assert [label for _, label in _links(html)] == ["A", "B"]


@pytest.mark.parametrize(
    "unit", ["<svg>", "<a href=x>", "<!--", "<", "<a ", "&#", "<![CDATA[", "<div/>"]
)
def test_a_hostile_megabyte_is_read_in_reasonable_time(unit: str) -> None:
    html = unit * (1_048_576 // len(unit))
    started = time.perf_counter()

    read_html(html, _URL)

    assert time.perf_counter() - started < 20


def _probe(
    body: str = "<title>Acme</title><p>We sell bolts.</p><a href='/rfq'>RFQ</a>",
    *,
    status: int | None = 200,
    url: str | None = _URL,
) -> ProbeResult:
    return ProbeResult(
        kind="ok",
        final_domain=None,
        status_code=status,
        body=body,
        hops=0,
        final_url=url,
    )


async def test_the_homepage_becomes_a_document() -> None:
    homepage = await read_homepage(_probe(url=_URL + "#top"))

    assert homepage is not None
    assert str(homepage.document.url) == _URL
    assert homepage.document.title == "Acme"
    assert homepage.document.text == "We sell bolts.\nRFQ"
    assert [link.url for link in homepage.links] == ["https://www.acme.com/rfq"]


@pytest.mark.parametrize("status", [301, 403, 404, 500, None])
async def test_an_error_page_is_never_evidence(status: int | None) -> None:
    assert await read_homepage(_probe(status=status)) is None


async def test_no_usable_homepage() -> None:
    unreachable = ProbeResult(
        kind="unreachable", final_domain=None, status_code=None, body="", hops=0
    )
    assert await read_homepage(None) is None
    assert await read_homepage(unreachable) is None
    assert await read_homepage(_probe("<script>app()</script>")) is None
    assert await read_homepage(_probe(url=None)) is None


def test_page_text_stays_out_of_reprs() -> None:
    page = read_html("<title>SECRET</title><a href='/x'>SECRET</a>", _URL)
    assert "SECRET" not in repr(page)
    assert "SECRET" not in repr(page.links)


def test_the_probe_always_reads_enough_for_the_parked_check() -> None:
    field = ResearchConfig.model_fields["probe_body_max_bytes"]
    assert ResearchConfig().probe_body_max_bytes == 1_048_576
    assert any(getattr(m, "ge", None) == PARKING_CHECK_BYTES for m in field.metadata)
