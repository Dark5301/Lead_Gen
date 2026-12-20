"""LG-016 B4: trimming, the gap marker and quotes that cross a gap."""

import random

import pytest
from pydantic import HttpUrl, ValidationError

from leadgen.agents.deps import evidence_documents
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import ResearchConfig
from leadgen.utils.text import GAP_MARKER, has_gap_marker, quote_in_context
from leadgen.utils.trim import strip_gap_markers, trim_pages


def _trim(
    *texts: str,
    own: list[bool] | None = None,
    head: int = 200,
    window: int = 100,
    limit: int = 1000,
) -> list[str]:
    return trim_pages(
        texts,
        [True] * len(texts) if own is None else own,
        head_chars=head,
        window_chars=window,
        max_chars=limit,
    )


def _filler(words: int, tag: str = "w") -> str:
    return " ".join(f"{tag}{n}" for n in range(words))


def _parts(text: str) -> list[str]:
    return [part.strip("\n") for part in text.split(GAP_MARKER) if part.strip()]


# --- the marker -----------------------------------------------------------------------


@pytest.mark.parametrize("marker", ["[…]", "[...]", "[ … ]", "[....]", "[[…]]"])
def test_a_marker_of_the_page_itself_is_disarmed(marker: str) -> None:
    cleaned = strip_gap_markers(f"Fax orders {marker} to us")

    assert not has_gap_marker(cleaned)
    assert "…" in cleaned
    # What the page left out stays left out: the two halves are not joined.
    assert not quote_in_context("fax orders to us", cleaned.casefold())


def test_markers_are_stripped_from_short_pages_too() -> None:
    assert _trim("One […] two") == ["One … two"]


def test_a_quote_with_the_marker_is_never_in_context() -> None:
    context = "we take orders [...] by fax"

    assert quote_in_context("we take orders", context)
    for quote in ("take orders […] by fax", "take orders [...] by fax", "by fax […]"):
        assert has_gap_marker(quote)
        assert not quote_in_context(quote, context)


# --- boilerplate ----------------------------------------------------------------------

_MENU = "Products\nBrands\nCall 555-0100"


def test_repeated_lines_stay_on_the_first_page_only() -> None:
    home, about, contact = _trim(
        f"{_MENU}\nWelcome",
        f"{_MENU}\nFounded in 1950\nCopyright Acme",
        f"{_MENU}\nVisit our counter\nCopyright Acme",
    )

    assert home == f"{_MENU}\nWelcome"
    assert about == f"{GAP_MARKER}\nFounded in 1950\nCopyright Acme"
    assert contact == f"{GAP_MARKER}\nVisit our counter\n{GAP_MARKER}"


def test_lines_match_despite_markdown_case_and_spacing() -> None:
    _, page = _trim(
        "Products\nOur Brands\nShop",
        "* **products**\n  -  our   BRANDS\n## Shop\nFounded in 1950",
    )

    assert page == f"{GAP_MARKER}\nFounded in 1950"


def test_a_removed_line_between_two_kept_ones_leaves_a_marker() -> None:
    _, page = _trim("Products", "We take orders\nProducts\nby fax")

    assert page == f"We take orders\n{GAP_MARKER}\nby fax"
    document = SourceDocument(
        url=HttpUrl("https://acme.com/x"), title="", text=page, used_raw=True
    )
    (evidence,) = evidence_documents("acme.com", [document])
    assert quote_in_context("We take orders", evidence.normalized_text)
    assert not quote_in_context("We take orders by fax", evidence.normalized_text)


def test_blank_lines_between_removed_lines_make_one_gap() -> None:
    _, page = _trim("A one\nB two", "Start\n\nA one\n\n---\n\nB two\n\nEnd")

    assert page == f"Start\n{GAP_MARKER}\nEnd"


def test_third_party_pages_are_not_compared() -> None:
    texts = ["Products\nHome", "Products\nReview", "Products\nListing"]

    assert _trim(*texts, own=[True, False, False]) == texts
    # Nor does a line on a third-party page count for the company's own pages.
    assert _trim(*texts, own=[False, True, False]) == texts


def test_a_page_with_nothing_of_its_own_is_empty() -> None:
    assert _trim(_MENU, f"{_MENU}\n\n", "  \n ") == [_MENU, "", ""]


def test_lines_repeated_on_one_page_are_kept() -> None:
    assert _trim("Call us\nText\nCall us") == ["Call us\nText\nCall us"]


# --- head and windows -----------------------------------------------------------------


def test_a_page_that_fits_is_unchanged() -> None:
    text = f"  Intro\n\n\n{_filler(50)}\n"

    assert _trim(text) == [text]


def test_a_long_page_keeps_its_head_and_the_passages_that_matter() -> None:
    text = (
        f"{_filler(300, 'a')}\nFax your purchase order to us.\n{_filler(300, 'b')}"
        f"\nWe are hiring order entry clerks.\n{_filler(300, 'c')}"
    )

    (trimmed,) = _trim(text)

    head, fax, hiring = _parts(trimmed)
    assert text.startswith(head)
    assert len(head) > 200
    assert "Fax your purchase order to us." in fax
    assert "We are hiring order entry clerks." in hiring
    assert trimmed.endswith(f"\n{GAP_MARKER}")
    assert trimmed.splitlines().count(GAP_MARKER) == 3
    assert len(trimmed) <= 1000


def test_close_keywords_share_one_passage() -> None:
    text = f"{_filler(300)} request a quote by fax on net 30 terms {_filler(300, 'z')}"

    assert len(_parts(_trim(text)[0])) == 2


def test_a_long_page_without_keywords_keeps_its_head() -> None:
    (trimmed,) = _trim(_filler(1000))

    assert len(_parts(trimmed)) == 1
    assert trimmed.endswith(f"\n{GAP_MARKER}")


def _trim_with_defaults(text: str) -> str:
    cfg = ResearchConfig()
    (trimmed,) = _trim(
        text,
        head=cfg.trim_head_chars,
        window=cfg.trim_window_chars,
        limit=cfg.trim_max_chars_per_page,
    )
    return trimmed


def test_without_keywords_the_head_takes_the_whole_budget() -> None:
    text = "\n".join(_filler(12, f"l{n}x") for n in range(300))[:15_000]
    assert len(text) == 15_000

    trimmed = _trim_with_defaults(text)

    (head,) = _parts(trimmed)
    assert text.startswith(f"{head}\n")
    assert len(head) >= 7500
    assert len(trimmed) <= 8000
    assert trimmed.endswith(f"\n{GAP_MARKER}")


def test_the_head_takes_what_a_late_window_leaves() -> None:
    text = f"{_filler(2500, 'a')}\nFax your order to us.\n{_filler(100, 'b')}"

    trimmed = _trim_with_defaults(text)

    head, window = _parts(trimmed)
    assert text.startswith(head)
    assert len(head) > ResearchConfig().trim_head_chars
    assert "Fax your order to us." in window
    assert f"{head}\n{GAP_MARKER}\n{window}" in trimmed
    assert 7800 <= len(trimmed) <= 8000


def test_the_head_merges_with_the_windows_it_reaches() -> None:
    text = f"{_filler(80, 'a')} fax {_filler(80, 'b')} rfq {_filler(1500, 'c')}"

    (trimmed,) = _trim(text)

    (head,) = _parts(trimmed)
    assert text.startswith(f"{head} ")
    assert "fax" in head
    assert "rfq" in head
    assert 980 <= len(trimmed) <= 1000


def test_windows_stop_at_the_limit_in_page_order() -> None:
    text = " ".join(f"{_filler(60, f'p{n}x')} quote{n} fax" for n in range(40))

    (trimmed,) = _trim(text)

    assert 850 <= len(trimmed) <= 1000
    assert "quote0 fax" in trimmed
    assert "quote39 fax" not in trimmed


@pytest.mark.parametrize(
    ("phrase", "kept"),
    [
        ("Request a Quote", True),
        ("RFQ", True),
        ("send a P.O. to", True),
        ("P.O. Box 12", False),
        ("Net-30", True),
        ("punch-out", True),
        ("PunchOut", True),
        ("_catalog_", True),
        ("line cards", True),
        ("call for pricing", True),
        ("editorial", False),
        ("capital", False),
        ("determine", False),
    ],
)
def test_keywords_are_whole_words(phrase: str, kept: bool) -> None:
    (trimmed,) = _trim(f"{_filler(300)} {phrase} {_filler(300, 'z')}")

    assert (phrase in trimmed) is kept


def test_text_without_spaces_is_still_cut() -> None:
    (trimmed,) = _trim("x" * 5000)

    assert trimmed == f"{'x' * 996}\n{GAP_MARKER}"
    assert len(trimmed) == 1000


def test_a_head_full_of_removed_lines_stays_within_the_limit() -> None:
    menu = [f"m{n}" for n in range(300)]
    own = "\n".join(f"{line}\nk{n}" for n, line in enumerate(menu))

    _, page = _trim("\n".join(menu), own * 2, head=900, limit=1000)

    assert 0 < len(page) <= 1000
    assert page.splitlines()[-1] == GAP_MARKER


def test_every_passage_is_on_the_page_and_the_result_is_stable() -> None:
    rng = random.Random(16)  # noqa: S311 - test data
    vocabulary = ["quote", "fax", "terms", "\n", "\n\n", "* item", "alpha", "beta", "-"]
    for _ in range(60):
        texts = [
            " ".join(rng.choices(vocabulary, k=rng.randint(0, 900))) for _ in range(4)
        ]

        trimmed = _trim(*texts, own=[True, True, False, True])

        assert trimmed == _trim(*texts, own=[True, True, False, True])
        for text, result in zip(texts, trimmed, strict=True):
            assert len(result) <= 1000
            position = 0
            for part in _parts(result):
                position = text.index(part, position) + len(part)


def test_the_defaults_and_their_limits() -> None:
    cfg = ResearchConfig()

    assert (
        cfg.trim_head_chars,
        cfg.trim_window_chars,
        cfg.trim_max_chars_per_page,
    ) == (1500, 600, 8000)
    with pytest.raises(ValidationError, match="must not exceed"):
        ResearchConfig(trim_max_chars_per_page=2000)
