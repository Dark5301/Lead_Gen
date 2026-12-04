from fastapi import APIRouter, Response

from leadgen.api.deps import PipelineDep
from leadgen.domain.schemas import SystemMeta
from leadgen.services.meta import get_meta

router = APIRouter(prefix="/meta")


@router.get("")
async def read_meta(response: Response, pipeline: PipelineDep) -> SystemMeta:
    response.headers["Cache-Control"] = "no-store"
    return await get_meta(pipeline)
