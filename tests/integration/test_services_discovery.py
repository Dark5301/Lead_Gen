import asyncio
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import QueuePool

from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.qualification import build_qualification_agent
from leadgen.clients.qdrant import LeadHit, LeadPointPayload, lead_point_id
from leadgen.clients.tavily import SearchResult, SourceDocument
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
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.enums import RunStatus
from leadgen.domain.errors import RunNotFoundError, RunStaleStateError, UpstreamError
from leadgen.domain.research import SearchDepth
from leadgen.domain.schemas import (
    DiscoveryQuery,
    ErrorLogEntry,
    NormalizedDomain,
    SectorRunRequest,
    SeedRunRequest,
)
from leadgen.services.deps import PipelineDeps, QualifierV1, SearchClient
from leadgen.services.discovery import discover_run
from leadgen.services.runs import create_run, get_run
from tests.support.infra import UnlimitedBudget, memory_redis
from tests.support.pipeline import StubSearch

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]


class _FakeSearch(StubSearch):
    def __init__(
        self,
        handler: (
            Callable[
                [DiscoveryQuery | str, Sequence[NormalizedDomain]],
                SearchResult,
            ]
            | None
        ) = None,
        *,
        on_call: Callable[[], None] | None = None,
    ) -> None:
        self._handler = handler
        self._on_call = on_call

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        if self._on_call is not None:
            self._on_call()
        if self._handler is not None:
            return self._handler(query, include_domains)
        q_text = query.query if isinstance(query, DiscoveryQuery) else query
        return SearchResult(query=q_text, documents=[], response_time_s=0.0)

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

    async def delete_lead(self, domain: NormalizedDomain) -> None:
        return None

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
    search_client: SearchClient | None = None,
    model: Model | None = None,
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
        search_client=search_client or _FakeSearch(),
        embedder=_NoopEmbedder(),
        vector_store=_NoopVectorStore(),
        model=model or TestModel(),
        discovery_agent=build_discovery_agent(cfg.llm, "discovery prompt"),
        qualifier=QualifierV1(
            build_qualification_agent(cfg.llm, "qualification prompt")
        ),
        llm_semaphore=asyncio.Semaphore(cfg.llm.max_concurrency),
    )


def _doc(url: str) -> SourceDocument:
    return SourceDocument(
        url=HttpUrl(url),
        title="Page",
        text="Company overview text.",
        used_raw=False,
    )


def _query_dict(text: str, exclude: list[str] | None = None) -> dict[str, Any]:
    return {
        "query": text,
        "topic": "general",
        "time_range": None,
        "exclude_domains": exclude or [],
        "rationale": "Finds matching firms.",
    }


async def test_discover_run_seed_mode_and_idempotent_rerun(
    session_factory: Factory,
) -> None:
    deps = _make_deps(session_factory)
    created = await create_run(
        deps,
        SeedRunRequest(
            mode="seed",
            seed_domains=[
                "https://Alpha.com/a",
                "beta.com",
                "alpha.com",
                "gamma.org",
            ],
        ),
    )

    first = await discover_run(deps, created.run_id)
    assert first.run_id == created.run_id
    assert first.inserted == 3
    assert len(first.pending_lead_ids) == 3
    assert first.searches_failed == 0

    read = await get_run(deps, created.run_id)
    assert read is not None
    assert read.run.status is RunStatus.COMPLETED

    second = await discover_run(deps, created.run_id)
    assert second.inserted == 0
    assert second.pending_lead_ids == first.pending_lead_ids
    assert second.searches_failed == 0


async def test_discover_run_sector_filters_dedupes_caps_and_releases_db(
    engine: AsyncEngine,
    session_factory: Factory,
) -> None:
    def assert_no_conn() -> None:
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.checkedout() == 0

    plan = {
        "queries": [
            _query_dict("logistics firms US", exclude=["excluded.com"]),
            _query_dict("freight tech US"),
        ]
    }

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert_no_conn()
        return ModelResponse(parts=[ToolCallPart("submit_plan", plan)])

    def handle_search(
        query: DiscoveryQuery | str,
        include_domains: Sequence[NormalizedDomain],
    ) -> SearchResult:
        q_text = query.query if isinstance(query, DiscoveryQuery) else query
        if "logistics" in q_text:
            return SearchResult(
                query=q_text,
                documents=[
                    _doc("http://localhost/local"),
                    _doc("https://www.linkedin.com/company/foo"),
                    _doc("https://excluded.com/about"),
                    # LG-017: on the block list, the second as a subdomain.
                    _doc("https://www.grainger.com/category/hoses"),
                    _doc("https://news.thomasnet.com/story"),
                    _doc("https://acme.com/pricing"),
                    _doc("https://blog.acme.com/post"),
                ],
                response_time_s=0.1,
            )
        return SearchResult(
            query=q_text,
            documents=[
                _doc("https://beta.io/home"),
                _doc("https://gamma.org/about"),
            ],
            response_time_s=0.1,
        )

    deps = _make_deps(
        session_factory,
        search_client=_FakeSearch(handle_search, on_call=assert_no_conn),
        model=FunctionModel(respond),
    )
    created = await create_run(
        deps,
        SectorRunRequest(
            mode="sector",
            sector="logistics",
            region="US",
            keywords=[],
        ),
    )

    # LG-015: no cut below RUN_DOMAIN_LIMIT; the follow-up plan repeats the
    # same queries, which are dropped, so the search ends after one round.
    outcome = await discover_run(deps, created.run_id)
    assert outcome.inserted == 3
    assert outcome.searches_failed == 0

    async with session_scope(session_factory) as s:
        domains = list(
            (
                await s.scalars(
                    select(Lead.domain)
                    .where(Lead.run_id == created.run_id)
                    .order_by(Lead.created_at.asc(), Lead.id.asc())
                )
            ).all()
        )
    assert set(domains) == {"acme.com", "beta.io", "gamma.org"}


async def test_discover_run_partial_search_failure_tolerated(
    session_factory: Factory,
) -> None:
    plan = {"queries": [_query_dict("query failing"), _query_dict("query succeeding")]}

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_plan", plan)])

    def handle_search(
        query: DiscoveryQuery | str,
        include_domains: Sequence[NormalizedDomain],
    ) -> SearchResult:
        q_text = query.query if isinstance(query, DiscoveryQuery) else query
        if "failing" in q_text:
            raise UpstreamError(
                service="tavily",
                retryable=True,
                status_code=503,
                error_type="HTTPStatusError",
            )
        return SearchResult(
            query=q_text,
            documents=[_doc("https://survivor.com/about")],
            response_time_s=0.1,
        )

    deps = _make_deps(
        session_factory,
        search_client=_FakeSearch(handle_search),
        model=FunctionModel(respond),
    )
    created = await create_run(
        deps,
        SectorRunRequest(mode="sector", sector="saas", region="EU", keywords=[]),
    )

    outcome = await discover_run(deps, created.run_id)
    assert outcome.inserted == 1
    assert outcome.searches_failed == 1


async def test_discover_run_all_searches_fail_and_non_upstream_errors(
    session_factory: Factory,
) -> None:
    plan = {"queries": [_query_dict("first query"), _query_dict("second query")]}

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_plan", plan)])

    def all_fail(
        query: DiscoveryQuery | str,
        include_domains: Sequence[NormalizedDomain],
    ) -> SearchResult:
        q_text = query.query if isinstance(query, DiscoveryQuery) else query
        err_type = "FirstErr" if "first" in q_text else "SecondErr"
        raise UpstreamError(
            service="tavily",
            retryable=True,
            status_code=502,
            error_type=err_type,
        )

    deps_fail = _make_deps(
        session_factory,
        search_client=_FakeSearch(all_fail),
        model=FunctionModel(respond),
    )
    run_a = await create_run(
        deps_fail,
        SectorRunRequest(mode="sector", sector="saas", region="EU", keywords=[]),
    )
    with pytest.raises(UpstreamError) as err:
        await discover_run(deps_fail, run_a.run_id)
    assert err.value.error_type == "FirstErr"
    run_a_state = await get_run(deps_fail, run_a.run_id)
    assert run_a_state is not None
    assert run_a_state.run.status is RunStatus.RUNNING

    def bug_search(
        query: DiscoveryQuery | str,
        include_domains: Sequence[NormalizedDomain],
    ) -> SearchResult:
        q_text = query.query if isinstance(query, DiscoveryQuery) else query
        if "second" in q_text:
            raise RuntimeError("unexpected bug")
        return SearchResult(query=q_text, documents=[], response_time_s=0.1)

    deps_bug = _make_deps(
        session_factory,
        search_client=_FakeSearch(bug_search),
        model=FunctionModel(respond),
    )
    run_b = await create_run(
        deps_bug,
        SectorRunRequest(mode="sector", sector="saas", region="EU", keywords=[]),
    )
    with pytest.raises(RuntimeError, match="unexpected bug"):
        await discover_run(deps_bug, run_b.run_id)


async def test_discover_run_missing_or_failed_raises(
    session_factory: Factory,
) -> None:
    deps = _make_deps(session_factory)
    with pytest.raises(RunNotFoundError):
        await discover_run(deps, uuid.uuid4())

    created = await create_run(
        deps, SeedRunRequest(mode="seed", seed_domains=["acme.com"])
    )
    async with session_scope(session_factory) as s:
        await RunRepository(s).mark_failed(
            created.run_id,
            ErrorLogEntry(
                at=datetime(2026, 11, 15, 12, 0, tzinfo=UTC),
                stage="discovery",
                error_type="Fatal",
                message="failed",
                retryable=False,
                attempt=1,
            ),
        )

    with pytest.raises(RunStaleStateError):
        await discover_run(deps, created.run_id)
