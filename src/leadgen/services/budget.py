"""
Daily upstream budgets, counted in Redis per UTC day.

Hunter meters use a hard atomic reservation taken before each call. Tavily and
LLM meters are soft caps: checked before work is claimed, recorded after calls.
Gates raise RedisError when Redis cannot answer, so nothing is spent and the
task is retried. Bookkeeping after the fact only logs a warning.
"""

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Final, Literal, get_args

from pydantic_ai.usage import RunUsage
from redis.asyncio import Redis
from redis.exceptions import RedisError

from leadgen.config.settings import BudgetConfig
from leadgen.domain.prices import bare_model
from leadgen.domain.schemas import BudgetUsage

type Meter = Literal["hunter_search", "hunter_verify", "tavily", "llm"]

METERS: Final[tuple[Meter, ...]] = get_args(Meter.__value__)

# Counters outlive their day a little so a late release still finds them.
TTL_GRACE_S: Final[int] = 3600

_NO_CAP: Final[int] = -1

RESERVE_HALTED: Final[int] = -1
RESERVE_OVER_CAP: Final[int] = 0
RESERVE_OK: Final[int] = 1

# KEYS: counter, halt flag. ARGV: cap (-1 means none), ttl seconds, units.
_RESERVE_LUA: Final[str] = """
if redis.call('EXISTS', KEYS[2]) == 1 then
  return -1
end
local used = tonumber(redis.call('GET', KEYS[1]) or '0')
local cap = tonumber(ARGV[1])
local units = tonumber(ARGV[3])
if cap >= 0 and used + units > cap then
  return 0
end
redis.call('INCRBY', KEYS[1], units)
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

# KEYS: tokens of the day. ARGV: field, amount, field, amount, ttl seconds.
_TOKENS_LUA: Final[str] = """
redis.call('HINCRBY', KEYS[1], ARGV[1], ARGV[2])
redis.call('HINCRBY', KEYS[1], ARGV[3], ARGV[4])
redis.call('EXPIRE', KEYS[1], ARGV[5])
return 1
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

    async def _eval(
        self, script: str, keys: list[str], args: Sequence[int | str]
    ) -> int:
        return int(await self._redis.eval(script, len(keys), *keys, *args))

    async def reserve(self, meter: Meter, units: int = 1) -> bool:
        """
        Atomically take ``units``. False when halted or when they do not all fit
        under the cap; nothing is taken then.
        """
        if units < 1:
            raise ValueError("units must be at least 1")
        now = self._clock()
        counter, halt = self._keys(meter, now)
        cap = self._caps[meter]
        code = await self._eval(
            _RESERVE_LUA,
            [counter, halt],
            [_NO_CAP if cap is None else cap, budget_ttl_s(now), units],
        )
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

    def _tokens_key(self, now: datetime) -> str:
        return f"leadgen:budget:tokens:{now.astimezone(UTC):%Y%m%d}"

    async def record_llm(
        self, model: str, usage: RunUsage, *, requests: int | None = None
    ) -> None:
        """
        Count one agent run: its requests against the ``llm`` cap, and its tokens for
        the cost of the day. Best effort, like ``record``.

        ``requests`` replaces the figure of ``usage``, which holds answered requests
        only.
        """
        await self.record("llm", usage.requests if requests is None else requests)
        if not usage.input_tokens and not usage.output_tokens:
            return
        now = self._clock()
        name = bare_model(model)
        try:
            await self._eval(
                _TOKENS_LUA,
                [self._tokens_key(now)],
                [
                    f"{name}:in",
                    usage.input_tokens,
                    f"{name}:out",
                    usage.output_tokens,
                    budget_ttl_s(now),
                ],
            )
        except RedisError as exc:
            _logger.warning(
                "token record failed error_type=%s",
                type(exc).__name__,
            )

    async def tokens(self) -> dict[str, tuple[int, int]]:
        """
        Today's (input, output) tokens of every model. Raises RedisError if Redis
        fails.
        """
        found = await self._redis.hgetall(self._tokens_key(self._clock()))
        totals: dict[str, tuple[int, int]] = {}
        for field, value in found.items():
            name, _, side = str(field).rpartition(":")
            read, written = totals.get(name, (0, 0))
            if side == "in":
                read += int(value)
            else:
                written += int(value)
            totals[name] = (read, written)
        return dict(sorted(totals.items()))

    async def _read(self, meter: Meter, now: datetime) -> tuple[int, bool]:
        counter, halt = self._keys(meter, now)
        raw, halted = await self._redis.mget(counter, halt)
        return int(raw or 0), halted is not None

    async def is_exhausted(self, meter: Meter, need: int = 1) -> bool:
        """True when halted, or when ``need`` more units would not fit the cap."""
        used, halted = await self._read(meter, self._clock())
        cap = self._caps[meter]
        return halted or (cap is not None and used + need > cap)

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
