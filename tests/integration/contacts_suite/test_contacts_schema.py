import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine as make_engine

from leadgen.db.engine import session_scope
from leadgen.db.models import Base
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus

from .support import seed_lead

pytestmark = pytest.mark.asyncio(loop_scope="session")

_ROOT = Path(__file__).resolve().parents[3]
Factory = async_sessionmaker[AsyncSession]

_NEW_CHECKS_SQL = text(
    """
    SELECT conrelid::regclass::text AS table_name, conname,
           pg_get_constraintdef(oid) AS definition
    FROM pg_constraint
    WHERE contype = 'c'
      AND (conrelid::regclass::text IN ('contacts', 'contact_suppressions')
           OR conname IN ('ck_leads_contacts_status_valid',
                          'ck_leads_contacts_attempts_nonneg',
                          'ck_leads_contacts_requires_qualification'))
    ORDER BY conname
    """
)


def _alembic_config() -> Config:
    cfg = Config(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    return cfg


def _reenable_loggers() -> None:
    for logger in logging.root.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.disabled = False


def _cycle(url: str) -> None:
    patch = pytest.MonkeyPatch()
    patch.setenv("ALEMBIC_DATABASE_URL", url)
    try:
        cfg = _alembic_config()
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "0002")
        command.upgrade(cfg, "head")
        command.check(cfg)
    finally:
        patch.undo()
        _reenable_loggers()


@pytest_asyncio.fixture(loop_scope="session")
async def scratch_db(engine: AsyncEngine, postgres_url: str) -> AsyncIterator[str]:
    name = f"lg010_{uuid.uuid4().hex[:12]}"
    async with engine.connect() as conn:
        raw = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await raw.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield (
            make_url(postgres_url)
            .set(database=name)
            .render_as_string(hide_password=False)
        )
    finally:
        async with engine.connect() as conn:
            raw = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await raw.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


async def test_migration_up_down_up_leaves_no_drift(scratch_db: str) -> None:
    await asyncio.to_thread(_cycle, scratch_db)
    eng = make_engine(scratch_db)
    try:
        async with eng.connect() as conn:
            tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        assert {"contacts", "contact_suppressions"} <= tables
    finally:
        await eng.dispose()


async def test_downgrade_removes_contact_objects(scratch_db: str) -> None:
    def _run() -> None:
        patch = pytest.MonkeyPatch()
        patch.setenv("ALEMBIC_DATABASE_URL", scratch_db)
        try:
            cfg = _alembic_config()
            command.upgrade(cfg, "head")
            command.downgrade(cfg, "0002")
        finally:
            patch.undo()
            _reenable_loggers()

    await asyncio.to_thread(_run)
    eng = make_engine(scratch_db)
    try:
        async with eng.connect() as conn:
            tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
            columns = await conn.run_sync(
                lambda c: {col["name"] for col in inspect(c).get_columns("leads")}
            )
        assert "contacts" not in tables
        assert "contact_suppressions" not in tables
        assert not {"contacts_status", "contacts_attempts", "contacts_updated_at"} & (
            columns
        )
    finally:
        await eng.dispose()


async def test_check_constraints_match_the_orm_definitions(
    engine: AsyncEngine, scratch_db: str
) -> None:
    orm_engine = make_engine(scratch_db)
    try:
        async with orm_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            orm_rows = (await conn.execute(_NEW_CHECKS_SQL)).all()
    finally:
        await orm_engine.dispose()
    async with engine.connect() as conn:
        migrated_rows = (await conn.execute(_NEW_CHECKS_SQL)).all()

    orm = {(r.table_name, r.conname): r.definition for r in orm_rows}
    migrated = {(r.table_name, r.conname): r.definition for r in migrated_rows}
    assert len(migrated) >= 15
    assert migrated == orm


async def test_deleting_a_lead_cascades_to_contacts(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(session_factory, run_id)
    async with session_scope(session_factory) as session:
        await session.execute(
            text(
                "INSERT INTO contacts (lead_id, full_name, title, seniority, "
                "persona_tier, email, verification_status, source_provider, rank) "
                "VALUES (:lead, 'A B', 'CEO', 'OWNER', 1, 'a@example.com', "
                "'unverified', 'hunter', 1)"
            ),
            {"lead": lead_id},
        )
    async with session_scope(session_factory) as session:
        await session.execute(text("DELETE FROM leads WHERE id = :id"), {"id": lead_id})
    async with session_scope(session_factory) as session:
        count = await session.scalar(text("SELECT count(*) FROM contacts"))
    assert count == 0


_INSERT = (
    "INSERT INTO contacts (lead_id, full_name, title, seniority, persona_tier, "
    "email, phone, linkedin_url, verification_status, source_provider, "
    "provider_confidence, rank, verified_at) "
    "VALUES (:lead, :name, 'CEO', 'OWNER', :tier, :email, :phone, :linkedin, "
    ":status, 'hunter', :confidence, :rank, :verified_at)"
)


def _row(lead_id: uuid.UUID, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "lead": lead_id,
        "name": "A B",
        "tier": 1,
        "email": "a@example.com",
        "phone": None,
        "linkedin": None,
        "status": "unverified",
        "confidence": None,
        "rank": 1,
        "verified_at": None,
    }
    return base | overrides


_NOW = datetime.now(UTC)


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"status": "invalid", "verified_at": _NOW}, "persistable_status"),
        ({"status": "unverified", "verified_at": _NOW}, "verified_consistency"),
        ({"status": "valid", "verified_at": None}, "verified_consistency"),
        ({"email": "Upper@Example.com"}, "email_normalized"),
        ({"phone": "12345"}, "phone_e164"),
        ({"linkedin": "http://linkedin.com/in/x"}, "linkedin_shape"),
        ({"name": "   "}, "name_nonblank"),
        ({"tier": 0}, "tier_range"),
        ({"tier": 4}, "tier_range"),
        ({"rank": 0}, "rank_range"),
        ({"rank": 6}, "rank_range"),
        ({"confidence": 101}, "confidence_range"),
        ({"confidence": -1}, "confidence_range"),
    ],
)
async def test_contact_checks_reject_bad_rows(
    session_factory: Factory,
    run_id: uuid.UUID,
    overrides: dict[str, object],
    constraint: str,
) -> None:
    lead_id = await seed_lead(session_factory, run_id)
    with pytest.raises(IntegrityError, match=f"ck_contacts_{constraint}"):
        async with session_scope(session_factory) as session:
            await session.execute(text(_INSERT), _row(lead_id, **overrides))


async def test_unique_email_and_rank_per_lead(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(session_factory, run_id)
    async with session_scope(session_factory) as session:
        await session.execute(text(_INSERT), _row(lead_id))
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as session:
            await session.execute(text(_INSERT), _row(lead_id, rank=2))
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as session:
            await session.execute(text(_INSERT), _row(lead_id, email="b@example.com"))


async def test_sha256_check_on_suppressions(session_factory: Factory) -> None:
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as session:
            await session.execute(
                text("INSERT INTO contact_suppressions (email_sha256) VALUES ('xyz')")
            )


async def test_contact_search_requires_a_qualification(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory,
        run_id,
        domain="plain.example.com",
        status=LeadStatus.DISCOVERED,
    )
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as session:
            await session.execute(
                text("UPDATE leads SET contacts_status = 'PENDING' WHERE id = :id"),
                {"id": lead_id},
            )


async def test_contacts_status_must_be_a_known_value(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(session_factory, run_id)
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as session:
            await session.execute(
                text("UPDATE leads SET contacts_status = 'WEIRD' WHERE id = :id"),
                {"id": lead_id},
            )
    assert ContactSearchStatus.FOUND.value == "FOUND"
