"""LG-016 B1: Tavily credits, the metered client and settings back-compat."""

from typing import Any, cast

import pytest

from leadgen.clients.tavily import ExtractResult
from leadgen.config.settings import Settings
from leadgen.domain.errors import UpstreamError
from leadgen.domain.research import (
    SearchDepth,
    extract_credits,
    map_credits,
    search_credits,
)
from leadgen.services.budget import BudgetGuard
from leadgen.services.deps import MeteredTavilyClient
from leadgen.utils.urls import url_key
from tests.support.pipeline import StubSearch


class _Meter:
    def __init__(self) -> None:
        self.recorded: list[tuple[str, int]] = []

    async def record(self, meter: str, amount: int = 1) -> None:
        self.recorded.append((meter, amount))

    @property
    def total(self) -> int:
        return sum(amount for _, amount in self.recorded)


class _Tavily(StubSearch):
    def __init__(self, *, urls: int = 0, succeeded: int = 0, fail: bool = False):
        self._urls = urls
        self._succeeded = succeeded
        self._fail = fail

    def _check(self) -> None:
        if self._fail:
            raise UpstreamError(
                service="tavily", retryable=True, status_code=503, error_type="Boom"
            )

    async def search(self, *args: Any, **kwargs: Any) -> Any:
        self._check()
        return await super().search(*args, **kwargs)

    async def map(self, *args: Any, **kwargs: Any) -> list[str]:
        self._check()
        return [f"https://acme.com/{i}" for i in range(self._urls)]

    async def extract(self, *args: Any, **kwargs: Any) -> ExtractResult:
        self._check()
        return ExtractResult(documents=[], succeeded=self._succeeded, failed=0)


def _metered(inner: _Tavily) -> tuple[MeteredTavilyClient, _Meter]:
    meter = _Meter()
    return MeteredTavilyClient(inner, cast("BudgetGuard", meter)), meter


async def _map(client: MeteredTavilyClient) -> list[str]:
    return await client.map(
        "https://acme.com/",
        max_depth=2,
        limit=30,
        select_domains=(),
        exclude_paths=(),
        timeout_s=30,
    )


@pytest.mark.parametrize(
    ("units", "map_cost", "extract_cost"),
    [(0, 0, 0), (1, 1, 1), (5, 1, 1), (6, 1, 2), (10, 1, 2), (11, 2, 3), (30, 3, 6)],
)
def test_started_blocks_are_rounded_up(
    units: int, map_cost: int, extract_cost: int
) -> None:
    assert map_credits(units) == map_cost
    assert extract_credits(units) == extract_cost


@pytest.mark.parametrize(("depth", "credits"), [("basic", 1), ("advanced", 2)])
async def test_a_search_is_counted_even_when_it_fails(
    depth: SearchDepth, credits: int
) -> None:
    assert search_credits(depth) == credits
    client, meter = _metered(_Tavily())
    await client.search("q", depth=depth, raw=True)
    assert meter.recorded == [("tavily", credits)]

    client, meter = _metered(_Tavily(fail=True))
    with pytest.raises(UpstreamError):
        await client.search("q", depth=depth, raw=True)
    assert meter.recorded == [("tavily", credits)]


async def test_map_and_extract_are_counted_by_result() -> None:
    client, meter = _metered(_Tavily(urls=21, succeeded=5))
    assert len(await _map(client)) == 21
    assert meter.total == 3
    await client.extract(["https://acme.com/a"], timeout_s=30)
    assert meter.total == 4


async def test_failed_or_empty_map_and_extract_cost_nothing() -> None:
    client, meter = _metered(_Tavily(fail=True))
    with pytest.raises(UpstreamError):
        await _map(client)
    with pytest.raises(UpstreamError):
        await client.extract(["https://acme.com/a"], timeout_s=30)
    assert meter.recorded == []

    client, meter = _metered(_Tavily())
    await _map(client)
    await client.extract(["https://acme.com/a"], timeout_s=30)
    assert meter.total == 0


def test_the_live_server_settings_still_load(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "LEADGEN_POSTGRES__DSN": "postgresql+asyncpg://u:p@localhost/db",
        "LEADGEN_REDIS__URL": "redis://localhost:6379/0",
        "LEADGEN_TAVILY__API_KEY": "tvly-test",
        "LEADGEN_LLM__API_KEY": "sk-test",
        "LEADGEN_EMBEDDING__API_KEY": "sk-test",
        "LEADGEN_QDRANT__URL": "http://localhost:6333",
        "LEADGEN_QDRANT__API_KEY": "q-test",
        # As on the server, plus the fields LG-016 no longer reads.
        "LEADGEN_PIPELINE__ENRICHMENT_QUERIES_PER_DOMAIN": "2",
        "LEADGEN_BUDGET__TAVILY_DAILY": "60",
        "LEADGEN_TAVILY__SEARCH_DEPTH": "advanced",
        "LEADGEN_TAVILY__CHUNKS_PER_SOURCE": "3",
        "LEADGEN_TAVILY__MAX_CHARS_PER_SOURCE": "8000",
    }.items():
        monkeypatch.setenv(name, value)

    settings = Settings(_env_file=None)

    assert settings.budget.tavily_daily == 60
    assert settings.pipeline.enrichment_queries_per_domain == 2
    assert settings.tavily.search_depth == "advanced"


@pytest.mark.parametrize(
    "other",
    [
        "http://acme.com/Quote",
        "https://WWW.Acme.com/Quote/",
        "https://acme.com:443/Quote#form",
        "https://acme.com/Quote?utm_source=x&gclid=1",
    ],
)
def test_spellings_of_one_page_share_a_key(other: str) -> None:
    assert url_key(other) == url_key("https://acme.com/Quote")


@pytest.mark.parametrize(
    "other",
    [
        "https://acme.com/quote",
        "https://shop.acme.com/Quote",
        "https://acme.com/Quote?id=2",
        "https://acme.com:8443/Quote",
    ],
)
def test_different_pages_do_not(other: str) -> None:
    assert url_key(other) != url_key("https://acme.com/Quote")


def test_an_unparsable_url_is_its_own_key() -> None:
    assert url_key("http://[bad") == "http://[bad"
