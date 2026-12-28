"""
Stand-ins for the Redis client and budget guard, for tests of other things.

Budget and lock behaviour itself is tested against a real Redis.
"""

from datetime import UTC, datetime
from typing import cast

from pydantic_ai.usage import RunUsage
from redis.asyncio import Redis

from leadgen.config.settings import BudgetConfig
from leadgen.domain.schemas import BudgetUsage
from leadgen.services.budget import METERS, BudgetGuard, Meter, next_utc_midnight


class MemoryRedis:
    """Just enough of Redis for the contacts lock and the research memory."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(
        self, key: str, value: str, *, nx: bool = False, ex: int | None = None
    ) -> bool | None:
        if nx and key in self.data:
            return None
        self.data[key] = str(value)
        return True

    async def eval(self, script: str, numkeys: int, key: str, token: str) -> int:
        if self.data.get(key) != token:
            return 0
        del self.data[key]
        return 1

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def mget(self, *keys: str) -> list[str | None]:
        return [self.data.get(key) for key in keys]

    async def delete(self, *keys: str) -> int:
        return sum(self.data.pop(key, None) is not None for key in keys)

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


def memory_redis() -> Redis:
    return cast("Redis", MemoryRedis())


class UnlimitedBudget(BudgetGuard):
    """A budget guard that always allows spending and counts nothing."""

    def __init__(self) -> None:
        super().__init__(memory_redis(), BudgetConfig())

    async def reserve(self, meter: Meter, units: int = 1) -> bool:
        return True

    async def release(self, meter: Meter, amount: int = 1) -> None:
        return None

    async def record(self, meter: Meter, amount: int = 1) -> None:
        return None

    async def record_llm(
        self, model: str, usage: RunUsage, *, requests: int | None = None
    ) -> None:
        await self.record("llm", usage.requests if requests is None else requests)

    async def tokens(self) -> dict[str, tuple[int, int]]:
        return {}

    async def is_exhausted(self, meter: Meter, need: int = 1) -> bool:
        return False

    async def halt(self, meter: Meter) -> None:
        return None

    async def resume(self, meter: Meter) -> None:
        return None

    async def usage(self) -> list[BudgetUsage]:
        resets_at = next_utc_midnight(datetime.now(UTC))
        return [
            BudgetUsage(
                meter=meter,
                used=0,
                cap=self.cap(meter),
                halted=False,
                resets_at=resets_at,
            )
            for meter in METERS
        ]
