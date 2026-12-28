"""LG-020 batch 1: migration 0008, and going back to the code before it."""

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from testcontainers.community.postgres import PostgresContainer

pytestmark = pytest.mark.asyncio(loop_scope="session")

_ROOT = Path(__file__).resolve().parents[2]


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


async def test_the_migration_and_the_way_back(monkeypatch: pytest.MonkeyPatch) -> None:
    with PostgresContainer("postgres:17-alpine", driver="asyncpg") as pg:
        url = pg.get_connection_url()
        monkeypatch.setenv("ALEMBIC_DATABASE_URL", url)
        engine = create_async_engine(url)
        found = text(
            "SELECT count(*) FROM information_schema.columns WHERE "
            "table_name = 'lead_research' OR "
            "(table_name = 'leads' AND column_name LIKE 'research_%')"
        )
        version = text("SELECT version_num FROM alembic_version")
        try:
            await asyncio.to_thread(_alembic, command.upgrade, "0007")
            async with engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO leads (domain) VALUES ('old.com')")
                )
            for action, revision, count in (
                (command.upgrade, "0008", 27),
                (command.downgrade, "0007", 0),
                (command.upgrade, "head", 27),
            ):
                await asyncio.to_thread(_alembic, action, revision)
                async with engine.connect() as conn:
                    assert await conn.scalar(found) == count
            await asyncio.to_thread(_alembic, command.check)

            # The version before 0008 names none of the new columns.
            async with engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO leads (domain) VALUES ('new.com')")
                )
                await conn.execute(text("UPDATE leads SET status = 'ENRICHING'"))
                rows = await conn.execute(
                    text("SELECT DISTINCT research_status, research_id FROM leads")
                )
                assert [tuple(r) for r in rows] == [("IDLE", None)]

            with pytest.raises(IntegrityError, match="research_in_flight_has_id"):
                async with engine.begin() as conn:
                    await conn.execute(
                        text("UPDATE leads SET research_status = 'WAITING'")
                    )

            # Going back to its code: the runbook stamps 0007, and that version's
            # "upgrade head" (0007) then has nothing to do. Stamping 0008 lets the
            # new version come back without creating the table a second time.
            for stamped, target in (("0007", "0007"), ("0008", "head")):
                await asyncio.to_thread(_alembic, command.stamp, stamped)
                await asyncio.to_thread(_alembic, command.upgrade, target)
                async with engine.connect() as conn:
                    assert await conn.scalar(version) == stamped
                    assert await conn.scalar(found) == 27
        finally:
            await engine.dispose()
