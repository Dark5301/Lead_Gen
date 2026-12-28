"""LG-015 B3: source quotes are cleaned for display, on read only."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus, ResearchStatus
from leadgen.domain.quotes import clean_quote_text, is_label_only, select_display_quotes
from leadgen.domain.schemas import LeadRead, QualificationView
from leadgen.utils.text import normalize_for_quote, quote_in_context

# The two quotes stored for Akron Bearing in production: bold job titles.
AKRON_TITLES = [
    "**Vice-President, Inside Sales**",
    "**Vice-President/Purchasing/Inside Sales**",
]
GOOD = [
    "Our inside sales team quotes every bearing order by phone and email.",
    "We have served industrial customers across Northeast Ohio since 1950.",
]


@pytest.mark.parametrize(
    ("raw", "cleaned"),
    [
        ("**Vice-President, Inside Sales**", "Vice-President, Inside Sales"),
        ("## About   **our** team", "About our team"),
        ("Use `order_id` and _italic_ text", "Use order_id and italic text"),
        ("__Bold__ words\n\nacross  lines", "Bold words across lines"),
        ("C# and F# are languages", "C# and F# are languages"),
    ],
)
def test_clean_quote_text(raw: str, cleaned: str) -> None:
    assert clean_quote_text(raw) == cleaned


@pytest.mark.parametrize(
    ("raw", "label"),
    [
        (AKRON_TITLES[0], True),
        (AKRON_TITLES[1], True),
        ("# Inside Sales Team", True),
        ("**Sales**\n\n### Purchasing", True),
        ("_Emphasised from end to end, though long enough_", True),
        ("**Bold** start, then plain words follow", False),
        ("**A** and **B**", False),
        (GOOD[0], False),
        ("", False),
    ],
)
def test_is_label_only(raw: str, label: bool) -> None:
    assert is_label_only(raw) is label


def test_the_akron_titles_are_dropped_and_good_quotes_kept() -> None:
    texts = [AKRON_TITLES[0], GOOD[0], AKRON_TITLES[1], GOOD[1]]

    assert select_display_quotes(texts) == [(1, GOOD[0]), (3, GOOD[1])]


def test_short_quotes_and_entirely_bold_long_quotes_are_dropped() -> None:
    texts = [
        "Five words is too short",
        "**This whole sentence was bold on the page itself**",
        GOOD[0],
    ]

    assert select_display_quotes(texts) == [(2, GOOD[0])]


def test_if_all_would_be_dropped_the_longest_is_kept() -> None:
    assert select_display_quotes(AKRON_TITLES) == [
        (1, "Vice-President/Purchasing/Inside Sales")
    ]


def test_duplicates_after_cleaning_are_dropped() -> None:
    texts = [GOOD[0], f"**{GOOD[0][:20]}**{GOOD[0][20:]}", GOOD[0].upper()]

    assert select_display_quotes(texts) == [(0, GOOD[0])]


def test_nothing_in_gives_nothing_out() -> None:
    assert select_display_quotes([]) == []
    assert select_display_quotes(["**", "  "]) == []


def _view(quotes: list[Any]) -> QualificationView:
    return QualificationView.model_validate(
        {
            "company_name": "Akron Bearing",
            "estimated_tech_maturity": "Legacy",
            "ai_readiness_score": 7,
            "needs_automation": True,
            "pain_points_detected": [],
            "source_quotes": quotes,
            "personalized_pitch_angle": "Pitch",
            "reasoning": "Reasoning",
        }
    )


def test_the_view_keeps_links_and_the_first_party_badge() -> None:
    view = _view(
        [
            {
                "text": AKRON_TITLES[0],
                "url": "https://akronbearing.com/contact",
                "is_first_party": True,
            },
            {
                "text": f"**{GOOD[0]}** today",
                "url": "https://akronbearing.com/about",
                "is_first_party": True,
            },
            {
                "text": GOOD[1],
                "url": "https://news.example/akron",
                "is_first_party": False,
            },
        ]
    )

    assert [q.model_dump() for q in view.source_quotes] == [
        {
            "text": f"{GOOD[0]} today",
            "url": "https://akronbearing.com/about",
            "is_first_party": True,
        },
        {
            "text": GOOD[1],
            "url": "https://news.example/akron",
            "is_first_party": False,
        },
    ]


def test_v1_string_quotes_are_cleaned_too() -> None:
    view = _view([*AKRON_TITLES, GOOD[0]])

    assert [(q.text, q.url, q.is_first_party) for q in view.source_quotes] == [
        (GOOD[0], None, None)
    ]


def test_cleaning_is_idempotent_through_a_second_validation() -> None:
    view = _view(AKRON_TITLES)

    again = QualificationView.model_validate(view.model_dump())

    assert again == view
    assert [q.text for q in again.source_quotes] == [
        "Vice-President/Purchasing/Inside Sales"
    ]


def test_a_hidden_pitch_does_not_change_the_cleaned_quotes() -> None:
    now = datetime.now(UTC)
    read = LeadRead.model_validate(
        {
            "id": uuid.uuid4(),
            "run_id": None,
            "domain": "akronbearing.com",
            "status": LeadStatus.DISQUALIFIED,
            "ai_readiness_score": 7,
            "qualification": _view([AKRON_TITLES[0], GOOD[0]]).model_dump()
            | {"source_quotes": [AKRON_TITLES[0], GOOD[0]]},
            "created_at": now,
            "updated_at": now,
            "indexed_at": None,
            "contacts_status": ContactSearchStatus.NOT_REQUESTED,
            "research_status": ResearchStatus.IDLE,
        }
    )

    assert read.qualification is not None
    assert read.qualification.personalized_pitch_angle is None
    assert [q.text for q in read.qualification.source_quotes] == [GOOD[0]]


def test_grounding_is_untouched_by_display_cleaning() -> None:
    """quote_in_context still matches the stored (uncleaned) quote."""
    page = "Contact\n\n**Vice-President, Inside Sales**\n\nJohn Smith"

    assert quote_in_context(AKRON_TITLES[0], normalize_for_quote(page))
