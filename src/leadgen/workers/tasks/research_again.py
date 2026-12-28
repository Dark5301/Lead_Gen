import logging
import uuid
from typing import Annotated, Any

from taskiq import Context, TaskiqDepends
from taskiq.kicker import AsyncKicker

from leadgen.services.deps import PipelineDeps
from leadgen.services.research_again import (
    ResearchAgainOutcome,
    fail_research_again,
    research_again,
)
from leadgen.services.site_contacts import capture_site_contacts
from leadgen.workers.exceptions import TerminalTaskError, is_retryable
from leadgen.workers.lifecycle import get_pipeline
from leadgen.workers.middleware import current_attempt, is_last_attempt
from leadgen.workers.names import TASK_CONTACTS, TASK_INDEX

_logger = logging.getLogger(__name__)


async def _research(
    context: Context, pipeline: PipelineDeps, lead_id: uuid.UUID
) -> ResearchAgainOutcome:
    """
    Run the service call; Taskiq retries what may pass, anything else ends it.

    Not ``run_stage``, whose failures end the lead or go into its error log. Here
    only the new attempt fails, and the lead stays what it was.
    """
    message = context.message
    attempt = current_attempt(message)
    try:
        return await research_again(pipeline, lead_id, retry=attempt > 0)
    except Exception as exc:
        max_retries = pipeline.settings.worker.max_retries
        will_retry = is_retryable(exc) and not is_last_attempt(message, max_retries)
        error_type = getattr(exc, "error_type", None) or type(exc).__name__
        _logger.log(
            logging.WARNING if will_retry else logging.ERROR,
            "research again attempt failed lead_id=%s attempt=%s retryable=%s "
            "error_type=%s",
            lead_id,
            attempt,
            will_retry,
            error_type,
        )
        if will_retry:
            raise
        await fail_research_again(pipeline, lead_id, error_type)
        raise TerminalTaskError("qualification", error_type) from exc


async def _kick(context: Context, task_name: str, lead_id: uuid.UUID) -> None:
    """The sweeper starts it later when this fails."""
    try:
        await AsyncKicker[Any, Any](task_name, broker=context.broker, labels={}).kiq(
            str(lead_id)
        )
    except Exception as exc:
        _logger.warning(
            "failed to kick task=%s lead_id=%s error_type=%s",
            task_name,
            lead_id,
            type(exc).__name__,
        )


async def research_again_task(
    subject_id: str,
    context: Annotated[Context, TaskiqDepends()],
    pipeline: Annotated[PipelineDeps, TaskiqDepends(get_pipeline)],
) -> None:
    try:
        lead_id = uuid.UUID(subject_id)
    except ValueError:
        _logger.error("invalid lead_id payload: %r", subject_id)
        return

    outcome = await _research(context, pipeline, lead_id)

    if outcome.deferred:
        _logger.info("research again deferred lead_id=%s reason=budget", lead_id)
        return
    if outcome.skipped:
        _logger.debug("research again skipped lead_id=%s", lead_id)
        return
    if outcome.error_type is not None:
        _logger.warning(
            "research again failed lead_id=%s error_type=%s",
            lead_id,
            outcome.error_type,
        )
        return

    # First of all: the lead is hidden from search until it is indexed again.
    if outcome.index_required:
        await _kick(context, TASK_INDEX, lead_id)
    if outcome.contacts_required:
        await _kick(context, TASK_CONTACTS, lead_id)
    if outcome.index_required:
        await capture_site_contacts(
            pipeline,
            lead_id,
            outcome.domain,
            outcome.site_documents,
            keep_old=outcome.has_site_contacts,
        )
    _logger.info(
        "research again completed lead_id=%s status=%s", lead_id, outcome.status
    )
