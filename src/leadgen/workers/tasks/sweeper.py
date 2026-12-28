import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from taskiq import AsyncBroker, Context, TaskiqDepends
from taskiq.kicker import AsyncKicker

from leadgen.db.engine import session_scope
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.research import ResearchAgainRepository
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.contacts import ContactSearchStatus, hunter_search_credits
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.schemas import MAX_ATTEMPT, ErrorLogEntry
from leadgen.services.deps import PipelineDeps
from leadgen.services.failures import fail_contacts, fail_lead
from leadgen.workers.lifecycle import get_pipeline
from leadgen.workers.names import (
    TASK_CONTACTS,
    TASK_DISCOVER,
    TASK_INDEX,
    TASK_QUALIFY,
    TASK_RESEARCH_AGAIN,
)

_logger = logging.getLogger(__name__)


async def _safe_kick(
    broker: AsyncBroker,
    task_name: str,
    subject_id: uuid.UUID,
) -> bool:
    try:
        await AsyncKicker[Any, Any](
            task_name,
            broker=broker,
            labels={},
        ).kiq(str(subject_id))
    except Exception:
        _logger.exception(
            "sweeper failed to kick task=%s subject_id=%s",
            task_name,
            subject_id,
        )
        return False
    return True


def _exhausted_entry(
    *,
    stage: Literal["enrichment", "contacts"],
    error_type: str,
    message: str,
    attempt: int,
) -> ErrorLogEntry:
    return ErrorLogEntry(
        stage=stage,
        error_type=error_type,
        message=message,
        retryable=False,
        attempt=min(attempt, MAX_ATTEMPT),
        at=datetime.now(UTC),
    )


async def _fail_contacts_quietly(
    pipeline: PipelineDeps,
    lead_id: uuid.UUID,
    entry: ErrorLogEntry,
) -> bool:
    try:
        return await fail_contacts(pipeline, lead_id, entry)
    except Exception as exc:
        _logger.warning(
            "sweeper failed to mark contacts failed lead_id=%s error_type=%s",
            lead_id,
            type(exc).__name__,
        )
        return False


async def _sweep_contacts(
    context: Context,
    pipeline: PipelineDeps,
) -> None:
    sweeper = pipeline.settings.sweeper
    cfg = pipeline.settings.contacts

    async with session_scope(pipeline.session_factory) as session:
        repo = ContactRepository(session)
        stale_pending = await repo.claim_stale_pending(
            older_than_s=cfg.pending_stale_s,
            limit=sweeper.batch_size,
        )
        stale_searching = await repo.claim_stale(
            ContactSearchStatus.SEARCHING,
            older_than_s=cfg.searching_stale_s,
            limit=sweeper.batch_size,
        )

    pending_kicked = 0
    pending_failed = 0
    for lead_id, kicks in stale_pending:
        if kicks > cfg.max_pending_kicks:
            entry = _exhausted_entry(
                stage="contacts",
                error_type="PendingExhausted",
                message="max pending contact kicks exhausted",
                attempt=kicks,
            )
            if await _fail_contacts_quietly(pipeline, lead_id, entry):
                pending_failed += 1
        elif await _safe_kick(context.broker, TASK_CONTACTS, lead_id):
            pending_kicked += 1

    searching_kicked = 0
    searching_failed = 0
    for lead_id, attempts in stale_searching:
        if attempts >= cfg.max_attempts:
            entry = _exhausted_entry(
                stage="contacts",
                error_type="LeaseExhausted",
                message="max contacts attempts exhausted",
                attempt=attempts,
            )
            if await _fail_contacts_quietly(pipeline, lead_id, entry):
                searching_failed += 1
        elif await _safe_kick(context.broker, TASK_CONTACTS, lead_id):
            searching_kicked += 1

    _logger.info(
        "sweeper contacts pending_claimed=%d pending_kicked=%d pending_failed=%d "
        "searching_claimed=%d searching_kicked=%d searching_failed=%d",
        len(stale_pending),
        pending_kicked,
        pending_failed,
        len(stale_searching),
        searching_kicked,
        searching_failed,
    )


async def _sweep_research_again(
    context: Context, pipeline: PipelineDeps, *, blocked: bool
) -> None:
    """
    Recover leads that are researched again (LG-020).

    One whose worker is lost waits again, or fails after too many attempts. Waiting
    for credits is no attempt: nothing is started before they are back.
    """
    sweeper = pipeline.settings.sweeper
    async with session_scope(pipeline.session_factory) as session:
        repo = ResearchAgainRepository(session)
        waiting, failed = await repo.recover_running(
            older_than_s=sweeper.enriching_stale_s,
            limit=sweeper.batch_size,
            max_attempts=sweeper.max_enrich_attempts,
        )
        if not blocked:
            waiting += await repo.claim_waiting(
                older_than_s=sweeper.discovered_stale_s, limit=sweeper.batch_size
            )
    kicked = 0
    if not blocked:
        for lead_id in waiting:
            if await _safe_kick(context.broker, TASK_RESEARCH_AGAIN, lead_id):
                kicked += 1
    if waiting or failed:
        _logger.info(
            "sweeper research_again waiting=%d kicked=%d failed=%d",
            len(waiting),
            kicked,
            failed,
        )


async def sweep_stale(
    context: Annotated[Context, TaskiqDepends()],
    pipeline: Annotated[PipelineDeps, TaskiqDepends(get_pipeline)],
) -> None:
    sweeper = pipeline.settings.sweeper
    deferred_phases: list[str] = []
    # While the research budget is spent, re-kicking would only defer again. In agent
    # mode a lead starts only when all its credits are left (LG-020).
    research = pipeline.settings.research
    research_blocked = await pipeline.budget.is_exhausted(
        "tavily", need=research.max_credits if research.mode == "agent" else 1
    ) or await pipeline.budget.is_exhausted("llm")

    async with session_scope(pipeline.session_factory) as session:
        stale_runs = await RunRepository(session).claim_stale(
            frozenset({RunStatus.PENDING, RunStatus.RUNNING}),
            older_than_s=sweeper.run_stale_s,
            limit=sweeper.batch_size,
        )
    runs_kicked = 0
    for run_id in stale_runs:
        if await _safe_kick(context.broker, TASK_DISCOVER, run_id):
            runs_kicked += 1

    stale_discovered: list[tuple[uuid.UUID, int]] = []
    if research_blocked:
        # Not claimed at all, so they are picked up right after the reset.
        deferred_phases.append("discovered")
    else:
        async with session_scope(pipeline.session_factory) as session:
            stale_discovered = await LeadRepository(session).claim_stale(
                LeadStatus.DISCOVERED,
                older_than_s=sweeper.discovered_stale_s,
                limit=sweeper.batch_size,
            )
    discovered_kicked = 0
    for lead_id, _ in stale_discovered:
        if await _safe_kick(context.broker, TASK_QUALIFY, lead_id):
            discovered_kicked += 1

    if research_blocked:
        deferred_phases.append("enriching")
    async with session_scope(pipeline.session_factory) as session:
        stale_enriching = await LeadRepository(session).claim_stale(
            LeadStatus.ENRICHING,
            older_than_s=sweeper.enriching_stale_s,
            limit=sweeper.batch_size,
            # Blocked: only claim the leases that are to be failed.
            min_attempts=sweeper.max_enrich_attempts if research_blocked else None,
        )
    enriching_failed = 0
    enriching_retried = 0
    for lead_id, attempt_count in stale_enriching:
        if attempt_count >= sweeper.max_enrich_attempts:
            entry = _exhausted_entry(
                stage="enrichment",
                error_type="LeaseExhausted",
                message="max enrichment attempts exhausted",
                attempt=attempt_count,
            )
            try:
                if await fail_lead(pipeline, lead_id, entry):
                    enriching_failed += 1
            except Exception:
                _logger.exception(
                    "sweeper failed to mark lead failed lead_id=%s",
                    lead_id,
                )
        elif await _safe_kick(context.broker, TASK_QUALIFY, lead_id):
            enriching_retried += 1

    await _sweep_research_again(context, pipeline, blocked=research_blocked)

    async with session_scope(pipeline.session_factory) as session:
        stale_qualified = await LeadRepository(session).claim_stale(
            LeadStatus.QUALIFIED,
            older_than_s=sweeper.qualified_stale_s,
            limit=sweeper.batch_size,
            max_index_errors=sweeper.max_index_errors,
        )
        exceeded_count = await LeadRepository(session).count_index_capped(
            max_index_errors=sweeper.max_index_errors,
        )
    if exceeded_count > 0:
        _logger.warning(
            "qualified leads exceeded max_index_errors count=%d max=%d",
            exceeded_count,
            sweeper.max_index_errors,
        )
    qualified_kicked = 0
    for lead_id, _ in stale_qualified:
        if await _safe_kick(context.broker, TASK_INDEX, lead_id):
            qualified_kicked += 1

    contacts_enabled = pipeline.contact_enricher is not None
    contacts_blocked = contacts_enabled and await pipeline.budget.is_exhausted(
        "hunter_search",
        need=hunter_search_credits(pipeline.settings.contacts.candidate_limit),
    )
    if contacts_blocked:
        deferred_phases.append("contacts")

    _logger.info(
        "sweeper completed runs_claimed=%d runs_kicked=%d "
        "discovered_claimed=%d discovered_kicked=%d "
        "enriching_retried=%d enriching_failed=%d "
        "qualified_claimed=%d qualified_kicked=%d "
        "index_exceeded=%d budget_deferred_phases=%s",
        len(stale_runs),
        runs_kicked,
        len(stale_discovered),
        discovered_kicked,
        enriching_retried,
        enriching_failed,
        len(stale_qualified),
        qualified_kicked,
        exceeded_count,
        ",".join(deferred_phases) or "none",
    )

    if contacts_enabled and not contacts_blocked:
        await _sweep_contacts(context, pipeline)
