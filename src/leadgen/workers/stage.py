import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Literal

from taskiq import TaskiqMessage

from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import ErrorLogEntry
from leadgen.services.deps import PipelineDeps
from leadgen.services.failures import (
    fail_contacts,
    fail_lead,
    fail_run,
    note_lead_error,
)
from leadgen.workers.exceptions import TerminalTaskError, is_retryable
from leadgen.workers.middleware import current_attempt, is_last_attempt

_logger = logging.getLogger(__name__)


async def run_stage[T](
    *,
    stage: Literal["discovery", "enrichment", "qualification", "indexing", "contacts"],
    subject: Literal["lead", "run"],
    subject_id: uuid.UUID,
    pipeline: PipelineDeps,
    message: TaskiqMessage,
    max_retries: int,
    call: Callable[[], Awaitable[T]],
) -> T:
    """
    Run one service call and record any failure.

    Error log stages: the TASK_QUALIFY worker records errors under
    stage="qualification", while sweeper lease exhaustion records
    stage="enrichment". Both end the lead in FAILED.

    The "contacts" stage never touches the lead's own status: it only moves the
    lead's contact search to FAILED. Its error text is always redacted, and the
    exception raised to Taskiq never carries the original message.
    """
    try:
        return await call()
    except Exception as exc:
        retryable = is_retryable(exc)
        attempt = current_attempt(message)
        last = is_last_attempt(message, max_retries)
        will_retry = retryable and not last
        if stage == "contacts":
            entry = ErrorLogEntry.redacted(
                stage=stage,
                exc=exc,
                retryable=will_retry,
                attempt=attempt,
            )
        else:
            entry = ErrorLogEntry.from_exception(
                stage=stage,
                exc=exc,
                retryable=will_retry,
                attempt=attempt,
            )

        level = logging.WARNING if will_retry else logging.ERROR
        _logger.log(
            level,
            "stage failed task=%s stage=%s subject_id=%s "
            "attempt=%s retryable=%s error_type=%s",
            message.task_name,
            stage,
            subject_id,
            attempt,
            will_retry,
            entry.error_type,
            extra={
                "task": message.task_name,
                "stage": stage,
                "subject_id": str(subject_id),
                "attempt": attempt,
                "retryable": will_retry,
                "error_type": entry.error_type,
            },
        )

        if subject == "lead" and stage in ("enrichment", "qualification"):
            recorded = (
                await note_lead_error(pipeline, subject_id, entry)
                if will_retry
                else await fail_lead(pipeline, subject_id, entry)
            )
            if not recorded:
                _logger.warning(
                    "failed to persist lead error task=%s stage=%s subject_id=%s",
                    message.task_name,
                    stage,
                    subject_id,
                )
        elif subject == "lead" and stage == "contacts":
            recorded = (
                await note_lead_error(pipeline, subject_id, entry)
                if will_retry
                else await fail_contacts(pipeline, subject_id, entry)
            )
            if not recorded:
                _logger.warning(
                    "failed to persist lead error task=%s stage=%s subject_id=%s",
                    message.task_name,
                    stage,
                    subject_id,
                )
        elif subject == "lead" and stage == "indexing":
            recorded = await note_lead_error(pipeline, subject_id, entry)
            if not recorded:
                _logger.warning(
                    "failed to persist lead error task=%s stage=%s subject_id=%s",
                    message.task_name,
                    stage,
                    subject_id,
                )
        elif subject == "run" and not will_retry:
            recorded = await fail_run(pipeline, subject_id, entry)
            if not recorded:
                _logger.warning(
                    "failed to persist run error task=%s stage=%s subject_id=%s",
                    message.task_name,
                    stage,
                    subject_id,
                )

        if will_retry:
            if stage == "contacts":
                raise UpstreamError(
                    service="contacts",
                    retryable=True,
                    status_code=None,
                    error_type=entry.error_type,
                ) from None
            raise
        if stage == "contacts":
            raise TerminalTaskError(stage, entry.error_type) from None
        raise TerminalTaskError(stage, entry.error_type) from exc
