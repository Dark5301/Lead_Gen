import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final

from redis.exceptions import RedisError

from leadgen.agents.deps import DiscoveryDeps
from leadgen.agents.discovery import run_discovery
from leadgen.clients.tavily import SearchResult
from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.enums import TERMINAL_RUN_STATES, RunStatus
from leadgen.domain.errors import RunStaleStateError, UpstreamError
from leadgen.domain.schemas import (
    RUN_DOMAIN_LIMIT,
    STORED_RUN_ADAPTER,
    DiscoveryQuery,
    NormalizedDomain,
    SectorRunRequest,
    SeedRunRequest,
)
from leadgen.services.compliance import excluded_domains, is_excluded
from leadgen.services.deps import PipelineDeps
from leadgen.utils.domains import normalize_domain, normalize_many

# Hard caps of one sector run (LG-015). A round is one planning call followed by
# its searches; the run stops as soon as it has RUN_DOMAIN_LIMIT new domains.
DISCOVERY_MAX_PLANNING_CALLS: Final[int] = 4
DISCOVERY_MAX_SEARCHES: Final[int] = 20
# No follow-up round starts after this many seconds, and each one gets at most
# DISCOVERY_FOLLOWUP_ROUND_TIMEOUT_S, so a run ends well inside the 600 s
# discovery task timeout (DISCOVER_TIMEOUT_S).
DISCOVERY_FOLLOWUP_CUTOFF_S: Final[float] = 240.0
DISCOVERY_FOLLOWUP_ROUND_TIMEOUT_S: Final[float] = 150.0
# Bounds what a follow-up planning call is shown, so its prompt stays small.
DISCOVERY_MAX_KNOWN_IN_PROMPT: Final[int] = 60

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DiscoveryOutcome:
    run_id: uuid.UUID
    inserted: int
    pending_lead_ids: list[uuid.UUID]
    searches_failed: int
    skipped: bool = False
    deferred: bool = False


@dataclass(slots=True)
class _SectorSearch:
    """What one sector run has found and spent so far."""

    new: list[NormalizedDomain] = field(default_factory=list)
    known: list[NormalizedDomain] = field(default_factory=list)
    seen: set[NormalizedDomain] = field(default_factory=set)
    queries: list[str] = field(default_factory=list)
    plans: int = 0
    searches: int = 0
    searches_failed: int = 0

    @property
    def full(self) -> bool:
        return len(self.new) >= RUN_DOMAIN_LIMIT


async def _plan(
    deps: PipelineDeps, request: SectorRunRequest, state: _SectorSearch
) -> list[DiscoveryQuery]:
    """One planning call. Returns only queries not yet run, within the search cap."""
    state.plans += 1
    async with deps.llm_semaphore:
        plan_run = await run_discovery(
            deps.discovery_agent,
            model=deps.model,
            cfg=deps.settings.llm,
            deps=DiscoveryDeps(
                request=request,
                max_queries=deps.settings.pipeline.discovery_max_queries,
                round_number=state.plans,
                previous_queries=tuple(state.queries),
                known_domains=tuple(state.known[:DISCOVERY_MAX_KNOWN_IN_PROMPT]),
            ),
        )

    await deps.budget.record("llm", plan_run.requests)

    asked = {query.casefold() for query in state.queries}
    fresh: list[DiscoveryQuery] = []
    for query in plan_run.output.queries:
        key = query.query.casefold()
        if key not in asked:
            asked.add(key)
            fresh.append(query)
    return fresh[: DISCOVERY_MAX_SEARCHES - state.searches]


async def _search(
    deps: PipelineDeps, queries: list[DiscoveryQuery], state: _SectorSearch
) -> list[tuple[DiscoveryQuery, SearchResult]]:
    """Run the searches; raise the first error only if every one failed."""
    state.searches += len(queries)
    state.queries.extend(query.query for query in queries)
    results = await asyncio.gather(
        # Only the result URLs are used, so whole pages would be paid for nothing.
        *(deps.search_client.search(q, depth="basic", raw=False) for q in queries),
        return_exceptions=True,
    )

    succeeded: list[tuple[DiscoveryQuery, SearchResult]] = []
    first_error: UpstreamError | None = None
    for query, result in zip(queries, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, UpstreamError):
                raise result
            if first_error is None:
                first_error = result
            state.searches_failed += 1
        else:
            succeeded.append((query, result))

    if not succeeded and first_error is not None:
        raise first_error
    return succeeded


def _candidates(
    succeeded: list[tuple[DiscoveryQuery, SearchResult]],
    never: frozenset[str],
    seen: set[NormalizedDomain],
) -> list[NormalizedDomain]:
    """Domains of the results, in order, not excluded and not seen before."""
    found: list[NormalizedDomain] = []
    local: set[NormalizedDomain] = set()
    for query, result in succeeded:
        excluded = set(query.exclude_domains)
        for doc in result.documents:
            domain = normalize_domain(str(doc.url))
            if (
                domain is None
                or is_excluded(domain, never)
                or domain in excluded
                or domain in seen
                or domain in local
            ):
                continue
            local.add(domain)
            found.append(domain)
    return found


async def _absorb(
    deps: PipelineDeps, state: _SectorSearch, candidates: list[NormalizedDomain]
) -> int:
    """Count the candidates that are not leads yet; return how many were added."""
    if not candidates:
        return 0
    async with session_scope(deps.session_factory) as session:
        existing = await LeadRepository(session).existing_domains(candidates)
    added = 0
    for domain in candidates:
        if state.full:
            break
        state.seen.add(domain)
        state.known.append(domain)
        if domain not in existing:
            state.new.append(domain)
            added += 1
    return added


async def _round(
    deps: PipelineDeps,
    request: SectorRunRequest,
    state: _SectorSearch,
    never: frozenset[str],
) -> int:
    queries = await _plan(deps, request, state)
    if not queries:
        return 0
    succeeded = await _search(deps, queries, state)
    return await _absorb(deps, state, _candidates(succeeded, never, state.seen))


async def _research_spent(deps: PipelineDeps) -> bool:
    try:
        return await deps.budget.is_exhausted("llm") or await deps.budget.is_exhausted(
            "tavily"
        )
    except RedisError:
        # Unknown is treated as spent: keep what the run already has.
        return True


async def _discover_sector_domains(
    deps: PipelineDeps,
    request: SectorRunRequest,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[NormalizedDomain], int]:
    """
    Find up to RUN_DOMAIN_LIMIT domains that are not leads yet.

    The first round fails the run as before. Follow-up rounds are best effort:
    a failure, timeout, spent budget or the time cutoff ends the search and
    keeps what was found.
    """
    started = clock()
    never = excluded_domains(deps.settings.pipeline.exclude_domains)
    state = _SectorSearch()

    await _round(deps, request, state, never)

    stop = "limit"
    while not state.full:
        if state.plans >= DISCOVERY_MAX_PLANNING_CALLS:
            stop = "planning_cap"
            break
        if state.searches >= DISCOVERY_MAX_SEARCHES:
            stop = "search_cap"
            break
        if clock() - started >= DISCOVERY_FOLLOWUP_CUTOFF_S:
            stop = "time"
            break
        if await _research_spent(deps):
            stop = "budget"
            break
        try:
            async with asyncio.timeout(DISCOVERY_FOLLOWUP_ROUND_TIMEOUT_S):
                added = await _round(deps, request, state, never)
        except (UpstreamError, TimeoutError) as exc:
            stop = f"error:{type(exc).__name__}"
            break
        if added == 0:
            stop = "no_new_domains"
            break

    _logger.info(
        "sector discovery new=%d known=%d plans=%d searches=%d "
        "searches_failed=%d stop=%s",
        len(state.new),
        len(state.known) - len(state.new),
        state.plans,
        state.searches,
        state.searches_failed,
        stop,
    )
    return state.new, state.searches_failed


async def _sector_budget_exhausted(deps: PipelineDeps, run_id: uuid.UUID) -> bool:
    """True when an unfinished sector run cannot be afforded right now."""
    async with session_scope(deps.session_factory) as session:
        run = await RunRepository(session).get(run_id)
    if run is None or run.status in TERMINAL_RUN_STATES:
        return False
    request = STORED_RUN_ADAPTER.validate_python(run.input_params)
    if not isinstance(request, SectorRunRequest):
        return False
    return await deps.budget.is_exhausted("tavily") or await deps.budget.is_exhausted(
        "llm"
    )


async def discover_run(
    deps: PipelineDeps,
    run_id: uuid.UUID,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> DiscoveryOutcome:
    if await _sector_budget_exhausted(deps, run_id):
        return DiscoveryOutcome(
            run_id=run_id,
            inserted=0,
            pending_lead_ids=[],
            searches_failed=0,
            skipped=True,
            deferred=True,
        )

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

    request = STORED_RUN_ADAPTER.validate_python(run.input_params)

    if isinstance(request, SeedRunRequest):
        # Checked again here: the exclusion list may have changed since create.
        # The run limit is checked only when a run is created, so a run stored
        # before LG-015 keeps all of its seeds.
        excluded = excluded_domains(deps.settings.pipeline.exclude_domains)
        domains = [
            domain
            for domain in normalize_many(request.seed_domains)[0]
            if not is_excluded(domain, excluded)
        ]
        searches_failed = 0
    else:
        domains, searches_failed = await _discover_sector_domains(
            deps, request, clock=clock
        )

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
