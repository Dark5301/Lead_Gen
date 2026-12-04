import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response

from leadgen.api.deps import PipelineDep
from leadgen.domain.schemas import (
    LeadDetail,
    LeadExportParams,
    LeadListParams,
    LeadRead,
    LeadSearchParams,
    Page,
)
from leadgen.services.exports import leads_csv
from leadgen.services.leads import get_lead, get_lead_detail, list_leads
from leadgen.services.search import search_leads

router = APIRouter(prefix="/leads")


@router.get("")
async def list_leads_route(
    params: Annotated[LeadListParams, Query()],
    pipeline: PipelineDep,
) -> Page[LeadRead]:
    return await list_leads(pipeline, params)


@router.get("/search")
async def search_leads_route(
    params: Annotated[LeadSearchParams, Query()],
    pipeline: PipelineDep,
) -> Page[LeadRead]:
    items = await search_leads(pipeline, params)
    return Page[LeadRead](items=items, next_cursor=None)


# Declared before "/{lead_id}", which would otherwise capture "export".
@router.get("/export", response_class=Response)
async def export_leads_route(
    params: Annotated[LeadExportParams, Query()],
    pipeline: PipelineDep,
) -> Response:
    export = await leads_csv(pipeline, params)
    filename = f"leads-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.csv"
    return Response(
        content=export.content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Export-Rows": str(export.rows),
            "X-Export-Truncated": "true" if export.truncated else "false",
        },
    )


@router.get("/{lead_id}")
async def read_lead(lead_id: uuid.UUID, pipeline: PipelineDep) -> LeadRead:
    lead = await get_lead(pipeline, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="not found")
    return lead


@router.get("/{lead_id}/detail")
async def read_lead_detail(lead_id: uuid.UUID, pipeline: PipelineDep) -> LeadDetail:
    lead = await get_lead_detail(pipeline, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="not found")
    return lead
