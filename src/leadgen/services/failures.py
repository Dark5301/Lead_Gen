import uuid

from leadgen.db.engine import session_scope
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.errors import (
    LeadNotFoundError,
    RunNotFoundError,
    RunStaleStateError,
    StaleStateError,
)
from leadgen.domain.schemas import ErrorLogEntry
from leadgen.services.deps import PipelineDeps


async def fail_lead(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
    entry: ErrorLogEntry,
) -> bool:
    async with session_scope(deps.session_factory) as session:
        try:
            await LeadRepository(session).mark_failed(lead_id, entry)
        except LeadNotFoundError, StaleStateError:
            return False
    return True


async def fail_contacts(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
    entry: ErrorLogEntry,
) -> bool:
    """
    Mark a lead's contact search FAILED. The lead's own status is not touched.

    Returns False when the lead is missing or its search is not in flight.
    """
    async with session_scope(deps.session_factory) as session:
        return await ContactRepository(session).fail(lead_id, entry)


async def note_lead_error(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
    entry: ErrorLogEntry,
) -> bool:
    async with session_scope(deps.session_factory) as session:
        try:
            await LeadRepository(session).append_error(lead_id, entry)
        except LeadNotFoundError:
            return False
    return True


async def fail_run(
    deps: PipelineDeps,
    run_id: uuid.UUID,
    entry: ErrorLogEntry,
) -> bool:
    async with session_scope(deps.session_factory) as session:
        try:
            await RunRepository(session).mark_failed(run_id, entry)
        except RunNotFoundError, RunStaleStateError:
            return False
    return True
