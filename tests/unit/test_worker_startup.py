"""P2: the worker refuses to start, slowly, while Redis cannot be reached."""

import logging
from types import SimpleNamespace
from typing import cast

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError, ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError
from taskiq import InMemoryBroker, ScheduledTask
from taskiq.abc.schedule_source import ScheduleSource

from leadgen.config.settings import Settings
from leadgen.workers import lifecycle

# require_redis and _on_startup only hand `.redis` on to patched collaborators.
_SETTINGS = cast(Settings, SimpleNamespace(redis=object()))
_SECRET = "s3cret-redis-password"


class _Redis:
    def __init__(self, error: Exception | None = None) -> None:
        self._error = error
        self.pings = 0
        self.closed = 0

    async def ping(self) -> bool:
        self.pings += 1
        if self._error is not None:
            raise self._error
        return True

    async def aclose(self) -> None:
        self.closed += 1


class _Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _use(monkeypatch: pytest.MonkeyPatch, client: _Redis) -> None:
    monkeypatch.setattr(lifecycle, "build_redis_client", lambda _cfg: client)


# --- require_redis ---


@pytest.mark.parametrize(
    ("error_type", "message"),
    [
        (RedisConnectionError, f"Error 111 connecting to redis://:{_SECRET}@h:6379"),
        (RedisTimeoutError, "Timeout connecting to server"),
        (ResponseError, "ERR max requests limit exceeded"),
    ],
)
async def test_an_unreachable_redis_backs_off_then_fails_and_closes_the_client(
    monkeypatch: pytest.MonkeyPatch, error_type: type[RedisError], message: str
) -> None:
    client = _Redis(error_type(message))
    sleeps = _Sleeps()
    _use(monkeypatch, client)

    with pytest.raises(
        RuntimeError, match="redis unavailable at worker startup"
    ) as info:
        await lifecycle.require_redis(_SETTINGS, sleep=sleeps)

    assert sleeps.calls == [30.0]
    assert lifecycle.REDIS_STARTUP_BACKOFF_S == 30.0
    assert client.pings == 1
    assert client.closed == 1
    # `from None`: nothing of the Redis error (it can carry the URL) is chained.
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__
    assert _SECRET not in str(info.value)


async def test_a_reachable_redis_returns_without_sleeping_and_closes_the_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Redis()
    sleeps = _Sleeps()
    _use(monkeypatch, client)

    await lifecycle.require_redis(_SETTINGS, sleep=sleeps)

    assert sleeps.calls == []
    assert client.pings == 1
    assert client.closed == 1


async def test_the_warning_names_the_error_type_and_never_its_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _use(monkeypatch, _Redis(RedisConnectionError(f"redis://:{_SECRET}@h:6379")))

    with (
        caplog.at_level(logging.WARNING, logger=lifecycle.__name__),
        pytest.raises(RuntimeError),
    ):
        await lifecycle.require_redis(_SETTINGS, sleep=_Sleeps())

    assert "redis unavailable at worker startup; retry in 30 s" in caplog.text
    assert "error_type=ConnectionError" in caplog.text
    assert _SECRET not in caplog.text


async def test_an_error_that_is_not_a_redis_error_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Redis(ValueError("a bug, not an outage"))
    sleeps = _Sleeps()
    _use(monkeypatch, client)

    with pytest.raises(ValueError, match="a bug"):
        await lifecycle.require_redis(_SETTINGS, sleep=sleeps)

    assert sleeps.calls == []
    assert client.closed == 1


# --- where it sits in _on_startup ---


class _Stop(Exception):
    """Raised by the fake pipeline builder so startup stops right after it."""


class _Schedules(ScheduleSource):
    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def startup(self) -> None:
        self._events.append("schedule_source.startup")

    async def get_schedules(self) -> list[ScheduledTask]:
        return []


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    log: list[str] = []

    def configure(_settings: Settings, *, process: str) -> None:
        log.append(f"telemetry:{process}")

    async def build(_settings: Settings, **_kwargs: object) -> object:
        log.append("build_pipeline_deps")
        raise _Stop

    monkeypatch.setattr(lifecycle, "get_settings", lambda: _SETTINGS)
    monkeypatch.setattr(lifecycle, "configure_telemetry", configure)
    monkeypatch.setattr(lifecycle, "build_pipeline_deps", build)
    return log


def _broker(events: list[str]) -> InMemoryBroker:
    broker = InMemoryBroker()
    broker.is_worker_process = True
    broker.state.schedule_source = _Schedules(events)
    lifecycle.register_lifecycle(broker)
    return broker


async def test_redis_is_checked_after_telemetry_and_before_anything_else_starts(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    async def require(_settings: Settings) -> None:
        events.append("require_redis")

    monkeypatch.setattr(lifecycle, "require_redis", require)

    with pytest.raises(_Stop):
        await _broker(events).startup()

    assert events == [
        "telemetry:worker",
        "require_redis",
        "schedule_source.startup",
        "build_pipeline_deps",
    ]


async def test_a_dead_redis_stops_startup_before_the_pipeline_is_built(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    async def require(_settings: Settings) -> None:
        events.append("require_redis")
        raise RuntimeError("redis unavailable at worker startup")

    monkeypatch.setattr(lifecycle, "require_redis", require)
    broker = _broker(events)

    with pytest.raises(RuntimeError, match="redis unavailable"):
        await broker.startup()

    # No schedule source start, and above all no Qdrant or Postgres boot calls.
    assert events == ["telemetry:worker", "require_redis"]
    assert not hasattr(broker.state, "pipeline")
