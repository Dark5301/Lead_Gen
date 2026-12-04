from typing import Final

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from leadgen.config.settings import RedisConfig

REDIS_SOCKET_TIMEOUT_S: Final[float] = 2.0
REDIS_HEALTH_CHECK_INTERVAL_S: Final[int] = 30


def build_redis_client(cfg: RedisConfig) -> Redis:
    """
    Create the Redis client used for budgets and locks.

    Short timeouts and no client retries: callers fail closed on any error.
    The only place the Redis URL is unwrapped for this client.
    """
    return Redis.from_url(
        cfg.url.get_secret_value(),
        decode_responses=True,
        socket_timeout=REDIS_SOCKET_TIMEOUT_S,
        socket_connect_timeout=REDIS_SOCKET_TIMEOUT_S,
        retry=Retry(NoBackoff(), 0),
        health_check_interval=REDIS_HEALTH_CHECK_INTERVAL_S,
    )


__all__ = [
    "REDIS_HEALTH_CHECK_INTERVAL_S",
    "REDIS_SOCKET_TIMEOUT_S",
    "build_redis_client",
]
