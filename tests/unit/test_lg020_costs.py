"""LG-020 B6: what models cost, what is left at the providers, and its cache."""

import asyncio
import json
from typing import Any, cast

import httpx
import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from leadgen.clients.contacts.hunter import HunterContactClient
from leadgen.domain.errors import UpstreamError
from leadgen.domain.prices import MODEL_PRICES, bare_model, cost_dollars
from leadgen.domain.schemas import MonthlyBalance
from leadgen.services import balances
from leadgen.services.balances import (
    BALANCE_TTL_S,
    FAILURE_TTL_S,
    read_balances,
)
from tests.support.infra import MemoryRedis

# --- dollars --------------------------------------------------------------------


def test_the_price_of_each_model() -> None:
    million = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}

    assert cost_dollars("openai:gemini-helium", **million) == 9.0
    assert cost_dollars("openai:gemini-4-neon", **million) == 18.0
    assert cost_dollars("gemini-helium", input_tokens=10_000, output_tokens=0) == 0.015
    assert cost_dollars("gemini-helium", input_tokens=0, output_tokens=10_000) == 0.075


def test_a_model_without_a_known_price_has_no_dollar_figure() -> None:
    assert cost_dollars("openai:gpt-9", input_tokens=5, output_tokens=5) is None
    assert set(MODEL_PRICES) == {"gemini-helium", "gemini-4-neon"}


def test_the_bare_model() -> None:
    assert bare_model("openai:gemini-helium") == "gemini-helium"
    assert bare_model("gemini-helium") == "gemini-helium"


# --- balances ---------------------------------------------------------------------


class Reader:
    def __init__(self, answer: float | Exception | None) -> None:
        self.answer = answer
        self.calls = 0

    async def __call__(self) -> float | None:
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class WatchingRedis(MemoryRedis):
    def __init__(self) -> None:
        super().__init__()
        self.expiry: dict[str, int | None] = {}

    async def set(
        self, key: str, value: str, *, nx: bool = False, ex: int | None = None
    ) -> bool | None:
        self.expiry[key] = ex
        return await super().set(key, value, nx=nx, ex=ex)


async def _read(redis: Any, **readers: Reader) -> dict[str, MonthlyBalance]:
    found = await read_balances(cast("Redis", redis), cast("Any", readers))
    return {item.service: item for item in found}


async def test_an_answer_is_kept_for_ten_minutes() -> None:
    redis = WatchingRedis()
    tavily, hunter = Reader(812), Reader(37.5)

    first = await _read(redis, tavily=tavily, hunter=hunter)
    second = await _read(redis, tavily=tavily, hunter=hunter)

    assert first == second
    assert (first["tavily"].credits_left, first["hunter"].credits_left) == (812, 37.5)
    assert all(item.known for item in first.values())
    assert (tavily.calls, hunter.calls) == (1, 1)
    assert BALANCE_TTL_S == 600
    assert set(redis.expiry.values()) == {BALANCE_TTL_S}


async def test_a_failure_is_unknown_and_soon_asked_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    redis = WatchingRedis()
    error = UpstreamError(
        service="tavily", retryable=True, status_code=500, error_type="HTTPStatusError"
    )

    found = await _read(redis, tavily=Reader(error), hunter=Reader(None))

    assert (found["tavily"].known, found["tavily"].credits_left) == (False, None)
    # A plan without a limit is known, and has no number either.
    assert (found["hunter"].known, found["hunter"].credits_left) == (True, None)
    assert redis.expiry["leadgen:balance:tavily"] == FAILURE_TTL_S
    assert "HTTPStatusError" in caplog.text


async def test_a_provider_that_hangs_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(balances, "BALANCE_TIMEOUT_S", 0.01)

    async def hang() -> float | None:
        await asyncio.sleep(30)
        return 1.0

    found = await read_balances(cast("Redis", MemoryRedis()), {"tavily": hang})

    assert [item.known for item in found] == [False, False]


async def test_without_contacts_hunter_is_unknown() -> None:
    assert not (await _read(MemoryRedis(), tavily=Reader(1)))["hunter"].known


async def test_balances_do_not_need_redis() -> None:
    class Down(MemoryRedis):
        async def get(self, key: str) -> str | None:
            raise RedisConnectionError("secret-host")

        async def set(self, *args: Any, **kwargs: Any) -> bool | None:
            raise RedisConnectionError("secret-host")

    found = await _read(Down(), tavily=Reader(5), hunter=Reader(6))

    assert [found["tavily"].credits_left, found["hunter"].credits_left] == [5, 6]


async def test_a_damaged_cache_entry_is_read_again() -> None:
    redis = MemoryRedis()
    redis.data["leadgen:balance:tavily"] = "[1]"

    assert (await _read(redis, tavily=Reader(5)))["tavily"].credits_left == 5


# --- Hunter's account ---------------------------------------------------------------


def _hunter(status: int, body: Any) -> tuple[HunterContactClient, list[httpx.Request]]:
    asked: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(status, text=json.dumps(body))

    client = HunterContactClient(
        api_key="hunter-secret",
        base_url="https://api.hunter.test/v2",
        timeout_s=5,
        max_concurrency=1,
        candidate_limit=10,
        transport=httpx.MockTransport(handle),
    )
    return client, asked


def _account(**requests: Any) -> dict[str, Any]:
    return {
        "data": {
            "first_name": "SENTINEL-OWNER",
            "email": "owner@sentinel.test",
            "requests": requests,
        }
    }


async def test_hunter_tells_what_is_left() -> None:
    pool = {"used": 12.5, "available": 50, "remaining": 37.5}
    searches = {"used": 1, "available": 25, "remaining": 24}
    client, asked = _hunter(200, _account(credits=pool, searches=searches))

    assert await client.credits_left() == 37.5
    assert (asked[0].method, str(asked[0].url)) == (
        "GET",
        "https://api.hunter.test/v2/account",
    )

    separate, _ = _hunter(200, _account(searches=searches))
    assert await separate.credits_left() == 24


@pytest.mark.parametrize(
    ("status", "body", "error_type"),
    [
        (401, {}, "Unauthorized"),
        (500, {}, "HttpStatusError"),
        (200, _account(), "MalformedResponse"),
        (200, _account(credits={"remaining": "owner@sentinel.test"}), None),
    ],
)
async def test_a_hunter_answer_we_cannot_use(
    status: int, body: Any, error_type: str | None
) -> None:
    client, _ = _hunter(status, body)

    with pytest.raises(UpstreamError) as caught:
        await client.credits_left()

    assert caught.value.error_type == (error_type or "MalformedResponse")
    assert "sentinel" not in repr(caught.value).lower()
    assert "hunter-secret" not in repr(caught.value)
