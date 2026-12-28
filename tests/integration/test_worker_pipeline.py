import asyncio
import uuid
from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import HttpUrl
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq import BrokerMessage, InMemoryBroker
from taskiq.kicker import AsyncKicker

from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.prompts import load_prompt
from leadgen.agents.qualification import build_qualification_agent
from leadgen.clients.embeddings import Embedder
from leadgen.clients.qdrant import LeadHit, LeadPointPayload, lead_point_id
from leadgen.clients.tavily import SearchResult, SourceDocument
from leadgen.config.settings import Settings
from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.research import SearchDepth
from leadgen.domain.schemas import DiscoveryQuery, NormalizedDomain, SeedRunRequest
from leadgen.services.deps import PipelineDeps, QualifierV1, SearchClient, VectorStore
from leadgen.workers.kick import kick_discovery
from leadgen.workers.names import TASK_INDEX, TASK_QUALIFY
from tests.support.infra import UnlimitedBudget, memory_redis
from tests.support.pipeline import StubSearch

pytestmark = pytest.mark.asyncio(loop_scope="session")


class _FlakySearch(StubSearch):
    def __init__(self, fail_times: int = 0, retryable: bool = True) -> None:
        self._remaining_failures = fail_times
        self._retryable = retryable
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
        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            raise UpstreamError(
                service="tavily",
                retryable=self._retryable,
                status_code=503 if self._retryable else 400,
                error_type="SearchError",
            )
        q_text = query.query if isinstance(query, DiscoveryQuery) else query
        return SearchResult(
            query=q_text,
            documents=[
                SourceDocument(
                    url=HttpUrl("https://acme.com/about"),
                    title="About Acme",
                    text=(
                        "We still process invoices by hand in spreadsheets every week."
                    ),
                    used_raw=False,
                )
            ],
            response_time_s=0.05,
        )

    async def aclose(self) -> None:
        return None


class _FakeEmbedder:
    @property
    def dimension(self) -> int:
        return 1536

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [[0.1] * 1536 for _ in texts]

    async def aclose(self) -> None:
        return None


class _FakeVectorStore:
    def __init__(self, fail_upsert: Exception | None = None) -> None:
        self.fail_upsert = fail_upsert
        self.upserted: dict[NormalizedDomain, LeadPointPayload] = {}

    async def upsert_lead(
        self,
        *,
        domain: NormalizedDomain,
        vector: Sequence[float],
        payload: LeadPointPayload,
    ) -> uuid.UUID:
        if self.fail_upsert is not None:
            raise self.fail_upsert
        self.upserted[domain] = payload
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


def _qualify_model(qual_args: dict[str, Any]) -> Model:
    high_score = {**qual_args, "ai_readiness_score": 8}

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_qualification", high_score)])

    return FunctionModel(respond)


def _deps(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    qual_args: dict[str, Any],
    *,
    search_client: SearchClient | None = None,
    embedder: Embedder | None = None,
    vector_store: VectorStore | None = None,
) -> PipelineDeps:
    return PipelineDeps(
        redis=memory_redis(),
        budget=UnlimitedBudget(),
        settings=settings,
        session_factory=session_factory,
        search_client=search_client or _FlakySearch(),
        embedder=embedder or _FakeEmbedder(),
        vector_store=vector_store or _FakeVectorStore(),
        model=_qualify_model(qual_args),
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
        llm_semaphore=asyncio.Semaphore(2),
    )


async def test_pipeline_end_to_end_seed_run(
    session_factory: async_sessionmaker[AsyncSession],
    worker_settings: Settings,
    worker_broker: InMemoryBroker,
    qual_args: dict[str, Any],
) -> None:
    store = _FakeVectorStore()
    worker_broker.state.pipeline = _deps(
        session_factory,
        worker_settings,
        qual_args,
        vector_store=store,
    )

    async with session_scope(session_factory) as session:
        run = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["acme.com"])
        )
        run_id = run.id

    await kick_discovery(worker_broker, run_id)

    async with session_scope(session_factory) as session:
        loaded_run = await RunRepository(session).get(run_id)
        assert loaded_run is not None
        assert loaded_run.status == RunStatus.COMPLETED
        counts = await RunRepository(session).lead_counts(run_id)
        assert counts.indexed == 1

    assert "acme.com" in store.upserted


async def test_pipeline_retries_retryable_error_then_succeeds(
    session_factory: async_sessionmaker[AsyncSession],
    worker_settings: Settings,
    worker_broker: InMemoryBroker,
    qual_args: dict[str, Any],
) -> None:
    search = _FlakySearch(
        fail_times=1,
        retryable=True,
    )
    worker_broker.state.pipeline = _deps(
        session_factory,
        worker_settings,
        qual_args,
        search_client=search,
    )

    async with session_scope(session_factory) as session:
        run = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["retry-acme.com"])
        )
        inserted = await LeadRepository(session).insert_discovered(
            ["retry-acme.com"],
            run_id=run.id,
        )
        lead_id = inserted["retry-acme.com"]

    await AsyncKicker[Any, Any](
        TASK_QUALIFY,
        broker=worker_broker,
        labels={},
    ).kiq(str(lead_id))

    async with session_scope(session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])
        assert len(leads) == 1
        assert leads[0].status == LeadStatus.INDEXED
        assert len(leads[0].error_logs) == 1
        assert leads[0].error_logs[0]["retryable"] is True
    # Map finds nothing here, so each attempt runs the one fallback search.
    assert search.calls == 2


async def test_pipeline_terminal_error_marks_lead_failed_without_retry(
    session_factory: async_sessionmaker[AsyncSession],
    worker_settings: Settings,
    worker_broker: InMemoryBroker,
    qual_args: dict[str, Any],
) -> None:
    search = _FlakySearch(fail_times=5, retryable=False)
    worker_broker.state.pipeline = _deps(
        session_factory,
        worker_settings,
        qual_args,
        search_client=search,
    )

    async with session_scope(session_factory) as session:
        run = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["fail-acme.com"])
        )
        inserted = await LeadRepository(session).insert_discovered(
            ["fail-acme.com"],
            run_id=run.id,
        )
        lead_id = inserted["fail-acme.com"]

    await AsyncKicker[Any, Any](
        TASK_QUALIFY,
        broker=worker_broker,
        labels={},
    ).kiq(str(lead_id))

    async with session_scope(session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])
        assert len(leads) == 1
        assert leads[0].status == LeadStatus.FAILED
        assert len(leads[0].error_logs) == 1
        assert leads[0].error_logs[0]["retryable"] is False
    assert search.calls == 1


async def test_indexing_failure_never_fails_lead(
    session_factory: async_sessionmaker[AsyncSession],
    worker_settings: Settings,
    worker_broker: InMemoryBroker,
    qual_args: dict[str, Any],
) -> None:
    store = _FakeVectorStore(
        fail_upsert=UpstreamError(
            service="qdrant",
            retryable=False,
            status_code=400,
            error_type="BadRequest",
        )
    )
    worker_broker.state.pipeline = _deps(
        session_factory,
        worker_settings,
        qual_args,
        vector_store=store,
    )

    async with session_scope(session_factory) as session:
        run = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["index-fail.com"])
        )
        inserted = await LeadRepository(session).insert_discovered(
            ["index-fail.com"],
            run_id=run.id,
        )
        lead_id = inserted["index-fail.com"]

    await AsyncKicker[Any, Any](
        TASK_QUALIFY,
        broker=worker_broker,
        labels={},
    ).kiq(str(lead_id))

    async with session_scope(session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])
        assert len(leads) == 1
        assert leads[0].status == LeadStatus.QUALIFIED
        assert len(leads[0].error_logs) == 1
        assert leads[0].error_logs[0]["stage"] == "indexing"


async def test_invalid_uuid_payload_is_ignored(
    session_factory: async_sessionmaker[AsyncSession],
    worker_settings: Settings,
    worker_broker: InMemoryBroker,
    qual_args: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    worker_broker.state.pipeline = _deps(session_factory, worker_settings, qual_args)
    await AsyncKicker[Any, Any](
        TASK_INDEX,
        broker=worker_broker,
        labels={},
    ).kiq("not-a-uuid")
    assert "invalid lead_id payload" in caplog.text


async def test_pipeline_retry_exhaustion_marks_lead_failed(
    session_factory: async_sessionmaker[AsyncSession],
    worker_settings: Settings,
    worker_broker: InMemoryBroker,
    qual_args: dict[str, Any],
) -> None:
    max_retries = worker_settings.worker.max_retries
    search = _FlakySearch(fail_times=10_000, retryable=True)
    worker_broker.state.pipeline = _deps(
        session_factory,
        worker_settings,
        qual_args,
        search_client=search,
    )

    async with session_scope(session_factory) as session:
        run = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["exhaust-acme.com"])
        )
        inserted = await LeadRepository(session).insert_discovered(
            ["exhaust-acme.com"],
            run_id=run.id,
        )
        lead_id = inserted["exhaust-acme.com"]

    await AsyncKicker[Any, Any](
        TASK_QUALIFY,
        broker=worker_broker,
        labels={},
    ).kiq(str(lead_id))

    async with session_scope(session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])
        assert len(leads) == 1
        lead = leads[0]
        assert lead.status == LeadStatus.FAILED
        logs = lead.error_logs
        assert len(logs) == max_retries
        assert all(entry["retryable"] is True for entry in logs[:-1])
        assert logs[-1]["retryable"] is False


async def test_discovery_terminal_failure_fails_run_without_qualify_kicks(
    session_factory: async_sessionmaker[AsyncSession],
    worker_settings: Settings,
    worker_broker: InMemoryBroker,
    qual_args: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_broker.state.pipeline = _deps(session_factory, worker_settings, qual_args)

    async def _boom(*args: Any, **kwargs: Any) -> None:
        raise UpstreamError(
            service="tavily",
            retryable=False,
            status_code=400,
            error_type="BadRequest",
        )

    monkeypatch.setattr("leadgen.workers.tasks.discovery.discover_run", _boom)

    kicked: list[str] = []
    orig_kick = worker_broker.kick

    async def _recording_kick(message: BrokerMessage) -> None:
        kicked.append(message.task_name)
        await orig_kick(message)

    monkeypatch.setattr(worker_broker, "kick", _recording_kick)

    async with session_scope(session_factory) as session:
        run = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["disc-fail.com"])
        )
        run_id = run.id

    await kick_discovery(worker_broker, run_id)

    async with session_scope(session_factory) as session:
        loaded = await RunRepository(session).get(run_id)
        assert loaded is not None
        assert loaded.status == RunStatus.FAILED
        assert loaded.error is not None
        assert loaded.error["stage"] == "discovery"
    assert TASK_QUALIFY not in kicked
