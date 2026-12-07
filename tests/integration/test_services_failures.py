import asyncio
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai.models.test import TestModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.qualification import build_qualification_agent
from leadgen.clients.qdrant import LeadHit, LeadPointPayload, lead_point_id
from leadgen.clients.tavily import SearchResult
from leadgen.config.settings import (
    AppConfig,
    EmbeddingConfig,
    LLMConfig,
    PipelineConfig,
    PostgresConfig,
    QdrantConfig,
    QualificationConfig,
    RedisConfig,
    Settings,
    TavilyConfig,
    TelemetryConfig,
    WorkerConfig,
)
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.schemas import (
    DiscoveryQuery,
    ErrorLogEntry,
    NormalizedDomain,
    SeedRunRequest,
)
from leadgen.services.deps import PipelineDeps, QualifierV1
from leadgen.services.failures import fail_lead, fail_run, note_lead_error
from tests.support.infra import UnlimitedBudget, memory_redis

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]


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
        return 64

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [[0.0] * 64 for _ in texts]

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


def _make_deps(session_factory: Factory) -> PipelineDeps:
    cfg = Settings.model_construct(
        app=AppConfig(),
        postgres=PostgresConfig(dsn=SecretStr("postgresql+asyncpg://u:p@localhost/db")),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("test-tavily")),
        llm=LLMConfig(api_key=SecretStr("test-llm")),
        embedding=EmbeddingConfig(api_key=SecretStr("test-embed"), dimension=64),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"),
            api_key=SecretStr("test-qdrant"),
        ),
        qualification=QualificationConfig(prompt_version="v1"),
        worker=WorkerConfig(),
        telemetry=TelemetryConfig(),
        pipeline=PipelineConfig(),
    )
    return PipelineDeps(
        redis=memory_redis(),
        budget=UnlimitedBudget(),
        settings=cfg,
        session_factory=session_factory,
        search_client=_NoopSearch(),
        embedder=_NoopEmbedder(),
        vector_store=_NoopVectorStore(),
        model=TestModel(),
        discovery_agent=build_discovery_agent(cfg.llm, "discovery prompt"),
        qualifier=QualifierV1(
            build_qualification_agent(cfg.llm, "qualification prompt")
        ),
        llm_semaphore=asyncio.Semaphore(cfg.llm.max_concurrency),
    )


def _entry(msg: str = "boom", *, retryable: bool = False) -> ErrorLogEntry:
    return ErrorLogEntry(
        at=datetime(2026, 11, 15, 12, 0, tzinfo=UTC),
        stage="enrichment",
        error_type="UpstreamError",
        message=msg,
        retryable=retryable,
        attempt=1,
    )


async def test_fail_lead_and_note_lead_error(
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    deps = _make_deps(session_factory)
    async with session_scope(session_factory) as s:
        lead_id = (
            await LeadRepository(s).insert_discovered(["acme.com"], run_id=run_id)
        )["acme.com"]

    assert await note_lead_error(deps, lead_id, _entry("try 1", retryable=True)) is True
    assert await note_lead_error(deps, uuid.uuid4(), _entry("missing")) is False

    async with session_scope(session_factory) as s:
        lead = await s.get(Lead, lead_id)
        assert lead is not None
        assert lead.status is LeadStatus.DISCOVERED
        assert [e["message"] for e in lead.error_logs] == ["try 1"]

    assert await fail_lead(deps, lead_id, _entry("fatal")) is True
    assert await fail_lead(deps, lead_id, _entry("duplicate")) is False
    assert await fail_lead(deps, uuid.uuid4(), _entry("missing")) is False

    async with session_scope(session_factory) as s:
        lead = await s.get(Lead, lead_id)
        assert lead is not None
        assert lead.status is LeadStatus.FAILED
        assert [e["message"] for e in lead.error_logs] == ["try 1", "fatal"]


async def test_fail_run(session_factory: Factory) -> None:
    deps = _make_deps(session_factory)
    async with session_scope(session_factory) as s:
        run = await RunRepository(s).create(
            SeedRunRequest(mode="seed", seed_domains=["acme.com"])
        )

    assert await fail_run(deps, run.id, _entry("run fatal")) is True
    assert await fail_run(deps, run.id, _entry("duplicate")) is False
    assert await fail_run(deps, uuid.uuid4(), _entry("missing")) is False

    async with session_scope(session_factory) as s:
        stored = await s.get(Run, run.id)
        assert stored is not None
        assert stored.status is RunStatus.FAILED
        assert stored.error is not None
        assert stored.error["message"] == "run fatal"
