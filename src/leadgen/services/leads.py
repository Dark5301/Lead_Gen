import base64
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, LeadResearch
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.research import ResearchRepository
from leadgen.domain.company_research import CUT_SHORT_REASONS, RESEARCH_PIECES
from leadgen.domain.company_size import size_label
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import InvalidCursorError
from leadgen.domain.schemas import (
    CheckedSize,
    CompanyQualificationV5,
    FailureKind,
    InternalContract,
    LeadDetail,
    LeadListParams,
    LeadRead,
    LeadResearchRead,
    Page,
    PossibleDuplicate,
    StatedSizeQuote,
)
from leadgen.services.deps import PipelineDeps
from leadgen.services.evidence import SITE_REFUSED

_COLUMNS: Final[frozenset[str]] = frozenset(Lead.__table__.columns.keys())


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


def _size_quote(size: CheckedSize | None) -> StatedSizeQuote | None:
    return None if size is None else StatedSizeQuote(text=size.text, url=size.url)


def _judged(lead: Lead, *, quotes: bool) -> dict[str, Any]:
    """What a v5 qualification says about the company; nothing for older leads."""
    # Older rows are not parsed: one odd row must never break a whole list.
    if lead.qualification is None or lead.prompt_version != "v5":
        return {}
    stored = CompanyQualificationV5.model_validate(lead.qualification)
    employees, locations = stored.stated_employees, stored.stated_locations
    counts = (
        None if employees is None else employees.count,
        None if locations is None else locations.count,
    )
    fields: dict[str, Any] = {
        "business_type": stored.business_type,
        "size_label": size_label(*counts),
        "stated_employees": counts[0],
        "stated_locations": counts[1],
        "rejection_reasons": stored.rejection_reasons,
    }
    if quotes:
        fields |= {
            "stated_employees_quote": _size_quote(employees),
            "stated_locations_quote": _size_quote(locations),
        }
    return fields


def _failure_kind(lead: Lead) -> FailureKind | None:
    if lead.status != LeadStatus.FAILED:
        return None
    last = lead.error_logs[-1] if lead.error_logs else {}
    return "site_refused" if last.get("error_type") == SITE_REFUSED else "other"


def _research_view(row: LeadResearch) -> LeadResearchRead:
    pieces = row.pieces or {}
    return LeadResearchRead.model_validate(
        {
            "created_at": row.created_at,
            "trigger": row.trigger,
            "mode": row.mode,
            "pieces": [
                {"piece": piece} | pieces[piece]
                for piece in RESEARCH_PIECES
                if piece in pieces
            ],
            "credits_used": row.credits_used,
            "cut_short": row.stop_reason in CUT_SHORT_REASONS,
            "status_before": row.status_before,
            "score_before": row.score_before,
            "status_after": row.status_after,
            "score_after": row.score_after,
        }
    )


def _view[T: LeadRead](
    model: type[T],
    lead: Lead,
    originals: Mapping[uuid.UUID, str],
    research: LeadResearch | None,
) -> T:
    fields = {
        name: getattr(lead, name) for name in model.model_fields if name in _COLUMNS
    }
    fields |= _judged(lead, quotes=issubclass(model, LeadDetail))
    fields["failure_kind"] = _failure_kind(lead)
    if research is not None:
        fields["research"] = _research_view(research)
    if lead.duplicate_of is not None and lead.duplicate_of in originals:
        fields["possible_duplicate_of"] = PossibleDuplicate(
            id=lead.duplicate_of, domain=originals[lead.duplicate_of]
        )
    return model.model_validate(fields)


async def lead_views[T: LeadRead](
    session: AsyncSession,
    model: type[T],
    leads: Sequence[Lead],
    *,
    research: LeadResearch | None = None,
) -> list[T]:
    """
    The leads as the API shows them, in the same order.

    One extra query at most, however many leads: the domains of the originals, and
    only when one of the leads is a possible duplicate. ``research`` is for the
    detail of one lead.
    """
    originals = await LeadRepository(session).domains_by_id(
        {lead.duplicate_of for lead in leads if lead.duplicate_of is not None}
    )
    return [_view(model, lead, originals, research) for lead in leads]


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
        items = await lead_views(session, LeadRead, page)

    next_cursor: str | None = None
    if len(rows) > params.limit:
        last = page[-1]
        next_cursor = _encode_cursor(last.created_at, last.id)

    return Page[LeadRead](items=items, next_cursor=next_cursor)


async def get_lead(deps: PipelineDeps, lead_id: uuid.UUID) -> LeadRead | None:
    async with session_scope(deps.session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])
        views = await lead_views(session, LeadRead, leads)
    return views[0] if views else None


async def get_lead_detail(deps: PipelineDeps, lead_id: uuid.UUID) -> LeadDetail | None:
    async with session_scope(deps.session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])
        views = await lead_views(
            session,
            LeadDetail,
            leads,
            research=await ResearchRepository(session).latest(lead_id),
        )
    return views[0] if views else None
