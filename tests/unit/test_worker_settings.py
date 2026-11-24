import pytest
from pydantic import HttpUrl, SecretStr, ValidationError

from leadgen.config import settings as settings_mod
from leadgen.config.settings import (
    EmbeddingConfig,
    LLMConfig,
    PostgresConfig,
    QdrantConfig,
    RedisConfig,
    Settings,
    SweeperConfig,
    TavilyConfig,
    WorkerConfig,
)
from leadgen.workers import names


def _base_settings(
    *,
    postgres: PostgresConfig | None = None,
    worker: WorkerConfig | None = None,
    sweeper: SweeperConfig | None = None,
) -> Settings:
    return Settings(
        _env_file=None,
        postgres=postgres
        or PostgresConfig(
            dsn=SecretStr("postgresql+asyncpg://user:pass@localhost:5432/leadgen"),
            pool_size=10,
            max_overflow=10,
        ),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("tvly-test")),
        llm=LLMConfig(api_key=SecretStr("sk-test")),
        embedding=EmbeddingConfig(api_key=SecretStr("sk-test")),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"),
            api_key=SecretStr("qdrant-test"),
        ),
        worker=worker or WorkerConfig(),
        sweeper=sweeper or SweeperConfig(),
    )


def test_qualify_timeout_constant_matches_names() -> None:
    assert settings_mod._QUALIFY_TIMEOUT_S == names.QUALIFY_TIMEOUT_S


def test_pool_fit_validation() -> None:
    _base_settings(
        postgres=PostgresConfig(
            dsn=SecretStr("postgresql+asyncpg://user:pass@localhost:5432/leadgen"),
            pool_size=10,
            max_overflow=10,
        ),
        worker=WorkerConfig(max_async_tasks=20),
    )

    with pytest.raises(ValidationError, match="max_async_tasks"):
        _base_settings(
            postgres=PostgresConfig(
                dsn=SecretStr("postgresql+asyncpg://user:pass@localhost:5432/leadgen"),
                pool_size=10,
                max_overflow=10,
            ),
            worker=WorkerConfig(max_async_tasks=21),
        )


def test_stream_idle_timeout_validation() -> None:
    _base_settings(worker=WorkerConfig(stream_idle_timeout_s=601))

    with pytest.raises(ValidationError, match="stream_idle_timeout_s"):
        _base_settings(worker=WorkerConfig(stream_idle_timeout_s=600))


def test_sweeper_lease_validation() -> None:
    _base_settings(sweeper=SweeperConfig(enriching_stale_s=1200))

    with pytest.raises(ValidationError, match="enriching_stale_s"):
        _base_settings(sweeper=SweeperConfig(enriching_stale_s=1199))


def test_sweeper_config_bounds() -> None:
    with pytest.raises(ValidationError):
        SweeperConfig.model_validate({"interval_minutes": 3})

    with pytest.raises(ValidationError):
        SweeperConfig.model_validate({"unknown_field": 1})
