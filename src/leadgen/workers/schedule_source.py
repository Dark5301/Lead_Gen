"""Schedule source for delayed Taskiq retries (LG-013, R13).

``ListRedisScheduleSource`` keeps time schedules under ``{prefix}:time:{minute}``
and parses the minute back with ``key.split(":", 2)[2]``. A prefix that contains a
colon therefore yields ``"time:<minute>"``, ``strptime`` fails, and past-minute
recovery silently returns nothing (F1). With ``skip_past_schedules=False`` the
stock source also runs a full ``SCAN`` of the keyspace on every refresh (F2).

``LeadgenScheduleSource`` fixes both: a colon-free prefix, JSON instead of pickle,
one full ``SCAN`` on the first refresh of a process, then a fixed look-back over
computed key names.
"""

from datetime import UTC, datetime, timedelta
from typing import Final

from redis.asyncio import Redis
from taskiq.serializers import JSONSerializer
from taskiq_redis import ListRedisScheduleSource

# No ":" - taskiq-redis parses time keys with split(":", 2).
SCHEDULE_PREFIX: Final[str] = "leadgen_sched"
SCHEDULE_LOOKBACK_MINUTES: Final[int] = 2


class LeadgenScheduleSource(ListRedisScheduleSource):
    """JSON-serialized retry schedules; full SCAN once per process, then a look-back."""

    def __init__(self, url: str) -> None:
        super().__init__(
            url=url,
            prefix=SCHEDULE_PREFIX,
            serializer=JSONSerializer(),
            skip_past_schedules=False,
        )
        self._full_scan_done = False

    async def shutdown(self) -> None:
        """Release the pooled connections; the stock source never closes them."""
        await self._connection_pool.disconnect()
        await super().shutdown()

    async def _get_previous_time_schedules(self) -> list[bytes]:
        if not self._full_scan_done:
            scanned = await super()._get_previous_time_schedules()
            # Only after the scan succeeded: a failed first refresh is retried in full.
            self._full_scan_done = True
            return scanned
        minute = datetime.now(UTC).replace(second=0, microsecond=0)
        keys = [
            self._get_time_key(minute - timedelta(minutes=n))
            for n in range(1, SCHEDULE_LOOKBACK_MINUTES + 1)
        ]
        recent: list[bytes] = []
        async with Redis(connection_pool=self._connection_pool) as redis:
            for key in keys:
                recent.extend(await redis.lrange(key, 0, -1))  # type: ignore[arg-type]
        return recent
