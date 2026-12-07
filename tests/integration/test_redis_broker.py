import asyncio
import contextlib
import uuid

import pytest
from opentelemetry.sdk.trace import TracerProvider
from redis.asyncio import Redis
from taskiq_redis import RedisStreamBroker

from leadgen.config.settings import Settings, WorkerConfig
from leadgen.workers.broker import build_broker, register_tasks
from leadgen.workers.kick import kick_discovery
from leadgen.workers.middleware import (
    ClassifiedRetryMiddleware,
    TaskLabelsMiddleware,
    TraceContextMiddleware,
)
from leadgen.workers.names import DISCOVER_TIMEOUT_S, TASK_DISCOVER

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_redis_stream_broker_kick_listen_and_ack(
    worker_settings: Settings,
) -> None:
    broker = build_broker(worker_settings)
    assert isinstance(broker, RedisStreamBroker)
    assert broker.queue_name == worker_settings.worker.queue_name
    assert broker.consumer_group_name == worker_settings.worker.consumer_group
    assert broker.idle_timeout == worker_settings.worker.stream_idle_timeout_s * 1000
    assert isinstance(broker.middlewares[0], TaskLabelsMiddleware)
    assert isinstance(broker.middlewares[1], TraceContextMiddleware)
    assert isinstance(broker.middlewares[2], ClassifiedRetryMiddleware)

    register_tasks(broker, worker_settings)
    await broker.startup()

    run_id = uuid.uuid4()
    try:
        await kick_discovery(broker, run_id)

        async def _read_one() -> bytes:
            async for msg in broker.listen():
                ack_res = msg.ack()
                if ack_res is not None:
                    await ack_res
                return msg.data
            raise AssertionError("stream ended unexpectedly")

        raw = await asyncio.wait_for(_read_one(), timeout=5.0)
        parsed = broker.formatter.loads(raw)
        assert parsed.task_name == TASK_DISCOVER
        assert parsed.args == [str(run_id)]
    finally:
        await broker.shutdown()


async def test_an_idle_listen_outlives_the_default_socket_timeout(
    worker_settings: Settings,
) -> None:
    settings = worker_settings.model_copy(
        update={
            "worker": WorkerConfig(
                queue_name=f"idle-{uuid.uuid4().hex[:8]}",
                consumer_group="idle-workers",
                xread_block_ms=7000,
            )
        }
    )
    broker = build_broker(settings)
    assert isinstance(broker, RedisStreamBroker)
    register_tasks(broker, settings)
    await broker.startup()

    async def _read_one() -> bytes:
        async for msg in broker.listen():
            ack_res = msg.ack()
            if ack_res is not None:
                await ack_res
            return msg.data
        raise AssertionError("stream ended unexpectedly")

    reader = asyncio.create_task(_read_one())
    try:
        # Past redis-py's 5 s default socket timeout, inside the 7 s block.
        await asyncio.sleep(7.5)
        assert not reader.done()

        run_id = uuid.uuid4()
        await kick_discovery(broker, run_id)

        raw = await asyncio.wait_for(reader, 10)
        assert broker.formatter.loads(raw).args == [str(run_id)]
    finally:
        if not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader
        await broker.shutdown()


async def test_kick_enqueues_once_with_trace_and_task_labels(
    worker_settings: Settings,
    redis_url: str,
) -> None:
    queue_name = f"xlen-{uuid.uuid4().hex[:8]}"
    settings = worker_settings.model_copy(
        update={
            "worker": WorkerConfig(
                queue_name=queue_name,
                consumer_group="xlen-workers",
            )
        }
    )
    broker = build_broker(settings)
    assert isinstance(broker, RedisStreamBroker)
    register_tasks(broker, settings)
    await broker.startup()
    client = Redis.from_url(redis_url)
    tracer = TracerProvider().get_tracer("test")

    try:
        with tracer.start_as_current_span("api.request"):
            await kick_discovery(broker, uuid.uuid4())

        assert await client.xlen(queue_name) == 1

        async def _read_one() -> bytes:
            async for msg in broker.listen():
                ack_res = msg.ack()
                if ack_res is not None:
                    await ack_res
                return msg.data
            raise AssertionError("stream ended unexpectedly")

        raw = await asyncio.wait_for(_read_one(), timeout=5.0)
        labels = broker.formatter.loads(raw).labels
        assert "traceparent" in labels
        assert labels["timeout"] == DISCOVER_TIMEOUT_S
        assert labels["retry_on_error"] is True
        assert labels["max_retries"] == settings.worker.max_retries
    finally:
        await client.aclose()
        await broker.shutdown()


async def test_the_stream_is_trimmed_to_the_configured_maxlen_and_stays_ordered(
    worker_settings: Settings,
    redis_url: str,
) -> None:
    queue_name = f"trim-{uuid.uuid4().hex[:8]}"
    settings = worker_settings.model_copy(
        update={
            "worker": WorkerConfig(
                queue_name=queue_name,
                consumer_group="trim-workers",
                stream_maxlen=1000,
            )
        }
    )
    broker = build_broker(settings)
    assert isinstance(broker, RedisStreamBroker)
    assert broker.maxlen == 1000
    assert broker.approximate is True
    register_tasks(broker, settings)
    await broker.startup()
    client = Redis.from_url(redis_url)
    run_ids = [uuid.uuid4() for _ in range(3000)]

    try:
        for run_id in run_ids:
            await kick_discovery(broker, run_id)

        length = await client.xlen(queue_name)
        assert length <= 1100, "approximate trimming keeps the stream near maxlen"
        assert length >= 1000

        seen: list[str] = []

        async def _read(count: int) -> None:
            async for msg in broker.listen():
                ack_res = msg.ack()
                if ack_res is not None:
                    await ack_res
                seen.append(broker.formatter.loads(msg.data).args[0])
                if len(seen) == count:
                    return

        await asyncio.wait_for(_read(10), timeout=10.0)

        retained = [str(run_id) for run_id in run_ids[-length:]]
        assert seen == retained[:10], "oldest retained entries are read first, in order"
    finally:
        await client.aclose()
        await broker.shutdown()
