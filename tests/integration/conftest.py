import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from pydantic import HttpUrl, SecretStr
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from taskiq import InMemoryBroker
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from leadgen.clients.redis import build_redis_client
from leadgen.config.settings import (
    EmbeddingConfig,
    LLMConfig,
    PostgresConfig,
    QdrantConfig,
    QualificationConfig,
    RedisConfig,
    Settings,
    TavilyConfig,
)
from leadgen.db.engine import build_engine, build_session_factory, session_scope
from leadgen.db.models import Run
from leadgen.domain.schemas import RUN_CREATE_ADAPTER, SeedRunRequest
from leadgen.workers.broker import register_tasks
from leadgen.workers.middleware import (
    ClassifiedRetryMiddleware,
    TaskLabelsMiddleware,
    TraceContextMiddleware,
)

_ROOT = Path(__file__).resolve().parents[2]


def _upgrade_to_head() -> None:
    cfg = Config(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    command.upgrade(cfg, "head")
    for logger in logging.root.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.disabled = False


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    with PostgresContainer("postgres:17-alpine", driver="asyncpg") as pg:
        yield pg.get_connection_url()


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def engine(postgres_url: str) -> AsyncIterator[AsyncEngine]:
    # Build the schema with the real migration, not Base.metadata.create_all.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ALEMBIC_DATABASE_URL", postgres_url)
        # Alembic's async env.py starts its own event loop, so run it in a thread.
        await asyncio.to_thread(_upgrade_to_head)
    config = PostgresConfig(dsn=SecretStr(postgres_url), pool_size=5, max_overflow=5)
    eng = build_engine(config, application_name="leadgen-tests")
    yield eng
    await eng.dispose()


@pytest.fixture(scope="session")
def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return build_session_factory(engine)


@pytest_asyncio.fixture(loop_scope="session", autouse=True)
async def _truncate(engine: AsyncEngine) -> AsyncIterator[None]:
    yield
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE leads, runs, contact_suppressions, "
                "contact_access_events, vector_collections CASCADE"
            )
        )


@pytest_asyncio.fixture(loop_scope="session")
async def run_id(session_factory: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with session_scope(session_factory) as s:
        seed_request = SeedRunRequest(mode="seed", seed_domains=["example.com"])
        run = Run(
            input_params=RUN_CREATE_ADAPTER.dump_python(seed_request, mode="json")
        )
        s.add(run)
        await s.flush()
        return run.id


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    with RedisContainer("redis:7.4.2-alpine") as redis:
        host = redis.get_container_host_ip()
        port = redis.get_exposed_port(6379)
        yield f"redis://{host}:{port}/0"


@pytest_asyncio.fixture(loop_scope="session")
async def redis_client(redis_url: str) -> AsyncIterator[Redis]:
    """A real client on an emptied database."""
    client = build_redis_client(RedisConfig(url=SecretStr(redis_url)))
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture
def worker_settings(postgres_url: str, redis_url: str) -> Settings:
    return Settings(
        _env_file=None,
        postgres=PostgresConfig(dsn=SecretStr(postgres_url)),
        redis=RedisConfig(url=SecretStr(redis_url)),
        tavily=TavilyConfig(api_key=SecretStr("tvly-test")),
        llm=LLMConfig(api_key=SecretStr("sk-test")),
        embedding=EmbeddingConfig(api_key=SecretStr("sk-test")),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"),
            api_key=SecretStr("qdrant-test"),
        ),
        qualification=QualificationConfig(prompt_version="v1"),
    )


@pytest.fixture
def worker_broker(worker_settings: Settings) -> InMemoryBroker:
    broker = InMemoryBroker(await_inplace=True, propagate_exceptions=False)
    broker.with_middlewares(
        TaskLabelsMiddleware(),
        TraceContextMiddleware(),
        ClassifiedRetryMiddleware(worker_settings.worker),
    )
    register_tasks(broker, worker_settings)
    return broker
