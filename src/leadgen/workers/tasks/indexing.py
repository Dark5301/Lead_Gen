import logging
import uuid
from typing import Annotated

from taskiq import Context, TaskiqDepends

from leadgen.services.deps import PipelineDeps
from leadgen.services.indexing import index_lead
from leadgen.workers.lifecycle import get_pipeline
from leadgen.workers.stage import run_stage

_logger = logging.getLogger(__name__)


async def index_lead_task(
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
        stage="indexing",
        subject="lead",
        subject_id=lead_id,
        pipeline=pipeline,
        message=context.message,
        max_retries=pipeline.settings.worker.max_retries,
        call=lambda: index_lead(pipeline, lead_id),
    )

    if outcome.skipped:
        _logger.debug("indexing skipped lead_id=%s", lead_id)
        return

    _logger.info(
        "indexing completed lead_id=%s indexed=%s",
        lead_id,
        outcome.indexed,
    )
