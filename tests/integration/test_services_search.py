import asyncio
import uuid
from collections.abc import Callable, Sequence

import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai.models.test import TestModel
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import QueuePool

from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.qualification import build_qualification_agent
from leadgen.clients.embeddings import Embedder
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
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import (
    CompanyQualification,
    DiscoveryQuery,
    LeadSearchParams,
    NormalizedDomain,
    QualificationResult,
)
from leadgen.services.deps import PipelineDeps, QualifierV1, VectorStore
from leadgen.services.search import search_leads
from tests.support.infra import UnlimitedBudget, memory_redis

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]

_QUAL = CompanyQualification(
    company_name="Acme Corp",
    estimated_tech_maturity="Modern",
    ai_readiness_score=8,
    needs_automation=True,
    pain_points_detected=["Manual invoicing"],
    source_quotes=["We process invoices by hand."],
    personalized_pitch_angle="Automate invoicing.",
    reasoning="Clear manual workflow.",
)
_QUAL_RESULT = QualificationResult(
    qualification=_QUAL,
    outcome=LeadStatus.QUALIFIED,
    prompt_version="v1",
    model_name="openai:gpt-4o-mini",
    context_sha256="a" * 64,
)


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


class _FakeEmbedder:
    def __init__(self, *, on_call: Callable[[], None] | None = None) -> None:
        self._on_call = on_call

    @property
    def dimension(self) -> int:
        return 64

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self._on_call is not None:
            self._on_call()
        return [[0.25] * 64 for _ in texts]

    async def aclose(self) -> None:
        return None


class _FakeVectorStore:
    def __init__(
        self,
        hits: list[LeadHit],
        *,
        on_search: Callable[[], None] | None = None,
    ) -> None:
        self._hits = hits
        self._on_search = on_search
        self.searches: list[tuple[int, int | None]] = []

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
        if self._on_search is not None:
            self._on_search()
        self.searches.append((limit, min_score))
        return self._hits[:limit]

    async def aclose(self) -> None:
        return None


def _make_deps(
    session_factory: Factory,
    *,
    embedder: Embedder,
    vector_store: VectorStore,
) -> PipelineDeps:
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
        embedder=embedder,
        vector_store=vector_store,
        model=TestModel(),
        discovery_agent=build_discovery_agent(cfg.llm, "discovery prompt"),
        qualifier=QualifierV1(
            build_qualification_agent(cfg.llm, "qualification prompt")
        ),
        llm_semaphore=asyncio.Semaphore(cfg.llm.max_concurrency),
    )


def _hit(lead_id: uuid.UUID, domain: str, score: float) -> LeadHit:
    return LeadHit(
        lead_id=lead_id,
        point_id=lead_point_id(domain),
        score=score,
        payload=LeadPointPayload(
            lead_id=str(lead_id),
            domain=domain,
            company_name="Acme Corp",
            ai_readiness_score=8,
            estimated_tech_maturity="Modern",
            needs_automation=True,
            prompt_version="v1",
        ),
    )


async def test_search_leads_preserves_order_and_skips_non_indexed(
    engine: AsyncEngine,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    async with session_scope(session_factory) as s:
        repo = LeadRepository(s)
        ids = await repo.insert_discovered(["a.com", "b.com", "c.com"], run_id=run_id)
        for domain in ("a.com", "b.com", "c.com"):
            await repo.claim_for_enrichment(ids[domain])
            await repo.record_qualification(ids[domain], _QUAL_RESULT)
        await repo.mark_indexed(ids["a.com"], qdrant_point_id=lead_point_id("a.com"))
        await repo.mark_indexed(ids["b.com"], qdrant_point_id=lead_point_id("b.com"))

    def assert_no_conn() -> None:
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.checkedout() == 0

    hits = [
        _hit(ids["b.com"], "b.com", 0.95),
        _hit(uuid.uuid4(), "missing.com", 0.90),
        _hit(ids["c.com"], "c.com", 0.85),
        _hit(ids["a.com"], "a.com", 0.80),
    ]
    store = _FakeVectorStore(hits, on_search=assert_no_conn)
    deps = _make_deps(
        session_factory,
        embedder=_FakeEmbedder(on_call=assert_no_conn),
        vector_store=store,
    )

    results = await search_leads(
        deps, LeadSearchParams(q="manual invoicing", limit=10, min_score=7)
    )
    assert [r.domain for r in results] == ["b.com", "a.com"]
    assert store.searches == [(10, 7)]


async def test_search_leads_empty_hits_returns_empty(
    session_factory: Factory,
) -> None:
    deps = _make_deps(
        session_factory,
        embedder=_FakeEmbedder(),
        vector_store=_FakeVectorStore([]),
    )
    assert await search_leads(deps, LeadSearchParams(q="manual invoicing")) == []
