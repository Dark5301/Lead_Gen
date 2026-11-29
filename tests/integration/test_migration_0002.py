import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from testcontainers.community.postgres import PostgresContainer

pytestmark = pytest.mark.asyncio(loop_scope="session")

_ROOT = Path(__file__).resolve().parents[2]
_INDEX = "ix_leads_created_at_id"
_INDEXES_SQL = "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'leads'"


def _alembic(action: Callable[..., None], revision: str) -> None:
    cfg = Config(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    action(cfg, revision)
    # Alembic's logging setup disables existing loggers, so turn them back on.
    for logger in logging.root.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.disabled = False


async def _leads_indexes(url: str) -> dict[str, str]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text(_INDEXES_SQL))
            return {str(row[0]): str(row[1]) for row in result}
    finally:
        await engine.dispose()


async def test_migration_0002_upgrade_and_downgrade_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with PostgresContainer("postgres:17-alpine", driver="asyncpg") as pg:
        url = pg.get_connection_url()
        monkeypatch.setenv("ALEMBIC_DATABASE_URL", url)

        await asyncio.to_thread(_alembic, command.upgrade, "0001")
        assert _INDEX not in await _leads_indexes(url)

        await asyncio.to_thread(_alembic, command.upgrade, "head")
        indexes = await _leads_indexes(url)
        assert _INDEX in indexes
        assert "(created_at, id)" in indexes[_INDEX]

        await asyncio.to_thread(_alembic, command.downgrade, "0001")
        assert _INDEX not in await _leads_indexes(url)

        await asyncio.to_thread(_alembic, command.upgrade, "head")
        assert _INDEX in await _leads_indexes(url)
