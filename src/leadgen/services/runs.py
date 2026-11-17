import uuid

from leadgen.db.engine import session_scope
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.errors import NoValidDomainsError
from leadgen.domain.schemas import (
    RunCreateResponse,
    RunRead,
    RunSummary,
    SectorRunRequest,
    SeedRunRequest,
)
from leadgen.services.deps import PipelineDeps
from leadgen.utils.domains import normalize_many


async def create_run(
    deps: PipelineDeps,
    request: SeedRunRequest | SectorRunRequest,
) -> RunCreateResponse:
    if isinstance(request, SeedRunRequest):
        accepted, rejected = normalize_many(request.seed_domains)
        if not accepted:
            raise NoValidDomainsError(rejected)
        accepted_count = min(len(accepted), request.max_domains)
    else:
        accepted_count = 0
        rejected = []

    async with session_scope(deps.session_factory) as session:
        run = await RunRepository(session).create(request)

    return RunCreateResponse(
        run_id=run.id,
        status=run.status,
        accepted_count=accepted_count,
        rejected_inputs=rejected,
    )


async def get_run(
    deps: PipelineDeps,
    run_id: uuid.UUID,
) -> RunRead | None:
    async with session_scope(deps.session_factory) as session:
        repo = RunRepository(session)
        run = await repo.get(run_id)

        if run is None:
            return None

        counts = await repo.lead_counts(run_id)

    return RunRead(
        run=RunSummary.model_validate(run),
        lead_counts=counts,
    )
