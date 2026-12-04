"""LG-011 U7: excluded domains and whole-word disqualifier matching."""

import pytest
from pydantic import HttpUrl

from leadgen.clients.tavily import SourceDocument
from leadgen.services.compliance import is_excluded, match_disqualifiers
from leadgen.utils.text import normalize_for_compliance


def _doc(url: str, text: str, title: str = "Page") -> SourceDocument:
    return SourceDocument(url=HttpUrl(url), title=title, text=text, used_raw=False)


def _match(
    text: str,
    *tokens: str,
    url: str = "https://acme.com/about",
    min_matches: int = 1,
    title: str = "Page",
) -> tuple[str, ...]:
    return match_disqualifiers(
        [_doc(url, text, title)],
        lead_domain="acme.com",
        tokens=tokens,
        min_matches=min_matches,
    )


@pytest.mark.parametrize(
    ("domain", "expected"),
    [
        ("acme.com", True),
        ("shop.acme.com", True),
        ("notacme.com", False),
        ("acme.com.au", False),
        ("acme.co", False),
    ],
)
def test_is_excluded(domain: str, expected: bool) -> None:
    assert is_excluded(domain, ("acme.com",)) is expected


def test_nothing_is_excluded_by_default() -> None:
    assert not is_excluded("acme.com", ())


def test_normalization_turns_punctuation_into_word_breaks() -> None:
    assert normalize_for_compliance("  Do-NOT—contact, us!  ") == ("do not contact us")


@pytest.mark.parametrize(
    "text",
    [
        "Please do not contact us.",
        "DO-NOT-CONTACT",
        "do   not\ncontact",
        "(do not contact)",
    ],
)
def test_phrases_match_across_case_and_punctuation(text: str) -> None:
    assert _match(text, "do not contact") == ("do not contact",)


@pytest.mark.parametrize(
    ("text", "token"),
    [
        ("We run casinos.", "casino"),
        ("A precasino study", "casino"),
        ("do not contacted", "do not contact"),
        ("contact us, do not wait", "do not contact"),
    ],
)
def test_partial_words_do_not_match(text: str, token: str) -> None:
    assert _match(text, token) == ()


def test_the_title_is_searched() -> None:
    assert _match("Welcome", "casino", title="Acme Casino") == ("casino",)


@pytest.mark.parametrize(
    "url",
    ["https://www.acme.com/", "https://blog.acme.com/post", "https://ACME.com/x"],
)
def test_pages_of_the_leads_own_site_count(url: str) -> None:
    assert _match("casino", "casino", url=url) == ("casino",)


@pytest.mark.parametrize(
    "url",
    [
        "https://news.example.org/acme.com",
        "https://acme.com.evil.example/",
        "https://notacme.com/",
    ],
)
def test_third_party_pages_are_ignored(url: str) -> None:
    assert _match("casino", "casino", url=url) == ()


def test_minimum_number_of_distinct_tokens() -> None:
    text = "casino casino casino"
    assert _match(text, "casino", "lottery", min_matches=2) == ()
    assert _match(f"{text} lottery", "casino", "lottery", min_matches=2) == (
        "casino",
        "lottery",
    )


def test_no_tokens_means_no_match() -> None:
    assert _match("casino") == ()


def test_matches_never_span_two_documents() -> None:
    documents = [
        _doc("https://acme.com/a", "please do not"),
        _doc("https://acme.com/b", "contact"),
    ]
    assert (
        match_disqualifiers(
            documents, lead_domain="acme.com", tokens=("do not contact",), min_matches=1
        )
        == ()
    )
