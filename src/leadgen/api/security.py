import hmac
from typing import Annotated

from fastapi import Header, HTTPException

from leadgen.api.deps import PipelineDep


async def require_api_key(
    pipeline: PipelineDep,
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    key = pipeline.settings.api.api_key

    if key is None:
        return

    if (x_api_key is None) or (
        not hmac.compare_digest(x_api_key.encode(), key.get_secret_value().encode())
    ):
        raise HTTPException(
            status_code=401,
            detail="unauthorized",
            headers={"WWW-Authenticate": "ApiKey"},
        )
