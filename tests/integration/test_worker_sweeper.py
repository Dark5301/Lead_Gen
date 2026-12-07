import asyncio
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic_ai.models.test import TestModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq import BrokerMessage, InMemoryBroker
from taskiq.kicker import AsyncKicker

from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.prompts import load_prompt
from leadgen.agents.qualification import build_qualification_agent
from leadgen.clients.qdrant import LeadHit, LeadPointPayload, lead_point_id
from leadgen.clients.tavily import SearchResult
from leadgen.config.settings import Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.schemas import (
    CompanyQualification,
    DiscoveryQuery,
    ErrorLogEntry,
    NormalizedDomain,
    QualificationResult,
    SeedRunRequest,
)
from leadgen.services.deps import PipelineDeps, QualifierV1
from leadgen.workers.names import TASK_DISCOVER, TASK_INDEX, TASK_QUALIFY, TASK_SWEEP
from tests.support.infra import UnlimitedBudget, memory_redis


class _NoopSearch:
    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        return SearchResult(query=str(query), documents=[], response_time_s=0.0)

    async def aclose(self) -> None:
        return None


class _NoopEmbedder:
    @property
    def dimension(self) -> int:
        return 1536

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [[0.0] * 1536 for _ in texts]

    async def aclose(self) -> None:
        return None


class _NoopVectorStore:
    async def upsert_lead(
        self,
        *,
        domain: NormalizedDomain,
        vector: Sequence[float],
        payload: LeadPointPayload,
    ) -> uuid.UUID:
        return lead_point_id(domain)

    async def search(
        self,
        vector: Sequence[float],
        *,
        limit: int,
        min_score: int | None = None,
    ) -> list[LeadHit]:
        return []

    async def aclose(self) -> None:
        return None


pytestmark = pytest.mark.asyncio(loop_scope="session")


def _sweeper_deps(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> PipelineDeps:
    return PipelineDeps(
        redis=memory_redis(),
        budget=UnlimitedBudget(),
        settings=settings,
        session_factory=session_factory,
        search_client=_NoopSearch(),
        embedder=_NoopEmbedder(),
        vector_store=_NoopVectorStore(),
        model=TestModel(),
        discovery_agent=build_discovery_agent(
            settings.llm,
            load_prompt("discovery", settings.qualification.prompt_version),
        ),
        qualifier=QualifierV1(
            build_qualification_agent(
                settings.llm,
                load_prompt("qualification", settings.qualification.prompt_version),
            )
        ),
        llm_semaphore=asyncio.Semaphore(1),
    )


async def _set_run_updated_at(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    ts: datetime,
) -> None:
    async with session_scope(session_factory) as session:
        await session.execute(update(Run).where(Run.id == run_id).values(updated_at=ts))


async def _set_lead_updated_at(
    session_factory: async_sessionmaker[AsyncSession],
    lead_id: uuid.UUID,
    ts: datetime,
) -> None:
    async with session_scope(session_factory) as session:
        await session.execute(
            update(Lead).where(Lead.id == lead_id).values(updated_at=ts)
        )


async def test_sweeper_claims_stale_records_and_respects_caps(
    session_factory: async_sessionmaker[AsyncSession],
    worker_settings: Settings,
    worker_broker: InMemoryBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    worker_broker.state.pipeline = _sweeper_deps(session_factory, worker_settings)
    stale_ts = datetime.now(UTC) - timedelta(seconds=3600)

    async with session_scope(session_factory) as session:
        runs_repo = RunRepository(session)
        leads_repo = LeadRepository(session)

        stale_run = await runs_repo.create(
            SeedRunRequest(mode="seed", seed_domains=["s1.com"])
        )
        fresh_run = await runs_repo.create(
            SeedRunRequest(mode="seed", seed_domains=["s2.com"])
        )

        inserted = await leads_repo.insert_discovered(
            [
                "discovered-stale.com",
                "enriching-retry.com",
                "enriching-exhausted.com",
                "qualified-ok.com",
                "qualified-capped.com",
            ],
            run_id=fresh_run.id,
        )
        discovered_id = inserted["discovered-stale.com"]
        enriching_retry_id = inserted["enriching-retry.com"]
        enriching_exhausted_id = inserted["enriching-exhausted.com"]
        qualified_ok_id = inserted["qualified-ok.com"]
        qualified_capped_id = inserted["qualified-capped.com"]

        await leads_repo.claim_for_enrichment(enriching_retry_id)
        for _ in range(worker_settings.sweeper.max_enrich_attempts):
            await leads_repo.claim_for_enrichment(enriching_exhausted_id)

        q = CompanyQualification(
            company_name="Qual Co",
            estimated_tech_maturity="Modern",
            ai_readiness_score=8,
            needs_automation=True,
            pain_points_detected=["Manual spreadsheets"],
            source_quotes=["Quote"],
            personalized_pitch_angle="Automate",
            reasoning="Good fit",
        )
        q_res = QualificationResult(
            qualification=q,
            outcome=LeadStatus.QUALIFIED,
            prompt_version="v1",
            model_name="openai:gpt-4o-mini",
            context_sha256="a" * 64,
        )
        for qid in (qualified_ok_id, qualified_capped_id):
            await leads_repo.claim_for_enrichment(qid)
            await leads_repo.record_qualification(qid, q_res)

        for attempt in range(worker_settings.sweeper.max_index_errors):
            await leads_repo.append_error(
                qualified_capped_id,
                ErrorLogEntry(
                    stage="indexing",
                    error_type="UpstreamError",
                    message="qdrant timeout",
                    retryable=True,
                    attempt=attempt,
                    at=datetime.now(UTC),
                ),
            )

    await _set_run_updated_at(session_factory, stale_run.id, stale_ts)
    for lid in (
        discovered_id,
        enriching_retry_id,
        enriching_exhausted_id,
        qualified_ok_id,
        qualified_capped_id,
    ):
        await _set_lead_updated_at(session_factory, lid, stale_ts)

    kicked: list[tuple[str, str]] = []
    orig_kick = worker_broker.kick

    async def _recording_kick(message: BrokerMessage) -> None:
        if message.task_name == TASK_SWEEP:
            await orig_kick(message)
            return
        if message.task_name == TASK_DISCOVER:
            raise RuntimeError("simulated kick failure")
        parsed = worker_broker.formatter.loads(message.message)
        kicked.append((message.task_name, str(parsed.args[0])))

    monkeypatch.setattr(worker_broker, "kick", _recording_kick)
    sweep_task = await AsyncKicker[Any, Any](
        TASK_SWEEP,
        broker=worker_broker,
        labels={},
    ).kiq()
    (await sweep_task.wait_result()).raise_for_error()

    assert (TASK_DISCOVER, str(stale_run.id)) not in kicked
    assert (TASK_DISCOVER, str(fresh_run.id)) not in kicked
    assert (TASK_QUALIFY, str(discovered_id)) in kicked
    assert (TASK_QUALIFY, str(enriching_retry_id)) in kicked
    assert (TASK_QUALIFY, str(enriching_exhausted_id)) not in kicked
    assert (TASK_INDEX, str(qualified_ok_id)) in kicked
    assert (TASK_INDEX, str(qualified_capped_id)) not in kicked

    async with session_scope(session_factory) as session:
        leads = await LeadRepository(session).get_many([enriching_exhausted_id])
        assert leads[0].status == LeadStatus.FAILED
        assert leads[0].error_logs[-1]["error_type"] == "LeaseExhausted"

    assert "qualified leads exceeded max_index_errors" in caplog.text
    completed = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("sweeper completed")
    ]
    assert len(completed) == 1
    summary = completed[0]
    assert "runs_claimed=1 runs_kicked=0" in summary
    assert "discovered_claimed=1 discovered_kicked=1" in summary
    assert "enriching_retried=1 enriching_failed=1" in summary
    assert "qualified_claimed=1 qualified_kicked=1" in summary


async def test_claim_stale_skips_locked_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    stale_ts = datetime.now(UTC) - timedelta(seconds=3600)
    async with session_scope(session_factory) as session:
        run_a = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["lock-a.com"])
        )
        run_b = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["lock-b.com"])
        )

    await _set_run_updated_at(
        session_factory, run_a.id, stale_ts - timedelta(seconds=60)
    )
    await _set_run_updated_at(session_factory, run_b.id, stale_ts)

    async with session_factory() as lock_session:
        await lock_session.begin()
        locked = await RunRepository(lock_session).claim_stale(
            frozenset({RunStatus.PENDING}),
            older_than_s=60,
            limit=1,
        )
        assert locked == [run_a.id]

        async with session_scope(session_factory) as other_session:
            claimed = await RunRepository(other_session).claim_stale(
                frozenset({RunStatus.PENDING}),
                older_than_s=60,
                limit=10,
            )
            assert claimed == [run_b.id]

        await lock_session.rollback()


async def test_claim_stale_advances_updated_at(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    stale_ts = datetime.now(UTC) - timedelta(seconds=3600)
    async with session_scope(session_factory) as session:
        run = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["touch.com"])
        )
        inserted = await LeadRepository(session).insert_discovered(
            ["touch-lead.com"],
            run_id=run.id,
        )
        run_id = run.id
        lead_id = inserted["touch-lead.com"]

    await _set_run_updated_at(session_factory, run_id, stale_ts)
    await _set_lead_updated_at(session_factory, lead_id, stale_ts)

    async with session_scope(session_factory) as session:
        run_before = await session.scalar(
            select(Run.updated_at).where(Run.id == run_id)
        )
        lead_before = await session.scalar(
            select(Lead.updated_at).where(Lead.id == lead_id)
        )
        claimed_runs = await RunRepository(session).claim_stale(
            frozenset({RunStatus.PENDING}),
            older_than_s=60,
            limit=10,
        )
        claimed_leads = await LeadRepository(session).claim_stale(
            LeadStatus.DISCOVERED,
            older_than_s=60,
            limit=10,
        )

    async with session_scope(session_factory) as session:
        run_after = await session.scalar(select(Run.updated_at).where(Run.id == run_id))
        lead_after = await session.scalar(
            select(Lead.updated_at).where(Lead.id == lead_id)
        )

    assert claimed_runs == [run_id]
    assert [claimed_id for claimed_id, _ in claimed_leads] == [lead_id]
    assert run_before is not None
    assert run_after is not None
    assert lead_before is not None
    assert lead_after is not None
    assert run_after > run_before
    assert lead_after > lead_before
