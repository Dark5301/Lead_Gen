import asyncio
import contextlib
import os
import signal
from typing import Annotated

from taskiq import AsyncBroker, TaskiqDepends, TaskiqEvents, TaskiqState
from taskiq.abc.schedule_source import ScheduleSource

from leadgen.config.settings import get_settings
from leadgen.config.telemetry import configure_telemetry, instrument_engine
from leadgen.services.deps import PipelineDeps, build_pipeline_deps, close_pipeline_deps
from leadgen.workers.heartbeat import Heartbeat
from leadgen.workers.names import HEARTBEAT_PATH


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
        settings = get_settings()
        configure_telemetry(settings, process="worker")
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
