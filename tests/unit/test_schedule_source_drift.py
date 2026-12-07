"""LG-013 U17: guards on the taskiq-redis internals that LeadgenScheduleSource uses."""

import importlib.metadata
import inspect
from datetime import UTC, datetime

from taskiq_redis import ListRedisScheduleSource

from leadgen.workers.schedule_source import SCHEDULE_PREFIX, LeadgenScheduleSource

_URL = "redis://localhost:6379/0"
_MINUTE = datetime(2026, 12, 7, 10, 5, tzinfo=UTC)


def test_taskiq_redis_is_the_version_the_override_was_written_against() -> None:
    assert importlib.metadata.version("taskiq-redis") == "1.2.4"


def test_the_overridden_hook_exists_and_is_still_called_by_get_schedules() -> None:
    assert hasattr(ListRedisScheduleSource, "_get_previous_time_schedules")
    assert "_get_previous_time_schedules" in inspect.getsource(
        ListRedisScheduleSource.get_schedules
    )


def test_time_keys_round_trip_with_the_leadgen_prefix() -> None:
    source = LeadgenScheduleSource(_URL)

    key = source._get_time_key(_MINUTE)

    assert key == "leadgen_sched:time:2026-12-07T10:05"
    assert source._parse_time_key(key) == _MINUTE


def test_a_prefix_with_a_colon_cannot_be_parsed_back_which_is_f1() -> None:
    """The reason SCHEDULE_PREFIX has no colon: past-minute recovery finds nothing."""
    stock = ListRedisScheduleSource(_URL, prefix="leadgen:schedules")

    key = stock._get_time_key(_MINUTE)

    assert key == "leadgen:schedules:time:2026-12-07T10:05"
    assert stock._parse_time_key(key) is None
    assert ":" not in SCHEDULE_PREFIX
