from typing import Any

import pytest

from leadgen.domain.enums import LeadStatus
from leadgen.domain.policies import decide_outcome
from leadgen.domain.schemas import CompanyQualification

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
    result = decide_outcome(q, min_score=7, require_needs_automation=require)
    assert result == expected
