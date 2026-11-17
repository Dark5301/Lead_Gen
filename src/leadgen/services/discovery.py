import asyncio
import uuid
from dataclasses import dataclass

from leadgen.agents.deps import DiscoveryDeps
from leadgen.agents.discovery import run_discovery
from leadgen.clients.tavily import SearchResult
from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.enums import RunStatus
from leadgen.domain.errors import RunStaleStateError, UpstreamError
from leadgen.domain.schemas import (
    RUN_CREATE_ADAPTER,
    DiscoveryQuery,
    NormalizedDomain,
    SectorRunRequest,
    SeedRunRequest,
)
from leadgen.services.deps import PipelineDeps
from leadgen.utils.domains import (
    is_platform_domain,
    normalize_domain,
    normalize_many,
)


@dataclass(frozen=True, slots=True)
class DiscoveryOutcome:
    run_id: uuid.UUID
    inserted: int
    pending_lead_ids: list[uuid.UUID]
    searches_failed: int


async def _discover_sector_domains(
    deps: PipelineDeps,
    request: SectorRunRequest,
) -> tuple[list[NormalizedDomain], int]:
    async with deps.llm_semaphore:
        plan_run = await run_discovery(
            deps.discovery_agent,
            model=deps.model,
            cfg=deps.settings.llm,
            deps=DiscoveryDeps(
                request=request,
                max_queries=deps.settings.pipeline.discovery_max_queries,
            ),
        )

    queries = plan_run.output.queries
    results = await asyncio.gather(
        *(deps.search_client.search(q) for q in queries),
        return_exceptions=True,
    )

    succeeded: list[tuple[DiscoveryQuery, SearchResult]] = []
    first_error: UpstreamError | None = None
    searches_failed = 0

    for query, result in zip(queries, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, UpstreamError):
                raise result
            if first_error is None:
                first_error = result
            searches_failed += 1
        else:
            succeeded.append((query, result))

    if not succeeded and first_error is not None:
        raise first_error

    domains: list[NormalizedDomain] = []
    seen: set[NormalizedDomain] = set()

    for query, result in succeeded:
        excluded = set(query.exclude_domains)
        for doc in result.documents:
            domain = normalize_domain(str(doc.url))
            if (
                domain is None
                or is_platform_domain(domain)
                or domain in excluded
                or domain in seen
            ):
                continue
            seen.add(domain)
            domains.append(domain)
            if len(domains) >= request.max_domains:
                return domains, searches_failed

    return domains, searches_failed


async def discover_run(
    deps: PipelineDeps,
    run_id: uuid.UUID,
) -> DiscoveryOutcome:
    async with session_scope(deps.session_factory) as session:
        try:
            run = await RunRepository(session).mark_running(run_id)
        except RunStaleStateError as exc:
            if exc.actual == RunStatus.COMPLETED:
                pending = await LeadRepository(session).pending_ids_for_run(run_id)
                return DiscoveryOutcome(
                    run_id=run_id,
                    inserted=0,
                    pending_lead_ids=pending,
                    searches_failed=0,
                )
            raise

    request = RUN_CREATE_ADAPTER.validate_python(run.input_params)

    if isinstance(request, SeedRunRequest):
        domains = normalize_many(request.seed_domains)[0][: request.max_domains]
        searches_failed = 0
    else:
        domains, searches_failed = await _discover_sector_domains(deps, request)

    async with session_scope(deps.session_factory) as session:
        leads = LeadRepository(session)
        runs = RunRepository(session)
        inserted = await leads.insert_discovered(domains, run_id=run_id)
        await runs.mark_completed(run_id)
        pending = await leads.pending_ids_for_run(run_id)

    return DiscoveryOutcome(
        run_id=run_id,
        inserted=len(inserted),
        pending_lead_ids=pending,
        searches_failed=searches_failed,
    )
