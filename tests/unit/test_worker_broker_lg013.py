"""LG-013 U16: Redis stream broker, schedule source and the removed result backend."""

from pathlib import Path

import pytest
from pydantic import HttpUrl, SecretStr
from taskiq.serializers import JSONSerializer
from taskiq_redis import ListRedisScheduleSource, RedisStreamBroker

from leadgen.config.settings import (
    EmbeddingConfig,
    LLMConfig,
    PostgresConfig,
    QdrantConfig,
    RedisConfig,
    Settings,
    TavilyConfig,
    WorkerConfig,
)
from leadgen.workers.broker import XREAD_SOCKET_MARGIN_S, build_broker
from leadgen.workers.middleware import ClassifiedRetryMiddleware
from leadgen.workers.schedule_source import (
    SCHEDULE_LOOKBACK_MINUTES,
    SCHEDULE_PREFIX,
    LeadgenScheduleSource,
)

_SRC = Path(__file__).resolve().parents[2] / "src"


def _settings(worker: WorkerConfig | None = None) -> Settings:
    return Settings(
        _env_file=None,
        postgres=PostgresConfig(
            dsn=SecretStr("postgresql+asyncpg://user:pass@localhost:5432/leadgen")
        ),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("tvly-test")),
        llm=LLMConfig(api_key=SecretStr("sk-test")),
        embedding=EmbeddingConfig(api_key=SecretStr("sk-test")),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"), api_key=SecretStr("qdrant-test")
        ),
        worker=worker or WorkerConfig(),
    )


def test_the_stream_broker_takes_its_read_and_trim_settings() -> None:
    worker = WorkerConfig(xread_block_ms=5000, stream_maxlen=4321)

    broker = build_broker(_settings(worker))

    assert isinstance(broker, RedisStreamBroker)
    assert broker.block == 5000
    assert broker.maxlen == 4321
    assert broker.approximate is True
    assert broker.idle_timeout == worker.stream_idle_timeout_s * 1000


@pytest.mark.parametrize("block_ms", [1000, 10_000, 30_000])
def test_the_broker_socket_timeout_outlasts_the_blocking_read(block_ms: int) -> None:
    broker = build_broker(_settings(WorkerConfig(xread_block_ms=block_ms)))

    assert isinstance(broker, RedisStreamBroker)
    timeout = broker.connection_pool.connection_kwargs["socket_timeout"]
    assert timeout == block_ms / 1000 + XREAD_SOCKET_MARGIN_S
    assert timeout > block_ms / 1000


def test_the_broker_defaults_are_the_documented_ones() -> None:
    broker = build_broker(_settings())

    assert isinstance(broker, RedisStreamBroker)
    assert broker.block == 10_000
    assert broker.maxlen == 10_000


def test_there_is_no_result_backend() -> None:
    broker = build_broker(_settings())

    assert type(broker.result_backend).__name__ == "DummyResultBackend"


def test_the_schedule_source_is_json_with_a_colon_free_prefix() -> None:
    broker = build_broker(_settings())
    source = broker.state.schedule_source

    assert isinstance(source, LeadgenScheduleSource)
    assert isinstance(source, ListRedisScheduleSource)
    assert isinstance(source._serializer, JSONSerializer)
    assert source._prefix == SCHEDULE_PREFIX == "leadgen_sched"
    assert ":" not in SCHEDULE_PREFIX
    assert source._skip_past_schedules is False
    assert SCHEDULE_LOOKBACK_MINUTES == 2


def test_the_retry_middleware_writes_to_that_schedule_source() -> None:
    broker = build_broker(_settings())
    retry = next(
        m for m in broker.middlewares if isinstance(m, ClassifiedRetryMiddleware)
    )

    assert retry.schedule_source is broker.state.schedule_source


def test_the_old_prefix_is_gone_from_src() -> None:
    offenders = [
        path
        for path in _SRC.rglob("*.py")
        if "leadgen:schedules" in path.read_text(encoding="utf-8")
    ]

    assert offenders == []


def test_src_never_uses_pickle_or_a_redis_result_backend() -> None:
    needles = (
        "PickleSerializer",
        "RedisAsyncResultBackend",
        "import pickle",
        "from pickle",
        "pickle.loads",
        "pickle.dumps",
    )
    offenders = [
        (path.relative_to(_SRC), needle)
        for path in _SRC.rglob("*.py")
        for needle in needles
        if needle in path.read_text(encoding="utf-8")
    ]

    assert offenders == []
