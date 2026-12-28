import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from leadgen.clients.qdrant import LeadPointPayload
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import LeadNotFoundError, StaleStateError
from leadgen.domain.schemas import (
    NormalizedDomain,
    StoredQualification,
    parse_stored_qualification,
)

if TYPE_CHECKING:
    # Only for annotations: importing it at run time would close the cycle
    # deps -> vector_admin -> indexing -> deps.
    from leadgen.services.deps import PipelineDeps


def build_index_text(domain: NormalizedDomain, q: StoredQualification) -> str:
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
class LeadPoint:
    """Everything needed to embed and store one lead in the vector store."""

    domain: NormalizedDomain
    text: str
    payload: LeadPointPayload


def build_point(lead: Lead) -> LeadPoint:
    if lead.prompt_version is None:
        raise RuntimeError("invariant violated: qualified lead without prompt_version")
    if lead.qualification is None:
        raise RuntimeError("invariant violated: qualified lead without qualification")
    q = parse_stored_qualification(lead.qualification, lead.prompt_version)
    return LeadPoint(
        domain=lead.domain,
        text=build_index_text(lead.domain, q),
        payload=LeadPointPayload(
            lead_id=str(lead.id),
            domain=lead.domain,
            company_name=q.company_name,
            ai_readiness_score=q.ai_readiness_score,
            estimated_tech_maturity=q.estimated_tech_maturity,
            needs_automation=q.needs_automation,
            prompt_version=lead.prompt_version,
        ),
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

    point = build_point(lead)
    vector = (await deps.embedder.embed([point.text]))[0]
    point_id = await deps.vector_store.upsert_lead(
        domain=point.domain,
        vector=vector,
        payload=point.payload,
    )

    async with session_scope(deps.session_factory) as session:
        current = await LeadRepository(session).get_many([lead_id])
        if not current or current[0].context_sha256 != lead.context_sha256:
            # "Research again" replaced the result in the meantime; its own index task
            # writes the new one.
            return IndexOutcome(lead_id=lead_id, indexed=False, skipped=True)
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
