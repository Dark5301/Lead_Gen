"""LG-017 S2 B5: migration 0007 adds the duplicate mark and touches no row."""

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
_OBJECTS = {
    "fk_leads_duplicate_of_leads",
    "ck_leads_duplicate_of_other",
    "ix_leads_duplicate_of",
    "duplicate_of",
}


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


async def test_upgrade_downgrade_cycle_and_empty_alembic_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with PostgresContainer("postgres:17-alpine", driver="asyncpg") as pg:
        url = pg.get_connection_url()
        monkeypatch.setenv("ALEMBIC_DATABASE_URL", url)
        engine = create_async_engine(url)
        found = text(
            "SELECT conname FROM pg_constraint WHERE conname LIKE '%duplicate_of%' "
            "UNION SELECT indexname FROM pg_indexes "
            "WHERE indexname LIKE '%duplicate_of%' "
            "UNION SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'leads' AND column_name = 'duplicate_of'"
        )
        try:
            await asyncio.to_thread(_alembic, command.upgrade, "0006")
            async with engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO leads (domain) VALUES ('old.com')")
                )
            for action, revision, present in (
                (command.upgrade, "0007", True),
                (command.downgrade, "0006", False),
                (command.upgrade, "head", True),
            ):
                await asyncio.to_thread(_alembic, action, revision)
                async with engine.connect() as conn:
                    names = set((await conn.scalars(found)).all())
                assert names == (_OBJECTS if present else set())

            async with engine.connect() as conn:
                rows = (
                    await conn.execute(text("SELECT domain, duplicate_of FROM leads"))
                ).all()
            assert [tuple(row) for row in rows] == [("old.com", None)]
            await asyncio.to_thread(_alembic, command.check)
        finally:
            await engine.dispose()
