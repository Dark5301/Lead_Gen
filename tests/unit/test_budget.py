"""LG-011 U6: budget keys and lifetimes follow the UTC day."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, cast

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from leadgen.config.settings import BudgetConfig
from leadgen.services.budget import (
    _RESERVE_LUA,
    METERS,
    TTL_GRACE_S,
    BudgetGuard,
    budget_ttl_s,
    next_utc_midnight,
)
from leadgen.workers.exceptions import is_retryable

_DAY_S = 86_400
_IST = timezone(timedelta(hours=5, minutes=30))


class _RecordingRedis:
    def __init__(self) -> None:
        self.evals: list[tuple[Any, ...]] = []
        self.sets: list[tuple[str, str, int]] = []

    async def eval(self, script: str, numkeys: int, *rest: Any) -> int:
        self.evals.append(rest)
        return 1

    async def set(self, key: str, value: str, *, ex: int) -> None:
        self.sets.append((key, value, ex))


class _BrokenRedis:
    def __getattr__(self, name: str) -> Any:
        async def fail(*_args: Any, **_kwargs: Any) -> None:
            raise RedisConnectionError("down")

        return fail


def _guard(redis: object, now: datetime) -> BudgetGuard:
    return BudgetGuard(cast("Redis", redis), BudgetConfig(), clock=lambda: now)


@pytest.mark.parametrize(
    ("now", "midnight", "seconds"),
    [
        (datetime(2026, 12, 4, 0, 0, tzinfo=UTC), datetime(2026, 12, 5), _DAY_S),
        (datetime(2026, 12, 4, 23, 59, 59, tzinfo=UTC), datetime(2026, 12, 5), 1),
        (datetime(2026, 12, 31, 12, 0, tzinfo=UTC), datetime(2027, 1, 1), 43_200),
        # 02:00 in India is still the previous UTC day.
        (datetime(2026, 12, 5, 2, 0, tzinfo=_IST), datetime(2026, 12, 5), 12_600),
    ],
)
def test_next_utc_midnight_and_ttl(
    now: datetime, midnight: datetime, seconds: int
) -> None:
    assert next_utc_midnight(now) == midnight.replace(tzinfo=UTC)
    assert budget_ttl_s(now) == seconds + TTL_GRACE_S


async def test_keys_use_the_utc_date_and_expire_after_it() -> None:
    redis = _RecordingRedis()
    guard = _guard(redis, datetime(2026, 12, 5, 2, 0, tzinfo=_IST))

    assert await guard.reserve("hunter_search")
    await guard.record("tavily", 2)
    await guard.halt("llm")

    reserve, record = redis.evals
    assert reserve == (
        "leadgen:budget:hunter_search:20261204",
        "leadgen:budget:hunter_search:20261204:halt",
        100,
        12_600 + TTL_GRACE_S,
        1,
    )
    assert record == ("leadgen:budget:tavily:20261204", 2, 12_600 + TTL_GRACE_S)
    assert redis.sets == [
        ("leadgen:budget:llm:20261204:halt", "1", 12_600 + TTL_GRACE_S)
    ]


async def test_an_uncapped_meter_is_sent_as_no_cap() -> None:
    redis = _RecordingRedis()
    guard = _guard(redis, datetime(2026, 12, 4, tzinfo=UTC))

    await guard.reserve("tavily")

    assert redis.evals[0][2] == -1


async def test_recording_nothing_makes_no_call() -> None:
    redis = _RecordingRedis()

    await _guard(redis, datetime(2026, 12, 4, tzinfo=UTC)).record("llm", 0)

    assert redis.evals == []


@pytest.mark.parametrize(
    "call",
    [
        lambda guard: guard.reserve("hunter_search"),
        lambda guard: guard.is_exhausted("tavily"),
        lambda guard: guard.halt("llm"),
        lambda guard: guard.usage(),
    ],
    ids=["reserve", "is_exhausted", "halt", "usage"],
)
async def test_gates_raise_when_redis_is_down(
    call: Callable[[BudgetGuard], Awaitable[object]],
) -> None:
    guard = _guard(_BrokenRedis(), datetime(2026, 12, 4, tzinfo=UTC))

    with pytest.raises(RedisConnectionError):
        await call(guard)


async def test_bookkeeping_only_warns_when_redis_is_down(
    caplog: pytest.LogCaptureFixture,
) -> None:
    guard = _guard(_BrokenRedis(), datetime(2026, 12, 4, tzinfo=UTC))

    await guard.release("hunter_search")
    await guard.record("llm", 3)

    assert "budget release failed meter=hunter_search" in caplog.text
    assert "budget record failed meter=llm" in caplog.text


@pytest.mark.parametrize("error", [RedisConnectionError, RedisTimeoutError])
def test_redis_outages_are_retryable(error: type[Exception]) -> None:
    assert is_retryable(error("down"))


def test_meters_are_complete() -> None:
    assert METERS == ("hunter_search", "hunter_verify", "tavily", "llm")


# --- LG-013 U28: multi-unit reservations (Redis behaviour: I27) ---


def test_the_reserve_script_compares_the_whole_request_and_uses_incrby() -> None:
    assert "used + units > cap" in _RESERVE_LUA
    assert "INCRBY" in _RESERVE_LUA
    assert "ARGV[3]" in _RESERVE_LUA
    # The halt flag is still checked first.
    assert _RESERVE_LUA.index("EXISTS") < _RESERVE_LUA.index("used + units > cap")


@pytest.mark.parametrize("units", [0, -1, -10])
async def test_reserving_fewer_than_one_unit_is_refused_before_redis(
    units: int,
) -> None:
    redis = _RecordingRedis()
    guard = _guard(redis, datetime(2026, 12, 4, tzinfo=UTC))

    with pytest.raises(ValueError, match="at least 1"):
        await guard.reserve("hunter_search", units)

    assert redis.evals == []


async def test_the_unit_count_is_the_last_script_argument() -> None:
    redis = _RecordingRedis()
    guard = _guard(redis, datetime(2026, 12, 4, tzinfo=UTC))

    assert await guard.reserve("hunter_search", 7)

    assert redis.evals[0][-1] == 7
