"""LG-016 B3: choosing the pages to read."""

import pytest

from leadgen.domain.research import PAGE_TYPES
from leadgen.domain.schemas import MAX_SOURCE_URL_CHARS
from leadgen.utils.html_text import Link
from leadgen.utils.page_picker import PickedPage, pick_pages

_HOME = "https://acme.com/"


def _pick(*links: tuple[str, str], max_pages: int = 5) -> list[tuple[str, str]]:
    """(type, url) of each picked page; a bare path is on acme.com."""
    picked = pick_pages(
        [
            Link(url if "://" in url else f"https://acme.com{url}", label)
            for url, label in links
        ],
        domain="acme.com",
        max_pages=max_pages,
        homepage_url=_HOME,
    )
    return [(p.type, p.url.removeprefix("https://acme.com")) for p in picked]


@pytest.mark.parametrize(
    ("url", "label", "kind"),
    [
        ("/x1", "Request a Quote", "quote"),
        ("/rfq", "", "quote"),
        ("/x1", "How to Order", "ordering"),
        ("/terms-of-sale", "", "ordering"),
        ("/shipping-info", "", "ordering"),
        ("/docs/credit-app.pdf", "", "credit"),
        ("/x1", "Open an Account", "credit"),
        ("/x1", "We're Hiring!", "careers"),
        ("/x1", "We\u2019re hiring", "careers"),
        ("/employment.html", "", "careers"),
        ("/contact-us.php", "", "contact"),
        ("/x1", "Who We Are", "about"),
        ("/our_history", "", "about"),
        ("/x1", "EDI", "integration"),
        ("/punch-out", "", "integration"),
        ("/AboutUs.aspx", "", "about"),
        ("/RequestAQuote", "", "quote"),
        ("/requestaquote", "", "quote"),
    ],
)
def test_types_are_found_by_label_or_path(url: str, label: str, kind: str) -> None:
    assert _pick((url, label)) == [(kind, url)]


def test_one_page_per_type_in_order_of_priority() -> None:
    links = [
        ("/api", "API"),
        ("/about", "About"),
        ("/contact", "Contact"),
        ("/careers", "Careers"),
        ("/credit-application", "Credit application"),
        ("/ordering", "Ordering"),
        ("/quote", "Get a quote"),
        ("/quote-2", "Quote"),
    ]

    assert [kind for kind, _ in _pick(*links)] == list(PAGE_TYPES[:5])
    assert [kind for kind, _ in _pick(*links, max_pages=7)] == list(PAGE_TYPES)
    assert [kind for kind, _ in _pick(*links, max_pages=2)] == ["quote", "ordering"]


@pytest.mark.parametrize(
    ("links", "best"),
    [
        # The more telling phrase, then label over path, then the shorter path.
        ([("/a", "Quote"), ("/b", "Request a Quote")], "/b"),
        ([("/contact", ""), ("/reach", "Contact")], "/reach"),
        ([("/us/ohio/contact", ""), ("/contact", "")], "/contact"),
        ([("/one", "Contact"), ("/two", "Contact")], "/one"),
        # A page merely filed under "about-us" comes after the about page itself.
        ([("/about-us/relief", ""), ("/company", "")], "/company"),
    ],
)
def test_the_best_link_of_a_type_wins(links: list[tuple[str, str]], best: str) -> None:
    assert [url for _, url in _pick(*links)] == [best]


def test_a_page_is_used_for_one_type_only() -> None:
    assert _pick(("/x", "Request a quote or contact us")) == [("quote", "/x")]


@pytest.mark.parametrize(
    ("url", "label"),
    [
        ("/login", "Open an account"),
        ("/my-account/forms", ""),
        ("/account", "New account"),
        ("/cart", "Quote cart"),
        ("/wishlist", ""),
        ("/blog/how-to-order", "How to order"),
        ("/news/careers", "Careers"),
        ("/company-news", "Company news"),
        ("/privacy-policy", "Company privacy"),
        ("/cookie-terms", ""),
        ("/sitemap", "Company sitemap"),
        ("/terms-of-use", "Terms"),
        ("/legal", "Terms of Service"),
        ("/order-status", "Ordering"),
        ("/x", "Order history and shipping"),
        ("/about.jpg", "About"),
        ("/media/company.mp4", "Our company"),
        ("/products/contact-cleaner", "Contact Cleaner"),
        ("/collections/shipping-labels", "Shipping Labels"),
        ("/", "About"),
        ("/index", "Nothing to see"),
        ("/a", "Read how our company changed the way that people think about parts"),
    ],
)
def test_junk_and_unrelated_links_are_never_picked(url: str, label: str) -> None:
    assert _pick((url, label)) == []


def test_pdfs_are_kept() -> None:
    assert _pick(("/files/credit-application.pdf", "Download")) == [
        ("credit", "/files/credit-application.pdf")
    ]


def test_www_subdomain_and_duplicate_links() -> None:
    assert _pick(
        ("https://www.acme.com/", "Contact"),
        ("https://shop.acme.com/contact", "Contact"),
    ) == [("contact", "https://shop.acme.com/contact")]


def test_only_a_labelled_careers_page_may_be_external() -> None:
    hosted = "https://acme.applytojob.com/apply"

    assert _pick((hosted, "Careers")) == [("careers", hosted)]
    assert _pick(("https://jobs.example.net/careers", "")) == []
    assert _pick(("https://other.example.net/rfq", "Request a quote")) == []
    # A page of the company's own comes first, even with a weaker match.
    assert _pick((hosted, "Careers"), ("/employment", "")) == [
        ("careers", "/employment")
    ]


def test_a_platform_is_not_a_careers_page() -> None:
    assert _pick(("https://www.linkedin.com/company/acme/jobs", "Careers")) == []


def test_a_url_too_long_to_store_is_skipped() -> None:
    assert _pick(("/contact?" + "x" * MAX_SOURCE_URL_CHARS, "Contact")) == []


def test_a_second_round_only_fills_the_missing_types() -> None:
    first = (PickedPage("contact", "https://acme.com/contact", "Contact"),)
    mapped = [
        Link(f"https://acme.com{path}", "")
        for path in ("/contact-us", "/request-a-quote", "/about")
    ]

    picked = pick_pages(mapped, domain="acme.com", max_pages=2, already=first)

    assert [(p.type, p.url) for p in picked] == [
        ("quote", "https://acme.com/request-a-quote"),
        ("contact", "https://acme.com/contact"),
    ]


def test_the_label_stays_out_of_the_repr() -> None:
    assert "SECRET" not in repr(PickedPage("about", "https://acme.com/about", "SECRET"))
