import uuid
from dataclasses import dataclass

from leadgen.clients.qdrant import LeadPointPayload
from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import LeadNotFoundError, StaleStateError
from leadgen.domain.schemas import CompanyQualification, NormalizedDomain
from leadgen.services.deps import PipelineDeps


def build_index_text(domain: NormalizedDomain, q: CompanyQualification) -> str:
    pain_points = (
        "; ".join(q.pain_points_detected) if q.pain_points_detected else "none stated"
    )
    return "\n".join(
        [
            f"{q.company_name} ({domain})",
            (
                f"Tech maturity: {q.estimated_tech_maturity}. "
                f"AI readiness: {q.ai_readiness_score}/10."
            ),
            f"Pain points: {pain_points}",
            f"Pitch: {q.personalized_pitch_angle}",
        ]
    )


@dataclass(frozen=True, slots=True)
class IndexOutcome:
    lead_id: uuid.UUID
    indexed: bool
    skipped: bool


async def index_lead(deps: PipelineDeps, lead_id: uuid.UUID) -> IndexOutcome:
    async with session_scope(deps.session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])

        if not leads:
            raise LeadNotFoundError(lead_id)

        lead = leads[0]

        if lead.status != LeadStatus.QUALIFIED:
            return IndexOutcome(
                lead_id=lead_id,
                indexed=False,
                skipped=True,
            )

        if lead.prompt_version is None:
            raise RuntimeError(
                "invariant violated: QUALIFIED lead without prompt_version"
            )

    q = CompanyQualification.model_validate(lead.qualification)
    text = build_index_text(lead.domain, q)
    vector = (await deps.embedder.embed([text]))[0]

    payload = LeadPointPayload(
        lead_id=str(lead.id),
        domain=lead.domain,
        company_name=q.company_name,
        ai_readiness_score=q.ai_readiness_score,
        estimated_tech_maturity=q.estimated_tech_maturity,
        needs_automation=q.needs_automation,
        prompt_version=lead.prompt_version,
    )

    point_id = await deps.vector_store.upsert_lead(
        domain=lead.domain,
        vector=vector,
        payload=payload,
    )

    async with session_scope(deps.session_factory) as session:
        try:
            await LeadRepository(session).mark_indexed(
                lead_id, qdrant_point_id=point_id
            )
        except StaleStateError:
            return IndexOutcome(
                lead_id=lead_id,
                indexed=False,
                skipped=True,
            )

    return IndexOutcome(
        lead_id=lead_id,
        indexed=True,
        skipped=False,
    )
