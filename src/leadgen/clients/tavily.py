import asyncio
import inspect
from collections.abc import Sequence
from typing import Annotated, Any, Final

import httpx
import tavily.errors as tavily_errors
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    TypeAdapter,
    ValidationError,
)
from tavily import AsyncTavilyClient

from leadgen.config.settings import TavilyConfig
from leadgen.domain.errors import RETRYABLE_HTTP_STATUS, UpstreamError
from leadgen.domain.schemas import DiscoveryQuery, NormalizedDomain
from leadgen.utils.text import strip_markdown_noise, truncate

_TITLE_MAX_CHARS: Final[int] = 300


def _truncate_title(value: object) -> object:
    """Shorten over-long titles; leave non-strings for pydantic to reject."""
    if isinstance(value, str):
        return truncate(value, _TITLE_MAX_CHARS)
    return value


def _classify(exc: BaseException) -> UpstreamError | None:
    """Classify an exception as an UpstreamError, or return None."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return UpstreamError(
            service="tavily",
            retryable=status in RETRYABLE_HTTP_STATUS,
            status_code=status,
            error_type=type(exc).__name__,
        )

    if isinstance(
        exc,
        (
            httpx.TransportError,
            httpx.TimeoutException,
            TimeoutError,
            tavily_errors.TimeoutError,
        ),
    ):
        return UpstreamError(
            retryable=True,
            status_code=None,
            error_type=type(exc).__name__,
            service="tavily",
        )

    if isinstance(
        exc,
        (
            tavily_errors.BadRequestError,
            tavily_errors.ForbiddenError,
            tavily_errors.InvalidAPIKeyError,
            tavily_errors.MissingAPIKeyError,
            tavily_errors.UsageLimitExceededError,
            tavily_errors.KeylessUnsupportedEndpointError,
            tavily_errors.TavilyKeylessLimitError,
        ),
    ):
        return UpstreamError(
            retryable=False,
            status_code=None,
            error_type=type(exc).__name__,
            service="tavily",
        )

    return None


class TavilySource(BaseModel):
    """One raw search hit as Tavily returns it."""

    model_config = ConfigDict(
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    url: HttpUrl
    title: Annotated[str, BeforeValidator(_truncate_title)]
    content: str
    raw_content: str | None = None
    score: Annotated[float, Field(ge=0.0, le=1.0)]


_SOURCES_ADAPTER: Final[TypeAdapter[list[TavilySource]]] = TypeAdapter(
    list[TavilySource]
)


class SourceDocument(BaseModel):
    """One cleaned, size-limited page that the rest of the pipeline uses."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    url: HttpUrl
    title: str
    text: str
    used_raw: bool


class SearchResult(BaseModel):
    """The outcome of one search: the query, its documents and the timing."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    query: str
    documents: list[SourceDocument]
    response_time_s: Annotated[float, Field(ge=0.0)]


class TavilySearchClient:
    """Async, rate-limited wrapper around the Tavily search SDK."""

    def __init__(self, sdk: AsyncTavilyClient, config: TavilyConfig) -> None:
        self._sdk = sdk
        self._config = config
        self._sem = asyncio.Semaphore(config.max_concurrency)

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        """Run one search and return cleaned, size-limited documents."""
        cfg = self._config
        params: dict[str, Any] = {
            "search_depth": cfg.search_depth,
            "include_raw_content": cfg.include_raw_content,
            "max_results": cfg.max_results,
            "chunks_per_source": cfg.chunks_per_source,
            "timeout": cfg.timeout_s,
        }

        if isinstance(query, DiscoveryQuery):
            text = query.query
            params["topic"] = query.topic
            params["exclude_domains"] = list(query.exclude_domains)
            if query.time_range is not None:
                params["time_range"] = query.time_range
        else:
            text = query
            params["topic"] = "general"

        if include_domains:
            params["include_domains"] = list(include_domains)

        try:
            async with self._sem, asyncio.timeout(cfg.timeout_s + 5):
                response = await self._sdk.search(query=text, **params)
        except Exception as exc:
            classified = _classify(exc)
            if classified is None:
                raise
            raise classified from exc

        try:
            sources = _SOURCES_ADAPTER.validate_python(response["results"])
            elapsed = max(float(response.get("response_time", 0.0)), 0.0)
        except (ValidationError, KeyError, TypeError, ValueError) as exc:
            raise UpstreamError(
                service="tavily",
                retryable=False,
                status_code=None,
                error_type="MalformedResponse",
            ) from exc

        documents: list[SourceDocument] = []
        for src in sources:
            cleaned = truncate(
                strip_markdown_noise(src.raw_content or src.content),
                cfg.max_chars_per_source,
            )
            if not cleaned.strip():
                continue
            documents.append(
                SourceDocument(
                    url=src.url,
                    title=src.title,
                    text=cleaned,
                    used_raw=bool(src.raw_content),
                )
            )

        return SearchResult(
            query=text,
            documents=documents[: cfg.max_results],
            response_time_s=elapsed,
        )

    async def aclose(self) -> None:
        """Close the SDK client, if it has a close method."""
        close = getattr(self._sdk, "close", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result


def build_tavily_client(config: TavilyConfig) -> TavilySearchClient:
    """Create a real Tavily client. The only place the API key is unwrapped."""
    sdk = AsyncTavilyClient(api_key=config.api_key.get_secret_value())
    return TavilySearchClient(sdk, config)


__all__ = [
    "SearchResult",
    "SourceDocument",
    "TavilySearchClient",
    "TavilySource",
    "build_tavily_client",
]
