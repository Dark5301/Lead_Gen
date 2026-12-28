import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final

from pydantic_ai.usage import RunUsage
from redis.exceptions import RedisError

from leadgen.agents.deps import DiscoveryDeps
from leadgen.agents.discovery import run_discovery
from leadgen.agents.discovery_filter import (
    CandidateResult,
    DiscoveryCandidate,
    DiscoveryFilterDeps,
    accepted_drops,
    run_discovery_filter,
)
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
    DropReason,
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
DISCOVERY_MAX_SEARCHES: Final[int] = 10
# No follow-up round starts after this many seconds, and each one gets at most
# DISCOVERY_FOLLOWUP_ROUND_TIMEOUT_S, so a run ends inside the discovery
# task timeout (workers.names.DISCOVER_TIMEOUT_S).
DISCOVERY_FOLLOWUP_CUTOFF_S: Final[float] = 600.0
DISCOVERY_FOLLOWUP_ROUND_TIMEOUT_S: Final[float] = 300.0
# Bounds what a follow-up planning call is shown, so its prompt stays small.
DISCOVERY_MAX_KNOWN_IN_PROMPT: Final[int] = 60
# One filter call per round (LG-017-F1), with its wait for the LLM semaphore.
DISCOVERY_FILTER_TIMEOUT_S: Final[float] = 150.0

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

    run_id: uuid.UUID
    new: list[NormalizedDomain] = field(default_factory=list)
    known: list[NormalizedDomain] = field(default_factory=list)
    seen: set[NormalizedDomain] = field(default_factory=set)
    # Judged not worth research: seen, but never counted, stored or judged again.
    dropped: dict[NormalizedDomain, DropReason] = field(default_factory=dict)
    queries: list[str] = field(default_factory=list)
    plans: int = 0
    searches: int = 0
    searches_failed: int = 0
    # Rounds that had candidates to judge but got no verdict.
    filter_failed: int = 0

    @property
    def full(self) -> bool:
        return len(self.new) >= RUN_DOMAIN_LIMIT

    def dropped_for(self, reason: DropReason) -> int:
        return sum(r == reason for r in self.dropped.values())


@dataclass(frozen=True, slots=True)
class _RoundResult:
    """What one round added to the run and what the filter dropped."""

    added: int = 0
    dropped: int = 0


async def _plan(
    deps: PipelineDeps, request: SectorRunRequest, state: _SectorSearch
) -> list[DiscoveryQuery]:
    """One planning call. Returns only queries not yet run, within the search cap."""
    state.plans += 1
    usage = RunUsage()
    try:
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
                    known_domains=(*state.known, *state.dropped)[
                        :DISCOVERY_MAX_KNOWN_IN_PROMPT
                    ],
                ),
                usage=usage,
            )
    finally:
        # Counted even when the run failed: the requests were made.
        await deps.budget.record_llm(deps.settings.llm.model, usage)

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
        # The filter reads titles and snippets; whole pages would be paid for nothing.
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
) -> list[DiscoveryCandidate]:
    """
    Domains of the results, in order, not excluded and not seen before.

    Each one keeps every distinct result that named it.
    """
    found: dict[NormalizedDomain, dict[CandidateResult, None]] = {}
    for query, result in succeeded:
        excluded = set(query.exclude_domains)
        for doc in result.documents:
            domain = normalize_domain(str(doc.url))
            if (
                domain is None
                or is_excluded(domain, never)
                or domain in excluded
                or domain in seen
            ):
                continue
            shown = CandidateResult(url=str(doc.url), title=doc.title, snippet=doc.text)
            found.setdefault(domain, {})[shown] = None
    return [
        DiscoveryCandidate(domain=domain, results=tuple(results))
        for domain, results in found.items()
    ]


async def _judge(
    deps: PipelineDeps,
    request: SectorRunRequest,
    candidates: list[DiscoveryCandidate],
) -> dict[NormalizedDomain, DropReason] | str:
    """
    One filter call: the domains to drop, or a short reason why there is no verdict.

    Fails open: every error but a cancellation becomes a reason, so the caller
    keeps all candidates. The timeout of the round around it is a cancellation.
    """
    agent = deps.discovery_filter_agent
    if agent is None:
        return "no_agent"
    usage = RunUsage()
    started = finished = False
    try:
        if await deps.budget.is_exhausted("llm"):
            return "budget"
        filter_deps = DiscoveryFilterDeps.from_candidates(
            sector=request.sector, region=request.region, candidates=candidates
        )
        try:
            async with (
                asyncio.timeout(DISCOVERY_FILTER_TIMEOUT_S),
                deps.llm_semaphore,
            ):
                started = True
                run = await run_discovery_filter(
                    agent,
                    model=deps.model,
                    cfg=deps.settings.llm,
                    deps=filter_deps,
                    usage=usage,
                )
            finished = True
        finally:
            # A request that failed or timed out was made, but is not in ``usage``.
            if started:
                requests = usage.requests if finished else max(1, usage.requests)
                await deps.budget.record_llm(
                    deps.settings.llm.model, usage, requests=requests
                )
        accepted = accepted_drops(run.output.drops, filter_deps.evidence)
    except RedisError:
        return "redis"
    except UpstreamError as exc:
        return exc.error_type
    except Exception as exc:
        return type(exc).__name__
    return {candidates[index].domain: drop.reason for index, drop in accepted.items()}


async def _drop_unfit(
    deps: PipelineDeps,
    request: SectorRunRequest,
    state: _SectorSearch,
    candidates: list[DiscoveryCandidate],
) -> int:
    """Mark the candidates the filter drops as seen; return how many there were."""
    if not candidates:
        return 0
    verdict = await _judge(deps, request, candidates)
    if isinstance(verdict, str):
        state.filter_failed += 1
        _logger.warning(
            "discovery filter skipped run_id=%s round=%d reason=%s",
            state.run_id,
            state.plans,
            verdict,
        )
        return 0
    for domain, reason in verdict.items():
        state.seen.add(domain)
        state.dropped[domain] = reason
        _logger.info(
            "discovery candidate dropped run_id=%s domain=%s reason=%s",
            state.run_id,
            domain,
            reason,
        )
    return len(verdict)


async def _absorb(
    deps: PipelineDeps,
    request: SectorRunRequest,
    state: _SectorSearch,
    candidates: list[DiscoveryCandidate],
) -> _RoundResult:
    """Drop the candidates that do not fit, then count those that are not leads yet."""
    if not candidates:
        return _RoundResult()
    # Closed before the filter call: no session is held across network I/O.
    async with session_scope(deps.session_factory) as session:
        existing = await LeadRepository(session).existing_domains(
            [candidate.domain for candidate in candidates]
        )
    dropped = await _drop_unfit(
        deps, request, state, [c for c in candidates if c.domain not in existing]
    )
    added = 0
    for candidate in candidates:
        domain = candidate.domain
        if state.full:
            break
        if domain in state.dropped:
            continue
        state.seen.add(domain)
        state.known.append(domain)
        if domain not in existing:
            state.new.append(domain)
            added += 1
    return _RoundResult(added=added, dropped=dropped)


async def _round(
    deps: PipelineDeps,
    request: SectorRunRequest,
    state: _SectorSearch,
    never: frozenset[str],
) -> _RoundResult:
    queries = await _plan(deps, request, state)
    if not queries:
        return _RoundResult()
    succeeded = await _search(deps, queries, state)
    candidates = _candidates(succeeded, never, state.seen)
    return await _absorb(deps, request, state, candidates)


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
    run_id: uuid.UUID,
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
    state = _SectorSearch(run_id=run_id)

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
                result = await _round(deps, request, state, never)
        except (UpstreamError, TimeoutError) as exc:
            stop = f"error:{type(exc).__name__}"
            break
        # A round that only dropped candidates did find something new to look past.
        if result.added == 0 and result.dropped == 0:
            stop = "no_new_domains"
            break

    _logger.info(
        "sector discovery new=%d known=%d plans=%d searches=%d "
        "searches_failed=%d stop=%s dropped_kind=%d dropped_region=%d "
        "filter_failed=%d",
        len(state.new),
        len(state.known) - len(state.new),
        state.plans,
        state.searches,
        state.searches_failed,
        stop,
        state.dropped_for("not_a_distributor"),
        state.dropped_for("outside_region"),
        state.filter_failed,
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
            deps, request, run_id=run_id, clock=clock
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
