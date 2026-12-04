import logging
import uuid
from typing import Annotated

from taskiq import Context, TaskiqDepends

from leadgen.services.contacts import enrich_contacts
from leadgen.services.deps import PipelineDeps
from leadgen.workers.lifecycle import get_pipeline
from leadgen.workers.stage import run_stage

_logger = logging.getLogger(__name__)


async def enrich_contacts_task(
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
        stage="contacts",
        subject="lead",
        subject_id=lead_id,
        pipeline=pipeline,
        message=context.message,
        max_retries=pipeline.settings.worker.max_retries,
        call=lambda: enrich_contacts(pipeline, lead_id),
    )

    if outcome.deferred:
        _logger.info("contacts deferred lead_id=%s reason=budget", lead_id)
        return

    if outcome.skipped:
        _logger.debug("contacts skipped lead_id=%s", lead_id)
        return

    _logger.info(
        "contacts completed lead_id=%s status=%s saved_count=%d",
        lead_id,
        outcome.status,
        outcome.saved_count,
    )
