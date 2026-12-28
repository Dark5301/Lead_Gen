"""
"Research again": new research for a lead that is finished (LG-020, Part C).

The old result stays visible and untouched until the new one is ready, and then one
transaction replaces it. If the new research fails, the old result simply stays.
"""

import logging
import uuid
from dataclasses import dataclass, field
from typing import Final

from redis.exceptions import RedisError

from leadgen.clients.tavily import SourceDocument
from leadgen.db.engine import session_scope
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.db.repositories.research import (
    ResearchAgain,
    ResearchAgainRepository,
    ResearchAgainRequest,
    ResearchRepository,
)
from leadgen.db.repositories.site_contacts import SiteContactRepository
from leadgen.domain.enums import RESEARCH_AGAIN_LIMIT, LeadStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import (
    NormalizedDomain,
    ResearchAgainItem,
    ResearchAgainQueue,
)
from leadgen.services.assessment import (
    AssessmentDone,
    AssessmentFailed,
    assess_domain,
)
from leadgen.services.deps import PipelineDeps
from leadgen.services.duplicates import (
    DuplicateSignals,
    find_signals,
    lock_duplicates,
    mark_if_duplicate,
    save_phones,
)
from leadgen.services.evidence_store import ResearchMemory
from leadgen.services.qualification import must_wait_for_budget
from leadgen.services.research import max_credits_per_company

# A lead that qualifies from one of these does so for the first time.
_NEVER_QUALIFIED: Final[frozenset[LeadStatus]] = frozenset(
    {LeadStatus.DISQUALIFIED, LeadStatus.FAILED}
)

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ResearchAgainOutcome:
    lead_id: uuid.UUID
    status: LeadStatus | None = None
    skipped: bool = False
    deferred: bool = False
    # Why the new research gave no result; the old one stays.
    error_type: str | None = None
    index_required: bool = False
    contacts_required: bool = False
    # What the website contacts are read from; empty when they stay as they are.
    domain: NormalizedDomain = ""
    site_documents: tuple[SourceDocument, ...] = field(default=(), repr=False)
    has_site_contacts: bool = False


async def request_research_again(
    deps: PipelineDeps, lead_id: uuid.UUID
) -> ResearchAgainRequest:
    """The caller kicks the worker task when the answer is "requested"."""
    async with session_scope(deps.session_factory) as session:
        return await ResearchAgainRepository(session).request(lead_id)


async def fail_research_again(
    deps: PipelineDeps, lead_id: uuid.UUID, error_type: str
) -> bool:
    """
    End the attempt as FAILED. The lead keeps its status, its result and its error
    log. Returns False when it was not being researched again.
    """
    async with session_scope(deps.session_factory) as session:
        return await ResearchAgainRepository(session).fail(lead_id, error_type)


async def _credits_are_short(deps: PipelineDeps) -> bool:
    research = deps.settings.research
    need = research.max_credits if research.mode == "agent" else 1
    try:
        return await deps.budget.is_exhausted("tavily", need)
    except RedisError as exc:
        _logger.warning("failed to read budgets error_type=%s", type(exc).__name__)
        return False


async def research_again_queue(deps: PipelineDeps) -> ResearchAgainQueue:
    """The leads that wait or run, for the counter in the console."""
    async with session_scope(deps.session_factory) as session:
        rows = await ResearchAgainRepository(session).in_flight()
    research = deps.settings.research
    return ResearchAgainQueue(
        limit=RESEARCH_AGAIN_LIMIT,
        max_credits=(
            research.max_credits
            if research.mode == "agent"
            else max_credits_per_company(research)
        ),
        credits_short=await _credits_are_short(deps),
        items=[
            ResearchAgainItem(id=id_, domain=domain, research_status=status)
            for id_, domain, status in rows
        ],
    )


async def _store(
    deps: PipelineDeps,
    found: ResearchAgain,
    done: AssessmentDone,
    signals: DuplicateSignals | None,
) -> ResearchAgainOutcome:
    """Replace the result, in one transaction."""
    lead_id = found.lead_id
    result = done.result
    outcome = result.outcome
    async with session_scope(deps.session_factory) as session:
        # Taken before the verdict, as in the first run of a lead.
        locked = signals is not None and await lock_duplicates(session, lead_id)
        previous = await ResearchAgainRepository(session).replace_result(found, result)
        if previous is None:
            return ResearchAgainOutcome(lead_id, skipped=True)
        await ResearchRepository(session).add(
            lead_id,
            trigger="again",
            mode=deps.settings.research.mode,
            record=done.record,
            before=(previous.status, previous.score),
            after=(outcome, result.qualification.ai_readiness_score),
        )
        if outcome != LeadStatus.QUALIFIED:
            return ResearchAgainOutcome(lead_id, status=outcome, domain=found.domain)

        has_site_contacts = await SiteContactRepository(session).has_any(lead_id)
        contacts_required = False
        if previous.status in _NEVER_QUALIFIED:
            duplicate = False
            if signals is not None:
                if locked:
                    duplicate = await mark_if_duplicate(session, lead_id, signals)
                if not has_site_contacts:
                    # It deletes older rows, and the new capture may still fail.
                    await save_phones(session, lead_id, signals)
            # Does nothing when a search was made before or the lead is a duplicate.
            if not duplicate and deps.contact_enricher is not None:
                contacts_required = await ContactRepository(session).request(lead_id)
    return ResearchAgainOutcome(
        lead_id,
        status=outcome,
        index_required=True,
        contacts_required=contacts_required,
        domain=found.domain,
        site_documents=done.site_documents,
        has_site_contacts=has_site_contacts,
    )


async def _forget_point(deps: PipelineDeps, found: ResearchAgain) -> None:
    """Best effort: search never shows a lead that is not INDEXED anyway."""
    try:
        await deps.vector_store.delete_lead(found.domain)
    except UpstreamError as exc:
        _logger.warning(
            "point not deleted lead_id=%s error_type=%s",
            found.lead_id,
            exc.error_type,
        )


async def research_again(
    deps: PipelineDeps, lead_id: uuid.UUID, *, retry: bool = False
) -> ResearchAgainOutcome:
    """
    Research and score one waiting lead, and replace its result.

    ``retry`` is a later attempt of the same task. The caller starts the index and
    contact tasks and then reads the website contacts.
    """
    async with session_scope(deps.session_factory) as session:
        found = await ResearchAgainRepository(session).find(lead_id)
    if found is None:
        return ResearchAgainOutcome(lead_id, skipped=True)

    memory = (
        ResearchMemory(deps.redis, lead_id, found.research_id)
        if deps.settings.research.mode == "agent"
        else None
    )
    # Before the claim: waiting for credits must not use up an attempt.
    if await must_wait_for_budget(deps, memory):
        return ResearchAgainOutcome(lead_id, deferred=True)
    async with session_scope(deps.session_factory) as session:
        if not await ResearchAgainRepository(session).claim(found, retry=retry):
            return ResearchAgainOutcome(lead_id, skipped=True)

    assessment = await assess_domain(deps, found.domain, memory=memory)
    if isinstance(assessment, AssessmentFailed):
        await fail_research_again(deps, lead_id, assessment.error_type)
        outcome = ResearchAgainOutcome(lead_id, error_type=assessment.error_type)
    else:
        result = assessment.result
        # A lead that was QUALIFIED before was checked then, and a mark never changes.
        signals = (
            find_signals(
                found.domain,
                result.qualification.company_name,
                assessment.site_documents,
                assessment.linked_domains,
            )
            if result.outcome == LeadStatus.QUALIFIED
            and found.status in _NEVER_QUALIFIED
            and found.duplicate_of is None
            else None
        )
        outcome = await _store(deps, found, assessment, signals)
        if outcome.status == LeadStatus.DISQUALIFIED:
            await _forget_point(deps, found)

    if memory is not None:
        await memory.clear()
    return outcome


__all__ = [
    "ResearchAgainOutcome",
    "fail_research_again",
    "request_research_again",
    "research_again",
    "research_again_queue",
]
