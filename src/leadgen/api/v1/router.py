from fastapi import APIRouter, Depends

from leadgen.api.security import require_api_key
from leadgen.api.v1 import leads, runs

router = APIRouter(prefix="/v1", dependencies=[Depends(require_api_key)])

router.include_router(runs.router)
router.include_router(leads.router)
