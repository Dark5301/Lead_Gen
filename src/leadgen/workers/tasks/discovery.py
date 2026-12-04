import logging
import uuid
from typing import Annotated, Any

from taskiq import Context, TaskiqDepends
from taskiq.kicker import AsyncKicker

from leadgen.services.deps import PipelineDeps
from leadgen.services.discovery import discover_run
from leadgen.workers.lifecycle import get_pipeline
from leadgen.workers.names import TASK_QUALIFY
from leadgen.workers.stage import run_stage

_logger = logging.getLogger(__name__)


async def discover_run_task(
    subject_id: str,
    context: Annotated[Context, TaskiqDepends()],
    pipeline: Annotated[PipelineDeps, TaskiqDepends(get_pipeline)],
) -> None:
    try:
        run_id = uuid.UUID(subject_id)
    except ValueError:
        _logger.error("invalid run_id payload: %r", subject_id)
        return

    outcome = await run_stage(
        stage="discovery",
        subject="run",
        subject_id=run_id,
        pipeline=pipeline,
        message=context.message,
        max_retries=pipeline.settings.worker.max_retries,
        call=lambda: discover_run(pipeline, run_id),
    )

    if outcome.deferred:
        _logger.info("discovery deferred run_id=%s reason=budget", run_id)
        return

    for lead_id in outcome.pending_lead_ids:
        await AsyncKicker[Any, Any](
            TASK_QUALIFY,
            broker=context.broker,
            labels={},
        ).kiq(str(lead_id))

    _logger.info(
        "discovery completed run_id=%s inserted=%d searches_failed=%d",
        run_id,
        outcome.inserted,
        outcome.searches_failed,
    )
