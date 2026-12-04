import asyncio
import uuid
from collections.abc import Callable, Sequence
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.models.test import TestModel
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from taskiq import InMemoryBroker

from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.prompts import load_prompt
from leadgen.agents.qualification import build_qualification_agent
from leadgen.clients.qdrant import LeadHit, LeadPointPayload, lead_point_id
from leadgen.clients.tavily import SearchResult
from leadgen.config.settings import Settings
from leadgen.config.telemetry import instrument_engine
from leadgen.domain.schemas import DiscoveryQuery, NormalizedDomain
from leadgen.services.deps import PipelineDeps
from leadgen.workers import lifecycle
from tests.support.infra import UnlimitedBudget, memory_redis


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
        return 1536

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [[0.0] * 1536 for _ in texts]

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


pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_worker_lifecycle_startup_and_shutdown(
    session_factory: async_sessionmaker[AsyncSession],
    worker_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = InMemoryBroker()
    broker.is_worker_process = True

    with pytest.raises(RuntimeError, match="not initialized"):
        lifecycle.get_pipeline(broker.state)

    fake_deps = PipelineDeps(
        redis=memory_redis(),
        budget=UnlimitedBudget(),
        settings=worker_settings,
        session_factory=session_factory,
        search_client=_NoopSearch(),
        embedder=_NoopEmbedder(),
        vector_store=_NoopVectorStore(),
        model=TestModel(),
        discovery_agent=build_discovery_agent(
            worker_settings.llm,
            load_prompt("discovery", worker_settings.qualification.prompt_version),
        ),
        qualification_agent=build_qualification_agent(
            worker_settings.llm,
            load_prompt("qualification", worker_settings.qualification.prompt_version),
        ),
        llm_semaphore=asyncio.Semaphore(1),
    )

    telemetry_calls: list[tuple[Settings, str]] = []
    engine_hooks: list[object] = []
    close_mock = AsyncMock()

    async def _fake_build(
        settings: Settings,
        *,
        on_engine: Callable[[AsyncEngine], None] | None = None,
    ) -> PipelineDeps:
        engine_hooks.append(on_engine)
        return fake_deps

    def _fake_configure(settings: Settings, *, process: str) -> None:
        telemetry_calls.append((settings, process))

    monkeypatch.setattr(lifecycle, "get_settings", lambda: worker_settings)
    monkeypatch.setattr(lifecycle, "configure_telemetry", _fake_configure)
    monkeypatch.setattr(lifecycle, "build_pipeline_deps", _fake_build)
    monkeypatch.setattr(lifecycle, "close_pipeline_deps", close_mock)

    lifecycle.register_lifecycle(broker)

    await broker.startup()
    assert telemetry_calls == [(worker_settings, "worker")]
    assert engine_hooks == [instrument_engine]
    assert lifecycle.get_pipeline(broker.state) is fake_deps

    await broker.shutdown()
    close_mock.assert_awaited_once_with(fake_deps)
