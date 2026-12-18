import logging
from typing import Annotated

from taskiq import TaskiqDepends

from leadgen.domain.contacts import ContactAccessActor
from leadgen.services.contacts import purge_expired
from leadgen.services.deps import PipelineDeps
from leadgen.workers.exceptions import TerminalTaskError
from leadgen.workers.lifecycle import get_pipeline

_logger = logging.getLogger(__name__)


async def purge_contacts_task(
    pipeline: Annotated[PipelineDeps, TaskiqDepends(get_pipeline)],
) -> None:
    """Apply the contact retention period. Not retried: it runs again tomorrow."""
    retention_days = pipeline.settings.contacts.retention_days
    if retention_days is None:
        _logger.info("contacts purge skipped: retention disabled")
        return

    try:
        outcome = await purge_expired(
            pipeline.session_factory,
            retention_days=retention_days,
            actor=ContactAccessActor.WORKER,
        )
    except Exception as exc:
        # The original text could hold personal data, so only the type is kept.
        _logger.error("contacts purge failed error_type=%s", type(exc).__name__)
        raise TerminalTaskError("contacts", type(exc).__name__) from None

    _logger.info(
        "contacts purge completed leads=%d contacts_deleted=%d "
        "leads_reset=%d events_deleted=%d site_contacts_deleted=%d",
        outcome.leads_purged,
        outcome.contacts_deleted,
        outcome.leads_reset,
        outcome.events_deleted,
        outcome.site_contacts_deleted,
    )
