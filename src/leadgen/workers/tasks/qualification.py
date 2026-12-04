import logging
import uuid
from typing import Annotated, Any

from taskiq import Context, TaskiqDepends
from taskiq.kicker import AsyncKicker

from leadgen.services.deps import PipelineDeps
from leadgen.services.qualification import enrich_and_qualify
from leadgen.workers.lifecycle import get_pipeline
from leadgen.workers.names import TASK_CONTACTS, TASK_INDEX
from leadgen.workers.stage import run_stage

_logger = logging.getLogger(__name__)


async def enrich_and_qualify_task(
    subject_id: str,
    context: Annotated[Context, TaskiqDepends()],
    pipeline: Annotated[PipelineDeps, TaskiqDepends(get_pipeline)],
) -> None:
    try:
        lead_id = uuid.UUID(subject_id)
    except ValueError:
        _logger.error("invalid lead_id payload: %r", subject_id)
        return

    outcome = await run_stage(
        stage="qualification",
        subject="lead",
        subject_id=lead_id,
        pipeline=pipeline,
        message=context.message,
        max_retries=pipeline.settings.worker.max_retries,
        call=lambda: enrich_and_qualify(pipeline, lead_id),
    )

    if outcome.deferred:
        _logger.info("qualification deferred lead_id=%s reason=budget", lead_id)
        return

    if outcome.skipped:
        _logger.debug("qualification skipped lead_id=%s", lead_id)
        return

    if outcome.index_required:
        try:
            await AsyncKicker[Any, Any](
                TASK_INDEX,
                broker=context.broker,
                labels={},
            ).kiq(str(lead_id))
        except Exception as exc:
            _logger.warning(
                "failed to kick task=%s lead_id=%s error_type=%s",
                TASK_INDEX,
                lead_id,
                type(exc).__name__,
            )

    if outcome.contacts_required:
        try:
            await AsyncKicker[Any, Any](
                TASK_CONTACTS,
                broker=context.broker,
                labels={},
            ).kiq(str(lead_id))
        except Exception as exc:
            _logger.warning(
                "failed to kick task=%s lead_id=%s error_type=%s",
                TASK_CONTACTS,
                lead_id,
                type(exc).__name__,
            )

    _logger.info(
        "qualification completed lead_id=%s status=%s index_required=%s",
        lead_id,
        outcome.status,
        outcome.index_required,
    )
