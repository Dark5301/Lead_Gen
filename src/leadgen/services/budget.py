"""
Daily upstream budgets, counted in Redis per UTC day.

Hunter meters use a hard atomic reservation taken before each call. Tavily and
LLM meters are soft caps: checked before work is claimed, recorded after calls.
Every gate fails closed: if Redis cannot answer, nothing may be spent.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Final, Literal, get_args

from redis.asyncio import Redis
from redis.exceptions import RedisError

from leadgen.config.settings import BudgetConfig
from leadgen.domain.schemas import BudgetUsage

type Meter = Literal["hunter_search", "hunter_verify", "tavily", "llm"]

METERS: Final[tuple[Meter, ...]] = get_args(Meter.__value__)

# Counters outlive their day a little so a late release still finds them.
TTL_GRACE_S: Final[int] = 3600

_NO_CAP: Final[int] = -1

RESERVE_HALTED: Final[int] = -1
RESERVE_OVER_CAP: Final[int] = 0
RESERVE_OK: Final[int] = 1

# KEYS: counter, halt flag. ARGV: cap (-1 means none), ttl seconds.
_RESERVE_LUA: Final[str] = """
if redis.call('EXISTS', KEYS[2]) == 1 then
  return -1
end
local used = tonumber(redis.call('GET', KEYS[1]) or '0')
local cap = tonumber(ARGV[1])
if cap >= 0 and used >= cap then
  return 0
end
redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return 1
"""

# KEYS: counter. ARGV: amount. Never goes below zero.
_RELEASE_LUA: Final[str] = """
local used = tonumber(redis.call('GET', KEYS[1]) or '0')
if used <= 0 then
  return 0
end
local left = redis.call('DECRBY', KEYS[1], ARGV[1])
if left < 0 then
  redis.call('SET', KEYS[1], 0, 'KEEPTTL')
  return 0
end
return left
"""

# KEYS: counter. ARGV: amount, ttl seconds.
_RECORD_LUA: Final[str] = """
local used = redis.call('INCRBY', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return used
"""

_logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def next_utc_midnight(now: datetime) -> datetime:
    """The first midnight (UTC) strictly after ``now``."""
    day = now.astimezone(UTC).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def budget_ttl_s(now: datetime) -> int:
    """Seconds until the next UTC midnight, plus a grace period."""
    return int((next_utc_midnight(now) - now).total_seconds()) + TTL_GRACE_S


class BudgetGuard:
    def __init__(
        self,
        redis: Redis,
        cfg: BudgetConfig,
        *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._redis = redis
        self._clock = clock
        self._caps: dict[Meter, int | None] = {
            "hunter_search": cfg.hunter_search_daily,
            "hunter_verify": cfg.hunter_verify_daily,
            "tavily": cfg.tavily_daily,
            "llm": cfg.llm_requests_daily,
        }

    def cap(self, meter: Meter) -> int | None:
        return self._caps[meter]

    def _keys(self, meter: Meter, now: datetime) -> tuple[str, str]:
        counter = f"leadgen:budget:{meter}:{now.astimezone(UTC):%Y%m%d}"
        return counter, f"{counter}:halt"

    async def _eval(self, script: str, keys: list[str], args: list[int]) -> int:
        return int(await self._redis.eval(script, len(keys), *keys, *args))

    async def reserve(self, meter: Meter) -> bool:
        """
        Atomically take one unit. False when halted, over cap, or Redis fails.
        """
        now = self._clock()
        counter, halt = self._keys(meter, now)
        cap = self._caps[meter]
        try:
            code = await self._eval(
                _RESERVE_LUA,
                [counter, halt],
                [_NO_CAP if cap is None else cap, budget_ttl_s(now)],
            )
        except RedisError as exc:
            _logger.warning(
                "budget reserve failed meter=%s error_type=%s",
                meter,
                type(exc).__name__,
            )
            return False
        return code == RESERVE_OK

    async def release(self, meter: Meter, amount: int = 1) -> None:
        """Give back reserved units. Best effort: a failure only over-counts."""
        counter, _ = self._keys(meter, self._clock())
        try:
            await self._eval(_RELEASE_LUA, [counter], [amount])
        except RedisError as exc:
            _logger.warning(
                "budget release failed meter=%s error_type=%s",
                meter,
                type(exc).__name__,
            )

    async def record(self, meter: Meter, amount: int = 1) -> None:
        """
        Count spend on a soft meter. Best effort: the money is already spent,
        so a Redis failure here must not fail the work that spent it.
        """
        if amount <= 0:
            return
        now = self._clock()
        counter, _ = self._keys(meter, now)
        try:
            await self._eval(_RECORD_LUA, [counter], [amount, budget_ttl_s(now)])
        except RedisError as exc:
            _logger.warning(
                "budget record failed meter=%s error_type=%s",
                meter,
                type(exc).__name__,
            )

    async def _read(self, meter: Meter, now: datetime) -> tuple[int, bool]:
        counter, halt = self._keys(meter, now)
        raw, halted = await self._redis.mget(counter, halt)
        return int(raw or 0), halted is not None

    async def is_exhausted(self, meter: Meter) -> bool:
        """True when halted, at the cap, or when Redis cannot answer."""
        try:
            used, halted = await self._read(meter, self._clock())
        except RedisError as exc:
            _logger.warning(
                "budget check failed meter=%s error_type=%s",
                meter,
                type(exc).__name__,
            )
            return True
        cap = self._caps[meter]
        return halted or (cap is not None and used >= cap)

    async def halt(self, meter: Meter) -> None:
        """Stop all spending on a meter until the next UTC midnight."""
        now = self._clock()
        _, key = self._keys(meter, now)
        await self._redis.set(key, "1", ex=budget_ttl_s(now))

    async def resume(self, meter: Meter) -> None:
        """Lift today's halt. The usage counter is not reset."""
        _, key = self._keys(meter, self._clock())
        await self._redis.delete(key)

    async def usage(self) -> list[BudgetUsage]:
        """Today's usage of every meter. Raises RedisError if Redis fails."""
        now = self._clock()
        resets_at = next_utc_midnight(now)
        result: list[BudgetUsage] = []
        for meter in METERS:
            used, halted = await self._read(meter, now)
            result.append(
                BudgetUsage(
                    meter=meter,
                    used=used,
                    cap=self._caps[meter],
                    halted=halted,
                    resets_at=resets_at,
                )
            )
        return result


__all__ = [
    "METERS",
    "RESERVE_HALTED",
    "RESERVE_OK",
    "RESERVE_OVER_CAP",
    "TTL_GRACE_S",
    "BudgetGuard",
    "Meter",
    "budget_ttl_s",
    "next_utc_midnight",
]
