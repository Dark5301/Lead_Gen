import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime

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
from leadgen.db.models import Lead
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import LeadNotFoundError, UpstreamError
from leadgen.domain.schemas import (
    CompanyQualification,
    CompanyQualificationV2,
    DiscoveryQuery,
    ErrorLogEntry,
    NormalizedDomain,
    QualificationResult,
    SourceQuote,
)
from leadgen.services.deps import PipelineDeps, QualifierV1, VectorStore
from leadgen.services.indexing import build_index_text, index_lead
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
        self.calls: list[list[str]] = []

    @property
    def dimension(self) -> int:
        return 64

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self._on_call is not None:
            self._on_call()
        self.calls.append(list(texts))
        return [[0.5] * 64 for _ in texts]

    async def aclose(self) -> None:
        return None


class _FakeVectorStore:
    def __init__(
        self,
        *,
        on_upsert: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        self._on_upsert = on_upsert
        self.upserts: list[tuple[NormalizedDomain, list[float], LeadPointPayload]] = []

    async def upsert_lead(
        self,
        *,
        domain: NormalizedDomain,
        vector: Sequence[float],
        payload: LeadPointPayload,
    ) -> uuid.UUID:
        if self._on_upsert is not None:
            res = self._on_upsert()
            if res is not None:
                await res
        self.upserts.append((domain, list(vector), payload))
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


async def _seed_qualified(
    session_factory: Factory, run_id: uuid.UUID, domain: str = "acme.com"
) -> uuid.UUID:
    async with session_scope(session_factory) as s:
        repo = LeadRepository(s)
        lead_id = (await repo.insert_discovered([domain], run_id=run_id))[domain]
        await repo.claim_for_enrichment(lead_id)
        await repo.record_qualification(lead_id, _QUAL_RESULT)
    return lead_id


async def test_index_lead_happy_path_and_releases_db(
    engine: AsyncEngine,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    lead_id = await _seed_qualified(session_factory, run_id)

    def assert_no_conn() -> None:
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.checkedout() == 0

    embedder = _FakeEmbedder(on_call=assert_no_conn)
    store = _FakeVectorStore(on_upsert=assert_no_conn)
    deps = _make_deps(session_factory, embedder=embedder, vector_store=store)

    outcome = await index_lead(deps, lead_id)
    assert outcome.lead_id == lead_id
    assert outcome.indexed is True
    assert outcome.skipped is False

    assert embedder.calls == [[build_index_text("acme.com", _QUAL)]]
    assert len(store.upserts) == 1
    upserted_domain, _, payload = store.upserts[0]
    assert upserted_domain == "acme.com"
    assert payload.lead_id == str(lead_id)
    assert payload.ai_readiness_score == 8
    assert payload.prompt_version == "v1"

    async with session_scope(session_factory) as s:
        lead = await s.get(Lead, lead_id)
        assert lead is not None
        assert lead.status is LeadStatus.INDEXED
        assert lead.qdrant_point_id == lead_point_id("acme.com")
        assert lead.indexed_at is not None


async def test_index_lead_skips_non_qualified_with_zero_external_calls(
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    async with session_scope(session_factory) as s:
        discovered_id = (
            await LeadRepository(s).insert_discovered(["raw.com"], run_id=run_id)
        )["raw.com"]

    indexed_id = await _seed_qualified(session_factory, run_id, "done.com")
    async with session_scope(session_factory) as s:
        await LeadRepository(s).mark_indexed(
            indexed_id, qdrant_point_id=lead_point_id("done.com")
        )

    embedder = _FakeEmbedder()
    store = _FakeVectorStore()
    deps = _make_deps(session_factory, embedder=embedder, vector_store=store)

    for target_id in (discovered_id, indexed_id):
        outcome = await index_lead(deps, target_id)
        assert outcome.indexed is False
        assert outcome.skipped is True

    assert embedder.calls == []
    assert store.upserts == []


async def test_index_lead_missing_and_stale_on_write(
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    deps_missing = _make_deps(
        session_factory, embedder=_FakeEmbedder(), vector_store=_FakeVectorStore()
    )
    with pytest.raises(LeadNotFoundError):
        await index_lead(deps_missing, uuid.uuid4())

    lead_id = await _seed_qualified(session_factory, run_id, "race.com")

    async def fail_during_upsert() -> None:
        async with session_scope(session_factory) as s:
            await LeadRepository(s).mark_failed(
                lead_id,
                ErrorLogEntry(
                    at=datetime(2026, 11, 15, 12, 0, tzinfo=UTC),
                    stage="indexing",
                    error_type="Race",
                    message="concurrent failure",
                    retryable=False,
                    attempt=1,
                ),
            )

    deps_race = _make_deps(
        session_factory,
        embedder=_FakeEmbedder(),
        vector_store=_FakeVectorStore(on_upsert=fail_during_upsert),
    )
    outcome = await index_lead(deps_race, lead_id)
    assert outcome.indexed is False
    assert outcome.skipped is True


async def test_index_lead_embedder_upstream_error_leaves_lead_qualified(
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    lead_id = await _seed_qualified(session_factory, run_id, "fail-embed.com")

    def fail_embed() -> None:
        raise UpstreamError(
            service="embeddings",
            retryable=False,
            status_code=400,
            error_type="BadRequestError",
        )

    store = _FakeVectorStore()
    deps = _make_deps(
        session_factory,
        embedder=_FakeEmbedder(on_call=fail_embed),
        vector_store=store,
    )

    with pytest.raises(UpstreamError) as err:
        await index_lead(deps, lead_id)

    assert err.value.service == "embeddings"
    assert err.value.retryable is False
    assert err.value.status_code == 400
    assert err.value.error_type == "BadRequestError"
    assert store.upserts == []

    async with session_scope(session_factory) as s:
        lead = await s.get(Lead, lead_id)
        assert lead is not None
        assert lead.status is LeadStatus.QUALIFIED
        assert lead.error_logs == []


async def test_a_v2_lead_is_indexed_from_its_stored_quotes(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    """LG-013 I26: indexing reads a v2 row with the v2 contract."""
    q = CompanyQualificationV2(
        company_name="Acme",
        estimated_tech_maturity="Legacy",
        source_quotes=[
            SourceQuote(
                text="We invoice by hand.",
                url="https://acme.com/about",
                is_first_party=True,
            )
        ],
        pain_points_detected=["Manual invoicing"],
        needs_automation=True,
        ai_readiness_score=9,
        personalized_pitch_angle="Automate invoicing.",
        reasoning="Manual process.",
    )
    async with session_scope(session_factory) as s:
        repo = LeadRepository(s)
        lead_id = (await repo.insert_discovered(["acme.com"], run_id=run_id))[
            "acme.com"
        ]
        await repo.claim_for_enrichment(lead_id)
        await repo.record_qualification(
            lead_id,
            QualificationResult(
                qualification=q,
                outcome=LeadStatus.QUALIFIED,
                prompt_version="v2",
                model_name="openai:gpt-4o-mini",
                context_sha256="b" * 64,
            ),
        )
    embedder = _FakeEmbedder()
    store = _FakeVectorStore()
    deps = _make_deps(session_factory, embedder=embedder, vector_store=store)

    outcome = await index_lead(deps, lead_id)

    assert outcome.indexed is True
    assert embedder.calls == [[build_index_text("acme.com", q)]]
    _, _, payload = store.upserts[0]
    assert payload.company_name == "Acme"
    assert payload.ai_readiness_score == 9
    assert payload.prompt_version == "v2"
