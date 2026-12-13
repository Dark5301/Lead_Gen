import hashlib

import pytest
from pydantic import TypeAdapter

from leadgen.domain.schemas import Sha256Hex
from leadgen.utils.text import (
    LEGAL_SUFFIXES,
    normalize_for_compliance,
    normalize_for_match,
    normalize_for_quote,
    quote_in_context,
    sha256_hex,
    strip_legal_suffix,
    strip_markdown_noise,
    truncate,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a ![cat](cat.png) b", "a  b"),
        ("a ![x](img_(1).png) b", "a  b"),
        ("see [site](https://x.com) now", "see site now"),
        ("[w](https://en.wikipedia.org/wiki/Python_(language))", "w"),
        ("[![logo](a.png)](https://site.com)", ""),
        ("x<!-- one line -->y", "xy"),
        ("x<!-- multi\nline -->y", "xy"),
        ("see data:image/png;base64,AAAA== here", "see  here"),
        ("metadata:ok", "metadata:ok"),
        ("a  \nb\t\n", "a\nb\n"),
        ("a\n\n\n\nb", "a\n\nb"),
        ("a\n   \n\n\nb", "a\n\nb"),
        ("a\n\nb", "a\n\nb"),
        ("", ""),
    ],
)
def test_strip_markdown_noise(raw: str, expected: str) -> None:
    assert strip_markdown_noise(raw) == expected


def test_strip_markdown_noise_combined_sanity_check() -> None:
    raw = "Hi [site](http://x.com/a_(1))  \n\n\n\n![i](d.png)<!-- a\nb -->metadata:ok"
    assert strip_markdown_noise(raw) == "Hi site\n\nmetadata:ok"


@pytest.mark.parametrize("bad", [0, -1, -100])
def test_truncate_rejects_non_positive_max(bad: int) -> None:
    with pytest.raises(ValueError, match="max_chars"):
        truncate("hello", bad)


def test_truncate_returns_short_text_unchanged() -> None:
    assert truncate("hello", 5) == "hello"
    assert truncate("hello", 50) == "hello"
    assert truncate("", 5) == ""


def test_truncate_cuts_at_whitespace_when_close_to_the_end() -> None:
    assert truncate("hello world foo bar", 12) == "hello world"


def test_truncate_hard_cuts_when_whitespace_is_too_early() -> None:
    assert truncate("hello world foo bar", 14) == "hello world fo"


def test_truncate_hard_cuts_when_there_is_no_whitespace() -> None:
    assert truncate("abcdefghij", 4) == "abcd"


def test_truncate_threshold_boundary() -> None:
    # max=10 -> cutoff int(9.0) = 9; whitespace at index 9 qualifies.
    assert truncate("abcdefghi jkl", 10) == "abcdefghi"
    # whitespace at index 8 is below the cutoff -> hard cut.
    assert truncate("abcdefgh ijkl", 10) == "abcdefgh i"


@pytest.mark.parametrize("max_chars", [1, 5, 12, 14, 30])
def test_truncate_result_is_a_prefix_with_no_suffix(max_chars: int) -> None:
    text = "the quick brown fox jumps over the lazy dog " * 3
    out = truncate(text, max_chars)
    assert text.startswith(out)
    assert len(out) <= max_chars
    assert "..." not in out


def test_normalize_applies_nfkc_and_casefold() -> None:
    assert normalize_for_match("\uff2c\uff2f\uff36\uff25 \ufb01sh") == "love fish"
    assert normalize_for_match("Stra\u00dfe") == "strasse"


def test_normalize_maps_quotes_and_dashes() -> None:
    raw = "\u201cHi\u201d \u2014 it\u2019s \u2018ok\u2019 \u2013 fine"
    assert normalize_for_match(raw) == "\"hi\" - it's 'ok' - fine"


def test_normalize_collapses_whitespace_and_strips() -> None:
    assert normalize_for_match("  Hello \n\n  WORLD\t! ") == "hello world !"
    assert normalize_for_match("a\u00a0\u00a0b") == "a b"
    assert normalize_for_match("   ") == ""


def test_quote_in_context_matches_despite_case_spacing_and_punctuation() -> None:
    page = normalize_for_match("We process orders by hand \u2014 it\u2019s slow.")
    assert quote_in_context("PROCESS orders by   hand", page) is True
    assert quote_in_context("it's slow", page) is True
    assert quote_in_context("hand - it's", page) is True


def test_quote_in_context_rejects_empty_and_invented_quotes() -> None:
    page = normalize_for_match("We process orders by hand.")
    assert quote_in_context("", page) is False
    assert quote_in_context("   \n ", page) is False
    assert quote_in_context("we use AI", page) is False


def test_quote_in_context_does_not_renormalize_the_context() -> None:
    # The context must already be normalized; an un-normalized page won't match.
    assert quote_in_context("hello", "HELLO") is False


def test_sha256_hex_known_values_and_shape() -> None:
    assert sha256_hex("") == hashlib.sha256(b"").hexdigest()
    assert (
        sha256_hex("hello")
        == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    )
    out = sha256_hex("caf\u00e9 \U0001f600")
    assert len(out) == 64
    assert out == out.lower()
    assert out == hashlib.sha256("caf\u00e9 \U0001f600".encode()).hexdigest()


def test_sha256_hex_satisfies_the_sha256hex_type() -> None:
    assert TypeAdapter(Sha256Hex).validate_python(sha256_hex("x")) == sha256_hex("x")


def test_sha256_hex_abc_known_vector() -> None:
    assert (
        sha256_hex("abc")
        == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


# --- LG-013 U22: legal suffix cleanup ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Acme LLC", "Acme"),
        ("Acme Co., Ltd.", "Acme"),
        ("Acme Holdings Pty Ltd", "Acme Holdings"),
        ("The Coca-Cola Company", "The Coca-Cola Company"),
        ("Inc", "Inc"),
        ("Acme, Inc.", "Acme"),
        ("Costco", "Costco"),
        ("AB InBev", "AB InBev"),
    ],
)
def test_strip_legal_suffix_spec_table(raw: str, expected: str) -> None:
    assert strip_legal_suffix(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Acme Co. Inc.", "Acme"),
        ("Acme Group Ltd", "Acme Group"),
        ("Acme Holdings", "Acme Holdings"),
        ("Acme Group", "Acme Group"),
        ("Acme Company", "Acme Company"),
        ("  Acme  Corp  ", "Acme"),
        ("ACME GMBH", "ACME"),
        ("Acme gmbh", "Acme"),
        ("Acme,Inc.", "Acme"),
        ("Muller & Sohn AG", "Muller & Sohn"),
        ("A Ltd", "A Ltd"),
        ("Acme-Inc", "Acme-Inc"),
        ("Plc", "Plc"),
        ("Bravo Pvt. Ltd.", "Bravo"),
        ("Bravo Private Limited", "Bravo"),
        ("Delta S.A.S.", "Delta"),
    ],
)
def test_strip_legal_suffix_edges(raw: str, expected: str) -> None:
    assert strip_legal_suffix(raw) == expected


def test_a_suffix_inside_a_word_or_not_at_the_end_is_kept() -> None:
    assert strip_legal_suffix("Incorporate Labs") == "Incorporate Labs"
    assert strip_legal_suffix("Ltd Partners Group") == "Ltd Partners Group"
    assert strip_legal_suffix("Banco Ag Supplies") == "Banco Ag Supplies"


def test_strip_legal_suffix_is_idempotent() -> None:
    for raw in ("Acme Co. Inc.", "Acme LLC", "Acme Holdings Pty Ltd", "Costco"):
        once = strip_legal_suffix(raw)
        assert strip_legal_suffix(once) == once


def test_the_suffix_list_is_lowercase_and_unique() -> None:
    assert all(s == s.lower() for s in LEGAL_SUFFIXES)
    assert len(set(LEGAL_SUFFIXES)) == len(LEGAL_SUFFIXES)
    assert not {"company", "group", "holdings"} & set(LEGAL_SUFFIXES)


_EMPHASIS_PAGE = (
    "We offer **podcasts** and __livestreams__ with decades of experience** "
    "and help desk:** call us"
)


def test_normalize_for_quote_removes_emphasis_markers_and_tidies_spaces() -> None:
    assert normalize_for_quote("  A **Bold**  word_ and __more__ * text ") == (
        "a bold word and more text"
    )
    assert normalize_for_quote("***") == ""
    assert normalize_for_quote("plain text") == normalize_for_match("plain text")


def test_quote_written_without_markers_matches_a_page_that_has_them() -> None:
    page = normalize_for_quote(_EMPHASIS_PAGE)
    assert quote_in_context("offer podcasts and livestreams", page) is True
    assert quote_in_context("decades of experience and help desk", page) is True
    assert quote_in_context("help desk: call us", page) is True


def test_quote_keeping_markers_matches_a_page_without_them() -> None:
    page = normalize_for_quote("We offer podcasts and livestreams every week.")
    assert quote_in_context("offer **podcasts** and __livestreams__", page) is True
    assert quote_in_context("livestreams** every week", page) is True


def test_quote_differing_by_one_word_is_still_rejected() -> None:
    page = normalize_for_quote(_EMPHASIS_PAGE)
    assert quote_in_context("offer podcasts and videos", page) is False
    assert quote_in_context("offer **podcasts** or livestreams", page) is False


def test_empty_or_marker_only_quotes_are_rejected() -> None:
    page = normalize_for_quote(_EMPHASIS_PAGE)
    assert quote_in_context("", page) is False
    assert quote_in_context("   ", page) is False
    assert quote_in_context("****", page) is False
    assert quote_in_context("_ * __ **", page) is False


def test_normalize_for_match_and_compliance_are_unchanged_by_emphasis_handling() -> (
    None
):
    assert normalize_for_match("**Do_Not** Contact") == "**do_not** contact"
    assert normalize_for_compliance("**Do_Not** contact_us *now*") == (
        "do not contact us now"
    )
