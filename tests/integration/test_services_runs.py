import asyncio
import uuid
from collections.abc import Sequence

import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai.models.test import TestModel
from sqlalchemy import func, select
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
from leadgen.db.models import Run
from leadgen.domain.enums import RunStatus
from leadgen.domain.errors import NoValidDomainsError, TooManySeedDomainsError
from leadgen.domain.schemas import (
    RUN_DOMAIN_LIMIT,
    DiscoveryQuery,
    LeadCounts,
    NormalizedDomain,
    SectorRunRequest,
    SeedRunRequest,
)
from leadgen.services.deps import PipelineDeps, QualifierV1
from leadgen.services.runs import create_run, get_run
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


async def test_create_run_seed_normalizes_and_counts_every_domain(
    session_factory: Factory,
) -> None:
    deps = _make_deps(session_factory)
    req = SeedRunRequest(
        mode="seed",
        seed_domains=[
            "https://Acme.COM/about",
            "acme.com",
            "bad-domain",
            "Beta.io",
            "gamma.org",
        ],
    )
    created = await create_run(deps, req)

    assert created.status is RunStatus.PENDING
    # LG-015: nothing is cut any more; all three valid domains are accepted.
    assert created.accepted_count == 3
    assert created.rejected_inputs == ["bad-domain"]

    read = await get_run(deps, created.run_id)
    assert read is not None
    assert read.run.id == created.run_id
    assert read.run.status is RunStatus.PENDING
    assert read.lead_counts == LeadCounts(
        discovered=0,
        enriching=0,
        qualified=0,
        disqualified=0,
        indexed=0,
        failed=0,
    )


async def test_create_run_seed_all_invalid_raises_without_writing(
    session_factory: Factory,
) -> None:
    deps = _make_deps(session_factory)
    req = SeedRunRequest(mode="seed", seed_domains=["localhost", "not-a-domain"])

    with pytest.raises(NoValidDomainsError) as err:
        await create_run(deps, req)
    assert err.value.rejected == ["localhost", "not-a-domain"]

    async with session_scope(session_factory) as s:
        count = await s.scalar(select(func.count()).select_from(Run))
    assert count == 0


async def test_create_and_get_sector_run_and_missing(
    session_factory: Factory,
) -> None:
    deps = _make_deps(session_factory)
    req = SectorRunRequest(
        mode="sector",
        sector="fintech",
        region="UK",
        keywords=["payments"],
    )
    created = await create_run(deps, req)

    assert created.status is RunStatus.PENDING
    assert created.accepted_count == 0
    assert created.rejected_inputs == []

    read = await get_run(deps, created.run_id)
    assert read is not None
    assert read.run.input_params.model_dump() == req.model_dump()

    assert await get_run(deps, uuid.uuid4()) is None


async def test_create_run_refuses_more_than_the_run_limit(
    session_factory: Factory,
) -> None:
    """LG-015 B1: counted after normalization and de-duplication; never cut."""
    deps = _make_deps(session_factory)
    seeds = [f"https://www.company{i}.com/about" for i in range(RUN_DOMAIN_LIMIT + 1)]

    with pytest.raises(TooManySeedDomainsError) as err:
        await create_run(deps, SeedRunRequest(mode="seed", seed_domains=seeds))
    assert err.value.count == RUN_DOMAIN_LIMIT + 1
    assert err.value.limit == RUN_DOMAIN_LIMIT
    assert "the limit is 20 per run" in str(err.value)

    async with session_scope(session_factory) as s:
        count = await s.scalar(select(func.count()).select_from(Run))
    assert count == 0


async def test_create_run_accepts_duplicates_that_collapse_to_the_limit(
    session_factory: Factory,
) -> None:
    deps = _make_deps(session_factory)
    seeds = [f"company{i}.com" for i in range(RUN_DOMAIN_LIMIT)]
    seeds += [f"https://COMPANY{i}.com/" for i in range(5)]

    created = await create_run(deps, SeedRunRequest(mode="seed", seed_domains=seeds))

    assert len(seeds) == 25
    assert created.accepted_count == RUN_DOMAIN_LIMIT
