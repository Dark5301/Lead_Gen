"""Worker liveness heartbeat (LG-013, R11, F5).

Docker restarts a container only when its process exits, never because a health
check fails. The heartbeat therefore does two things: it touches a file the compose
health check reads, and after ``max_failures`` consecutive failures it stops the
process so the worker is relaunched with fresh connections.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from redis.exceptions import RedisError

_logger = logging.getLogger(__name__)

PING_TIMEOUT_S = 5


@dataclass(slots=True)
class Heartbeat:
    path: Path
    interval_s: float
    max_failures: int
    ping: Callable[[], Awaitable[object]]
    on_give_up: Callable[[], None]

    async def run(self) -> None:
        failures = 0
        while True:
            try:
                async with asyncio.timeout(PING_TIMEOUT_S):
                    await self.ping()
                await asyncio.to_thread(self.path.touch)
                failures = 0
            except (RedisError, TimeoutError, OSError) as exc:
                failures += 1
                _logger.warning(
                    "worker heartbeat failed failures=%d error_type=%s",
                    failures,
                    type(exc).__name__,
                )
                if failures >= self.max_failures:
                    _logger.error("worker heartbeat giving up; stopping process")
                    self.on_give_up()
                    return
            await asyncio.sleep(self.interval_s)
