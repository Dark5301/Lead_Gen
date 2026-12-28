import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from leadgen.db.engine import session_scope
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.research import ResearchRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import StaleStateError
from leadgen.domain.schemas import ErrorLogEntry
from leadgen.services.assessment import AssessmentFailed, assess_domain
from leadgen.services.deps import PipelineDeps
from leadgen.services.duplicates import (
    find_signals,
    lock_duplicates,
    mark_if_duplicate,
    save_phones,
)
from leadgen.services.evidence_store import ResearchMemory
from leadgen.services.site_contacts import capture_site_contacts


@dataclass(frozen=True, slots=True)
class QualifyOutcome:
    lead_id: uuid.UUID
    status: LeadStatus | None
    index_required: bool
    skipped: bool
    agent_requests: int
    contacts_required: bool = False
    deferred: bool = False


def _skipped(
    lead_id: uuid.UUID, *, agent_requests: int = 0, deferred: bool = False
) -> QualifyOutcome:
    return QualifyOutcome(
        lead_id=lead_id,
        status=None,
        index_required=False,
        skipped=True,
        agent_requests=agent_requests,
        deferred=deferred,
    )


async def _fail_before_agent(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
    *,
    error_type: str,
    message: str,
    attempt: int,
) -> QualifyOutcome:
    """End a claimed lead as FAILED without ever calling the model."""
    entry = ErrorLogEntry(
        stage="enrichment",
        error_type=error_type,
        message=message,
        retryable=False,
        attempt=attempt,
        at=datetime.now(UTC),
    )
    async with session_scope(deps.session_factory) as session:
        try:
            await LeadRepository(session).mark_failed(lead_id, entry)
        except StaleStateError:
            return _skipped(lead_id)
    return QualifyOutcome(
        lead_id=lead_id,
        status=LeadStatus.FAILED,
        index_required=False,
        skipped=False,
        agent_requests=0,
    )


async def must_wait_for_budget(
    deps: PipelineDeps, memory: ResearchMemory | None
) -> bool:
    """
    Whether today's budgets are too low to start on a lead.

    In agent mode every credit this lead may still use must be left (LG-020 R5), so
    a research does not start that cannot finish; ``memory`` is then loaded. Nothing
    is reserved: leads that start together can overspend together.
    """
    if memory is None:
        return await deps.budget.is_exhausted(
            "tavily"
        ) or await deps.budget.is_exhausted("llm")
    if await deps.budget.is_exhausted("llm"):
        return True
    await memory.load()
    need = deps.settings.research.max_credits - memory.credits_used
    if memory.finished or need <= 0:
        return False
    return await deps.budget.is_exhausted("tavily", need)


async def enrich_and_qualify(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
) -> QualifyOutcome:
    # Checked before the claim, so a deferred lead does not use up an attempt.
    memory = (
        ResearchMemory(deps.redis, lead_id)
        if deps.settings.research.mode == "agent"
        else None
    )
    if await must_wait_for_budget(deps, memory):
        return _skipped(lead_id, deferred=True)

    async with session_scope(deps.session_factory) as session:
        try:
            lead = await LeadRepository(session).claim_for_enrichment(lead_id)
        except StaleStateError:
            return _skipped(lead_id)

    assessment = await assess_domain(deps, lead.domain, memory=memory)

    if isinstance(assessment, AssessmentFailed):
        if memory is not None:
            await memory.clear()
        return await _fail_before_agent(
            deps,
            lead_id,
            error_type=assessment.error_type,
            message=assessment.message,
            attempt=lead.attempt_count,
        )

    result = assessment.result
    outcome = result.outcome

    # Found before the transaction: it reads every page of the lead.
    signals = (
        find_signals(
            lead.domain,
            result.qualification.company_name,
            assessment.site_documents,
            assessment.linked_domains,
        )
        if outcome == LeadStatus.QUALIFIED
        else None
    )

    contacts_required = False
    async with session_scope(deps.session_factory) as session:
        # Taken before the verdict, so of two leads of one company that qualify
        # together the second sees the first.
        locked = signals is not None and await lock_duplicates(session, lead_id)
        try:
            await LeadRepository(session).record_qualification(lead_id, result)
        except StaleStateError:
            return _skipped(lead_id, agent_requests=assessment.agent_requests)
        if assessment.record is not None:
            await ResearchRepository(session).add(
                lead_id,
                trigger="run",
                mode="agent",
                record=assessment.record,
                before=(LeadStatus.DISCOVERED, None),
                after=(outcome, result.qualification.ai_readiness_score),
            )
        duplicate = False
        if signals is not None:
            if locked:
                duplicate = await mark_if_duplicate(session, lead_id, signals)
            await save_phones(session, lead_id, signals)
        # A possible duplicate is marked or searched for, never both.
        if (
            outcome == LeadStatus.QUALIFIED
            and not duplicate
            and deps.contact_enricher is not None
        ):
            contacts_required = await ContactRepository(session).request(lead_id)

    if memory is not None:
        await memory.clear()

    if outcome == LeadStatus.QUALIFIED:
        # Best effort, after the outcome is saved; it never raises (LG-015 B4).
        await capture_site_contacts(
            deps, lead_id, lead.domain, assessment.site_documents
        )

    return QualifyOutcome(
        lead_id=lead_id,
        status=outcome,
        index_required=(outcome == LeadStatus.QUALIFIED),
        skipped=False,
        agent_requests=assessment.agent_requests,
        contacts_required=contacts_required,
    )
