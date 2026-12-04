"""LG-011 I1: migration 0004 upgrades and downgrades; its CHECKs match the code."""

import asyncio
import logging
import re
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.community.postgres import PostgresContainer

from leadgen.db.engine import session_scope
from leadgen.domain.contacts import ContactAccessAction, ContactAccessActor

pytestmark = pytest.mark.asyncio(loop_scope="session")

_ROOT = Path(__file__).resolve().parents[2]
Factory = async_sessionmaker[AsyncSession]


def _alembic(action: Callable[..., None], revision: str) -> None:
    cfg = Config(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    action(cfg, revision)
    for logger in logging.root.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.disabled = False


async def _schema(url: str) -> dict[str, set[str]]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            tables = await conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
            indexes = await conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
            )
            columns = await conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'leads'"
                )
            )
            return {
                "tables": {str(r[0]) for r in tables},
                "indexes": {str(r[0]) for r in indexes},
                "lead_columns": {str(r[0]) for r in columns},
            }
    finally:
        await engine.dispose()


_NEW_TABLES = {"contact_access_events", "vector_collections"}
_NEW_INDEXES = {
    "ix_runs_created_at_id",
    "ix_contact_access_events_lead_id_at",
    "ix_contact_access_events_at",
}


async def test_upgrade_and_downgrade_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    with PostgresContainer("postgres:17-alpine", driver="asyncpg") as pg:
        url = pg.get_connection_url()
        monkeypatch.setenv("ALEMBIC_DATABASE_URL", url)

        for action, revision, present in (
            (command.upgrade, "0003", False),
            (command.upgrade, "head", True),
            (command.downgrade, "0003", False),
            (command.upgrade, "head", True),
        ):
            await asyncio.to_thread(_alembic, action, revision)
            schema = await _schema(url)
            assert (schema["tables"] >= _NEW_TABLES) is present
            assert (schema["indexes"] >= _NEW_INDEXES) is present
            assert ("contacts_kicks" in schema["lead_columns"]) is present
            if not present:
                assert not _NEW_TABLES & schema["tables"]
                assert not _NEW_INDEXES & schema["indexes"]


async def _definitions(session_factory: Factory) -> dict[str, str]:
    async with session_scope(session_factory) as session:
        rows = await session.execute(
            text(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE contype = 'c'"
            )
        )
        return {str(r[0]): str(r[1]) for r in rows}


def _literals(definition: str) -> set[str]:
    return set(re.findall(r"'([^']*)'::", definition))


async def test_check_bodies_match_the_code(session_factory: Factory) -> None:
    checks = await _definitions(session_factory)

    assert "contacts_kicks >= 0" in checks["ck_leads_contacts_kicks_nonneg"]
    assert _literals(checks["ck_contact_access_events_action_valid"]) == {
        a.value for a in ContactAccessAction
    }
    assert _literals(checks["ck_contact_access_events_actor_valid"]) == {
        a.value for a in ContactAccessActor
    }
    assert "^[a-z][a-z0-9_]{2,62}$" in checks["ck_vector_collections_name_shape"]
    dimension = checks["ck_vector_collections_dimension_range"]
    assert ">= 64" in dimension
    assert "<= 4096" in dimension
    assert _literals(checks["ck_vector_collections_distance_valid"]) == {
        "Cosine",
        "Euclid",
        "Dot",
    }


_EVENT = (
    "INSERT INTO contact_access_events (lead_id, action, actor) "
    "VALUES (:lead, :action, :actor)"
)
_COLLECTION = (
    "INSERT INTO vector_collections (name, embedding_model, dimension, distance) "
    "VALUES (:name, 'm', :dimension, :distance)"
)


@pytest.mark.parametrize(
    ("statement", "values"),
    [
        (_EVENT, {"action": "READ", "actor": "api"}),
        (_EVENT, {"action": "LIST", "actor": "user"}),
        (_COLLECTION, {"name": "Bad", "dimension": 64, "distance": "Cosine"}),
        (_COLLECTION, {"name": "ab", "dimension": 64, "distance": "Cosine"}),
        (_COLLECTION, {"name": "good", "dimension": 63, "distance": "Cosine"}),
        (_COLLECTION, {"name": "good", "dimension": 4097, "distance": "Dot"}),
        (_COLLECTION, {"name": "good", "dimension": 64, "distance": "L1"}),
    ],
)
async def test_invalid_rows_are_rejected(
    session_factory: Factory, statement: str, values: dict[str, Any]
) -> None:
    params = {**values, "lead": uuid.uuid4()} if statement == _EVENT else values
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as session:
            await session.execute(text(statement), params)


async def test_negative_kick_counts_are_rejected(
    session_factory: Factory,
) -> None:
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as session:
            await session.execute(
                text(
                    "INSERT INTO leads (domain, contacts_kicks) VALUES ('acme.com', -1)"
                )
            )
