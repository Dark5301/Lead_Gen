import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response

from leadgen.api.deps import BrokerDep, PipelineDep
from leadgen.domain.schemas import (
    Page,
    RunCreateRequest,
    RunCreateResponse,
    RunListItem,
    RunListParams,
    RunRead,
)
from leadgen.services.runs import create_run, get_run, list_runs
from leadgen.workers.kick import kick_discovery

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/runs")


@router.post("", status_code=202)
async def submit_run(
    body: RunCreateRequest,
    response: Response,
    pipeline: PipelineDep,
    broker: BrokerDep,
) -> RunCreateResponse:
    result = await create_run(pipeline, body)
    response.headers["Location"] = f"/v1/runs/{result.run_id}"

    try:
        await kick_discovery(broker, result.run_id)
    except Exception:
        logger.exception("failed to enqueue discovery for run %s", result.run_id)

    return result


@router.get("")
async def list_runs_route(
    params: Annotated[RunListParams, Query()],
    pipeline: PipelineDep,
) -> Page[RunListItem]:
    return await list_runs(pipeline, params)


@router.get("/{run_id}")
async def read_run(
    run_id: uuid.UUID,
    pipeline: PipelineDep,
) -> RunRead:
    run = await get_run(pipeline, run_id)

    if run is None:
        raise HTTPException(
            status_code=404,
            detail="not found",
        )

    return run
