import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from leadgen.agents.deps import QualificationDeps
from leadgen.agents.qualification import run_qualification
from leadgen.db.engine import session_scope
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import StaleStateError
from leadgen.domain.policies import decide_outcome
from leadgen.domain.schemas import ErrorLogEntry, QualificationResult
from leadgen.services.deps import PipelineDeps
from leadgen.services.enrichment import gather_documents, select_documents


@dataclass(frozen=True, slots=True)
class QualifyOutcome:
    lead_id: uuid.UUID
    status: LeadStatus | None
    index_required: bool
    skipped: bool
    agent_requests: int
    contacts_required: bool = False


async def enrich_and_qualify(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
) -> QualifyOutcome:
    async with session_scope(deps.session_factory) as session:
        try:
            lead = await LeadRepository(session).claim_for_enrichment(lead_id)
        except StaleStateError:
            return QualifyOutcome(
                lead_id=lead_id,
                status=None,
                index_required=False,
                skipped=True,
                agent_requests=0,
            )

    documents, _ = await gather_documents(
        deps.search_client,
        lead.domain,
        queries=deps.settings.pipeline.enrichment_queries_per_domain,
    )

    selected = select_documents(
        documents,
        max_documents=deps.settings.pipeline.enrichment_max_documents,
    )

    if not selected:
        entry = ErrorLogEntry(
            stage="enrichment",
            error_type="NoEvidence",
            message="no usable documents",
            retryable=False,
            attempt=lead.attempt_count,
            at=datetime.now(UTC),
        )

        async with session_scope(deps.session_factory) as session:
            try:
                await LeadRepository(session).mark_failed(lead_id, entry)
            except StaleStateError:
                return QualifyOutcome(
                    lead_id=lead_id,
                    status=None,
                    index_required=False,
                    skipped=True,
                    agent_requests=0,
                )

        return QualifyOutcome(
            lead_id=lead_id,
            status=LeadStatus.FAILED,
            index_required=False,
            skipped=False,
            agent_requests=0,
        )

    qdeps = QualificationDeps.from_documents(
        domain=lead.domain,
        documents=selected,
        min_source_quotes=deps.settings.qualification.min_source_quotes,
    )

    async with deps.llm_semaphore:
        run = await run_qualification(
            deps.qualification_agent,
            model=deps.model,
            cfg=deps.settings.llm,
            deps=qdeps,
        )

    outcome = decide_outcome(
        run.output,
        min_score=deps.settings.qualification.min_ai_readiness_score,
        require_needs_automation=deps.settings.qualification.require_needs_automation,
    )

    result = QualificationResult(
        qualification=run.output,
        outcome=outcome,
        prompt_version=deps.settings.qualification.prompt_version,
        model_name=run.model_name,
        context_sha256=qdeps.context_sha256,
    )

    contacts_required = False
    async with session_scope(deps.session_factory) as session:
        try:
            await LeadRepository(session).record_qualification(lead_id, result)
        except StaleStateError:
            return QualifyOutcome(
                lead_id=lead_id,
                status=None,
                index_required=False,
                skipped=True,
                agent_requests=run.requests,
            )
        if outcome == LeadStatus.QUALIFIED and deps.contact_enricher is not None:
            contacts_required = await ContactRepository(session).request(lead_id)

    return QualifyOutcome(
        lead_id=lead_id,
        status=outcome,
        index_required=(outcome == LeadStatus.QUALIFIED),
        skipped=False,
        agent_requests=run.requests,
        contacts_required=contacts_required,
    )
