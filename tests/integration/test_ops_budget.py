"""LG-011 I6, I17, I18: budgets on a real Redis, deferral and sweeper gating."""

import asyncio
import logging
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RunUsage
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.config.settings import BudgetConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import SectorRunRequest, SeedRunRequest
from leadgen.services.budget import TTL_GRACE_S, BudgetGuard
from leadgen.services.contacts import enrich_contacts
from leadgen.services.discovery import discover_run
from leadgen.services.qualification import enrich_and_qualify
from leadgen.workers import names
from leadgen.workers.tasks import sweeper
from tests.integration.contacts_suite.support import (
    FakeEnricher,
    contacts_settings,
    seed_lead,
)
from tests.support.pipeline import FakeSearch, QualifyModel, document, make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]


def _guard(redis: Redis, **caps: Any) -> BudgetGuard:
    return BudgetGuard(redis, BudgetConfig(**caps))


async def _used(guard: BudgetGuard) -> dict[str, int]:
    return {item.meter: item.used for item in await guard.usage()}


# --- I6: real Redis ---------------------------------------------------------


async def test_concurrent_reservations_never_exceed_the_cap(
    redis_client: Redis,
) -> None:
    guard = _guard(redis_client, hunter_search_daily=10)

    results = await asyncio.gather(*(guard.reserve("hunter_search") for _ in range(60)))

    assert sum(results) == 10
    assert (await _used(guard))["hunter_search"] == 10
    assert await guard.is_exhausted("hunter_search")
    [key] = await redis_client.keys("leadgen:budget:hunter_search:*")
    assert 0 < await redis_client.ttl(key) <= 86_400 + TTL_GRACE_S


async def test_release_gives_units_back_and_stops_at_zero(
    redis_client: Redis,
) -> None:
    guard = _guard(redis_client, hunter_search_daily=1)
    assert await guard.reserve("hunter_search")
    assert not await guard.reserve("hunter_search")

    await guard.release("hunter_search")
    assert await guard.reserve("hunter_search")

    await guard.release("hunter_search", 5)
    await guard.release("hunter_search")
    assert (await _used(guard))["hunter_search"] == 0
    [key] = await redis_client.keys("leadgen:budget:hunter_search:*")
    assert await redis_client.ttl(key) > 0


async def test_halt_and_resume(redis_client: Redis) -> None:
    guard = _guard(redis_client)
    assert not await guard.is_exhausted("llm")

    await guard.halt("llm")

    assert await guard.is_exhausted("llm")
    assert not await guard.reserve("llm")
    halted = {item.meter: item.halted for item in await guard.usage()}
    assert halted == {
        "hunter_search": False,
        "hunter_verify": False,
        "tavily": False,
        "llm": True,
    }
    [key] = await redis_client.keys("leadgen:budget:llm:*:halt")
    assert 0 < await redis_client.ttl(key) <= 86_400 + TTL_GRACE_S

    await guard.resume("llm")
    assert await guard.reserve("llm")


async def test_a_zero_cap_allows_nothing_and_days_are_separate(
    redis_client: Redis,
) -> None:
    assert not await _guard(redis_client, hunter_verify_daily=0).reserve(
        "hunter_verify"
    )

    day = [datetime(2026, 12, 4, 23, 59, tzinfo=UTC)]
    guard = BudgetGuard(
        redis_client, BudgetConfig(tavily_daily=2), clock=lambda: day[0]
    )
    await guard.record("tavily", 2)
    assert await guard.is_exhausted("tavily")

    day[0] = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)
    assert not await guard.is_exhausted("tavily")


async def test_tokens_are_counted_per_model_and_day(redis_client: Redis) -> None:
    day = [datetime(2026, 12, 28, 12, tzinfo=UTC)]
    guard = BudgetGuard(redis_client, BudgetConfig(), clock=lambda: day[0])
    helium, neon = "openai:gemini-helium", "openai:gemini-4-neon"

    await guard.record_llm(
        helium, RunUsage(requests=2, input_tokens=900, output_tokens=80)
    )
    await guard.record_llm(
        helium, RunUsage(requests=1, input_tokens=100, output_tokens=20)
    )
    await guard.record_llm(
        neon, RunUsage(requests=1, input_tokens=5, output_tokens=7), requests=3
    )
    # A request that timed out is counted, but reports no tokens.
    await guard.record_llm(helium, RunUsage(), requests=1)

    assert await guard.tokens() == {
        "gemini-4-neon": (5, 7),
        "gemini-helium": (1000, 100),
    }
    assert (await _used(guard))["llm"] == 7
    [key] = await redis_client.keys("leadgen:budget:tokens:*")
    assert 0 < await redis_client.ttl(key) <= 13 * 3600

    day[0] = datetime(2026, 12, 29, tzinfo=UTC)
    assert await guard.tokens() == {}


async def test_a_failed_scoring_is_paid_for_too(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
    qual_args: dict[str, Any],
) -> None:
    """Every answer is unusable, so the run fails after all its tries."""
    lead_id = await seed_lead(
        session_factory, run_id, domain="acme.com", status=LeadStatus.DISCOVERED
    )
    model = QualifyModel({**qual_args, "source_quotes": ["never on any page"]})
    budget = _guard(redis_client)
    deps = make_deps(
        worker_settings,
        session_factory,
        search=FakeSearch([document("https://acme.com/about")]),
        model=model.build(),
        budget=budget,
    )

    with pytest.raises(UpstreamError):
        await enrich_and_qualify(deps, lead_id)

    assert (await _used(budget))["llm"] == model.calls > 1
    assert await budget.tokens()


# --- I17: soft caps defer work ----------------------------------------------


async def _lead(factory: Factory, lead_id: uuid.UUID) -> Lead:
    async with session_scope(factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        return lead


@pytest.mark.parametrize("meter", ["tavily", "llm"])
async def test_qualification_defers_without_using_an_attempt(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
    qual_args: dict[str, Any],
    meter: str,
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, domain="acme.com", status=LeadStatus.DISCOVERED
    )
    cap = "tavily_daily" if meter == "tavily" else "llm_requests_daily"
    search = FakeSearch([document("https://acme.com/about")])
    model = QualifyModel({**qual_args, "ai_readiness_score": 9})
    blocked = make_deps(
        worker_settings,
        session_factory,
        search=search,
        model=model.build(),
        budget=_guard(redis_client, **{cap: 0}),
    )

    outcome = await enrich_and_qualify(blocked, lead_id)

    assert outcome.deferred
    assert outcome.skipped
    assert search.calls == model.calls == 0
    lead = await _lead(session_factory, lead_id)
    assert (lead.status, lead.attempt_count, lead.error_logs) == (
        LeadStatus.DISCOVERED,
        0,
        [],
    )

    budget = _guard(redis_client)
    allowed = make_deps(
        worker_settings,
        session_factory,
        search=search,
        model=model.build(),
        budget=budget,
    )
    done = await enrich_and_qualify(allowed, lead_id)

    assert done.status is LeadStatus.QUALIFIED
    assert not done.deferred
    used = await _used(budget)
    # LG-016: credits. A map that finds nothing is free; the search costs 1.
    assert used["tavily"] == search.calls == 1
    assert used["llm"] == done.agent_requests == 1


async def _new_run(
    factory: Factory, request: SeedRunRequest | SectorRunRequest
) -> uuid.UUID:
    async with session_scope(factory) as session:
        return (await RunRepository(session).create(request)).id


async def _run_status(factory: Factory, run_id: uuid.UUID) -> RunStatus:
    async with session_scope(factory) as session:
        run = await session.get(Run, run_id)
        assert run is not None
        return run.status


async def test_sector_discovery_defers_but_seed_discovery_runs(
    worker_settings: Settings,
    session_factory: Factory,
    redis_client: Redis,
) -> None:
    budget = _guard(redis_client)
    await budget.halt("tavily")
    plan: dict[str, Any] = {
        "queries": [
            {
                "query": "independent dental clinics in Pune",
                "topic": "general",
                "time_range": None,
                "exclude_domains": [],
                "rationale": "Find official clinic sites.",
            }
        ]
    }
    calls = 0

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        return ModelResponse(parts=[ToolCallPart("submit_plan", plan)])

    search = FakeSearch([document("https://acme.com/")])
    deps = make_deps(
        worker_settings,
        session_factory,
        search=search,
        model=FunctionModel(respond),
        budget=budget,
    )
    sector = await _new_run(
        session_factory,
        SectorRunRequest(mode="sector", sector="Dental", region="Pune", keywords=[]),
    )
    seed = await _new_run(
        session_factory, SeedRunRequest(mode="seed", seed_domains=["globex.com"])
    )

    deferred = await discover_run(deps, sector)
    seeded = await discover_run(deps, seed)

    assert deferred.deferred
    assert deferred.skipped
    assert calls == search.calls == 0
    assert await _run_status(session_factory, sector) is RunStatus.PENDING
    assert seeded.inserted == 1
    assert not seeded.deferred

    await budget.resume("tavily")
    done = await discover_run(deps, sector)

    assert done.inserted == 1
    assert await _run_status(session_factory, sector) is RunStatus.COMPLETED
    used = await _used(budget)
    # LG-015: one domain is short of the run limit, so a follow-up plan is
    # asked for; it repeats the first query, which is dropped unsearched.
    assert used["llm"] == calls == 2
    assert used["tavily"] == search.calls == 1
    # A finished run is not deferred, whatever the budget says.
    await budget.halt("llm")
    assert not (await discover_run(deps, sector)).deferred


# --- I18: the sweeper respects the budgets ----------------------------------


class _Kicks:
    def __init__(self) -> None:
        self.calls: list[tuple[str, uuid.UUID]] = []

    async def __call__(
        self, _broker: object, task_name: str, subject_id: uuid.UUID
    ) -> bool:
        self.calls.append((task_name, subject_id))
        return True


async def _age(factory: Factory) -> None:
    async with session_scope(factory) as session:
        await session.execute(
            text(
                "UPDATE leads SET updated_at = now() - interval '3 hours', "
                "contacts_updated_at = now() - interval '3 hours'"
            )
        )
        await session.execute(
            text("UPDATE runs SET updated_at = now() - interval '3 hours'")
        )


async def test_sweeper_holds_back_work_the_budget_cannot_pay_for(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    discovered = await seed_lead(
        session_factory, run_id, domain="new.com", status=LeadStatus.DISCOVERED
    )
    retryable = await seed_lead(
        session_factory, run_id, domain="retry.com", status=LeadStatus.ENRICHING
    )
    exhausted = await seed_lead(
        session_factory, run_id, domain="done.com", status=LeadStatus.ENRICHING
    )
    qualified = await seed_lead(session_factory, run_id, domain="q.com")
    pending = await seed_lead(
        session_factory,
        run_id,
        domain="contacts.com",
        status=LeadStatus.INDEXED,
        contacts_status=ContactSearchStatus.PENDING,
    )
    async with session_scope(session_factory) as session:
        await session.execute(
            text("UPDATE leads SET attempt_count = 5 WHERE id = :id"),
            {"id": exhausted},
        )
    await _age(session_factory)
    budget = _guard(redis_client)
    await budget.halt("tavily")
    await budget.halt("hunter_search")
    kicks = _Kicks()
    monkeypatch.setattr(sweeper, "_safe_kick", kicks)
    deps = make_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher(),
        budget=budget,
    )
    context: Any = SimpleNamespace(broker=SimpleNamespace())

    await sweeper.sweep_stale(context, deps)

    # Runs and indexing continue; research and contact work waits.
    assert set(kicks.calls) == {
        (names.TASK_DISCOVER, run_id),
        (names.TASK_INDEX, qualified),
    }
    assert (await _lead(session_factory, exhausted)).status is LeadStatus.FAILED
    assert (await _lead(session_factory, retryable)).status is LeadStatus.ENRICHING
    held = await _lead(session_factory, pending)
    assert held.contacts_kicks == 0
    assert "budget_deferred_phases=discovered,enriching,contacts" in caplog.text
    assert "sweeper contacts " not in caplog.text

    await budget.resume("tavily")
    await budget.resume("hunter_search")
    kicks.calls.clear()
    caplog.clear()
    await sweeper.sweep_stale(context, deps)

    # Nothing was claimed while blocked, so it is all still stale.
    assert set(kicks.calls) == {
        (names.TASK_QUALIFY, discovered),
        (names.TASK_QUALIFY, retryable),
        (names.TASK_CONTACTS, pending),
    }
    assert "budget_deferred_phases=none" in caplog.text


# --- LG-013 I27: Hunter credits (R21) ---------------------------------------


async def test_a_multi_unit_reservation_fits_exactly_and_refuses_one_over(
    redis_client: Redis,
) -> None:
    guard = _guard(redis_client, hunter_search_daily=10)

    assert await guard.reserve("hunter_search", 6)
    assert not await guard.reserve("hunter_search", 5)
    assert (await _used(guard))["hunter_search"] == 6, "a refusal takes nothing"
    assert await guard.reserve("hunter_search", 4)
    assert (await _used(guard))["hunter_search"] == 10
    assert not await guard.reserve("hunter_search", 1)


async def test_a_halt_beats_a_reservation_that_would_fit(redis_client: Redis) -> None:
    guard = _guard(redis_client, hunter_search_daily=100)
    await guard.halt("hunter_search")

    assert not await guard.reserve("hunter_search", 3)
    assert (await _used(guard))["hunter_search"] == 0


async def test_is_exhausted_takes_the_size_of_the_request(redis_client: Redis) -> None:
    guard = _guard(redis_client, hunter_search_daily=10)
    assert await guard.reserve("hunter_search", 8)

    assert not await guard.is_exhausted("hunter_search")
    assert not await guard.is_exhausted("hunter_search", need=2)
    assert await guard.is_exhausted("hunter_search", need=3)
    assert await guard.reserve("hunter_search", 2)
    assert await guard.is_exhausted("hunter_search")


async def test_a_meter_without_a_cap_is_never_exhausted_by_size(
    redis_client: Redis,
) -> None:
    guard = _guard(redis_client)

    assert not await guard.is_exhausted("tavily", need=1_000_000)


async def test_concurrent_multi_unit_reservations_never_exceed_the_cap(
    redis_client: Redis,
) -> None:
    guard = _guard(redis_client, hunter_search_daily=30)

    results = await asyncio.gather(
        *(guard.reserve("hunter_search", 10) for _ in range(20))
    )

    assert sum(results) == 3
    assert (await _used(guard))["hunter_search"] == 30


async def _search(
    settings: Settings,
    factory: Factory,
    redis: Redis,
    run_id: uuid.UUID,
    *,
    enricher: FakeEnricher,
    cap: int,
    limit: int,
) -> tuple[BudgetGuard, Any]:
    lead_id = await seed_lead(
        factory,
        run_id,
        domain="contacts.com",
        status=LeadStatus.INDEXED,
        contacts_status=ContactSearchStatus.PENDING,
    )
    guard = _guard(redis, hunter_search_daily=cap)
    deps = make_deps(
        contacts_settings(settings, candidate_limit=limit),
        factory,
        redis=redis,
        budget=guard,
        enricher=enricher,
    )
    return guard, await enrich_contacts(deps, lead_id)


async def test_hunter_reserves_credits_and_keeps_only_what_was_billed(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    guard, outcome = await _search(
        worker_settings,
        session_factory,
        redis_client,
        run_id,
        enricher=FakeEnricher([], billed=2),
        cap=20,
        limit=25,  # reserves ceil(25 / 10) = 3 credits
    )

    assert not outcome.skipped
    assert (await _used(guard))["hunter_search"] == 2


async def test_zero_emails_billed_gives_the_whole_reservation_back(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    guard, _ = await _search(
        worker_settings,
        session_factory,
        redis_client,
        run_id,
        enricher=FakeEnricher([], billed=0),
        cap=20,
        limit=10,
    )

    assert (await _used(guard))["hunter_search"] == 0


async def test_billing_is_capped_at_the_reservation(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    guard, _ = await _search(
        worker_settings,
        session_factory,
        redis_client,
        run_id,
        enricher=FakeEnricher([], billed=25),
        cap=20,
        limit=25,
    )

    assert (await _used(guard))["hunter_search"] == 3


async def test_quota_exhausted_releases_every_reserved_credit_and_halts(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    quota = UpstreamError(
        service="contacts",
        retryable=False,
        status_code=429,
        error_type="QuotaExhausted",
    )

    guard, outcome = await _search(
        worker_settings,
        session_factory,
        redis_client,
        run_id,
        enricher=FakeEnricher([], errors=[quota]),
        cap=20,
        limit=10,
    )

    assert outcome.deferred
    usage = {item.meter: item for item in await guard.usage()}
    assert usage["hunter_search"].used == 0
    assert usage["hunter_search"].halted


async def _failing_search(
    settings: Settings,
    factory: Factory,
    redis: Redis,
    run_id: uuid.UUID,
    error: UpstreamError,
    *,
    limit: int,
) -> BudgetGuard:
    lead_id = await seed_lead(
        factory,
        run_id,
        domain="contacts.com",
        status=LeadStatus.INDEXED,
        contacts_status=ContactSearchStatus.PENDING,
    )
    guard = _guard(redis, hunter_search_daily=20)
    deps = make_deps(
        contacts_settings(settings, candidate_limit=limit),
        factory,
        redis=redis,
        budget=guard,
        enricher=FakeEnricher([], errors=[error]),
    )
    with pytest.raises(UpstreamError) as info:
        await enrich_contacts(deps, lead_id)
    assert info.value is error
    return guard


async def test_an_http_error_status_bills_nothing_so_its_reservation_is_released(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    rate_limited = UpstreamError(
        service="contacts",
        retryable=True,
        status_code=403,
        error_type="RateLimited",
    )

    guard = await _failing_search(
        worker_settings, session_factory, redis_client, run_id, rate_limited, limit=10
    )

    usage = {item.meter: item for item in await guard.usage()}
    assert usage["hunter_search"].used == 0
    assert not usage["hunter_search"].halted


async def test_a_5xx_status_also_releases_the_reservation(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    unavailable = UpstreamError(
        service="contacts",
        retryable=True,
        status_code=503,
        error_type="HttpStatusError",
    )

    guard = await _failing_search(
        worker_settings, session_factory, redis_client, run_id, unavailable, limit=10
    )

    assert (await _used(guard))["hunter_search"] == 0


async def test_a_timeout_keeps_the_reservation_because_billing_is_unknown(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    timeout = UpstreamError(
        service="contacts",
        retryable=True,
        status_code=None,
        error_type="Timeout",
    )

    guard = await _failing_search(
        worker_settings, session_factory, redis_client, run_id, timeout, limit=25
    )

    assert (await _used(guard))["hunter_search"] == 3


async def test_a_malformed_200_keeps_the_reservation_because_it_may_have_billed(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    malformed = UpstreamError(
        service="contacts",
        retryable=True,
        status_code=200,
        error_type="MalformedResponse",
    )

    guard = await _failing_search(
        worker_settings, session_factory, redis_client, run_id, malformed, limit=25
    )

    assert (await _used(guard))["hunter_search"] == 3


async def test_a_search_that_does_not_fit_is_deferred_without_calling_hunter(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    enricher = FakeEnricher([], billed=1)

    guard, outcome = await _search(
        worker_settings,
        session_factory,
        redis_client,
        run_id,
        enricher=enricher,
        cap=2,
        limit=25,  # needs 3 credits
    )

    assert outcome.deferred
    assert enricher.calls == 0
    assert (await _used(guard))["hunter_search"] == 0


async def test_the_sweeper_does_not_kick_contacts_when_a_search_cannot_fit(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    pending = await seed_lead(
        session_factory,
        run_id,
        domain="contacts.com",
        status=LeadStatus.INDEXED,
        contacts_status=ContactSearchStatus.PENDING,
    )
    await _age(session_factory)
    budget = _guard(redis_client, hunter_search_daily=12)
    assert await budget.reserve("hunter_search", 10)  # 2 left, a search needs 3
    kicks = _Kicks()
    monkeypatch.setattr(sweeper, "_safe_kick", kicks)
    deps = make_deps(
        contacts_settings(worker_settings, candidate_limit=25),
        session_factory,
        enricher=FakeEnricher(),
        budget=budget,
    )
    context: Any = SimpleNamespace(broker=SimpleNamespace())

    await sweeper.sweep_stale(context, deps)

    assert (names.TASK_CONTACTS, pending) not in kicks.calls
    assert (await _lead(session_factory, pending)).contacts_kicks == 0
    assert "contacts" in caplog.text
    assert "budget_deferred_phases" in caplog.text

    await budget.release("hunter_search", 1)  # 3 left: a search fits again
    kicks.calls.clear()
    await sweeper.sweep_stale(context, deps)

    assert (names.TASK_CONTACTS, pending) in kicks.calls
