"""LG-017 S1: the company size a text states."""

import time

import pytest

from leadgen.utils.stated_size import StatedSize, stated_size
from leadgen.utils.text import normalize_for_quote

_TABLE: list[tuple[str, int | None, int | None]] = [
    ("With over 9,000 North American employees, Uline has", 9000, None),
    ("industrial distributor with 200+ locations", None, 200),
    ("more than 300 distribution centers with", None, 300),
    (
        "Our team of over 100 full-time employees manage a stock of 33,000-plus items",
        100,
        None,
    ),
    ("17 Canadian branches", None, 17),
    ("100+ dedicated employees", 100, None),
    ("grown to include over 400 teammates", 400, None),
    ("A staff of over 80 across 7 US locations", 80, 7),
    ("a workforce of 1,377", 1377, None),
    ("serving 5,000 customer locations", None, None),
    ("since 1980 employees have", None, None),
    ("over 50,000 products in stock", None, None),
    ("Call 800-333-3331 staff are ready", None, None),
    ("$500 employees discount", None, None),
    ("99.5% of employees", None, None),
    ("operates six locations in Illinois", None, None),
    # A postcode before a menu entry, seen on a real page.
    (
        "12575 Uline Drive, Pleasant Prairie, WI 53158 Locations & Directions",
        None,
        None,
    ),
    ("53158 employees", None, None),
    ("53,158 employees in 10000+ stores", 53158, 10000),
    ("a workforce of 1980", None, None),
    ("1,980 employees", 1980, None),
    ("80 suppliers and staff", None, None),
    ("", None, None),
]


@pytest.mark.parametrize(("text", "employees", "locations"), _TABLE)
def test_the_size_a_text_states(
    text: str, employees: int | None, locations: int | None
) -> None:
    want = StatedSize(employees=employees, locations=locations)

    assert stated_size([text]) == want
    # The evidence is stored in this form.
    assert stated_size([normalize_for_quote(text)]) == want


def test_the_largest_number_over_all_texts_wins() -> None:
    texts = ["2 employees in 1951. 90 employees today.", "a staff of 85", "7 branches"]

    assert stated_size(iter(texts)) == StatedSize(employees=90, locations=7)
    assert stated_size([]) == StatedSize(employees=None, locations=None)


@pytest.mark.parametrize(
    "unit",
    [
        "1",
        "1 ",
        "1,111",
        "1 a ",
        "1 a b c ",
        "1" + " " * 50 + "a",
        "team of ",
        "1 " + "a" * 5000 + " ",
        "1 " + "a-" * 5000,
    ],
)
def test_long_texts_do_not_backtrack(unit: str) -> None:
    text = (unit * (200_000 // len(unit) + 1))[:200_000]
    spaced = "1" + " " * 200_000
    started = time.perf_counter()

    stated_size([text, spaced])

    # Takes well under a second; the margin is for a busy machine.
    assert time.perf_counter() - started < 5
