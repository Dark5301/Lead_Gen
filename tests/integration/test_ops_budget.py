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
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.config.settings import BudgetConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.schemas import SectorRunRequest, SeedRunRequest
from leadgen.services.budget import TTL_GRACE_S, BudgetGuard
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
    assert used["tavily"] == search.calls > 0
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
    assert used["llm"] == calls == 1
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
