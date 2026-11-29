import logging
import uuid

from fastapi import APIRouter, HTTPException, Response

from leadgen.api.deps import BrokerDep, PipelineDep
from leadgen.domain.schemas import RunCreateRequest, RunCreateResponse, RunRead
from leadgen.services.runs import create_run, get_run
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
