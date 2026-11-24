import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from taskiq import AsyncBroker, Context, TaskiqDepends
from taskiq.kicker import AsyncKicker

from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.schemas import ErrorLogEntry
from leadgen.services.deps import PipelineDeps
from leadgen.services.failures import fail_lead
from leadgen.workers.lifecycle import get_pipeline
from leadgen.workers.names import TASK_DISCOVER, TASK_INDEX, TASK_QUALIFY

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


async def sweep_stale(
    context: Annotated[Context, TaskiqDepends()],
    pipeline: Annotated[PipelineDeps, TaskiqDepends(get_pipeline)],
) -> None:
    sweeper = pipeline.settings.sweeper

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

    async with session_scope(pipeline.session_factory) as session:
        stale_enriching = await LeadRepository(session).claim_stale(
            LeadStatus.ENRICHING,
            older_than_s=sweeper.enriching_stale_s,
            limit=sweeper.batch_size,
        )
    enriching_failed = 0
    enriching_retried = 0
    for lead_id, attempt_count in stale_enriching:
        if attempt_count >= sweeper.max_enrich_attempts:
            entry = ErrorLogEntry(
                stage="enrichment",
                error_type="LeaseExhausted",
                message="max enrichment attempts exhausted",
                retryable=False,
                attempt=attempt_count,
                at=datetime.now(UTC),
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

    _logger.info(
        "sweeper completed runs_claimed=%d runs_kicked=%d "
        "discovered_claimed=%d discovered_kicked=%d "
        "enriching_retried=%d enriching_failed=%d "
        "qualified_claimed=%d qualified_kicked=%d "
        "index_exceeded=%d",
        len(stale_runs),
        runs_kicked,
        len(stale_discovered),
        discovered_kicked,
        enriching_retried,
        enriching_failed,
        len(stale_qualified),
        qualified_kicked,
        exceeded_count,
    )
