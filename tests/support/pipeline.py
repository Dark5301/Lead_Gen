"""In-memory stand-ins for the pipeline's upstream services."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import httpx
import pytest
from pydantic import HttpUrl
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq import InMemoryBroker
from taskiq.message import BrokerMessage

from leadgen import main as main_mod
from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.qualification import build_qualification_agent
from leadgen.clients.qdrant import LeadHit, LeadPointPayload, lead_point_id
from leadgen.clients.tavily import ExtractResult, SearchResult, SourceDocument
from leadgen.config.settings import Settings
from leadgen.domain.research import ExtractDepth, SearchDepth
from leadgen.domain.schemas import DiscoveryQuery, NormalizedDomain
from leadgen.services.budget import BudgetGuard
from leadgen.services.deps import (
    MeteredTavilyClient,
    PipelineDeps,
    Prober,
    Qualifier,
    QualifierV1,
    Researcher,
)
from tests.support.infra import UnlimitedBudget, memory_redis

SessionFactory = async_sessionmaker[AsyncSession]

EVIDENCE = "We still process invoices by hand in spreadsheets every week."


def document(url: str, text: str = EVIDENCE) -> SourceDocument:
    return SourceDocument(url=HttpUrl(url), title="Page", text=text, used_raw=False)


class StubSearch:
    """A Tavily client that finds nothing. Fakes override what they need."""

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        text = query.query if isinstance(query, DiscoveryQuery) else query
        return SearchResult(query=text, documents=[], response_time_s=0.0)

    async def map(
        self,
        url: str,
        *,
        max_depth: int,
        limit: int,
        select_domains: Sequence[str],
        exclude_paths: Sequence[str],
        timeout_s: float,
        allow_external: bool = False,
    ) -> list[str]:
        return []

    async def extract(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        depth: ExtractDepth = "basic",
    ) -> ExtractResult:
        return ExtractResult(documents=[], succeeded=0, failed=len(urls))

    async def aclose(self) -> None:
        return None


class FakeSearch(StubSearch):
    def __init__(self, documents: list[SourceDocument] | None = None) -> None:
        self.documents = documents if documents is not None else []
        self.calls = 0

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        self.calls += 1
        text = query.query if isinstance(query, DiscoveryQuery) else query
        return SearchResult(query=text, documents=self.documents, response_time_s=0.0)


class FakeSite(StubSearch):
    """
    Scripted answers for company research. ``pages`` maps a URL to its text for
    Extract; an exception given for a call is raised instead of an answer.
    ``calls`` keeps (call, what was asked) in order.
    """

    def __init__(
        self,
        *,
        mapped: Sequence[str] | Exception = (),
        pages: dict[str, str] | Exception | None = None,
        found: Sequence[SourceDocument] | Exception = (),
    ) -> None:
        self._mapped = mapped
        self._pages = {} if pages is None else pages
        self._found = found
        self.calls: list[tuple[str, Any]] = []

    def asked(self) -> list[str]:
        return [name for name, _ in self.calls]

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        self.calls.append(("search", (str(query), depth, raw, tuple(include_domains))))
        if isinstance(self._found, Exception):
            raise self._found
        return SearchResult(
            query=str(query), documents=list(self._found), response_time_s=0.0
        )

    async def map(
        self,
        url: str,
        *,
        max_depth: int,
        limit: int,
        select_domains: Sequence[str],
        exclude_paths: Sequence[str],
        timeout_s: float,
        allow_external: bool = False,
    ) -> list[str]:
        asked = {
            "url": url,
            "max_depth": max_depth,
            "limit": limit,
            "select_domains": tuple(select_domains),
            "exclude_paths": tuple(exclude_paths),
            "timeout_s": timeout_s,
            "allow_external": allow_external,
        }
        self.calls.append(("map", asked))
        if isinstance(self._mapped, Exception):
            raise self._mapped
        return list(self._mapped)

    async def extract(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        depth: ExtractDepth = "basic",
    ) -> ExtractResult:
        self.calls.append(("extract", list(urls)))
        if isinstance(self._pages, Exception):
            raise self._pages
        documents = [
            SourceDocument(
                url=HttpUrl(url), title="", text=self._pages[url], used_raw=True
            )
            for url in urls
            if url in self._pages
        ]
        return ExtractResult(
            documents=documents,
            succeeded=len(documents),
            failed=len(urls) - len(documents),
        )


class FakeEmbedder:
    def __init__(self, dimension: int = 64) -> None:
        self._dimension = dimension
        self.texts: list[str] = []

    @property
    def dimension(self) -> int:
        return self._dimension

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return [[0.1] * self._dimension for _ in texts]

    async def aclose(self) -> None:
        return None


class MemoryQdrant:
    """Collections shared by every store created from one instance."""

    def __init__(self) -> None:
        self.collections: dict[str, dict[uuid.UUID, LeadPointPayload]] = {}

    def store(self, name: str = "qualified_leads") -> MemoryStore:
        return MemoryStore(self, name)


class MemoryStore:
    def __init__(self, server: MemoryQdrant, name: str) -> None:
        self._server = server
        self._name = name

    @property
    def collection_name(self) -> str:
        return self._name

    async def collection_exists(self) -> bool:
        return self._name in self._server.collections

    async def ensure_collection(self) -> None:
        self._server.collections.setdefault(self._name, {})

    async def points_count(self) -> int:
        return len(self._server.collections[self._name])

    async def delete_collection(self) -> None:
        del self._server.collections[self._name]

    async def upsert_lead(
        self,
        *,
        domain: NormalizedDomain,
        vector: Sequence[float],
        payload: LeadPointPayload,
    ) -> uuid.UUID:
        point_id = lead_point_id(domain)
        self._server.collections[self._name][point_id] = payload
        return point_id

    async def delete_lead(self, domain: NormalizedDomain) -> None:
        points = self._server.collections.get(self._name, {})
        points.pop(lead_point_id(domain), None)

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


class QualifyModel:
    """A model that always submits the given qualification, and counts calls."""

    def __init__(self, args: dict[str, Any]) -> None:
        self._args = args
        self.calls = 0

    def build(self) -> Model:
        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.calls += 1
            return ModelResponse(
                parts=[ToolCallPart("submit_qualification", self._args)]
            )

        return FunctionModel(respond)


def forbidden_model() -> Model:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("the model must not be called")

    return FunctionModel(respond)


def make_deps(
    settings: Settings,
    session_factory: SessionFactory,
    *,
    search: StubSearch | None = None,
    embedder: FakeEmbedder | None = None,
    store: MemoryStore | None = None,
    model: Model | None = None,
    redis: Redis | None = None,
    budget: BudgetGuard | None = None,
    enricher: Any | None = None,
    verifier: Any | None = None,
    qualifier: Qualifier | None = None,
    host_probe: Prober | None = None,
    site_people_agent: Any | None = None,
    discovery_filter_agent: Any | None = None,
    researcher: Researcher | None = None,
) -> PipelineDeps:
    """With a real ``budget``, searches are counted as in production."""
    guard = budget or UnlimitedBudget()
    inner = search or FakeSearch()
    return PipelineDeps(
        settings=settings,
        session_factory=session_factory,
        search_client=MeteredTavilyClient(inner, guard),
        embedder=embedder or FakeEmbedder(),
        vector_store=store or MemoryQdrant().store(),
        model=model or forbidden_model(),
        discovery_agent=build_discovery_agent(settings.llm, "discovery prompt"),
        qualifier=qualifier
        or QualifierV1(build_qualification_agent(settings.llm, "qualification prompt")),
        llm_semaphore=asyncio.Semaphore(2),
        host_probe=host_probe,
        redis=redis or memory_redis(),
        budget=guard,
        contact_enricher=enricher,
        email_verifier=verifier,
        site_people_agent=site_people_agent,
        discovery_filter_agent=discovery_filter_agent,
        researcher=researcher,
        _closer=AsyncExitStack(),
    )


class RecordingBroker(InMemoryBroker):
    """Records kicks and runs nothing."""

    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self.sent: list[BrokerMessage] = []
        self.fail = fail

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def kick(self, message: BrokerMessage) -> None:
        if self.fail:
            raise RuntimeError("redis unavailable")
        self.sent.append(message)


@asynccontextmanager
async def api_client(
    monkeypatch: pytest.MonkeyPatch,
    deps: PipelineDeps,
    *,
    broker: RecordingBroker | None = None,
    api_key: str | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    """The real application around the given dependencies."""
    monkeypatch.setattr(
        main_mod, "configure_telemetry", lambda settings, *, process: None
    )
    monkeypatch.setattr(main_mod, "instrument_app", lambda app: None)
    live = broker or RecordingBroker()

    async def pipeline_factory(
        settings: Settings, *, on_engine: object = None
    ) -> PipelineDeps:
        return deps

    app = main_mod.create_app(
        deps.settings,
        pipeline_factory=pipeline_factory,
        broker_factory=lambda _: live,
    )
    headers = {} if api_key is None else {"X-API-Key": api_key}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers=headers,
        ) as client,
    ):
        yield client
