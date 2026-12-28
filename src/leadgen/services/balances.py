"""
What is left this month at Tavily and Hunter, for the console (LG-020).

Both calls are free. An answer is kept in Redis for ten minutes and a failure for
one, so a provider that is down is not asked on every page view. Nothing here ever
raises or decides anything: a balance we cannot read is "unknown".
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Final, Literal

from redis.asyncio import Redis
from redis.exceptions import RedisError

from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import MonthlyBalance

BALANCE_TTL_S: Final[int] = 600
FAILURE_TTL_S: Final[int] = 60
# The whole answer waits for this, so a slow provider may not hold up the console.
BALANCE_TIMEOUT_S: Final[float] = 4.0

type BalanceService = Literal["tavily", "hunter"]
# Credits left, or None when the plan has no limit.
type BalanceReader = Callable[[], Awaitable[float | None]]

_SERVICES: Final[tuple[BalanceService, ...]] = ("tavily", "hunter")

_logger = logging.getLogger(__name__)


async def _cached(redis: Redis, key: str) -> MonthlyBalance | None:
    try:
        value = await redis.get(key)
        return None if value is None else MonthlyBalance(**json.loads(value))
    except (RedisError, ValueError, TypeError) as exc:
        _logger.warning("balance cache failed error_type=%s", type(exc).__name__)
        return None


async def _balance(
    redis: Redis, service: BalanceService, read: BalanceReader | None
) -> MonthlyBalance:
    unknown = MonthlyBalance(service=service, known=False, credits_left=None)
    if read is None:
        return unknown
    key = f"leadgen:balance:{service}"
    found = await _cached(redis, key)
    if found is not None:
        return found
    ttl = BALANCE_TTL_S
    try:
        async with asyncio.timeout(BALANCE_TIMEOUT_S):
            found = MonthlyBalance(
                service=service, known=True, credits_left=await read()
            )
    except (UpstreamError, TimeoutError) as exc:
        _logger.warning(
            "balance unknown service=%s error_type=%s",
            service,
            exc.error_type if isinstance(exc, UpstreamError) else type(exc).__name__,
        )
        found, ttl = unknown, FAILURE_TTL_S
    try:
        await redis.set(key, found.model_dump_json(), ex=ttl)
    except RedisError as exc:
        _logger.warning("balance cache failed error_type=%s", type(exc).__name__)
    return found


async def read_balances(
    redis: Redis, readers: Mapping[BalanceService, BalanceReader]
) -> list[MonthlyBalance]:
    return list(
        await asyncio.gather(
            *(_balance(redis, name, readers.get(name)) for name in _SERVICES)
        )
    )


__all__ = [
    "BALANCE_TIMEOUT_S",
    "BALANCE_TTL_S",
    "FAILURE_TTL_S",
    "BalanceReader",
    "BalanceService",
    "read_balances",
]
