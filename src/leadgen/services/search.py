from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import LeadRead, LeadSearchParams
from leadgen.services.deps import PipelineDeps


async def search_leads(
    deps: PipelineDeps,
    params: LeadSearchParams,
) -> list[LeadRead]:
    vector = (await deps.embedder.embed([params.q]))[0]
    hits = await deps.vector_store.search(
        vector,
        limit=params.limit,
        min_score=params.min_score,
    )

    if not hits:
        return []

    async with session_scope(deps.session_factory) as session:
        leads = await LeadRepository(session).get_many([h.lead_id for h in hits])

    by_id = {lead.id: lead for lead in leads}
    results: list[LeadRead] = []
    for hit in hits:
        lead = by_id.get(hit.lead_id)
        if lead is None or lead.status != LeadStatus.INDEXED:
            continue
        results.append(LeadRead.model_validate(lead))

    return results
