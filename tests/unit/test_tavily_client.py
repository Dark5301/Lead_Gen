import asyncio
import inspect
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
import tavily.errors as tavily_errors
from pydantic import SecretStr
from tavily import AsyncTavilyClient

from leadgen.clients.tavily import (
    MAX_EXTRACT_URLS,
    MAX_PAGE_CHARS,
    ExtractResult,
    TavilySearchClient,
    _classify,
    build_tavily_client,
)
from leadgen.config.settings import TavilyConfig
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import DiscoveryQuery


def _config(**overrides: Any) -> TavilyConfig:
    return TavilyConfig(api_key=SecretStr("tvly-test"), **overrides)


def _hit(
    url: str = "https://example.com/a",
    content: str = "hello world",
    raw: str | None = None,
) -> dict[str, Any]:
    return {
        "url": url,
        "title": "Title",
        "content": content,
        "raw_content": raw,
        "score": 0.5,
    }


class FakeSDK:
    """Answers every endpoint with the same response or error."""

    def __init__(
        self,
        response: Any = None,
        exc: BaseException | None = None,
        delay: float = 0.0,
    ) -> None:
        self.response = response if response is not None else {"results": []}
        self.exc = exc
        self.delay = delay
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        self.in_flight = 0
        self.max_in_flight = 0

    async def map(self, url: str, **kwargs: Any) -> Any:
        return await self.search(url=url, **kwargs)

    async def extract(self, urls: list[str], **kwargs: Any) -> Any:
        return await self.search(urls=urls, **kwargs)

    async def search(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.exc is not None:
                raise self.exc
            return self.response
        finally:
            self.in_flight -= 1

    async def close(self) -> None:
        self.closed = True


def _discovery(**overrides: Any) -> DiscoveryQuery:
    data: dict[str, Any] = {
        "query": "ai automation companies",
        "topic": "general",
        "time_range": None,
        "exclude_domains": [],
        "rationale": "find leads",
    }
    data.update(overrides)
    return DiscoveryQuery(**data)


async def test_string_query_uses_locked_params() -> None:
    sdk = FakeSDK({"results": [_hit()], "response_time": 1.2})
    client = TavilySearchClient(sdk, _config())

    result = await client.search("find ai companies", depth="advanced", raw=True)

    call = sdk.calls[0]
    assert call["query"] == "find ai companies"
    assert call["topic"] == "general"
    assert "time_range" not in call
    assert call["search_depth"] == "advanced"
    assert call["include_raw_content"] == "markdown"
    assert call["max_results"] == 5
    assert call["chunks_per_source"] == 3
    assert call["timeout"] == 60.0
    assert result.query == "find ai companies"
    assert result.response_time_s == 1.2
    assert len(result.documents) == 1
    assert result.documents[0].used_raw is False


async def test_discovery_query_passes_topic_and_exclusions() -> None:
    sdk = FakeSDK({"results": [_hit()]})
    client = TavilySearchClient(sdk, _config())
    query = _discovery(
        topic="news", time_range="week", exclude_domains=["bad.example.com"]
    )

    await client.search(query, depth="advanced", raw=True)

    call = sdk.calls[0]
    assert call["topic"] == "news"
    assert call["time_range"] == "week"
    assert call["exclude_domains"] == ["bad.example.com"]


async def test_time_range_omitted_when_none() -> None:
    sdk = FakeSDK({"results": [_hit()]})
    client = TavilySearchClient(sdk, _config())

    await client.search(_discovery(time_range=None), depth="advanced", raw=True)

    assert "time_range" not in sdk.calls[0]


async def test_include_domains_forwarded() -> None:
    sdk = FakeSDK({"results": [_hit()]})
    client = TavilySearchClient(sdk, _config())

    await client.search(
        "find ai companies", include_domains=["acme.com"], depth="advanced", raw=True
    )

    assert sdk.calls[0]["include_domains"] == ["acme.com"]


async def test_raw_content_preferred_and_cleaned() -> None:
    raw = "Real text ![pic](x.png) and [a link](https://x.com)"
    sdk = FakeSDK({"results": [_hit(raw=raw)]})
    client = TavilySearchClient(sdk, _config())

    result = await client.search("find ai companies", depth="advanced", raw=True)

    doc = result.documents[0]
    assert doc.used_raw is True
    assert "![" not in doc.text
    assert "https://x.com" not in doc.text
    assert "a link" in doc.text


async def test_empty_cleaned_text_is_dropped() -> None:
    sdk = FakeSDK({"results": [_hit(raw="<!-- nothing here -->"), _hit()]})
    client = TavilySearchClient(sdk, _config())

    result = await client.search("find ai companies", depth="advanced", raw=True)

    assert len(result.documents) == 1


async def test_documents_capped_at_max_results() -> None:
    hits = [_hit(url=f"https://example.com/{i}") for i in range(4)]
    sdk = FakeSDK({"results": hits})
    client = TavilySearchClient(sdk, _config(max_results=2))

    result = await client.search("find ai companies", depth="advanced", raw=True)

    assert len(result.documents) == 2


@pytest.mark.parametrize(
    "response",
    [{"nope": 1}, {"results": [{"url": "not a url"}]}, None, {"results": "x"}],
)
async def test_malformed_response_raises_terminal_error(response: Any) -> None:
    sdk = FakeSDK(response)
    if response is None:
        sdk.response = None
    client = TavilySearchClient(sdk, _config())

    with pytest.raises(UpstreamError) as info:
        await client.search("find ai companies", depth="advanced", raw=True)

    assert info.value.error_type == "MalformedResponse"
    assert info.value.retryable is False
    assert info.value.service == "tavily"


async def test_sdk_error_is_wrapped_and_chained() -> None:
    original = httpx.ConnectTimeout("slow")
    sdk = FakeSDK(exc=original)
    client = TavilySearchClient(sdk, _config())

    with pytest.raises(UpstreamError) as info:
        await client.search("find ai companies", depth="advanced", raw=True)

    assert info.value.retryable is True
    assert info.value.__cause__ is original
    assert "slow" not in str(info.value)


async def test_unknown_error_propagates_unwrapped() -> None:
    sdk = FakeSDK(exc=KeyError("bug"))
    client = TavilySearchClient(sdk, _config())

    with pytest.raises(KeyError):
        await client.search("find ai companies", depth="advanced", raw=True)


@pytest.mark.parametrize(
    ("status", "retryable"),
    [
        (429, True),
        (503, True),
        (401, False),
        (422, False),
        (433, False),
        (432, False),
        (418, False),
        (501, False),
    ],
)
async def test_http_status_classification(status: int, retryable: bool) -> None:
    request = httpx.Request("POST", "https://api.tavily.com/search")
    response = httpx.Response(status, request=request)
    error = httpx.HTTPStatusError("boom", request=request, response=response)
    client = TavilySearchClient(FakeSDK(exc=error), _config())

    with pytest.raises(UpstreamError) as info:
        await client.search("find ai companies", depth="advanced", raw=True)

    assert info.value.retryable is retryable
    assert info.value.status_code == status


async def test_semaphore_limits_concurrency() -> None:
    sdk = FakeSDK({"results": [_hit()]}, delay=0.01)
    client = TavilySearchClient(sdk, _config(max_concurrency=2))

    await asyncio.gather(
        *(
            client.search("find ai companies", depth="advanced", raw=True)
            for _ in range(6)
        )
    )

    assert sdk.max_in_flight == 2


async def test_aclose_closes_sdk_and_tolerates_missing_close() -> None:
    sdk = FakeSDK()
    await TavilySearchClient(sdk, _config()).aclose()
    assert sdk.closed is True

    await TavilySearchClient(object(), _config()).aclose()


def test_build_tavily_client_returns_client() -> None:
    assert isinstance(build_tavily_client(_config()), TavilySearchClient)


def test_every_tavily_exception_is_classified() -> None:
    classes = [
        cls
        for _, cls in inspect.getmembers(tavily_errors, inspect.isclass)
        if issubclass(cls, Exception) and cls.__module__ == tavily_errors.__name__
    ]
    assert classes
    for cls in classes:
        # __new__ skips __init__, so odd constructor arguments can't break this.
        exc = cls.__new__(cls)
        assert _classify(exc) is not None, cls.__name__


async def test_a_page_is_cut_only_at_the_safety_cap() -> None:
    sdk = FakeSDK({"results": [_hit(raw="word " * 30_000)]})
    client = TavilySearchClient(sdk, _config(max_chars_per_source=1000))

    result = await client.search("q", depth="basic", raw=True)

    assert 90_000 <= len(result.documents[0].text) <= MAX_PAGE_CHARS


async def test_upstream_error_message_hides_key_and_query() -> None:
    query = "super secret query text"
    sdk = FakeSDK(exc=httpx.ConnectTimeout(f"tvly-test {query}"))
    client = TavilySearchClient(sdk, _config())

    with pytest.raises(UpstreamError) as info:
        await client.search(query, depth="advanced", raw=True)

    assert "tvly-test" not in str(info.value)
    assert query not in str(info.value)


# --- LG-016 B1: depth, map, extract -----------------------------------------------

type Call = Callable[[TavilySearchClient], Awaitable[object]]


async def _search(client: TavilySearchClient) -> object:
    return await client.search("q", depth="basic", raw=True)


async def _map(client: TavilySearchClient) -> list[str]:
    return await client.map(
        "https://acme.com/",
        max_depth=2,
        limit=30,
        select_domains=[r"^acme\.com$"],
        exclude_paths=["/login"],
        timeout_s=30.0,
    )


async def _extract(client: TavilySearchClient, *urls: str) -> ExtractResult:
    return await client.extract(urls or ("https://acme.com/a",), timeout_s=30.0)


EVERY_CALL = pytest.mark.parametrize("call", [_search, _map, _extract])


async def test_a_basic_search_without_raw_sends_no_chunks_and_uses_content() -> None:
    sdk = FakeSDK({"results": [_hit(content="snippet", raw="whole page")]})

    result = await TavilySearchClient(sdk, _config()).search(
        _discovery(), depth="basic", raw=False
    )

    assert sdk.calls[0]["search_depth"] == "basic"
    assert sdk.calls[0]["include_raw_content"] is False
    assert "chunks_per_source" not in sdk.calls[0]
    assert [(d.text, d.used_raw) for d in result.documents] == [("snippet", False)]


async def test_map_sends_its_limits_and_returns_urls() -> None:
    sdk = FakeSDK({"results": ["https://acme.com/quote", "https://acme.com/terms"]})

    urls = await _map(TavilySearchClient(sdk, _config()))

    assert urls == ["https://acme.com/quote", "https://acme.com/terms"]
    assert sdk.calls == [
        {
            "url": "https://acme.com/",
            "max_depth": 2,
            "limit": 30,
            "select_domains": [r"^acme\.com$"],
            "exclude_paths": ["/login"],
            "allow_external": False,
            "timeout": 30.0,
            "include_usage": True,
        }
    ]


async def test_extract_cleans_orders_and_counts_pages() -> None:
    sdk = FakeSDK(
        {
            "results": [
                {"url": "https://acme.com/b/", "raw_content": "B ![x](y.png) page"},
                {"url": "https://acme.com/empty", "raw_content": "<!-- none -->"},
                {"url": "https://acme.com/a", "raw_content": "A page"},
            ],
            "failed_results": [{"url": "https://acme.com/c", "error": "nope"}],
        }
    )

    result = await _extract(
        TavilySearchClient(sdk, _config()),
        "https://acme.com/a",
        "https://acme.com/b",
        "https://acme.com/empty",
        "https://acme.com/c",
    )

    assert [(str(d.url), d.text) for d in result.documents] == [
        ("https://acme.com/a", "A page"),
        ("https://acme.com/b/", "B  page"),
    ]
    assert all(d.title == "" and d.used_raw for d in result.documents)
    assert (result.succeeded, result.failed) == (3, 1)
    assert sdk.calls[0]["extract_depth"] == "basic"
    assert sdk.calls[0]["format"] == "markdown"
    assert sdk.calls[0]["timeout"] == 30.0


@pytest.mark.parametrize("count", [0, MAX_EXTRACT_URLS + 1])
async def test_extract_refuses_a_url_count_tavily_would(count: int) -> None:
    sdk = FakeSDK()
    with pytest.raises(ValueError, match="1 to 20"):
        await TavilySearchClient(sdk, _config()).extract(
            ["https://acme.com/a"] * count, timeout_s=30.0
        )
    assert sdk.calls == []


@pytest.mark.parametrize(
    "response", [{"nope": 1}, {"results": "x"}, {"results": ["not a url"]}, []]
)
@pytest.mark.parametrize("call", [_map, _extract])
async def test_malformed_map_and_extract_answers_are_terminal(
    call: Call, response: Any
) -> None:
    with pytest.raises(UpstreamError) as info:
        await call(TavilySearchClient(FakeSDK(response), _config()))

    assert info.value.error_type == "MalformedResponse"
    assert info.value.retryable is False


@EVERY_CALL
async def test_a_429_is_retryable_on_every_call(call: Call) -> None:
    sdk = FakeSDK(exc=tavily_errors.UsageLimitExceededError("slow down"))

    with pytest.raises(UpstreamError) as info:
        await call(TavilySearchClient(sdk, _config()))

    assert (info.value.retryable, info.value.status_code) == (True, 429)
    assert info.value.error_type == "UsageLimitExceededError"


@EVERY_CALL
async def test_a_spent_plan_is_terminal_on_every_call(call: Call) -> None:
    sdk = FakeSDK(exc=tavily_errors.ForbiddenError("plan limit"))

    with pytest.raises(UpstreamError) as info:
        await call(TavilySearchClient(sdk, _config()))

    assert info.value.retryable is False
    assert info.value.error_type == "ForbiddenError"


def test_the_keyless_limit_is_not_mistaken_for_a_429() -> None:
    cls = tavily_errors.TavilyKeylessLimitError
    assert issubclass(cls, tavily_errors.UsageLimitExceededError)

    classified = _classify(cls.__new__(cls))

    assert classified is not None
    assert classified.retryable is False


async def test_the_sdk_raises_these_errors_for_these_statuses() -> None:
    """The classification above rests on this mapping inside tavily-python."""
    sdk = AsyncTavilyClient(api_key="tvly-test")
    request = httpx.Request("POST", "https://api.tavily.com/search")
    try:
        for status, expected in (
            (429, tavily_errors.UsageLimitExceededError),
            (403, tavily_errors.ForbiddenError),
            (432, tavily_errors.ForbiddenError),
            (433, tavily_errors.ForbiddenError),
        ):
            with pytest.raises(expected):
                sdk._handle_error_response(
                    httpx.Response(status, request=request, json={})
                )
    finally:
        await sdk.close()
