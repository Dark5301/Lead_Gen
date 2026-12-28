"""LG-020 B4: what a research in agent mode stores, and what a retry keeps."""

import uuid
from collections.abc import Sequence
from typing import Any, cast

import pytest
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, LeadResearch
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.research import ResearchRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import UpstreamError
from leadgen.services.deps import PipelineDeps
from leadgen.services.qualification import enrich_and_qualify
from tests.support.infra import MemoryRedis, UnlimitedBudget
from tests.support.research import (
    Checker,
    FakeProbe,
    FakeRobots,
    FakeWeb,
    Script,
    ScriptedAgent,
    agent_deps,
    agent_settings,
    busy,
    fact,
    homepage,
    page,
    turn,
    verdict,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
QUOTE = "Email your list and we price it by hand"


class World:
    """Agent mode against the real database, for one company."""

    def __init__(self, factory: Factory, run_id: uuid.UUID) -> None:
        self.factory = factory
        self.run_id = run_id
        self.domain = f"acme-{uuid.uuid4().hex[:8]}.com"
        self.redis = MemoryRedis()
        self.web = FakeWeb(
            pages=[page(f"https://{self.domain}/quote", f"{QUOTE}. Call us.")]
        )
        self.robots = FakeRobots()

    def deps(
        self,
        script: Sequence[Script] = (),
        scoring: Sequence[Script] = (),
        **more: Any,
    ) -> PipelineDeps:
        return agent_deps(
            agent_settings(),
            session_factory=self.factory,
            agent=ScriptedAgent(script),
            checker=Checker(),
            scorer=ScriptedAgent(scoring),
            web=self.web,
            robots=self.robots,
            host_probe=FakeProbe(
                homepage(
                    {"/quote": "Request a Quote"},
                    "Acme Supply",
                    url=f"https://{self.domain}/",
                )
            ),
            redis=cast("Redis", self.redis),
            **more,
        )

    async def discover(self) -> uuid.UUID:
        async with session_scope(self.factory) as session:
            inserted = await LeadRepository(session).insert_discovered(
                [self.domain], run_id=self.run_id
            )
        return inserted[self.domain]

    async def lead(self, lead_id: uuid.UUID) -> Lead:
        async with session_scope(self.factory) as session:
            lead = await session.get(Lead, lead_id)
            assert lead is not None
            return lead

    async def researches(self, lead_id: uuid.UUID) -> list[LeadResearch]:
        async with session_scope(self.factory) as session:
            return list(
                await session.scalars(
                    select(LeadResearch).where(LeadResearch.lead_id == lead_id)
                )
            )


@pytest.fixture
def world(session_factory: Factory, run_id: uuid.UUID) -> World:
    return World(session_factory, run_id)


async def test_a_finished_research_is_stored_with_the_verdict(world: World) -> None:
    lead_id = await world.discover()
    script = [turn(facts=[fact("quoting_ordering", QUOTE, 1)])]

    outcome = await enrich_and_qualify(world.deps(script, [verdict(QUOTE, 1)]), lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    [row] = await world.researches(lead_id)
    assert (row.trigger, row.mode, row.stop_reason) == ("run", "agent", "finished")
    assert (row.status_before, row.score_before) == ("DISCOVERED", None)
    assert (row.status_after, row.score_after) == ("QUALIFIED", 8)
    assert row.pieces is not None
    assert row.pieces["quoting_ordering"]["state"] == "found_own_site"
    assert row.pieces["quoting_ordering"]["facts"][0]["quote"] == QUOTE
    assert row.credits_used == row.credits_at_last_fact == 1
    assert row.model == row.check_model
    assert row.research_input_tokens
    assert row.check_output_tokens
    # Nothing is remembered once the result is stored.
    assert world.redis.data == {}
    async with session_scope(world.factory) as session:
        latest = await ResearchRepository(session).latest(lead_id)
    assert latest is not None
    assert latest.id == row.id


async def test_a_failed_scoring_is_retried_without_research(world: World) -> None:
    lead_id = await world.discover()
    with pytest.raises(UpstreamError):
        await enrich_and_qualify(world.deps([turn()], [busy()]), lead_id)
    assert await world.researches(lead_id) == []
    paid = list(world.web.calls)
    assert paid

    # Not one credit is left for today, and none is needed.
    outcome = await enrich_and_qualify(
        world.deps([], [verdict(QUOTE, 1)], budget=_NoCredits()), lead_id
    )

    assert outcome.status is LeadStatus.QUALIFIED
    assert world.web.calls == paid
    [row] = await world.researches(lead_id)
    assert row.credits_used == 1
    assert (await world.lead(lead_id)).attempt_count == 2


class _NoCredits(UnlimitedBudget):
    async def is_exhausted(self, meter: Any, need: int = 1) -> bool:
        return bool(meter == "tavily" and need > 0)


async def test_a_lead_that_cannot_finish_today_does_not_start(world: World) -> None:
    lead_id = await world.discover()

    outcome = await enrich_and_qualify(world.deps(budget=_NoCredits()), lead_id)

    assert outcome.deferred
    lead = await world.lead(lead_id)
    assert (lead.status, lead.attempt_count) == (LeadStatus.DISCOVERED, 0)
    assert world.web.calls == []


async def test_a_site_that_refuses_ends_the_lead_as_failed(world: World) -> None:
    lead_id = await world.discover()
    deps = world.deps()
    cast("FakeProbe", deps.host_probe).result = homepage(status=403)

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.FAILED
    lead = await world.lead(lead_id)
    assert lead.error_logs[-1]["error_type"] == "SiteRefused"
    assert lead.error_logs[-1]["stage"] == "enrichment"
    assert world.web.calls == []
    assert await world.researches(lead_id) == []


async def test_a_result_that_comes_too_late_stores_no_research(world: World) -> None:
    lead_id = await world.discover()

    def score_late(prompt: str) -> dict[str, Any]:
        return verdict(QUOTE, 1)

    deps = world.deps([turn()], [score_late])
    original = LeadRepository.record_qualification

    async def too_late(self: LeadRepository, *args: Any) -> Any:
        await self._session.execute(
            Lead.__table__.update()  # type: ignore[attr-defined]
            .where(Lead.id == lead_id)
            .values(status=LeadStatus.FAILED)
        )
        return await original(self, *args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(LeadRepository, "record_qualification", too_late)
        outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.skipped
    assert await world.researches(lead_id) == []
