from typing import Any

import pytest

from leadgen.domain.enums import LeadStatus
from leadgen.domain.policies import decide_outcome
from leadgen.domain.schemas import (
    CompanyQualification,
    CompanyQualificationV2,
    SourceQuote,
)

Q = LeadStatus.QUALIFIED
D = LeadStatus.DISQUALIFIED


def _qual(base: dict[str, Any], score: int, needs: bool) -> CompanyQualification:
    return CompanyQualification(
        **{
            **base,
            "ai_readiness_score": score,
            "needs_automation": needs,
            "pain_points_detected": ["Manual invoicing"] if needs else [],
        }
    )


@pytest.mark.parametrize(
    ("score", "needs", "require", "expected"),
    [
        (6, True, True, D),
        (6, True, False, D),
        (6, False, True, D),
        (6, False, False, D),
        (7, True, True, Q),
        (7, True, False, Q),
        (7, False, True, D),
        (7, False, False, Q),
        (8, True, True, Q),
        (8, True, False, Q),
        (8, False, True, D),
        (8, False, False, Q),
    ],
)
def test_decide_outcome_truth_table(
    qual_args: dict[str, Any],
    score: int,
    needs: bool,
    require: bool,
    expected: LeadStatus,
) -> None:
    q = _qual(qual_args, score, needs)
    result = decide_outcome(
        q, min_score=7, require_needs_automation=require, min_source_quotes=1
    )
    assert result == expected


def _v2(
    *, first_party: int, third_party: int, score: int = 8
) -> CompanyQualificationV2:
    quotes = [
        SourceQuote(
            text=f"first party quote {i}",
            url="https://acme.com/about",
            is_first_party=True,
        )
        for i in range(first_party)
    ] + [
        SourceQuote(
            text=f"third party quote {i}",
            url="https://directory.test/acme",
            is_first_party=False,
        )
        for i in range(third_party)
    ]
    return CompanyQualificationV2(
        company_name="Acme",
        estimated_tech_maturity="Legacy",
        source_quotes=quotes,
        pain_points_detected=["Manual invoicing"],
        needs_automation=True,
        ai_readiness_score=score,
        personalized_pitch_angle="Automate invoicing.",
        reasoning="Manual process.",
    )


@pytest.mark.parametrize(
    ("first_party", "third_party", "min_quotes", "expected"),
    [
        (1, 0, 1, Q),
        (2, 3, 2, Q),
        (1, 3, 2, D),
        (0, 3, 1, D),
        (0, 1, 1, D),
        (1, 0, 3, D),
    ],
)
def test_v2_needs_enough_first_party_quotes(
    first_party: int, third_party: int, min_quotes: int, expected: LeadStatus
) -> None:
    q = _v2(first_party=first_party, third_party=third_party)

    result = decide_outcome(
        q, min_score=7, require_needs_automation=True, min_source_quotes=min_quotes
    )

    assert result == expected


def test_v2_evidence_cannot_rescue_a_low_score() -> None:
    q = _v2(first_party=5, third_party=0, score=6)

    result = decide_outcome(
        q, min_score=7, require_needs_automation=True, min_source_quotes=1
    )

    assert result == D


def test_v1_ignores_min_source_quotes() -> None:
    """v1 rows carry no source, so a huge minimum must not disqualify them."""
    q = _qual(
        {
            "company_name": "Acme",
            "estimated_tech_maturity": "Legacy",
            "source_quotes": ["a quote"],
            "personalized_pitch_angle": "Pitch",
            "reasoning": "Because",
        },
        8,
        True,
    )

    result = decide_outcome(
        q, min_score=7, require_needs_automation=True, min_source_quotes=10
    )

    assert result == Q
