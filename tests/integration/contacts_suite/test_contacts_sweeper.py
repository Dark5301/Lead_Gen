import logging
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.config.settings import Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.workers import names
from leadgen.workers.tasks import sweeper
from leadgen.workers.tasks.sweeper import sweep_stale

from .support import FakeEnricher, build_deps, contacts_settings, seed_lead

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]


class _Kicks:
    def __init__(self, *, succeed: bool = True) -> None:
        self.calls: list[tuple[str, uuid.UUID]] = []
        self.succeed = succeed

    async def __call__(
        self, _broker: object, task_name: str, subject_id: uuid.UUID
    ) -> bool:
        self.calls.append((task_name, subject_id))
        return self.succeed


async def _age(factory: Factory, *lead_ids: uuid.UUID) -> None:
    async with session_scope(factory) as session:
        await session.execute(
            text(
                "UPDATE leads SET contacts_updated_at = now() - interval '3 hours' "
                "WHERE id = ANY(:ids)"
            ),
            {"ids": list(lead_ids)},
        )


async def _sweep(deps: object) -> None:
    context = SimpleNamespace(broker=SimpleNamespace())
    await sweep_stale(context, deps)  # type: ignore[arg-type]


async def test_stale_pending_and_searching_are_kicked(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    pending = await seed_lead(
        session_factory,
        run_id,
        domain="pending.example.com",
        contacts_status=ContactSearchStatus.PENDING,
    )
    searching = await seed_lead(
        session_factory,
        run_id,
        domain="searching.example.com",
        contacts_status=ContactSearchStatus.SEARCHING,
        contacts_attempts=1,
    )
    fresh = await seed_lead(
        session_factory,
        run_id,
        domain="fresh.example.com",
        contacts_status=ContactSearchStatus.PENDING,
    )
    await _age(session_factory, pending, searching)
    kicks = _Kicks()
    monkeypatch.setattr(sweeper, "_safe_kick", kicks)
    deps = build_deps(
        contacts_settings(worker_settings), session_factory, enricher=FakeEnricher()
    )

    await _sweep(deps)

    contact_kicks = {c for c in kicks.calls if c[0] == names.TASK_CONTACTS}
    assert contact_kicks == {
        (names.TASK_CONTACTS, pending),
        (names.TASK_CONTACTS, searching),
    }
    assert (names.TASK_CONTACTS, fresh) not in kicks.calls
    line = next(r.message for r in caplog.records if "sweeper contacts" in r.message)
    assert "pending_claimed=1 pending_kicked=1" in line
    assert "searching_claimed=1 searching_kicked=1 searching_failed=0" in line


async def test_kick_failures_are_not_counted(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    pending = await seed_lead(
        session_factory,
        run_id,
        contacts_status=ContactSearchStatus.PENDING,
    )
    await _age(session_factory, pending)
    monkeypatch.setattr(sweeper, "_safe_kick", _Kicks(succeed=False))
    deps = build_deps(
        contacts_settings(worker_settings), session_factory, enricher=FakeEnricher()
    )
    await _sweep(deps)
    line = next(r.message for r in caplog.records if "sweeper contacts" in r.message)
    assert "pending_claimed=1 pending_kicked=0" in line


async def test_searching_lease_exhaustion_fails_the_search(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    settings = contacts_settings(worker_settings)
    lead_id = await seed_lead(
        session_factory,
        run_id,
        contacts_status=ContactSearchStatus.SEARCHING,
        contacts_attempts=settings.contacts.max_attempts,
    )
    await _age(session_factory, lead_id)
    kicks = _Kicks()
    monkeypatch.setattr(sweeper, "_safe_kick", kicks)
    deps = build_deps(settings, session_factory, enricher=FakeEnricher())

    await _sweep(deps)

    assert (names.TASK_CONTACTS, lead_id) not in kicks.calls
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
    assert lead is not None
    assert lead.contacts_status == ContactSearchStatus.FAILED
    (entry,) = lead.error_logs
    assert entry["stage"] == "contacts"
    assert entry["error_type"] == "LeaseExhausted"
    assert entry["retryable"] is False


async def test_contacts_phase_is_skipped_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    lead_id = await seed_lead(
        session_factory,
        run_id,
        contacts_status=ContactSearchStatus.PENDING,
    )
    await _age(session_factory, lead_id)
    kicks = _Kicks()
    monkeypatch.setattr(sweeper, "_safe_kick", kicks)
    deps = build_deps(worker_settings, session_factory, enricher=None)

    await _sweep(deps)

    assert all(task != names.TASK_CONTACTS for task, _ in kicks.calls)
    assert not any("sweeper contacts" in r.message for r in caplog.records)
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
    assert lead is not None
    assert lead.contacts_status == ContactSearchStatus.PENDING
