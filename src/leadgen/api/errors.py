import logging
from typing import cast

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from leadgen.domain.errors import (
    InvalidCursorError,
    NoValidDomainsError,
    TooManySeedDomainsError,
    UpstreamError,
)

logger = logging.getLogger(__name__)


async def _no_valid_domains(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    error = cast(NoValidDomainsError, exc)

    return JSONResponse(
        status_code=422,
        content={
            "detail": "no valid seed domains",
            "rejected_inputs": error.rejected,
        },
    )


async def _too_many_seed_domains(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    error = cast(TooManySeedDomainsError, exc)

    return JSONResponse(
        status_code=422,
        content={
            "detail": "too many seed domains",
            "count": error.count,
            "limit": error.limit,
        },
    )


async def _invalid_cursor(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "detail": "invalid cursor",
        },
    )


async def _upstream_error(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    error = cast(UpstreamError, exc)

    if error.retryable:
        return JSONResponse(
            status_code=503,
            content={
                "detail": "upstream unavailable",
            },
            headers={
                "Retry-After": "5",
            },
        )

    return JSONResponse(
        status_code=502,
        content={
            "detail": "upstream error",
        },
    )


async def _unhandled_error(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    logger.exception("unhandled exception while handling request")

    return JSONResponse(
        status_code=500,
        content={
            "detail": "internal error",
        },
    )


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(NoValidDomainsError, _no_valid_domains)
    app.add_exception_handler(TooManySeedDomainsError, _too_many_seed_domains)
    app.add_exception_handler(InvalidCursorError, _invalid_cursor)
    app.add_exception_handler(UpstreamError, _upstream_error)
    app.add_exception_handler(Exception, _unhandled_error)
