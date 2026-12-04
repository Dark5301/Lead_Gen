import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic_ai import Agent
from pydantic_ai.models import Model
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from leadgen.agents.deps import DiscoveryDeps, QualificationDeps
from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.models import build_chat_model
from leadgen.agents.prompts import load_prompt
from leadgen.agents.qualification import build_qualification_agent
from leadgen.clients.contacts import build_contact_clients
from leadgen.clients.embeddings import Embedder, build_embedder
from leadgen.clients.qdrant import (
    LeadHit,
    LeadPointPayload,
    build_vector_store,
)
from leadgen.clients.redis import build_redis_client
from leadgen.clients.tavily import SearchResult, build_tavily_client
from leadgen.config.settings import Settings
from leadgen.db.engine import build_engine, build_session_factory
from leadgen.domain.contacts import ContactVerificationStatus
from leadgen.domain.personas import PersonaSpec
from leadgen.domain.schemas import (
    CompanyQualification,
    ContactCandidate,
    DiscoveryPlan,
    DiscoveryQuery,
    NormalizedDomain,
)
from leadgen.services.budget import BudgetGuard
from leadgen.services.vector_admin import expected_provenance, verify_provenance
from leadgen.utils.domains import warm_psl


class SearchClient(Protocol):
    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult: ...

    async def aclose(self) -> None: ...


class VectorStore(Protocol):
    async def upsert_lead(
        self,
        *,
        domain: NormalizedDomain,
        vector: Sequence[float],
        payload: LeadPointPayload,
    ) -> uuid.UUID: ...

    async def search(
        self,
        vector: Sequence[float],
        *,
        limit: int,
        min_score: int | None = None,
    ) -> list[LeadHit]: ...

    async def aclose(self) -> None: ...


class ContactEnricher(Protocol):
    async def find_candidates(
        self,
        domain: NormalizedDomain,
        *,
        persona: PersonaSpec,
    ) -> list[ContactCandidate]: ...

    async def aclose(self) -> None: ...


class EmailVerifier(Protocol):
    async def verify(self, email: str) -> ContactVerificationStatus: ...

    async def aclose(self) -> None: ...


class MeteredSearchClient:
    """Counts every search against the daily Tavily budget."""

    def __init__(self, inner: SearchClient, budget: BudgetGuard) -> None:
        self._inner = inner
        self._budget = budget

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        # Counted before the call: a failed search may still be billed.
        await self._budget.record("tavily", 1)
        return await self._inner.search(query, include_domains=include_domains)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _safe_close(name: str, fn: Callable[[], Awaitable[Any]]) -> None:
    try:
        await fn()
    except Exception:
        logging.getLogger(__name__).exception("failed to close %s", name)


@dataclass(frozen=True, slots=True)
class PipelineDeps:
    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    search_client: SearchClient
    embedder: Embedder
    vector_store: VectorStore
    model: Model
    discovery_agent: Agent[DiscoveryDeps, DiscoveryPlan]
    qualification_agent: Agent[QualificationDeps, CompanyQualification]
    llm_semaphore: asyncio.Semaphore
    redis: Redis
    budget: BudgetGuard
    contact_enricher: ContactEnricher | None = None
    email_verifier: EmailVerifier | None = None
    _closer: AsyncExitStack = field(default_factory=AsyncExitStack, repr=False)


async def build_pipeline_deps(
    settings: Settings, *, on_engine: Callable[[AsyncEngine], None] | None = None
) -> PipelineDeps:
    warm_psl()

    discovery_prompt = load_prompt("discovery", settings.qualification.prompt_version)
    qualification_prompt = load_prompt(
        "qualification", settings.qualification.prompt_version
    )

    async with AsyncExitStack() as stack:
        engine = build_engine(
            settings.postgres, application_name=settings.app.service_name
        )
        stack.push_async_callback(_safe_close, "engine", engine.dispose)

        if on_engine is not None:
            on_engine(engine)

        session_factory = build_session_factory(engine)

        redis = build_redis_client(settings.redis)
        stack.push_async_callback(_safe_close, "redis", redis.aclose)
        budget = BudgetGuard(redis, settings.budget)

        search_client = MeteredSearchClient(
            build_tavily_client(settings.tavily), budget
        )
        stack.push_async_callback(_safe_close, "search_client", search_client.aclose)
        embedder = build_embedder(settings.embedding)
        stack.push_async_callback(_safe_close, "embedder", embedder.aclose)
        vector_store = build_vector_store(settings.qdrant, settings.embedding.dimension)
        stack.push_async_callback(_safe_close, "vector_store", vector_store.aclose)

        contact_enricher: ContactEnricher | None = None
        email_verifier: EmailVerifier | None = None
        contact_clients = build_contact_clients(settings.contacts)
        if contact_clients is not None:
            contact_enricher = contact_clients.enricher
            stack.push_async_callback(
                _safe_close, "contact_enricher", contact_enricher.aclose
            )
            if contact_clients.verifier is not None:
                email_verifier = contact_clients.verifier
                stack.push_async_callback(
                    _safe_close, "email_verifier", email_verifier.aclose
                )

        await vector_store.ensure_collection()
        await verify_provenance(
            session_factory, vector_store, expected_provenance(settings)
        )

        model = build_chat_model(settings.llm)
        discovery_agent = build_discovery_agent(settings.llm, discovery_prompt)
        qualification_agent = build_qualification_agent(
            settings.llm, qualification_prompt
        )
        llm_semaphore = asyncio.Semaphore(settings.llm.max_concurrency)

        closer = stack.pop_all()

        return PipelineDeps(
            settings=settings,
            session_factory=session_factory,
            search_client=search_client,
            embedder=embedder,
            vector_store=vector_store,
            model=model,
            discovery_agent=discovery_agent,
            qualification_agent=qualification_agent,
            llm_semaphore=llm_semaphore,
            redis=redis,
            budget=budget,
            contact_enricher=contact_enricher,
            email_verifier=email_verifier,
            _closer=closer,
        )


async def close_pipeline_deps(deps: PipelineDeps) -> None:
    await deps._closer.aclose()
