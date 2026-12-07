"""LG-013 U19: parked and for-sale pages are recognized, ordinary pages are not."""

import pytest

from leadgen.utils.parking import (
    MIN_PARKING_PHRASES,
    PARKING_DOMAINS,
    PARKING_PHRASES,
    looks_parked,
)


def test_two_distinct_phrases_mean_parked() -> None:
    body = "<h1>This domain is for sale</h1><p>Sponsored Listings</p>"

    assert looks_parked(body)


def test_one_phrase_alone_is_not_enough() -> None:
    assert not looks_parked("<p>Buy this domain today.</p>")


def test_the_same_phrase_twice_counts_once() -> None:
    assert not looks_parked("Buy this domain. Seriously, buy this domain!")


@pytest.mark.parametrize(
    "markup",
    [
        '<iframe src="//sedoparking.com/frmpark/x/y"></iframe>',
        '<script src="https://www.parkingcrew.net/js/park.js"></script>',
        "<a href='https://dan.com/buy-domain/example.com'>Buy</a>",
        "<a href=https://afternic.com/domain/x>x</a>",
        '<IFRAME SRC="HTTPS://Cdn.Sedoparking.COM/x">',
    ],
)
def test_a_parking_provider_embed_is_enough(markup: str) -> None:
    assert looks_parked(f"<html><body>{markup}</body></html>")


@pytest.mark.parametrize(
    "markup",
    [
        '<a href="https://example.com/dan.com">x</a>',
        '<img src="/static/sedoparking.com.png">',
        '<a href="https://notdan.com/">x</a>',
        '<a href="https://dan.com.evil.test/">x</a>',
        "<p>visit sedoparking.com for details</p>",
    ],
)
def test_a_parking_name_that_is_not_the_host_of_a_url_attribute_is_ignored(
    markup: str,
) -> None:
    assert not looks_parked(f"<html><body>{markup}</body></html>")


def test_a_malformed_url_attribute_is_ignored_and_raises_nothing() -> None:
    assert not looks_parked('<a href="http://[bad/">click</a>')
    assert not looks_parked('<img src="https://[::1/x"><a href="http://[/">x</a>')


def test_an_ordinary_company_page_is_not_parked() -> None:
    body = (
        "<html><head><title>Acme Industrial Supply</title></head><body>"
        "<h1>Industrial fasteners and fittings</h1>"
        "<p>Order by phone or email. We ship across the country.</p>"
        '<a href="https://www.linkedin.com/company/acme">LinkedIn</a>'
        "</body></html>"
    )

    assert not looks_parked(body)


def test_a_shop_that_sells_domain_names_is_not_flagged_by_one_phrase() -> None:
    body = "<p>We offer domain parking and web hosting for small businesses.</p>"

    assert not looks_parked(body)


def test_case_spacing_and_punctuation_do_not_matter() -> None:
    assert looks_parked("THIS   DOMAIN\n is  for-sale?  Make an OFFER on this domain!")


def test_an_empty_body_is_not_parked() -> None:
    assert not looks_parked("")


def test_phrases_match_whole_words_only() -> None:
    assert not looks_parked("this domain is for salesmanship; get this domainer")


def test_the_data_is_well_formed() -> None:
    assert MIN_PARKING_PHRASES == 2
    assert len(PARKING_DOMAINS) == 17
    assert all(d == d.lower() and "." in d for d in PARKING_DOMAINS)
    assert len(set(PARKING_PHRASES)) == len(PARKING_PHRASES) == 15
