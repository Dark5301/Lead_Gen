from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
import openai
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelHTTPError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)

from leadgen.domain.errors import RETRYABLE_HTTP_STATUS, UpstreamError


@asynccontextmanager
async def translate_agent_errors() -> AsyncGenerator[None]:
    try:
        yield
    except ModelHTTPError as exc:
        raise UpstreamError(
            service="llm",
            retryable=exc.status_code in RETRYABLE_HTTP_STATUS,
            status_code=exc.status_code,
            error_type="ModelHTTPError",
        ) from exc
    except (
        openai.APIConnectionError,
        openai.APITimeoutError,
        httpx.TransportError,
        httpx.TimeoutException,
        TimeoutError,
        ModelAPIError,
    ) as exc:
        raise UpstreamError(
            service="llm",
            retryable=True,
            status_code=None,
            error_type=type(exc).__name__,
        ) from exc
    except UnexpectedModelBehavior as exc:
        raise UpstreamError(
            service="llm",
            retryable=False,
            status_code=None,
            error_type="UnexpectedModelBehavior",
        ) from exc
    except UsageLimitExceeded as exc:
        raise UpstreamError(
            service="llm",
            retryable=False,
            status_code=None,
            error_type="UsageLimitExceeded",
        ) from exc
