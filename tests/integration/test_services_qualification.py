import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import QueuePool

from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.qualification import build_qualification_agent
from leadgen.clients.probe import HostProbe, build_host_probe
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
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import LeadNotFoundError
from leadgen.domain.research import SearchDepth
from leadgen.domain.schemas import DiscoveryQuery, ErrorLogEntry, NormalizedDomain
from leadgen.services.deps import PipelineDeps, QualifierV1, SearchClient
from leadgen.services.qualification import enrich_and_qualify
from tests.support.http import on_the_wire
from tests.support.infra import UnlimitedBudget, memory_redis
from tests.support.pipeline import StubSearch

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]


class _FakeSearch(StubSearch):
    def __init__(
        self,
        documents: list[SourceDocument],
        *,
        batches: list[list[SourceDocument]] | None = None,
        on_call: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        self._documents = documents
        self._batches = batches
        self._on_call = on_call
        self.calls: list[str] = []

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        if self._on_call is not None:
            res = self._on_call()
            if res is not None:
                await res
        docs = (
            self._batches[len(self.calls)]
            if self._batches is not None
            else self._documents
        )
        q_text = query.query if isinstance(query, DiscoveryQuery) else query
        self.calls.append(q_text)
        return SearchResult(
            query=q_text,
            documents=docs,
            response_time_s=0.05,
        )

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


def _make_deps(
    session_factory: Factory,
    *,
    search_client: SearchClient,
    model: Model | None = None,
    pipeline: PipelineConfig | None = None,
    host_probe: HostProbe | None = None,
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
        pipeline=pipeline or PipelineConfig(),
    )
    return PipelineDeps(
        redis=memory_redis(),
        budget=UnlimitedBudget(),
        settings=cfg,
        session_factory=session_factory,
        search_client=search_client,
        embedder=_NoopEmbedder(),
        vector_store=_NoopVectorStore(),
        model=model or TestModel(),
        discovery_agent=build_discovery_agent(cfg.llm, "discovery prompt"),
        qualifier=QualifierV1(
            build_qualification_agent(cfg.llm, "qualification prompt")
        ),
        llm_semaphore=asyncio.Semaphore(cfg.llm.max_concurrency),
        host_probe=host_probe,
    )


async def _seed(session_factory: Factory, run_id: uuid.UUID) -> uuid.UUID:
    async with session_scope(session_factory) as s:
        inserted = await LeadRepository(s).insert_discovered(
            ["example.com"], run_id=run_id
        )
    return inserted["example.com"]


async def test_enrich_and_qualify_qualified_and_releases_db(
    engine: AsyncEngine,
    session_factory: Factory,
    run_id: uuid.UUID,
    docs: list[SourceDocument],
    qual_args: dict[str, Any],
) -> None:
    lead_id = await _seed(session_factory, run_id)
    high_score = {**qual_args, "ai_readiness_score": 8}

    async def assert_no_conn() -> None:
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.checkedout() == 0

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.checkedout() == 0
        return ModelResponse(parts=[ToolCallPart("submit_qualification", high_score)])

    deps = _make_deps(
        session_factory,
        search_client=_FakeSearch(docs, on_call=assert_no_conn),
        model=FunctionModel(respond),
    )

    outcome = await enrich_and_qualify(deps, lead_id)
    assert outcome.lead_id == lead_id
    assert outcome.status is LeadStatus.QUALIFIED
    assert outcome.index_required is True
    assert outcome.skipped is False
    assert outcome.agent_requests == 1

    async with session_scope(session_factory) as s:
        lead = await s.get(Lead, lead_id)
        assert lead is not None
        assert lead.status is LeadStatus.QUALIFIED
        assert lead.ai_readiness_score == 8
        assert lead.prompt_version == "v1"
        assert lead.model_name == deps.settings.llm.model
        assert lead.context_sha256 is not None


async def test_enrich_and_qualify_disqualified_by_policy(
    session_factory: Factory,
    run_id: uuid.UUID,
    docs: list[SourceDocument],
    qual_args: dict[str, Any],
) -> None:
    lead_id = await _seed(session_factory, run_id)

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_qualification", qual_args)])

    deps = _make_deps(
        session_factory,
        search_client=_FakeSearch(docs),
        model=FunctionModel(respond),
    )

    outcome = await enrich_and_qualify(deps, lead_id)
    assert outcome.status is LeadStatus.DISQUALIFIED
    assert outcome.index_required is False
    assert outcome.skipped is False


async def test_enrich_and_qualify_no_evidence_marks_failed(
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    lead_id = await _seed(session_factory, run_id)
    deps = _make_deps(session_factory, search_client=_FakeSearch([]))

    outcome = await enrich_and_qualify(deps, lead_id)
    assert outcome.status is LeadStatus.FAILED
    assert outcome.index_required is False
    assert outcome.skipped is False
    assert outcome.agent_requests == 0

    async with session_scope(session_factory) as s:
        lead = await s.get(Lead, lead_id)
        assert lead is not None
        assert lead.status is LeadStatus.FAILED
        assert lead.attempt_count == 1
        assert len(lead.error_logs) == 1
        assert lead.error_logs[0]["error_type"] == "NoEvidence"
        assert lead.error_logs[0]["retryable"] is False


async def test_enrich_and_qualify_stale_skips_with_zero_external_calls(
    session_factory: Factory,
    run_id: uuid.UUID,
    docs: list[SourceDocument],
) -> None:
    lead_id = await _seed(session_factory, run_id)
    async with session_scope(session_factory) as s:
        await LeadRepository(s).mark_failed(
            lead_id,
            ErrorLogEntry(
                at=datetime(2026, 11, 15, 12, 0, tzinfo=UTC),
                stage="enrichment",
                error_type="ManualFail",
                message="stopped",
                retryable=False,
                attempt=0,
            ),
        )

    llm_calls = 0

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal llm_calls
        llm_calls += 1
        return ModelResponse(parts=[])

    search = _FakeSearch(docs)
    deps = _make_deps(
        session_factory, search_client=search, model=FunctionModel(respond)
    )

    outcome = await enrich_and_qualify(deps, lead_id)
    assert outcome.skipped is True
    assert outcome.status is None
    assert outcome.index_required is False
    assert outcome.agent_requests == 0
    assert search.calls == []
    assert llm_calls == 0


async def test_enrich_and_qualify_missing_lead_and_stale_on_write(
    session_factory: Factory,
    run_id: uuid.UUID,
    docs: list[SourceDocument],
    qual_args: dict[str, Any],
) -> None:
    deps_missing = _make_deps(session_factory, search_client=_FakeSearch(docs))
    with pytest.raises(LeadNotFoundError):
        await enrich_and_qualify(deps_missing, uuid.uuid4())

    lead_id = await _seed(session_factory, run_id)
    raced = False

    async def fail_during_search() -> None:
        nonlocal raced
        if raced:
            return
        raced = True
        async with session_scope(session_factory) as s:
            await LeadRepository(s).mark_failed(
                lead_id,
                ErrorLogEntry(
                    at=datetime(2026, 11, 15, 12, 0, tzinfo=UTC),
                    stage="enrichment",
                    error_type="Race",
                    message="concurrent cancel",
                    retryable=False,
                    attempt=1,
                ),
            )

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_qualification", qual_args)])

    deps_race = _make_deps(
        session_factory,
        search_client=_FakeSearch(docs, on_call=fail_during_search),
        model=FunctionModel(respond),
    )

    outcome = await enrich_and_qualify(deps_race, lead_id)
    assert outcome.skipped is True
    assert outcome.status is None
    assert outcome.index_required is False


async def test_enrich_and_qualify_dedupes_urls_across_queries(
    session_factory: Factory,
    run_id: uuid.UUID,
    qual_args: dict[str, Any],
) -> None:
    lead_id = await _seed(session_factory, run_id)
    about_doc = SourceDocument(
        url=HttpUrl("https://example.com/about"),
        title="About",
        text="We still process invoices by hand every week.",
        used_raw=False,
    )
    careers_doc = SourceDocument(
        url=HttpUrl("https://example.com/careers"),
        title="Careers",
        text="Hiring operations coordinators.",
        used_raw=False,
    )
    captured_prompts: list[str] = []
    high_score = {**qual_args, "ai_readiness_score": 8}

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        for msg in messages:
            for part in msg.parts:
                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                    captured_prompts.append(part.content)
        return ModelResponse(parts=[ToolCallPart("submit_qualification", high_score)])

    deps = _make_deps(
        session_factory,
        search_client=_FakeSearch([], batches=[[about_doc], [about_doc, careers_doc]]),
        model=FunctionModel(respond),
        pipeline=PipelineConfig(enrichment_queries_per_domain=2),
    )

    outcome = await enrich_and_qualify(deps, lead_id)
    assert outcome.status is LeadStatus.QUALIFIED
    assert len(captured_prompts) == 1
    assert captured_prompts[0].count("https://example.com/about") == 1
    assert '<document index="0"' in captured_prompts[0]
    assert '<document index="1"' in captured_prompts[0]
    assert '<document index="2"' not in captured_prompts[0]


async def test_enrich_and_qualify_concurrent_race_single_winner(
    session_factory: Factory,
    run_id: uuid.UUID,
    docs: list[SourceDocument],
    qual_args: dict[str, Any],
) -> None:
    lead_id = await _seed(session_factory, run_id)
    high_score = {**qual_args, "ai_readiness_score": 8}
    arrived = 0
    both_arrived = asyncio.Event()

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both_arrived.set()
        await asyncio.wait_for(both_arrived.wait(), timeout=5.0)
        return ModelResponse(parts=[ToolCallPart("submit_qualification", high_score)])

    deps = _make_deps(
        session_factory,
        search_client=_FakeSearch(docs),
        model=FunctionModel(respond),
    )

    outcomes = await asyncio.gather(
        enrich_and_qualify(deps, lead_id),
        enrich_and_qualify(deps, lead_id),
    )
    winners = [o for o in outcomes if not o.skipped]
    losers = [o for o in outcomes if o.skipped]

    assert len(winners) == 1
    assert winners[0].status is LeadStatus.QUALIFIED
    assert winners[0].index_required is True

    assert len(losers) == 1
    assert losers[0].status is None
    assert losers[0].index_required is False

    async with session_scope(session_factory) as s:
        lead = await s.get(Lead, lead_id)
        assert lead is not None
        assert lead.status is LeadStatus.QUALIFIED


_PUBLIC_IP = "93.184.216.34"


async def _public_resolver(host: str) -> list[str]:
    return [_PUBLIC_IP]


def _probe(handler: Callable[[httpx.Request], httpx.Response]) -> HostProbe:
    def wired(request: httpx.Request) -> httpx.Response:
        return on_the_wire(handler(request))

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(wired), follow_redirects=False
    )
    return HostProbe(client, timeout_s=5.0, resolver=_public_resolver)


async def _lead_row(session_factory: Factory, lead_id: uuid.UUID) -> Lead:
    async with session_scope(session_factory) as s:
        lead = await s.get(Lead, lead_id)
        assert lead is not None
        return lead


async def test_a_cross_domain_redirect_fails_the_lead_before_any_search(
    session_factory: Factory, run_id: uuid.UUID, docs: list[SourceDocument]
) -> None:
    """LG-013 I24: the identity check costs no Tavily and no LLM spend."""
    lead_id = await _seed(session_factory, run_id)
    search = _FakeSearch(docs)
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.host)
        return httpx.Response(
            302, headers={"Location": "https://northwestregisteredagent.com/"}
        )

    llm_calls = 0

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal llm_calls
        llm_calls += 1
        return ModelResponse(parts=[])

    deps = _make_deps(
        session_factory,
        search_client=search,
        model=FunctionModel(respond),
        host_probe=_probe(handler),
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.FAILED
    assert outcome.agent_requests == 0
    assert search.calls == []
    assert llm_calls == 0
    assert "northwestregisteredagent.com" not in requested
    lead = await _lead_row(session_factory, lead_id)
    assert lead.status is LeadStatus.FAILED
    assert lead.domain == "example.com"
    assert lead.error_logs[0]["error_type"] == "DomainRedirected"
    assert lead.error_logs[0]["message"] == "redirects to northwestregisteredagent.com"
    assert lead.error_logs[0]["retryable"] is False
    assert lead.error_logs[0]["stage"] == "enrichment"


async def test_a_parked_page_fails_the_lead_before_any_search(
    session_factory: Factory, run_id: uuid.UUID, docs: list[SourceDocument]
) -> None:
    lead_id = await _seed(session_factory, run_id)
    search = _FakeSearch(docs)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="<h1>This domain is for sale</h1><p>Related searches</p>"
        )

    deps = _make_deps(session_factory, search_client=search, host_probe=_probe(handler))

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.FAILED
    assert search.calls == []
    lead = await _lead_row(session_factory, lead_id)
    assert lead.error_logs[0]["error_type"] == "ParkedDomain"


async def test_an_unreachable_host_does_not_stop_enrichment(
    session_factory: Factory,
    run_id: uuid.UUID,
    docs: list[SourceDocument],
    qual_args: dict[str, Any],
) -> None:
    """Fail-open: a probe that cannot reach the host proves nothing."""
    lead_id = await _seed(session_factory, run_id)
    search = _FakeSearch(docs)
    high_score = {**qual_args, "ai_readiness_score": 8}

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_qualification", high_score)])

    deps = _make_deps(
        session_factory,
        search_client=search,
        model=FunctionModel(respond),
        host_probe=_probe(handler),
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    assert search.calls != []


async def test_an_ordinary_site_passes_the_probe(
    session_factory: Factory,
    run_id: uuid.UUID,
    docs: list[SourceDocument],
    qual_args: dict[str, Any],
) -> None:
    lead_id = await _seed(session_factory, run_id)
    search = _FakeSearch(docs)
    high_score = {**qual_args, "ai_readiness_score": 8}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<h1>Example Dental</h1>")

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_qualification", high_score)])

    deps = _make_deps(
        session_factory,
        search_client=search,
        model=FunctionModel(respond),
        host_probe=_probe(handler),
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED


async def test_host_probe_disabled_skips_the_probe(
    session_factory: Factory,
    run_id: uuid.UUID,
    docs: list[SourceDocument],
    qual_args: dict[str, Any],
) -> None:
    lead_id = await _seed(session_factory, run_id)
    search = _FakeSearch(docs)
    high_score = {**qual_args, "ai_readiness_score": 8}

    assert build_host_probe(PipelineConfig(host_probe=False)) is None

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_qualification", high_score)])

    deps = _make_deps(
        session_factory,
        search_client=search,
        model=FunctionModel(respond),
        pipeline=PipelineConfig(host_probe=False),
        host_probe=None,
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    assert deps.host_probe is None


async def test_company_name_legal_suffix_is_stripped_before_storing(
    session_factory: Factory,
    run_id: uuid.UUID,
    docs: list[SourceDocument],
    qual_args: dict[str, Any],
) -> None:
    """LG-013 R18 applies to v1 results too; stored rows are never rewritten."""
    lead_id = await _seed(session_factory, run_id)
    args = {**qual_args, "ai_readiness_score": 8, "company_name": "Example Dental LLC"}

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_qualification", args)])

    deps = _make_deps(
        session_factory,
        search_client=_FakeSearch(docs),
        model=FunctionModel(respond),
    )

    await enrich_and_qualify(deps, lead_id)

    lead = await _lead_row(session_factory, lead_id)
    assert lead.qualification is not None
    assert lead.qualification["company_name"] == "Example Dental"
