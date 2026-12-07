from typing import Literal

from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import CompanyQualificationV2, StoredQualification


def decide_outcome(
    q: StoredQualification,
    *,
    min_score: int,
    require_needs_automation: bool,
    min_source_quotes: int,
) -> Literal[LeadStatus.QUALIFIED, LeadStatus.DISQUALIFIED]:
    """
    Decide QUALIFIED or DISQUALIFIED in Python, never in the model.

    A prompt v2 qualification also needs at least ``min_source_quotes`` quotes
    from the company's own pages. v1 rows carry no source, so they are judged
    on score and automation need alone.
    """
    score_ok = q.ai_readiness_score >= min_score
    automation_ok = q.needs_automation or not require_needs_automation
    evidence_ok = (
        not isinstance(q, CompanyQualificationV2)
        or sum(quote.is_first_party for quote in q.source_quotes) >= min_source_quotes
    )

    if score_ok and automation_ok and evidence_ok:
        return LeadStatus.QUALIFIED
    return LeadStatus.DISQUALIFIED
