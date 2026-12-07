"""LG-013 I22: LeadgenScheduleSource against a real Redis."""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from redis.asyncio import Redis
from taskiq import ScheduledTask

from leadgen.workers.schedule_source import SCHEDULE_PREFIX, LeadgenScheduleSource

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _task(at: datetime, *, name: str = "leadgen.enrich_and_qualify") -> ScheduledTask:
    return ScheduledTask(
        task_name=name,
        labels={},
        args=[str(uuid.uuid4())],
        kwargs={},
        schedule_id=uuid.uuid4().hex,
        time=at,
    )


def _minute(minutes_ago: int) -> datetime:
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    return now - timedelta(minutes=minutes_ago)


@pytest.fixture
async def source(
    redis_url: str, redis_client: Redis
) -> AsyncIterator[LeadgenScheduleSource]:
    # redis_client flushes the database before and after the test.
    src = LeadgenScheduleSource(redis_url)
    await src.startup()
    yield src
    await src.shutdown()


async def test_the_data_key_is_json_not_pickle(
    source: LeadgenScheduleSource, redis_client: Redis
) -> None:
    task = _task(_minute(0) + timedelta(minutes=30))

    await source.add_schedule(task)

    raw = await redis_client.get(f"{SCHEDULE_PREFIX}:data:{task.schedule_id}")
    assert raw is not None
    body = json.loads(raw)
    assert body["schedule_id"] == task.schedule_id
    assert body["task_name"] == task.task_name


async def test_the_old_prefix_is_never_written(
    source: LeadgenScheduleSource, redis_client: Redis
) -> None:
    await source.add_schedule(_task(_minute(0) + timedelta(minutes=5)))

    keys = [key async for key in redis_client.scan_iter("*")]

    assert keys
    assert all(key.startswith(f"{SCHEDULE_PREFIX}:") for key in keys)
    assert not any(key.startswith("leadgen:schedules") for key in keys)


async def test_a_task_due_in_the_current_minute_is_returned_once(
    source: LeadgenScheduleSource,
) -> None:
    task = _task(_minute(0))
    await source.add_schedule(task)

    found = await source.get_schedules()

    assert [t.schedule_id for t in found] == [task.schedule_id]


async def test_a_task_pushed_into_the_previous_minute_after_first_refresh_is_found(
    source: LeadgenScheduleSource,
) -> None:
    assert await source.get_schedules() == []  # first refresh: full scan, nothing there
    late = _task(_minute(1))
    await source.add_schedule(late)

    found = await source.get_schedules()

    assert [t.schedule_id for t in found] == [late.schedule_id]


async def test_the_lookback_reaches_two_minutes_back_but_no_further(
    source: LeadgenScheduleSource,
) -> None:
    await source.get_schedules()
    two = _task(_minute(2))
    three = _task(_minute(3))
    await source.add_schedule(two)
    await source.add_schedule(three)

    found = {t.schedule_id for t in await source.get_schedules()}

    assert found == {two.schedule_id}


async def test_an_old_key_is_only_found_by_the_first_full_scan(
    redis_url: str, redis_client: Redis
) -> None:
    old = _task(_minute(10))
    writer = LeadgenScheduleSource(redis_url)
    await writer.startup()
    await writer.add_schedule(old)
    await writer.shutdown()

    reader = LeadgenScheduleSource(redis_url)
    await reader.startup()
    try:
        first = await reader.get_schedules()
        second = await reader.get_schedules()
    finally:
        await reader.shutdown()

    assert [t.schedule_id for t in first] == [old.schedule_id]
    # The second refresh must not rescan the keyspace: it can only return what the
    # two-minute look-back covers, which excludes a ten-minute-old key.
    assert second == []


async def test_a_sent_schedule_is_removed_by_post_send(
    source: LeadgenScheduleSource, redis_client: Redis
) -> None:
    task = _task(_minute(0))
    await source.add_schedule(task)

    await source.post_send(task)

    assert await source.get_schedules() == []
    assert await redis_client.get(f"{SCHEDULE_PREFIX}:data:{task.schedule_id}") is None


async def test_shutdown_disconnects_the_connection_pool(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = LeadgenScheduleSource(redis_url)
    calls: list[str] = []
    real = src._connection_pool.disconnect

    async def spy(*args: object, **kwargs: object) -> None:
        calls.append("disconnect")
        await real()

    monkeypatch.setattr(src._connection_pool, "disconnect", spy)
    await src.add_schedule(_task(_minute(0) + timedelta(minutes=9)))

    await src.shutdown()

    assert calls == ["disconnect"]
