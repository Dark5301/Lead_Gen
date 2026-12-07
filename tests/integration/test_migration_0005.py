"""LG-013 I20: migration 0005 adds the provenance host; its CHECK matches the code."""

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Table, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.community.postgres import PostgresContainer

from leadgen.db.engine import session_scope
from leadgen.db.models import VectorCollection

pytestmark = pytest.mark.asyncio(loop_scope="session")

_ROOT = Path(__file__).resolve().parents[2]
Factory = async_sessionmaker[AsyncSession]
_CONSTRAINT = "ck_vector_collections_embedding_host_shape"


def _alembic(action: Callable[..., None], revision: str | None = None) -> None:
    cfg = Config(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    if revision is None:
        action(cfg)
    else:
        action(cfg, revision)
    for logger in logging.root.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.disabled = False


async def _facts(url: str) -> tuple[bool, bool]:
    """(column present, constraint present)."""
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            column = await conn.execute(
                text(
                    "SELECT 1 FROM information_schema.columns WHERE "
                    "table_name = 'vector_collections' "
                    "AND column_name = 'embedding_host'"
                )
            )
            constraint = await conn.execute(
                text("SELECT 1 FROM pg_constraint WHERE conname = :name"),
                {"name": _CONSTRAINT},
            )
            return column.first() is not None, constraint.first() is not None
    finally:
        await engine.dispose()


async def test_upgrade_downgrade_cycle_and_empty_alembic_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with PostgresContainer("postgres:17-alpine", driver="asyncpg") as pg:
        url = pg.get_connection_url()
        monkeypatch.setenv("ALEMBIC_DATABASE_URL", url)

        for action, revision, present in (
            (command.upgrade, "0004", False),
            (command.upgrade, "0005", True),
            (command.downgrade, "0004", False),
            (command.upgrade, "head", True),
        ):
            await asyncio.to_thread(_alembic, action, revision)
            assert await _facts(url) == (present, present)

        await asyncio.to_thread(_alembic, command.check)


async def test_existing_rows_get_a_null_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with PostgresContainer("postgres:17-alpine", driver="asyncpg") as pg:
        url = pg.get_connection_url()
        monkeypatch.setenv("ALEMBIC_DATABASE_URL", url)
        await asyncio.to_thread(_alembic, command.upgrade, "0004")
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO vector_collections "
                        "(name, embedding_model, dimension, distance) "
                        "VALUES ('legacy_one', 'm', 1536, 'Cosine')"
                    )
                )
            await asyncio.to_thread(_alembic, command.upgrade, "0005")
            async with engine.connect() as conn:
                host = await conn.scalar(
                    text(
                        "SELECT embedding_host FROM vector_collections "
                        "WHERE name = 'legacy_one'"
                    )
                )
        finally:
            await engine.dispose()

        assert host is None


async def test_the_check_body_matches_the_model(session_factory: Factory) -> None:
    async with session_scope(session_factory) as session:
        definition = await session.scalar(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"
            ),
            {"n": _CONSTRAINT},
        )

    assert definition is not None
    assert "embedding_host IS NULL" in definition
    assert "^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$" in definition
    table = VectorCollection.__table__
    assert isinstance(table, Table)
    assert _CONSTRAINT in {c.name for c in table.constraints}


_INSERT = (
    "INSERT INTO vector_collections "
    "(name, embedding_model, dimension, distance, embedding_host) "
    "VALUES ('good', 'm', 64, 'Cosine', :host)"
)


@pytest.mark.parametrize(
    "host",
    [
        "api.openai.com",
        "embed.example.test",
        "a",
        "localhost",
        "xn--bcher-kva.example",
        "10.0.0.1",
        None,
    ],
)
async def test_valid_hosts_are_accepted(
    session_factory: Factory, host: str | None
) -> None:
    async with session_scope(session_factory) as session:
        await session.execute(text(_INSERT), {"host": host})


@pytest.mark.parametrize(
    "host",
    [
        "API.openai.com",
        "https://api.openai.com",
        "api.openai.com:443",
        "api.openai.com/v1",
        "user@api.openai.com",
        "-bad.example",
        ".bad.example",
        "bad host.example",
        "",
    ],
)
async def test_malformed_hosts_are_rejected(
    session_factory: Factory, host: str
) -> None:
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as session:
            await session.execute(text(_INSERT), {"host": host})


async def test_a_host_longer_than_the_column_is_rejected(
    session_factory: Factory,
) -> None:
    with pytest.raises(DBAPIError):
        async with session_scope(session_factory) as session:
            await session.execute(text(_INSERT), {"host": "a" * 254})
