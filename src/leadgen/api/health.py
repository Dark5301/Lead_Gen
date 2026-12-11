import asyncio
import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from leadgen.api.deps import PipelineDep
from leadgen.db.engine import session_scope

router = APIRouter()
_log = logging.getLogger(__name__)


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(pipeline: PipelineDep) -> JSONResponse:
    try:
        async with (
            asyncio.timeout(pipeline.settings.api.ready_timeout_s),
            session_scope(pipeline.session_factory) as session,
        ):
            connection = await session.connection()
            await connection.exec_driver_sql("SELECT 1")
    except Exception as exc:
        # Type only: a driver message can carry the DSN host or user.
        _log.warning("readyz failed: %s", type(exc).__name__)
        return JSONResponse(status_code=503, content={"status": "unavailable"})

    return JSONResponse(status_code=200, content={"status": "ready"})
