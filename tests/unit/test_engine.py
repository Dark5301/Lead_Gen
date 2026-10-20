from pydantic import SecretStr
from sqlalchemy.pool import AsyncAdaptedQueuePool

from leadgen.config.settings import PostgresConfig
from leadgen.db.engine import build_engine, build_session_factory

_PASSWORD = "s3cr3t-pw"


def _config() -> PostgresConfig:
    return PostgresConfig(
        dsn=SecretStr(f"postgresql+asyncpg://u:{_PASSWORD}@localhost:5432/db"),
        pool_size=7,
        max_overflow=3,
    )


async def test_build_engine_applies_config_without_io() -> None:
    engine = build_engine(_config(), application_name="leadgen-test")
    try:
        assert engine.sync_engine.hide_parameters is True
        assert isinstance(engine.pool, AsyncAdaptedQueuePool)
        assert engine.pool.size() == 7
        assert _PASSWORD not in repr(engine)
        assert engine.url.drivername == "postgresql+asyncpg"
    finally:
        await engine.dispose()


async def test_session_factory_does_not_expire_or_autoflush() -> None:
    engine = build_engine(_config(), application_name="leadgen-test")
    try:
        factory = build_session_factory(engine)
        assert factory.kw["expire_on_commit"] is False
        assert factory.kw["autoflush"] is False
    finally:
        await engine.dispose()
