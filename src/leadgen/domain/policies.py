from typing import Literal

from leadgen.domain.company_size import is_too_big
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import (
    CompanyQualificationV2,
    CompanyQualificationV5,
    RejectionReason,
    StoredQualification,
)


def _wrong_company(q: CompanyQualificationV5) -> list[RejectionReason]:
    """What rules a company out whatever its score (LG-017)."""
    reasons: list[RejectionReason] = []
    if q.business_type == "manufacturer":
        reasons.append("manufacturer")
    if q.business_type == "automation_vendor":
        reasons.append("automation_vendor")
    employees = None if q.stated_employees is None else q.stated_employees.count
    locations = None if q.stated_locations is None else q.stated_locations.count
    if is_too_big(employees, locations):
        reasons.append("too_big")
    return reasons


def rejection_reasons(
    q: StoredQualification,
    *,
    min_score: int,
    require_needs_automation: bool,
    min_source_quotes: int,
) -> tuple[RejectionReason, ...]:
    """
    Every reason not to qualify a company, in a fixed order; empty means none.

    Business type and size are known for prompt v5 only. v2 and later also need at
    least ``min_source_quotes`` quotes from the company's own pages; v1 rows carry
    no source, so they are judged on score and automation need alone.
    """
    reasons = _wrong_company(q) if isinstance(q, CompanyQualificationV5) else []
    if require_needs_automation and not q.needs_automation:
        reasons.append("no_manual_work")
    if q.ai_readiness_score < min_score:
        reasons.append("low_score")
    if (
        isinstance(q, CompanyQualificationV2)
        and sum(quote.is_first_party for quote in q.source_quotes) < min_source_quotes
    ):
        reasons.append("few_own_quotes")
    return tuple(reasons)


def decide_outcome(
    q: StoredQualification,
    *,
    min_score: int,
    require_needs_automation: bool,
    min_source_quotes: int,
) -> Literal[LeadStatus.QUALIFIED, LeadStatus.DISQUALIFIED]:
    """QUALIFIED without a reason against it. Decided here, never in the model."""
    reasons = rejection_reasons(
        q,
        min_score=min_score,
        require_needs_automation=require_needs_automation,
        min_source_quotes=min_source_quotes,
    )
    return LeadStatus.DISQUALIFIED if reasons else LeadStatus.QUALIFIED
