import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from leadgen.config.settings import PostgresConfig


def prepared_statement_name_func() -> str:
    """Generate a globally unique name for Postgres prepared statements."""
    return f"__asyncpg_{uuid.uuid4()}__"


def build_engine(config: PostgresConfig, *, application_name: str) -> AsyncEngine:
    return create_async_engine(
        config.dsn.get_secret_value(),
        pool_size=config.pool_size,
        max_overflow=config.max_overflow,
        pool_timeout=config.pool_timeout_s,
        echo=config.echo,
        hide_parameters=True,
        pool_recycle=config.pool_recycle_s,
        pool_pre_ping=True,
        # Neon's `-pooler` host runs through PgBouncer, so asyncpg must not
        # cache prepared statements, and every statement gets a unique name
        # so two connections sharing one real connection cannot clash.
        connect_args={
            "statement_cache_size": 0,
            "prepared_statement_cache_size": 0,
            "prepared_statement_name_func": prepared_statement_name_func,
            "server_settings": {"application_name": application_name},
        },
    )


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=engine,
        expire_on_commit=False,
        autoflush=False,
    )


@asynccontextmanager
async def session_scope(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncSession]:
    """Commit if the block finishes cleanly, roll back and re-raise on any error."""
    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
