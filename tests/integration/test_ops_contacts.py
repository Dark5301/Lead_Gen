"""LG-011 I7-I11, I14: contact budgets, locks, kick limits and retention."""

import asyncio
import logging
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.clients.contacts.hunter import CandidateSearch, HunterContactClient
from leadgen.config.settings import BudgetConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Contact, ContactAccessEvent, Lead
from leadgen.db.repositories.contacts import ContactRepository, sha256_hex
from leadgen.domain.contacts import (
    ContactAccessActor,
    ContactSearchStatus,
    ContactVerificationStatus,
)
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import UpstreamError
from leadgen.services.budget import BudgetGuard
from leadgen.services.contacts import (
    CONTACTS_LOCK_TTL_S,
    count_expired_contacts,
    delete_contact,
    enrich_contacts,
    purge_expired,
)
from leadgen.services.deps import PipelineDeps
from leadgen.workers import names
from leadgen.workers.tasks import sweeper
from leadgen.workers.tasks.contacts import enrich_contacts_task
from leadgen.workers.tasks.purge import purge_contacts_task
from tests.integration.contacts_suite.support import (
    FakeEnricher,
    FakeVerifier,
    candidate,
    contacts_settings,
    fake_context,
    seed_lead,
)
from tests.support.pipeline import make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
_ONE = "one@example.com"
_TWO = "two@example.com"
_THREE = "three@example.com"


def _candidates() -> list[Any]:
    return [
        candidate(_ONE, confidence=99, name="One P"),
        candidate(_TWO, confidence=95, name="Two P"),
        candidate(_THREE, confidence=90, name="Three P"),
    ]


def _upstream(error_type: str, *, status: int, retryable: bool) -> UpstreamError:
    return UpstreamError(
        service="contacts",
        retryable=retryable,
        status_code=status,
        error_type=error_type,
    )


def _quota() -> UpstreamError:
    return _upstream("QuotaExhausted", status=429, retryable=False)


def _rate_limit() -> UpstreamError:
    return _upstream("RateLimited", status=403, retryable=True)


def _deps(
    settings: Settings,
    factory: Factory,
    redis: Redis,
    *,
    enricher: Any,
    verifier: Any | None = None,
    **caps: Any,
) -> PipelineDeps:
    return make_deps(
        contacts_settings(settings),
        factory,
        redis=redis,
        budget=BudgetGuard(redis, BudgetConfig(**caps)),
        enricher=enricher,
        verifier=verifier,
    )


async def _used(deps: PipelineDeps) -> dict[str, tuple[int, bool]]:
    return {i.meter: (i.used, i.halted) for i in await deps.budget.usage()}


async def _state(factory: Factory, lead_id: uuid.UUID) -> tuple[str, int]:
    async with session_scope(factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        return lead.contacts_status.value, lead.contacts_attempts


async def _contacts(factory: Factory, lead_id: uuid.UUID) -> list[Contact]:
    async with session_scope(factory) as session:
        return await ContactRepository(session).list_for_lead(lead_id)


async def _pending(factory: Factory, run_id: uuid.UUID, **kwargs: Any) -> uuid.UUID:
    return await seed_lead(
        factory, run_id, contacts_status=ContactSearchStatus.PENDING, **kwargs
    )


# --- I7: budgets, quota and rate limits -------------------------------------


async def test_an_empty_search_budget_defers_without_claiming(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    enricher = FakeEnricher(_candidates())
    deps = _deps(
        worker_settings,
        session_factory,
        redis_client,
        enricher=enricher,
        hunter_search_daily=0,
    )

    outcome = await enrich_contacts(deps, lead_id)

    assert outcome.deferred
    assert outcome.skipped
    assert enricher.calls == 0
    assert await _state(session_factory, lead_id) == ("PENDING", 0)


async def test_quota_exhaustion_halts_and_refunds_the_attempt(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    enricher = FakeEnricher(_candidates(), errors=[_quota()])
    deps = _deps(worker_settings, session_factory, redis_client, enricher=enricher)

    first = await enrich_contacts(deps, lead_id)
    second = await enrich_contacts(deps, lead_id)

    assert first.deferred
    assert not first.skipped
    assert first.status is ContactSearchStatus.SEARCHING
    assert second.deferred
    assert second.skipped
    assert enricher.calls == 1
    assert (await _used(deps))["hunter_search"] == (0, True)
    assert await _state(session_factory, lead_id) == ("SEARCHING", 0)

    await deps.budget.resume("hunter_search")
    assert (await enrich_contacts(deps, lead_id)).status is ContactSearchStatus.FOUND


async def test_a_real_429_through_the_worker_is_not_a_failure(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    lead_id = await _pending(session_factory, run_id)
    hunter = HunterContactClient(
        api_key="hunter-test-key",
        base_url="https://api.hunter.io/v2",
        timeout_s=5.0,
        max_concurrency=1,
        candidate_limit=10,
        transport=httpx.MockTransport(lambda _r: httpx.Response(429, json={})),
    )
    deps = _deps(worker_settings, session_factory, redis_client, enricher=hunter)
    try:
        await enrich_contacts_task(str(lead_id), fake_context(), deps)
    finally:
        await hunter.aclose()

    assert f"contacts deferred lead_id={lead_id} reason=budget" in caplog.text
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        assert lead.error_logs == []
    assert await _state(session_factory, lead_id) == ("SEARCHING", 0)


async def test_a_rate_limit_is_retried(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    enricher = FakeEnricher(_candidates(), errors=[_rate_limit()])
    deps = _deps(
        worker_settings,
        session_factory,
        redis_client,
        enricher=enricher,
        verifier=FakeVerifier(),
    )

    with pytest.raises(UpstreamError) as info:
        await enrich_contacts(deps, lead_id)

    assert info.value.retryable
    assert await _state(session_factory, lead_id) == ("SEARCHING", 1)
    # LG-013 R21: an HTTP 403 bills nothing, so the reservation is given back.
    assert (await _used(deps))["hunter_search"] == (0, False)

    outcome = await enrich_contacts(deps, lead_id)

    assert outcome.saved_count == 3
    # LG-014 A1: the retry reserved ceil(candidate_limit / 10) credits, and the
    # three emails returned cost one.
    assert (await _used(deps))["hunter_search"] == (1, False)


async def test_nothing_claimable_gives_the_reservation_back(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, contacts_status=ContactSearchStatus.FOUND
    )
    enricher = FakeEnricher(_candidates())
    deps = _deps(worker_settings, session_factory, redis_client, enricher=enricher)

    outcome = await enrich_contacts(deps, lead_id)

    assert outcome.skipped
    assert not outcome.deferred
    assert enricher.calls == 0
    assert (await _used(deps))["hunter_search"] == (0, False)


async def test_verification_stops_at_its_budget(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    verifier = FakeVerifier()
    deps = _deps(
        worker_settings,
        session_factory,
        redis_client,
        enricher=FakeEnricher(_candidates()),
        verifier=verifier,
        hunter_verify_daily=1,
    )

    await enrich_contacts(deps, lead_id)

    assert verifier.calls == [_ONE]
    saved = await _contacts(session_factory, lead_id)
    statuses = {c.email: c.verification_status for c in saved}
    assert statuses == {
        _ONE: ContactVerificationStatus.VALID,
        _TWO: ContactVerificationStatus.UNVERIFIED,
        _THREE: ContactVerificationStatus.UNVERIFIED,
    }
    assert (await _used(deps))["hunter_verify"] == (1, False)


class _FailingVerifier(FakeVerifier):
    def __init__(self, error: UpstreamError) -> None:
        super().__init__()
        self.error = error

    async def verify(self, email: str) -> ContactVerificationStatus:
        if email == _TWO:
            raise self.error
        return await super().verify(email)


async def test_verify_quota_halts_and_keeps_the_contact_unverified(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = _deps(
        worker_settings,
        session_factory,
        redis_client,
        enricher=FakeEnricher(_candidates()),
        verifier=_FailingVerifier(_quota()),
    )

    outcome = await enrich_contacts(deps, lead_id)

    assert outcome.status is ContactSearchStatus.FOUND
    saved = await _contacts(session_factory, lead_id)
    statuses = {c.email: c.verification_status for c in saved}
    assert statuses[_TWO] is ContactVerificationStatus.UNVERIFIED
    assert statuses[_ONE] is ContactVerificationStatus.VALID
    assert (await _used(deps))["hunter_verify"][1] is True


async def test_verify_rate_limit_is_raised(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = _deps(
        worker_settings,
        session_factory,
        redis_client,
        enricher=FakeEnricher(_candidates()),
        verifier=_FailingVerifier(_rate_limit()),
    )

    with pytest.raises(UpstreamError, match="RateLimited"):
        await enrich_contacts(deps, lead_id)

    assert await _contacts(session_factory, lead_id) == []


# --- I-R8: budget deferrals never use up the sweeper kicks ------------------


class _Kicked:
    def __init__(self) -> None:
        self.contacts: list[uuid.UUID] = []

    async def __call__(
        self, _broker: object, task_name: str, subject_id: uuid.UUID
    ) -> bool:
        if task_name == names.TASK_CONTACTS:
            self.contacts.append(subject_id)
        return True


async def _age(factory: Factory) -> None:
    async with session_scope(factory) as session:
        await session.execute(
            text("UPDATE leads SET contacts_updated_at = now() - interval '3 hours'")
        )


async def _kicks_of(factory: Factory, lead_id: uuid.UUID) -> int:
    async with session_scope(factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        return lead.contacts_kicks


async def test_a_lead_waiting_for_budget_is_never_failed(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    ids = [
        await _pending(session_factory, run_id, domain=domain)
        for domain in ("first.com", "second.com")
    ]
    # One credit billed although nothing usable came back: it still counts.
    enricher = FakeEnricher([], billed=1)
    deps = make_deps(
        contacts_settings(worker_settings, max_pending_kicks=1, candidate_limit=1),
        session_factory,
        redis=redis_client,
        budget=BudgetGuard(redis_client, BudgetConfig(hunter_search_daily=1)),
        enricher=enricher,
    )
    kicked = _Kicked()
    monkeypatch.setattr(sweeper, "_safe_kick", kicked)
    context: Any = SimpleNamespace(broker=SimpleNamespace())

    async def cycle() -> None:
        """Sweep, then run the worker for every lead still waiting."""
        await _age(session_factory)
        await sweeper.sweep_stale(context, deps)
        for lead_id in ids:
            await enrich_contacts(deps, lead_id)

    await cycle()
    waiting = [
        lead_id
        for lead_id in ids
        if (await _state(session_factory, lead_id))[0] == "PENDING"
    ]
    [second] = waiting
    await cycle()

    assert enricher.calls == 1
    assert await _state(session_factory, second) == ("PENDING", 0)
    assert await _kicks_of(session_factory, second) == 0

    # The next UTC day: the budget key is gone.
    [key] = await redis_client.keys("leadgen:budget:hunter_search:*")
    await redis_client.delete(key)
    kicked.contacts.clear()
    await cycle()

    assert kicked.contacts == [second]
    assert enricher.calls == 2
    assert await _state(session_factory, second) == ("NONE_FOUND", 1)


@pytest.mark.parametrize("cap", [0, 100])
async def test_both_budget_deferrals_give_the_kick_back(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
    cap: int,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    async with session_scope(session_factory) as session:
        await session.execute(text("UPDATE leads SET contacts_kicks = 3"))
    guard = BudgetGuard(redis_client, BudgetConfig(hunter_search_daily=cap))
    if cap > 0:
        # Passes the first check, then loses the race for the reservation.
        async def refuse(_meter: str, _units: int = 1) -> bool:
            return False

        monkeypatch.setattr(guard, "reserve", refuse)
    deps = make_deps(
        contacts_settings(worker_settings),
        session_factory,
        redis=redis_client,
        budget=guard,
        enricher=FakeEnricher([]),
    )

    outcome = await enrich_contacts(deps, lead_id)

    assert outcome.deferred
    assert await _kicks_of(session_factory, lead_id) == 2


@pytest.mark.parametrize(
    ("status", "kicks", "refunded", "left"),
    [
        (ContactSearchStatus.PENDING, 2, True, 1),
        (ContactSearchStatus.PENDING, 0, False, 0),
        (ContactSearchStatus.SEARCHING, 2, False, 2),
        (ContactSearchStatus.FAILED, 2, False, 2),
    ],
)
async def test_refund_kick(
    session_factory: Factory,
    run_id: uuid.UUID,
    status: ContactSearchStatus,
    kicks: int,
    refunded: bool,
    left: int,
) -> None:
    lead_id = await seed_lead(session_factory, run_id, contacts_status=status)
    async with session_scope(session_factory) as session:
        await session.execute(
            text("UPDATE leads SET contacts_kicks = :kicks"), {"kicks": kicks}
        )
    stamps = text("SELECT updated_at, contacts_updated_at FROM leads")
    async with session_scope(session_factory) as session:
        before = (await session.execute(stamps)).one()

    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).refund_kick(lead_id) is refunded

    assert await _kicks_of(session_factory, lead_id) == left
    async with session_scope(session_factory) as session:
        assert (await session.execute(stamps)).one() == before


# --- I8: one search per lead at a time --------------------------------------


class _GatedEnricher(FakeEnricher):
    def __init__(self) -> None:
        super().__init__(_candidates())
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def find_candidates(self, domain: str, *, persona: Any) -> CandidateSearch:
        found = await super().find_candidates(domain, persona=persona)
        self.entered.set()
        await self.release.wait()
        return found


async def test_concurrent_searches_of_one_lead_run_once(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    enricher = _GatedEnricher()
    deps = _deps(worker_settings, session_factory, redis_client, enricher=enricher)
    key = f"leadgen:lock:contacts:{lead_id}"

    first = asyncio.create_task(enrich_contacts(deps, lead_id))
    await asyncio.wait_for(enricher.entered.wait(), 5)
    ttl = await redis_client.ttl(key)
    second = await enrich_contacts(deps, lead_id)
    enricher.release.set()
    done = await asyncio.wait_for(first, 5)

    assert 0 < ttl <= CONTACTS_LOCK_TTL_S
    assert second.skipped
    assert not second.deferred
    assert done.status is ContactSearchStatus.FOUND
    assert enricher.calls == 1
    assert await _state(session_factory, lead_id) == ("FOUND", 1)
    assert await redis_client.exists(key) == 0
    assert (await _used(deps))["hunter_search"] == (1, False)


async def test_the_lock_is_released_on_failure_and_foreign_locks_are_kept(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = _deps(
        worker_settings,
        session_factory,
        redis_client,
        enricher=FakeEnricher(_candidates(), errors=[_rate_limit()]),
    )
    key = f"leadgen:lock:contacts:{lead_id}"

    with pytest.raises(UpstreamError):
        await enrich_contacts(deps, lead_id)
    assert await redis_client.exists(key) == 0

    await redis_client.set(key, "someone-else")
    assert (await enrich_contacts(deps, lead_id)).skipped
    assert await redis_client.get(key) == "someone-else"


# --- I9: the per-lead database lock -----------------------------------------


class _GatedVerifier(FakeVerifier):
    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def verify(self, email: str) -> ContactVerificationStatus:
        self.entered.set()
        await self.release.wait()
        return await super().verify(email)


async def test_a_search_waits_for_a_deletion_in_progress(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    verifier = _GatedVerifier()
    deps = _deps(
        worker_settings,
        session_factory,
        redis_client,
        enricher=FakeEnricher(_candidates()),
        verifier=verifier,
    )
    search = asyncio.create_task(enrich_contacts(deps, lead_id))
    await asyncio.wait_for(verifier.entered.wait(), 5)

    async with session_scope(session_factory) as session:
        repo = ContactRepository(session)
        await repo.lock_lead(lead_id)
        await repo.suppress(sha256_hex(_ONE))
        verifier.release.set()
        await asyncio.sleep(0.5)
        # Without the lock the search would already have saved the contact.
        assert not search.done()

    outcome = await asyncio.wait_for(search, 5)

    assert outcome.saved_count == 2
    saved = {c.email for c in await _contacts(session_factory, lead_id)}
    assert saved == {_TWO, _THREE}


async def test_a_deletion_waits_for_the_lead_lock(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = _deps(
        worker_settings,
        session_factory,
        redis_client,
        enricher=FakeEnricher(_candidates()),
    )
    await enrich_contacts(deps, lead_id)
    target = (await _contacts(session_factory, lead_id))[0].id

    async with session_scope(session_factory) as session:
        await ContactRepository(session).lock_lead(lead_id)
        removal = asyncio.create_task(delete_contact(deps, lead_id, target))
        await asyncio.sleep(0.5)
        assert not removal.done()

    assert await asyncio.wait_for(removal, 5) is True


# --- I10: a search that never starts is eventually failed -------------------


async def test_pending_searches_are_kicked_a_limited_number_of_times(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    lead_id = await _pending(session_factory, run_id, status=LeadStatus.INDEXED)
    settings = contacts_settings(worker_settings, max_pending_kicks=2)
    deps = make_deps(settings, session_factory, enricher=FakeEnricher())
    kicked: list[str] = []

    async def record(_broker: object, task_name: str, _subject: uuid.UUID) -> bool:
        kicked.append(task_name)
        return True

    monkeypatch.setattr(sweeper, "_safe_kick", record)
    context: Any = SimpleNamespace(broker=SimpleNamespace())

    for _ in range(4):
        async with session_scope(session_factory) as session:
            await session.execute(
                text(
                    "UPDATE leads SET contacts_updated_at = now() - interval '3 hours'"
                )
            )
        await sweeper.sweep_stale(context, deps)

    assert kicked.count(names.TASK_CONTACTS) == 2
    assert "pending_failed=1" in caplog.text
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        assert lead.contacts_status is ContactSearchStatus.FAILED
        assert lead.contacts_kicks == 3
        [entry] = lead.error_logs
        assert entry["error_type"] == "PendingExhausted"
        assert entry["stage"] == "contacts"


# --- I11, I14: retention ----------------------------------------------------


async def _found(
    settings: Settings, factory: Factory, run_id: uuid.UUID, domain: str
) -> uuid.UUID:
    lead_id = await _pending(factory, run_id, domain=domain)
    deps = make_deps(
        contacts_settings(settings),
        factory,
        enricher=FakeEnricher(
            [
                candidate(f"one@{domain}", confidence=99, name="One P"),
                candidate(f"two@{domain}", confidence=90, name="Two P"),
            ]
        ),
    )
    assert (await enrich_contacts(deps, lead_id)).saved_count == 2
    return lead_id


async def _make_old(factory: Factory, *emails: str) -> None:
    async with session_scope(factory) as session:
        await session.execute(
            text(
                "UPDATE contacts SET created_at = now() - interval '400 days' "
                "WHERE email = ANY(:emails)"
            ),
            {"emails": list(emails)},
        )


async def _events(factory: Factory) -> list[tuple[uuid.UUID, str, str]]:
    async with session_scope(factory) as session:
        rows = await session.scalars(
            select(ContactAccessEvent).order_by(ContactAccessEvent.id)
        )
        return [(r.lead_id, r.action.value, r.actor.value) for r in rows]


async def test_purge_deletes_expired_contacts_and_resets_emptied_leads(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    emptied = await _found(worker_settings, session_factory, run_id, "gone.com")
    partial = await _found(worker_settings, session_factory, run_id, "half.com")
    fresh = await _found(worker_settings, session_factory, run_id, "new.com")
    await _make_old(session_factory, "one@gone.com", "two@gone.com", "two@half.com")
    old_event = uuid.uuid4()
    async with session_scope(session_factory) as session:
        await ContactRepository(session).suppress(sha256_hex("x@gone.com"))
        await session.execute(
            text(
                "INSERT INTO contact_access_events (lead_id, action, actor, at) "
                "VALUES (:lead, 'LIST', 'api', now() - interval '401 days')"
            ),
            {"lead": old_event},
        )

    assert await count_expired_contacts(session_factory, retention_days=365) == (2, 3)
    untouched = await purge_expired(
        session_factory, retention_days=None, actor=ContactAccessActor.CLI
    )
    outcome = await purge_expired(
        session_factory, retention_days=365, actor=ContactAccessActor.CLI
    )

    assert untouched.contacts_deleted == 0
    assert (
        outcome.leads_purged,
        outcome.contacts_deleted,
        outcome.leads_reset,
        outcome.events_deleted,
    ) == (2, 3, 1, 1)
    assert await _state(session_factory, emptied) == ("NOT_REQUESTED", 0)
    assert (await _state(session_factory, partial))[0] == "FOUND"
    assert len(await _contacts(session_factory, partial)) == 1
    assert len(await _contacts(session_factory, fresh)) == 2
    events = await _events(session_factory)
    purged = [(emptied, "PURGE", "cli"), (partial, "PURGE", "cli")]
    assert sorted(events) == sorted(purged)
    async with session_scope(session_factory) as session:
        count = await session.scalar(text("SELECT count(*) FROM contact_suppressions"))
    assert count == 1


async def test_the_purge_task_acts_as_the_worker_and_logs_counts_only(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lead_id = await _found(worker_settings, session_factory, run_id, "gone.com")
    await _make_old(session_factory, "one@gone.com", "two@gone.com")
    deps = make_deps(contacts_settings(worker_settings), session_factory)
    caplog.set_level(logging.INFO)
    caplog.clear()

    await purge_contacts_task(deps)

    assert "contacts purge completed leads=1 contacts_deleted=2" in caplog.text
    assert "one@gone.com" not in caplog.text
    assert (lead_id, "PURGE", "worker") in await _events(session_factory)


async def test_the_purge_task_does_nothing_without_retention(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lead_id = await _found(worker_settings, session_factory, run_id, "gone.com")
    await _make_old(session_factory, "one@gone.com")
    deps = make_deps(
        contacts_settings(worker_settings, retention_days=None), session_factory
    )
    caplog.set_level(logging.INFO)

    await purge_contacts_task(deps)

    assert len(await _contacts(session_factory, lead_id)) == 2
    assert "retention disabled" in caplog.text


# --- LG-014 A1 U14-42: reservations are counted in Hunter credits -----------


def _hunter_emails(count: int) -> dict[str, Any]:
    emails = [
        {
            "value": f"person{n}@example.com",
            "type": "personal",
            "confidence": 90,
            "first_name": "Person",
            "last_name": str(n),
            "position": "CEO",
        }
        for n in range(count)
    ]
    return {"data": {"emails": emails}}


@pytest.mark.parametrize(
    ("emails", "header", "used"),
    [(3, "1", 1), (3, None, 1), (0, None, 0), (3, "0", 0)],
    ids=["billed-one", "no-header", "no-emails", "free-repeat"],
)
async def test_one_search_reserves_and_keeps_whole_credits(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
    emails: int,
    header: str | None,
    used: int,
) -> None:
    lead_id = await _pending(session_factory, run_id)
    headers = {} if header is None else {"X-Credits-Used": header}
    hunter = HunterContactClient(
        api_key="hunter-test-key",
        base_url="https://api.hunter.io/v2",
        timeout_s=5.0,
        max_concurrency=1,
        candidate_limit=10,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json=_hunter_emails(emails), headers=headers)
        ),
    )
    # A cap of one credit fits one search of ten candidates.
    guard = BudgetGuard(redis_client, BudgetConfig(hunter_search_daily=1))
    needs: list[int] = []
    reserved: list[int] = []
    released: list[int] = []
    real = (guard.is_exhausted, guard.reserve, guard.release)

    async def is_exhausted(meter: Any, need: int = 1) -> bool:
        if meter == "hunter_search":
            needs.append(need)
        return await real[0](meter, need=need)

    async def reserve(meter: Any, units: int = 1) -> bool:
        if meter == "hunter_search":
            reserved.append(units)
        return await real[1](meter, units)

    async def release(meter: Any, units: int = 1) -> None:
        if meter == "hunter_search":
            released.append(units)
        await real[2](meter, units)

    monkeypatch.setattr(guard, "is_exhausted", is_exhausted)
    monkeypatch.setattr(guard, "reserve", reserve)
    monkeypatch.setattr(guard, "release", release)
    deps = make_deps(
        contacts_settings(worker_settings, candidate_limit=10),
        session_factory,
        redis=redis_client,
        budget=guard,
        enricher=hunter,
    )
    try:
        outcome = await enrich_contacts(deps, lead_id)
    finally:
        await hunter.aclose()

    assert not outcome.deferred
    assert needs == [1]
    assert reserved == [1]
    assert released == ([] if used else [1])
    assert (await _used(deps))["hunter_search"] == (used, False)
