from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy.exc import DBAPIError, OperationalError

from leadgen.domain.errors import UpstreamError


class TerminalTaskError(Exception):
    def __init__(self, stage: str, error_type: str) -> None:
        super().__init__(f"terminal task failure in {stage}: {error_type}")

        self.stage = stage
        self.error_type = error_type


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, UpstreamError):
        return exc.retryable is True
    if isinstance(exc, OperationalError):
        return True
    if isinstance(exc, DBAPIError):
        return exc.connection_invalidated is True
    return isinstance(exc, TimeoutError | RedisConnectionError | RedisTimeoutError)
