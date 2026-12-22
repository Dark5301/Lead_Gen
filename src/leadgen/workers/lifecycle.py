import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Awaitable, Callable
from typing import Annotated, Final

from redis.exceptions import RedisError
from taskiq import AsyncBroker, TaskiqDepends, TaskiqEvents, TaskiqState
from taskiq.abc.schedule_source import ScheduleSource

from leadgen.clients.redis import build_redis_client
from leadgen.config.settings import Settings, get_settings
from leadgen.config.telemetry import configure_telemetry, instrument_engine
from leadgen.services.deps import PipelineDeps, build_pipeline_deps, close_pipeline_deps
from leadgen.workers.heartbeat import Heartbeat
from leadgen.workers.names import HEARTBEAT_PATH

_logger = logging.getLogger(__name__)

# Inside the container's stop_grace_period (60 s), so SIGTERM still exits cleanly.
REDIS_STARTUP_BACKOFF_S: Final[float] = 30.0

_LOG_FORMAT: Final[str] = "[%(asctime)s][%(name)s][%(levelname)s] %(message)s"


def configure_worker_logging() -> None:
    """
    Show our own INFO lines in the worker process.

    Taskiq configures logging in the worker child for the "spawn" start method
    only, and Python 3.14 uses "forkserver" on Linux, so the child printed
    warnings only. Only the ``leadgen`` logger is opened up: httpx logs full URLs
    at INFO, and those can hold email addresses. Safe to call more than once.
    """
    logger = logging.getLogger("leadgen")
    logger.setLevel(logging.INFO)
    if not logger.handlers and not logging.getLogger().handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        logger.addHandler(handler)


async def require_redis(
    settings: Settings,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """
    Fail worker startup, slowly, while Redis cannot be reached.

    Taskiq relaunches a child that dies during startup within about a second and
    keeps doing so without limit. Each relaunch builds the pipeline, which calls
    Qdrant and Postgres, so a Redis outage became a storm of calls that also kept
    a scale-to-zero database awake. Sleeping before raising turns that into one
    attempt per backoff. Uses ``build_redis_client``, the one place the Redis URL
    is unwrapped; the error text is never logged, only its type.
    """
    client = build_redis_client(settings.redis)
    try:
        await client.ping()
    except RedisError as exc:
        _logger.warning(
            "redis unavailable at worker startup; retry in %.0f s error_type=%s",
            REDIS_STARTUP_BACKOFF_S,
            type(exc).__name__,
        )
        await sleep(REDIS_STARTUP_BACKOFF_S)
        raise RuntimeError("redis unavailable at worker startup") from None
    finally:
        await client.aclose()


async def _stop_heartbeat(state: TaskiqState) -> None:
    task = getattr(state, "heartbeat", None)
    try:
        if isinstance(task, asyncio.Task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    finally:
        HEARTBEAT_PATH.unlink(missing_ok=True)


def register_lifecycle(broker: AsyncBroker) -> None:
    async def _on_startup(state: TaskiqState) -> None:
        configure_worker_logging()
        settings = get_settings()
        configure_telemetry(settings, process="worker")
        await require_redis(settings)
        schedule_source = getattr(state, "schedule_source", None)
        if isinstance(schedule_source, ScheduleSource):
            await schedule_source.startup()
        state.pipeline = await build_pipeline_deps(
            settings, on_engine=instrument_engine
        )
        state.heartbeat = asyncio.create_task(
            Heartbeat(
                HEARTBEAT_PATH,
                settings.worker.heartbeat_interval_s,
                settings.worker.heartbeat_max_failures,
                state.pipeline.redis.ping,
                lambda: os.kill(os.getpid(), signal.SIGTERM),
            ).run()
        )

    async def _on_shutdown(state: TaskiqState) -> None:
        try:
            await _stop_heartbeat(state)
            schedule_source = getattr(state, "schedule_source", None)
            if isinstance(schedule_source, ScheduleSource):
                await schedule_source.shutdown()
        finally:
            if hasattr(state, "pipeline") and isinstance(state.pipeline, PipelineDeps):
                await close_pipeline_deps(state.pipeline)

    broker.add_event_handler(TaskiqEvents.WORKER_STARTUP, _on_startup)
    broker.add_event_handler(TaskiqEvents.WORKER_SHUTDOWN, _on_shutdown)


def get_pipeline(state: Annotated[TaskiqState, TaskiqDepends()]) -> PipelineDeps:
    pipeline = getattr(state, "pipeline", None)

    if not isinstance(pipeline, PipelineDeps):
        raise RuntimeError("worker pipeline state is not initialized")

    return pipeline
