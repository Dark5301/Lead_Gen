from typing import Literal

from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import CompanyQualification


def decide_outcome(
    q: CompanyQualification,
    *,
    min_score: int,
    require_needs_automation: bool,
) -> Literal[LeadStatus.QUALIFIED, LeadStatus.DISQUALIFIED]:
    score_ok = q.ai_readiness_score >= min_score
    automation_ok = q.needs_automation or not require_needs_automation

    if score_ok and automation_ok:
        return LeadStatus.QUALIFIED
    return LeadStatus.DISQUALIFIED
