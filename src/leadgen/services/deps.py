import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Protocol, assert_never

from pydantic_ai import Agent
from pydantic_ai.models import Model
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from leadgen.agents.deps import DiscoveryDeps, QualificationDeps
from leadgen.agents.discovery import DISCOVERY_PROMPT_VERSION, build_discovery_agent
from leadgen.agents.discovery_filter import (
    DISCOVERY_FILTER_PROMPT_VERSION,
    DiscoveryFilterDeps,
    build_discovery_filter_agent,
)
from leadgen.agents.fact_check import (
    FACT_CHECK_PROMPT_VERSION,
    build_fact_check_agent,
)
from leadgen.agents.models import build_chat_model
from leadgen.agents.prompts import load_prompt
from leadgen.agents.qualification import (
    build_qualification_agent,
    build_qualification_agent_v2,
    build_qualification_agent_v3,
    build_qualification_agent_v5,
)
from leadgen.agents.research import RESEARCH_PROMPT_VERSION, build_research_agent
from leadgen.agents.site_people import (
    SITE_PEOPLE_PROMPT_VERSION,
    SitePeopleDeps,
    build_site_people_agent,
)
from leadgen.clients.contacts import CandidateSearch, build_contact_clients
from leadgen.clients.embeddings import Embedder, build_embedder
from leadgen.clients.probe import ProbeResult, build_host_probe
from leadgen.clients.qdrant import (
    LeadHit,
    LeadPointPayload,
    build_vector_store,
)
from leadgen.clients.redis import build_redis_client
from leadgen.clients.tavily import (
    ExtractResult,
    MappedUrls,
    SearchResult,
    build_tavily_client,
)
from leadgen.config.settings import Settings, research_llm
from leadgen.db.engine import build_engine, build_session_factory
from leadgen.domain.contacts import ContactVerificationStatus
from leadgen.domain.personas import PersonaSpec
from leadgen.domain.research import (
    ExtractDepth,
    SearchDepth,
    billed,
    extract_credits,
    map_credits,
    search_credits,
)
from leadgen.domain.research_schemas import FactChecks, ResearchTurn
from leadgen.domain.schemas import (
    CompanyQualification,
    CompanyQualificationV2Output,
    CompanyQualificationV3Output,
    CompanyQualificationV5Output,
    DiscoveryFilterOutput,
    DiscoveryPlan,
    DiscoveryQuery,
    NormalizedDomain,
    SitePeopleOutput,
)
from leadgen.services.balances import BalanceReader, BalanceService
from leadgen.services.budget import BudgetGuard
from leadgen.services.robots import RobotsGate
from leadgen.services.vector_admin import expected_provenance, verify_provenance
from leadgen.utils.domains import warm_psl


class SearchClient(Protocol):
    """Everything the pipeline asks of Tavily."""

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult: ...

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
    ) -> list[str]: ...

    async def extract(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        depth: ExtractDepth = "basic",
    ) -> ExtractResult: ...

    async def aclose(self) -> None: ...


class Prober(Protocol):
    async def probe(self, domain: NormalizedDomain) -> ProbeResult: ...

    async def aclose(self) -> None: ...


class PageVisitor(Protocol):
    async def visit(self, url: str, domain: NormalizedDomain) -> ProbeResult: ...


class VectorStore(Protocol):
    async def upsert_lead(
        self,
        *,
        domain: NormalizedDomain,
        vector: Sequence[float],
        payload: LeadPointPayload,
    ) -> uuid.UUID: ...

    async def delete_lead(self, domain: NormalizedDomain) -> None: ...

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
    ) -> CandidateSearch: ...

    async def aclose(self) -> None: ...


class EmailVerifier(Protocol):
    async def verify(self, email: str) -> ContactVerificationStatus: ...

    async def aclose(self) -> None: ...


def billed_map(urls: Sequence[str]) -> int:
    reported = urls.credits if isinstance(urls, MappedUrls) else None
    return billed(map_credits(len(urls)), reported)


def billed_extract(result: ExtractResult) -> int:
    return billed(extract_credits(result.succeeded), result.credits)


class MeteredTavilyClient:
    """
    Counts the Tavily credits of every call against the daily budget (LG-016).

    A search is counted before the call, because a failed one may still be
    billed. Map and Extract are billed by result, so they are counted after. When
    Tavily reports more than our rule, its figure counts (LG-020).
    """

    def __init__(self, inner: SearchClient, budget: BudgetGuard) -> None:
        self._inner = inner
        self._budget = budget

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        rule = search_credits(depth)
        await self._budget.record("tavily", rule)
        result = await self._inner.search(
            query, depth=depth, raw=raw, include_domains=include_domains
        )
        if (more := billed(rule, result.credits) - rule) > 0:
            await self._budget.record("tavily", more)
        return result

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
        urls = await self._inner.map(
            url,
            max_depth=max_depth,
            limit=limit,
            select_domains=select_domains,
            exclude_paths=exclude_paths,
            timeout_s=timeout_s,
            allow_external=allow_external,
        )
        await self._budget.record("tavily", billed_map(urls))
        return urls

    async def extract(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        depth: ExtractDepth = "basic",
    ) -> ExtractResult:
        result = await self._inner.extract(urls, timeout_s=timeout_s, depth=depth)
        await self._budget.record("tavily", billed_extract(result))
        return result

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _safe_close(name: str, fn: Callable[[], Awaitable[Any]]) -> None:
    try:
        await fn()
    except Exception:
        logging.getLogger(__name__).exception("failed to close %s", name)


@dataclass(frozen=True, slots=True)
class QualifierV1:
    agent: Agent[QualificationDeps, CompanyQualification]


@dataclass(frozen=True, slots=True)
class QualifierV2:
    agent: Agent[QualificationDeps, CompanyQualificationV2Output]


@dataclass(frozen=True, slots=True)
class QualifierV3:
    agent: Agent[QualificationDeps, CompanyQualificationV3Output]


@dataclass(frozen=True, slots=True)
class QualifierV5:
    agent: Agent[QualificationDeps, CompanyQualificationV5Output]


@dataclass(frozen=True, slots=True)
class Researcher:
    """What ``research.mode=agent`` needs on top of the rest (LG-020)."""

    agent: Agent[None, ResearchTurn]
    # Maybe another model than the one that scores: research.model.
    model: Model
    # The fact check runs on llm.model.
    checker: Agent[None, FactChecks]
    robots: RobotsGate
    # Whether the company's site still serves a page (LG-020-F4).
    pages: PageVisitor


type Qualifier = QualifierV1 | QualifierV2 | QualifierV3 | QualifierV5


@dataclass(frozen=True, slots=True)
class PipelineDeps:
    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    search_client: SearchClient
    embedder: Embedder
    vector_store: VectorStore
    model: Model
    discovery_agent: Agent[DiscoveryDeps, DiscoveryPlan]
    qualifier: Qualifier
    llm_semaphore: asyncio.Semaphore
    redis: Redis
    budget: BudgetGuard
    host_probe: Prober | None = None
    contact_enricher: ContactEnricher | None = None
    email_verifier: EmailVerifier | None = None
    # None skips the people step of the website contacts (LG-015 B4).
    site_people_agent: Agent[SitePeopleDeps, SitePeopleOutput] | None = None
    # None skips the filter of new search results (LG-017-F1).
    discovery_filter_agent: Agent[DiscoveryFilterDeps, DiscoveryFilterOutput] | None = (
        None
    )
    # Set in agent mode only (LG-020).
    researcher: Researcher | None = None
    # How to ask Tavily and Hunter what is left this month (LG-020).
    balance_readers: Mapping[BalanceService, BalanceReader] = field(
        default_factory=dict
    )
    _closer: AsyncExitStack = field(default_factory=AsyncExitStack, repr=False)


async def build_pipeline_deps(
    settings: Settings,
    *,
    on_engine: Callable[[AsyncEngine], None] | None = None,
    prepare_store: bool = True,
) -> PipelineDeps:
    """
    Build every client and agent once per process.

    ``prepare_store=False`` skips creating the Qdrant collection and recording
    its provenance. Only ``leadgen eval`` uses it: that command must write
    nothing, and it never reads or writes the vector store.
    """
    warm_psl()

    discovery_prompt = load_prompt("discovery", DISCOVERY_PROMPT_VERSION)
    qualification_prompt = load_prompt(
        "qualification", settings.qualification.prompt_version
    )
    site_people_prompt = load_prompt("site_people", SITE_PEOPLE_PROMPT_VERSION)
    discovery_filter_prompt = load_prompt(
        "discovery_filter", DISCOVERY_FILTER_PROMPT_VERSION
    )

    # Before any client is opened, like the others, but only when they are used.
    agent_prompts = (
        (
            load_prompt("research", RESEARCH_PROMPT_VERSION),
            load_prompt("fact_check", FACT_CHECK_PROMPT_VERSION),
        )
        if settings.research.mode == "agent"
        else None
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

        tavily = build_tavily_client(settings.tavily)
        search_client = MeteredTavilyClient(tavily, budget)
        balance_readers: dict[BalanceService, BalanceReader] = {
            "tavily": tavily.credits_left
        }
        stack.push_async_callback(_safe_close, "search_client", search_client.aclose)
        embedder = build_embedder(settings.embedding)
        stack.push_async_callback(_safe_close, "embedder", embedder.aclose)
        vector_store = build_vector_store(settings.qdrant, settings.embedding.dimension)
        stack.push_async_callback(_safe_close, "vector_store", vector_store.aclose)

        host_probe = build_host_probe(
            settings.pipeline,
            max_body_bytes=settings.research.probe_body_max_bytes,
        )
        if host_probe is not None:
            stack.push_async_callback(_safe_close, "host_probe", host_probe.aclose)

        contact_enricher: ContactEnricher | None = None
        email_verifier: EmailVerifier | None = None
        contact_clients = build_contact_clients(settings.contacts)
        if contact_clients is not None:
            contact_enricher = contact_clients.enricher
            balance_readers["hunter"] = contact_clients.enricher.credits_left
            stack.push_async_callback(
                _safe_close, "contact_enricher", contact_enricher.aclose
            )
            if contact_clients.verifier is not None:
                email_verifier = contact_clients.verifier
                stack.push_async_callback(
                    _safe_close, "email_verifier", email_verifier.aclose
                )

        if prepare_store:
            await vector_store.ensure_collection()
            await verify_provenance(
                session_factory, vector_store, expected_provenance(settings)
            )

        model = build_chat_model(settings.llm)
        discovery_agent = build_discovery_agent(settings.llm, discovery_prompt)
        qualifier: Qualifier
        match settings.qualification.prompt_version:
            case "v1":
                qualifier = QualifierV1(
                    build_qualification_agent(settings.llm, qualification_prompt)
                )
            case "v2":
                qualifier = QualifierV2(
                    build_qualification_agent_v2(settings.llm, qualification_prompt)
                )
            case "v3" | "v4":
                qualifier = QualifierV3(
                    build_qualification_agent_v3(settings.llm, qualification_prompt)
                )
            case "v5":
                qualifier = QualifierV5(
                    build_qualification_agent_v5(settings.llm, qualification_prompt)
                )
            case unreachable:
                assert_never(unreachable)
        site_people_agent = build_site_people_agent(settings.llm, site_people_prompt)
        discovery_filter_agent = build_discovery_filter_agent(
            settings.llm, discovery_filter_prompt
        )
        llm_semaphore = asyncio.Semaphore(settings.llm.max_concurrency)
        researcher: Researcher | None = None
        # Settings refuse agent mode without the probe.
        if agent_prompts is not None and host_probe is not None:
            research_prompt, fact_check_prompt = agent_prompts
            research_cfg = research_llm(settings)
            researcher = Researcher(
                agent=build_research_agent(research_cfg, research_prompt),
                model=(
                    model
                    if research_cfg == settings.llm
                    else build_chat_model(research_cfg)
                ),
                checker=build_fact_check_agent(settings.llm, fact_check_prompt),
                robots=RobotsGate(host_probe),
                pages=host_probe,
            )

        closer = stack.pop_all()

        return PipelineDeps(
            settings=settings,
            session_factory=session_factory,
            search_client=search_client,
            embedder=embedder,
            vector_store=vector_store,
            model=model,
            discovery_agent=discovery_agent,
            qualifier=qualifier,
            host_probe=host_probe,
            llm_semaphore=llm_semaphore,
            redis=redis,
            budget=budget,
            contact_enricher=contact_enricher,
            email_verifier=email_verifier,
            site_people_agent=site_people_agent,
            discovery_filter_agent=discovery_filter_agent,
            researcher=researcher,
            _closer=closer,
        )


async def close_pipeline_deps(deps: PipelineDeps) -> None:
    await deps._closer.aclose()
