import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Annotated, Any, Final, Self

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
from leadgen.domain.research import ExtractDepth, SearchDepth
from leadgen.domain.schemas import DiscoveryQuery, NormalizedDomain
from leadgen.utils.domains import domains_in_text
from leadgen.utils.text import strip_markdown_noise, truncate
from leadgen.utils.urls import url_key

TITLE_MAX_CHARS: Final[int] = 300
# A safety cap only: what the model sees is trimmed after research.
MAX_PAGE_CHARS: Final[int] = 100_000
SNIPPET_CHARS: Final[int] = 500
# The most URLs Tavily accepts in one Extract call.
MAX_EXTRACT_URLS: Final[int] = 20
# Our own deadline, a little after the one Tavily was given.
_TIMEOUT_MARGIN_S: Final[float] = 5.0
# The only address our own HTTP client talks to; the SDK has no call for it.
_USAGE_URL: Final = "https://api.tavily.com/usage"
_USAGE_TIMEOUT_S: Final[float] = 10.0


def _truncate_title(value: object) -> object:
    """Shorten over-long titles; leave non-strings for pydantic to reject."""
    if isinstance(value, str):
        return truncate(value, TITLE_MAX_CHARS)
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

    # HTTP 429 only: a short rate limit, worth a retry. A spent plan (432/433)
    # arrives as ForbiddenError. The keyless error is a subclass, and final.
    if isinstance(exc, tavily_errors.UsageLimitExceededError) and not isinstance(
        exc, tavily_errors.TavilyKeylessLimitError
    ):
        return UpstreamError(
            retryable=True,
            status_code=429,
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


class TavilyPage(BaseModel):
    """One successful page of an Extract call as Tavily returns it."""

    model_config = ConfigDict(
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    url: HttpUrl
    raw_content: str | None = None


_SOURCES_ADAPTER: Final[TypeAdapter[list[TavilySource]]] = TypeAdapter(
    list[TavilySource]
)
_PAGES_ADAPTER: Final[TypeAdapter[list[TavilyPage]]] = TypeAdapter(list[TavilyPage])
_URLS_ADAPTER: Final[TypeAdapter[list[HttpUrl]]] = TypeAdapter(list[HttpUrl])
_FAILED_ADAPTER: Final[TypeAdapter[list[dict[str, Any]]]] = TypeAdapter(
    list[dict[str, Any]]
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
    # The last two are for the research agent (LG-020) and never written to a file,
    # so a recorded snapshot looks as it always did.
    # Tavily's extract of the page, from a search.
    snippet: str = Field(default="", exclude=True, repr=False)
    # Every site the page links to or names, read before cleaning removes the links.
    linked_domains: frozenset[NormalizedDomain] = Field(
        default=frozenset(), exclude=True, repr=False
    )

    def revised(self, *, title: str | None = None, text: str | None = None) -> Self:
        """A copy with another title or text. Built anew, so it is validated."""
        return type(self)(
            url=self.url,
            title=self.title if title is None else title,
            text=self.text if text is None else text,
            used_raw=self.used_raw,
            snippet=self.snippet,
            linked_domains=self.linked_domains,
        )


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
    # The credits Tavily reports for the call, or None. Never written to a file.
    credits: int | None = Field(default=None, exclude=True, repr=False)


class ExtractResult(BaseModel):
    """
    The pages of one Extract call, in the order they were asked for.

    ``succeeded`` is the number of pages Tavily bills. It can exceed the number
    of documents, because a page with no text left after cleaning is dropped.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    documents: list[SourceDocument]
    succeeded: Annotated[int, Field(ge=0)]
    failed: Annotated[int, Field(ge=0)]
    credits: int | None = Field(default=None, exclude=True, repr=False)


class MappedUrls(list[str]):
    """The URLs of one Map call, with the credits Tavily reports for it."""

    def __init__(self, urls: Iterable[str] = (), *, credits: int | None = None) -> None:
        super().__init__(urls)
        self.credits = credits


def _reported_credits(response: Any) -> int | None:
    """Tavily's own count, or None when it is missing or makes no sense."""
    usage = response.get("usage") if isinstance(response, dict) else None
    credits = usage.get("credits") if isinstance(usage, dict) else None
    if isinstance(credits, bool) or not isinstance(credits, int | float):
        return None
    return math.ceil(credits) if math.isfinite(credits) and credits >= 0 else None


class _KeyUsage(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    usage: Annotated[float, Field(ge=0)]
    limit: Annotated[float, Field(ge=0)] | None = None


class _AccountUsage(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    plan_usage: Annotated[float, Field(ge=0)]
    plan_limit: Annotated[float, Field(ge=0)] | None = None


class _UsageAnswer(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    key: _KeyUsage
    account: _AccountUsage

    def credits_left(self) -> int | None:
        """What this key may still use this month; None when nothing limits it."""
        left = [
            limit - used
            for used, limit in (
                (self.key.usage, self.key.limit),
                (self.account.plan_usage, self.account.plan_limit),
            )
            if limit is not None
        ]
        return max(math.floor(min(left)), 0) if left else None


def _malformed() -> UpstreamError:
    return UpstreamError(
        service="tavily",
        retryable=False,
        status_code=None,
        error_type="MalformedResponse",
    )


def _clean(text: str) -> str:
    return truncate(strip_markdown_noise(text), MAX_PAGE_CHARS)


class TavilySearchClient:
    """Async, rate-limited wrapper around the Tavily SDK: search, map, extract."""

    def __init__(
        self,
        sdk: AsyncTavilyClient,
        config: TavilyConfig,
        *,
        account: httpx.AsyncClient | None = None,
    ) -> None:
        self._sdk = sdk
        self._account = account
        self._config = config
        self._sem = asyncio.Semaphore(config.max_concurrency)

    async def _call(
        self, call: Callable[[], Awaitable[Any]], *, timeout_s: float
    ) -> Any:
        """One SDK call under the shared limit, with its errors classified."""
        try:
            async with self._sem, asyncio.timeout(timeout_s + _TIMEOUT_MARGIN_S):
                return await call()
        except Exception as exc:
            classified = _classify(exc)
            if classified is None:
                raise
            raise classified from exc

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        """
        Run one search and return cleaned documents.

        ``raw`` asks for whole pages; without it a document is Tavily's extract
        of the page.
        """
        cfg = self._config
        params: dict[str, Any] = {
            "search_depth": depth,
            "include_raw_content": cfg.include_raw_content if raw else False,
            "max_results": cfg.max_results,
            "timeout": cfg.timeout_s,
            "include_usage": True,
        }
        if depth == "advanced":
            params["chunks_per_source"] = cfg.chunks_per_source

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

        response = await self._call(
            lambda: self._sdk.search(query=text, **params), timeout_s=cfg.timeout_s
        )

        try:
            sources = _SOURCES_ADAPTER.validate_python(response["results"])
            elapsed = max(float(response.get("response_time", 0.0)), 0.0)
        except (ValidationError, KeyError, TypeError, ValueError) as exc:
            raise _malformed() from exc

        documents: list[SourceDocument] = []
        for src in sources:
            page = src.raw_content if raw else None
            cleaned = _clean(page or src.content)
            if not cleaned.strip():
                continue
            documents.append(
                SourceDocument(
                    url=src.url,
                    title=src.title,
                    text=cleaned,
                    used_raw=bool(page),
                    snippet=truncate(strip_markdown_noise(src.content), SNIPPET_CHARS),
                    linked_domains=domains_in_text(page or src.content),
                )
            )

        return SearchResult(
            query=text,
            documents=documents[: cfg.max_results],
            response_time_s=elapsed,
            credits=_reported_credits(response),
        )

    async def map(
        self,
        url: str,
        *,
        max_depth: int,
        limit: int,
        select_domains: Sequence[str],
        exclude_paths: Sequence[str],
        timeout_s: float,
        allow_external: bool = False,
    ) -> list[str]:
        """List the URLs Tavily finds from ``url``. The patterns are regexes."""
        response = await self._call(
            lambda: self._sdk.map(
                url,
                max_depth=max_depth,
                limit=limit,
                select_domains=list(select_domains),
                exclude_paths=list(exclude_paths),
                allow_external=allow_external,
                timeout=timeout_s,
                include_usage=True,
            ),
            timeout_s=timeout_s,
        )
        try:
            return MappedUrls(
                (str(u) for u in _URLS_ADAPTER.validate_python(response["results"])),
                credits=_reported_credits(response),
            )
        except (ValidationError, KeyError, TypeError) as exc:
            raise _malformed() from exc

    async def extract(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        depth: ExtractDepth = "basic",
    ) -> ExtractResult:
        """
        Fetch whole pages. Tavily returns no titles, so they are empty.

        A page that fails on its own is only counted; the call still succeeds.
        """
        if not 1 <= len(urls) <= MAX_EXTRACT_URLS:
            raise ValueError(f"extract takes 1 to {MAX_EXTRACT_URLS} urls")

        response = await self._call(
            lambda: self._sdk.extract(
                list(urls),
                extract_depth=depth,
                format="markdown",
                timeout=timeout_s,
                include_usage=True,
            ),
            timeout_s=timeout_s,
        )
        try:
            pages = _PAGES_ADAPTER.validate_python(response["results"])
            failed = _FAILED_ADAPTER.validate_python(
                response.get("failed_results") or []
            )
        except (ValidationError, KeyError, TypeError, AttributeError) as exc:
            raise _malformed() from exc

        order = {url_key(url): i for i, url in enumerate(urls)}
        pages.sort(key=lambda page: order.get(url_key(str(page.url)), len(order)))
        documents = [
            SourceDocument(
                url=page.url,
                title="",
                text=cleaned,
                used_raw=True,
                linked_domains=domains_in_text(page.raw_content or ""),
            )
            for page in pages
            if (cleaned := _clean(page.raw_content or "")).strip()
        ]
        return ExtractResult(
            documents=documents,
            succeeded=len(pages),
            failed=len(failed),
            credits=_reported_credits(response),
        )

    async def credits_left(self) -> int | None:
        """
        What the plan still has this month, or None when it has no limit. Free.

        Raises UpstreamError when Tavily does not answer.
        """
        if self._account is None:
            raise UpstreamError(
                service="tavily",
                retryable=False,
                status_code=None,
                error_type="NotConfigured",
            )
        try:
            async with asyncio.timeout(_USAGE_TIMEOUT_S):
                response = await self._account.get(_USAGE_URL)
            # A redirect is an error too: the key goes to this one address only.
            if response.status_code != httpx.codes.OK:
                raise UpstreamError(
                    service="tavily",
                    retryable=response.status_code in RETRYABLE_HTTP_STATUS,
                    status_code=response.status_code,
                    error_type="HTTPStatusError",
                )
            return _UsageAnswer.model_validate_json(response.content).credits_left()
        except ValidationError:
            raise _malformed() from None
        except (httpx.HTTPError, TimeoutError) as exc:
            # "from None": the failed request carries the key in its headers.
            raise UpstreamError(
                service="tavily",
                retryable=True,
                status_code=None,
                error_type=type(exc).__name__,
            ) from None

    async def aclose(self) -> None:
        """Close both clients; the SDK's only if it has a close method."""
        if self._account is not None:
            await self._account.aclose()
        close = getattr(self._sdk, "close", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result


def build_tavily_client(config: TavilyConfig) -> TavilySearchClient:
    """Create a real Tavily client. The only place the API key is unwrapped."""
    key = config.api_key.get_secret_value()
    account = httpx.AsyncClient(
        follow_redirects=False,
        max_redirects=0,
        timeout=httpx.Timeout(_USAGE_TIMEOUT_S, connect=5.0),
        headers={"Authorization": f"Bearer {key}"},
    )
    return TavilySearchClient(AsyncTavilyClient(api_key=key), config, account=account)


__all__ = [
    "MAX_EXTRACT_URLS",
    "MAX_PAGE_CHARS",
    "TITLE_MAX_CHARS",
    "ExtractResult",
    "MappedUrls",
    "SearchResult",
    "SourceDocument",
    "TavilyPage",
    "TavilySearchClient",
    "TavilySource",
    "build_tavily_client",
]
