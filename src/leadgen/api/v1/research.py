import logging
import uuid
from typing import Final

from fastapi import APIRouter, HTTPException, Response

from leadgen.api.deps import BrokerDep, PipelineDep
from leadgen.domain.enums import ResearchStatus
from leadgen.domain.schemas import ResearchAgainQueue, ResearchAgainResponse
from leadgen.services.research_again import (
    request_research_again,
    research_again_queue,
)
from leadgen.workers.kick import kick_research_again

_CONFLICTS: Final[dict[str, str]] = {
    "in_flight": "research in progress",
    "contacts_in_flight": "contacts search in progress",
    "not_finished": "lead not finished",
    "full": "research again limit reached",
}

_logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/research-again")
async def read_research_again(
    response: Response, pipeline: PipelineDep
) -> ResearchAgainQueue:
    """The leads that are being researched again, and what one may cost."""
    response.headers["Cache-Control"] = "no-store"
    return await research_again_queue(pipeline)


@router.post("/leads/{lead_id}/research-again", status_code=202)
async def research_again_route(
    lead_id: uuid.UUID, pipeline: PipelineDep, broker: BrokerDep
) -> ResearchAgainResponse:
    result = await request_research_again(pipeline, lead_id)
    if result == "missing":
        raise HTTPException(status_code=404, detail="not found")
    if result in _CONFLICTS:
        raise HTTPException(status_code=409, detail=_CONFLICTS[result])

    try:
        await kick_research_again(broker, lead_id)
    except Exception as exc:
        # The request is saved; the sweeper will pick it up.
        _logger.warning(
            "failed to enqueue research again lead_id=%s error_type=%s",
            lead_id,
            type(exc).__name__,
        )
    return ResearchAgainResponse(
        lead_id=lead_id, research_status=ResearchStatus.WAITING
    )
