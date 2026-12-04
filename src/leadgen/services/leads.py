import base64
import uuid
from datetime import datetime

from pydantic import AwareDatetime

from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.errors import InvalidCursorError
from leadgen.domain.schemas import (
    InternalContract,
    LeadDetail,
    LeadListParams,
    LeadRead,
    Page,
)
from leadgen.services.deps import PipelineDeps


class _Cursor(InternalContract):
    c: AwareDatetime
    i: uuid.UUID


def _encode_cursor(created_at: datetime, lead_id: uuid.UUID) -> str:
    payload = _Cursor(c=created_at, i=lead_id).model_dump_json()
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
        parsed = _Cursor.model_validate_json(raw)
    except ValueError as exc:
        raise InvalidCursorError from exc
    return parsed.c, parsed.i


async def list_leads(deps: PipelineDeps, params: LeadListParams) -> Page[LeadRead]:
    after = _decode_cursor(params.cursor) if params.cursor is not None else None

    async with session_scope(deps.session_factory) as session:
        rows = await LeadRepository(session).list_page(
            status=params.status,
            min_score=params.min_score,
            limit=params.limit,
            after=after,
            run_id=params.run_id,
            contacts_status=params.contacts_status,
        )

    page = rows[: params.limit]
    next_cursor: str | None = None
    if len(rows) > params.limit:
        last = page[-1]
        next_cursor = _encode_cursor(last.created_at, last.id)

    return Page[LeadRead](
        items=[LeadRead.model_validate(lead) for lead in page],
        next_cursor=next_cursor,
    )


async def get_lead(deps: PipelineDeps, lead_id: uuid.UUID) -> LeadRead | None:
    async with session_scope(deps.session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])

    if not leads:
        return None
    return LeadRead.model_validate(leads[0])


async def get_lead_detail(deps: PipelineDeps, lead_id: uuid.UUID) -> LeadDetail | None:
    async with session_scope(deps.session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])

    if not leads:
        return None
    return LeadDetail.model_validate(leads[0])
