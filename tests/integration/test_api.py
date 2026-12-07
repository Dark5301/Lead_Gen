import asyncio
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from pydantic_ai.models.test import TestModel
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from taskiq import InMemoryBroker, ScheduledTask, TaskiqMessage, TaskiqResult
from taskiq.message import BrokerMessage
from taskiq_redis import ListRedisScheduleSource

from leadgen import main as main_mod
from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.qualification import build_qualification_agent
from leadgen.clients.qdrant import LeadPointPayload, lead_point_id
from leadgen.clients.tavily import SearchResult
from leadgen.config.settings import Settings, WorkerConfig
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import (
    CompanyQualification,
    DiscoveryQuery,
    NormalizedDomain,
)
from leadgen.services.deps import PipelineDeps, QualifierV1
from leadgen.workers.broker import build_broker, register_tasks
from leadgen.workers.middleware import (
    ClassifiedRetryMiddleware,
    TaskLabelsMiddleware,
    TraceContextMiddleware,
)
from leadgen.workers.names import DISCOVER_TIMEOUT_S, TASK_DISCOVER
from tests.support.infra import UnlimitedBudget, memory_redis

pytestmark = pytest.mark.asyncio(loop_scope="session")

type Factory = async_sessionmaker[AsyncSession]

_KEY = "k" * 32
_WRONG_KEY = "w" * 32
_QUAL = CompanyQualification(
    company_name="Acme",
    estimated_tech_maturity="Modern",
    ai_readiness_score=8,
    needs_automation=True,
    pain_points_detected=["Manual invoicing"],
    source_quotes=["We still invoice by hand."],
    personalized_pitch_angle="Automate the invoicing workflow.",
    reasoning="Manual processes are visible on the website.",
)
_SEED_BODY: dict[str, Any] = {
    "mode": "seed",
    "seed_domains": ["acme.com", "globex.com"],
}


# --------------------------------------------------------------------------
# Fakes and builders
# --------------------------------------------------------------------------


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


@dataclass(frozen=True)
class _Hit:
    lead_id: uuid.UUID


class _FakeVectorStore:
    def __init__(self) -> None:
        self.hits: list[_Hit] = []
        self.error: UpstreamError | None = None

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
    ) -> list[Any]:
        if self.error is not None:
            raise self.error
        return list(self.hits)

    async def aclose(self) -> None:
        return None


class _TestBroker(InMemoryBroker):
    # InMemoryBroker acts as its own worker on startup and would run the real
    # worker startup hook. The API tests skip startup and shutdown entirely.
    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None


class _RecordingBroker(_TestBroker):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[BrokerMessage] = []

    async def kick(self, message: BrokerMessage) -> None:
        self.sent.append(message)


class _FailingBroker(_TestBroker):
    async def kick(self, message: BrokerMessage) -> None:
        raise RuntimeError("redis unavailable")


def _wire[B: InMemoryBroker](broker: B, settings: Settings) -> B:
    broker.with_middlewares(
        TaskLabelsMiddleware(),
        TraceContextMiddleware(),
        ClassifiedRetryMiddleware(settings.worker),
    )
    return broker


def _settings(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "postgres": {"dsn": "postgresql+asyncpg://user:pass@localhost:5432/leadgen"},
        "redis": {"url": "redis://localhost:6379/0"},
        "tavily": {"api_key": "tvly-test"},
        "llm": {"api_key": "sk-test"},
        "embedding": {"api_key": "sk-test"},
        "qdrant": {"url": "http://localhost:6333", "api_key": "qdrant-test"},
    }
    data.update(overrides)
    return Settings(_env_file=None, **data)


def _production_settings() -> Settings:
    return _settings(
        app={"environment": "production"},
        api={"api_key": _KEY},
        telemetry={"logfire_token": "lf-test-token"},
    )


def _make_deps(
    settings: Settings, factory: Factory, vector_store: _FakeVectorStore
) -> PipelineDeps:
    return PipelineDeps(
        redis=memory_redis(),
        budget=UnlimitedBudget(),
        settings=settings,
        session_factory=factory,
        search_client=_NoopSearch(),
        embedder=_NoopEmbedder(),
        vector_store=vector_store,
        model=TestModel(),
        discovery_agent=build_discovery_agent(settings.llm, "discovery prompt"),
        qualifier=QualifierV1(
            build_qualification_agent(settings.llm, "qualification prompt")
        ),
        llm_semaphore=asyncio.Semaphore(1),
    )


@pytest.fixture(autouse=True)
def _no_real_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        main_mod, "configure_telemetry", lambda settings, *, process: None
    )
    monkeypatch.setattr(main_mod, "instrument_app", lambda app: None)


@asynccontextmanager
async def _api(
    settings: Settings,
    factory: Factory,
    *,
    broker: InMemoryBroker | None = None,
    vector_store: _FakeVectorStore | None = None,
    raise_app_exceptions: bool = True,
) -> AsyncIterator[httpx.AsyncClient]:
    deps = _make_deps(settings, factory, vector_store or _FakeVectorStore())
    live_broker = _wire(broker or _RecordingBroker(), settings)

    async def pipeline_factory(
        resolved: Settings,
        *,
        on_engine: Callable[[AsyncEngine], None] | None = None,
    ) -> PipelineDeps:
        return deps

    app = main_mod.create_app(
        settings,
        pipeline_factory=pipeline_factory,
        broker_factory=lambda _: live_broker,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(
            app=app, raise_app_exceptions=raise_app_exceptions
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            yield client


# --------------------------------------------------------------------------
# Database helpers
# --------------------------------------------------------------------------


async def _add_lead(
    factory: Factory,
    *,
    domain: str,
    status: LeadStatus = LeadStatus.DISCOVERED,
    score: int | None = None,
    created_at: datetime | None = None,
    run_id: uuid.UUID | None = None,
    error_logs: list[dict[str, Any]] | None = None,
) -> uuid.UUID:
    lead = Lead(domain=domain, status=status, run_id=run_id)
    if created_at is not None:
        lead.created_at = created_at
    if status in (LeadStatus.QUALIFIED, LeadStatus.DISQUALIFIED, LeadStatus.INDEXED):
        lead.qualification = _QUAL.model_dump(mode="json")
        lead.ai_readiness_score = 8 if score is None else score
        lead.prompt_version = "v1"
        lead.model_name = "openai:gpt-4o-mini"
        lead.context_sha256 = "a" * 64
    if status == LeadStatus.INDEXED:
        lead.qdrant_point_id = uuid.uuid4()
        lead.indexed_at = datetime.now(UTC)
    if error_logs is not None:
        lead.error_logs = error_logs
    async with session_scope(factory) as session:
        session.add(lead)
        await session.flush()
        return lead.id


async def _run_statuses(factory: Factory) -> list[RunStatus]:
    async with session_scope(factory) as session:
        return list((await session.scalars(select(Run.status))).all())


class _FailingScope:
    async def __aenter__(self) -> AsyncSession:
        raise RuntimeError("database unavailable")

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class _HangingScope:
    async def __aenter__(self) -> AsyncSession:
        await asyncio.sleep(3600)
        raise AssertionError("scope should have timed out")

    async def __aexit__(self, *exc_info: object) -> None:
        return None


async def _run_count(factory: Factory) -> int:
    async with session_scope(factory) as session:
        return (await session.scalar(select(func.count()).select_from(Run))) or 0


# --------------------------------------------------------------------------
# 1-3. POST /v1/runs
# --------------------------------------------------------------------------


async def test_seed_post_returns_202_and_enqueues_one_discovery_kick(
    session_factory: Factory,
) -> None:
    settings = _settings()
    broker = _RecordingBroker()
    tracer = TracerProvider().get_tracer("test")

    async with _api(settings, session_factory, broker=broker) as client:
        with tracer.start_as_current_span("api.request"):
            response = await client.post("/v1/runs", json=_SEED_BODY)

    assert response.status_code == 202
    body = response.json()
    assert response.headers["location"] == f"/v1/runs/{body['run_id']}"
    assert body["status"] == "PENDING"
    assert body["accepted_count"] == 2
    assert body["rejected_inputs"] == []
    assert await _run_statuses(session_factory) == [RunStatus.PENDING]

    assert len(broker.sent) == 1
    message = broker.formatter.loads(broker.sent[0].message)
    assert message.task_name == TASK_DISCOVER
    assert message.args == [body["run_id"]]
    assert "traceparent" in message.labels
    assert message.labels["timeout"] == DISCOVER_TIMEOUT_S
    assert message.labels["retry_on_error"] is True


async def test_seed_post_with_only_invalid_domains_returns_422(
    session_factory: Factory,
) -> None:
    broker = _RecordingBroker()
    body = {"mode": "seed", "seed_domains": ["not a domain", "???", "a"]}

    async with _api(_settings(), session_factory, broker=broker) as client:
        response = await client.post("/v1/runs", json=body)

    assert response.status_code == 422
    payload = response.json()
    assert payload["detail"] == "no valid seed domains"
    assert payload["rejected_inputs"]
    assert await _run_count(session_factory) == 0
    assert broker.sent == []


async def test_unknown_body_field_returns_422(session_factory: Factory) -> None:
    broker = _RecordingBroker()
    body = {**_SEED_BODY, "unexpected": 1}

    async with _api(_settings(), session_factory, broker=broker) as client:
        response = await client.post("/v1/runs", json=body)

    assert response.status_code == 422
    assert await _run_count(session_factory) == 0
    assert broker.sent == []


# --------------------------------------------------------------------------
# 4. Body size limit
# --------------------------------------------------------------------------


async def test_oversize_body_is_rejected_on_content_length_and_streamed_paths(
    session_factory: Factory,
) -> None:
    settings = _settings(api={"max_body_bytes": 1024})
    headers = {"content-type": "application/json"}

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(4):
            yield b"x" * 600

    async with _api(settings, session_factory) as client:
        by_length = await client.post("/v1/runs", content=b"x" * 2048, headers=headers)
        streamed = await client.post("/v1/runs", content=chunks(), headers=headers)

    for response in (by_length, streamed):
        assert response.status_code == 413
        assert response.json() == {"detail": "request too large"}
    assert await _run_count(session_factory) == 0


# --------------------------------------------------------------------------
# 5. Kick failure
# --------------------------------------------------------------------------


async def test_kick_failure_still_returns_202_and_run_stays_pending(
    session_factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    async with _api(_settings(), session_factory, broker=_FailingBroker()) as client:
        response = await client.post("/v1/runs", json=_SEED_BODY)

    assert response.status_code == 202
    assert await _run_statuses(session_factory) == [RunStatus.PENDING]
    assert any(
        "failed to enqueue discovery" in record.getMessage()
        for record in caplog.records
    )


# --------------------------------------------------------------------------
# 6. Auth matrix
# --------------------------------------------------------------------------


async def test_auth_matrix(session_factory: Factory) -> None:
    async with _api(_settings(api={"api_key": _KEY}), session_factory) as client:
        missing = await client.get("/v1/leads")
        wrong = await client.get("/v1/leads", headers={"X-API-Key": _WRONG_KEY})
        valid = await client.get("/v1/leads", headers={"X-API-Key": _KEY})
        healthz = await client.get("/healthz")
        readyz = await client.get("/readyz")

    for response in (missing, wrong):
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "ApiKey"
        assert response.json() == {"detail": "unauthorized"}
    assert valid.status_code == 200
    assert healthz.status_code == 200
    assert readyz.status_code == 200

    async with _api(_settings(), session_factory) as client:
        open_response = await client.get("/v1/leads")
    assert open_response.status_code == 200


# --------------------------------------------------------------------------
# 7. Run lookup
# --------------------------------------------------------------------------


async def test_run_lookup(session_factory: Factory, run_id: uuid.UUID) -> None:
    await _add_lead(session_factory, domain="acme.com", run_id=run_id)

    async with _api(_settings(), session_factory) as client:
        found = await client.get(f"/v1/runs/{run_id}")
        unknown = await client.get(f"/v1/runs/{uuid.uuid4()}")
        malformed = await client.get("/v1/runs/not-a-uuid")

    assert found.status_code == 200
    body = found.json()
    assert body["run"]["id"] == str(run_id)
    assert body["run"]["status"] == "PENDING"
    assert body["lead_counts"]["discovered"] == 1
    assert unknown.status_code == 404
    assert unknown.json() == {"detail": "not found"}
    assert malformed.status_code == 422


# --------------------------------------------------------------------------
# 8. Lead listing
# --------------------------------------------------------------------------


async def test_lead_listing_pages_without_gaps_or_duplicates(
    session_factory: Factory,
) -> None:
    base = datetime(2025, 1, 1, tzinfo=UTC)
    ids = [
        await _add_lead(
            session_factory,
            domain=f"lead{i}.example.com",
            created_at=base + timedelta(minutes=i),
        )
        for i in range(5)
    ]

    async with _api(_settings(), session_factory) as client:
        first = (await client.get("/v1/leads", params={"limit": 2})).json()
        second = (
            await client.get(
                "/v1/leads", params={"limit": 2, "cursor": first["next_cursor"]}
            )
        ).json()
        third = (
            await client.get(
                "/v1/leads", params={"limit": 2, "cursor": second["next_cursor"]}
            )
        ).json()

    assert [item["id"] for item in first["items"]] == [str(ids[4]), str(ids[3])]
    assert [item["id"] for item in second["items"]] == [str(ids[2]), str(ids[1])]
    assert [item["id"] for item in third["items"]] == [str(ids[0])]
    assert first["next_cursor"] is not None
    assert second["next_cursor"] is not None
    assert third["next_cursor"] is None


async def test_lead_listing_filters_by_status_and_min_score(
    session_factory: Factory,
) -> None:
    high = await _add_lead(
        session_factory, domain="high.example.com", status=LeadStatus.QUALIFIED, score=9
    )
    low = await _add_lead(
        session_factory, domain="low.example.com", status=LeadStatus.QUALIFIED, score=4
    )
    await _add_lead(
        session_factory,
        domain="no.example.com",
        status=LeadStatus.DISQUALIFIED,
        score=2,
    )
    await _add_lead(session_factory, domain="new.example.com")

    async with _api(_settings(), session_factory) as client:
        by_status = await client.get("/v1/leads", params={"status": "QUALIFIED"})
        by_score = await client.get("/v1/leads", params={"min_score": 3})
        both = await client.get(
            "/v1/leads", params={"status": "QUALIFIED", "min_score": 5}
        )

    def ids_of(response: httpx.Response) -> set[str]:
        return {item["id"] for item in response.json()["items"]}

    assert ids_of(by_status) == {str(high), str(low)}
    assert ids_of(by_score) == {str(high), str(low)}
    assert ids_of(both) == {str(high)}


async def test_tampered_cursor_returns_400(session_factory: Factory) -> None:
    async with _api(_settings(), session_factory) as client:
        response = await client.get("/v1/leads", params={"cursor": "!!not-a-cursor!!"})

    assert response.status_code == 400
    assert response.json() == {"detail": "invalid cursor"}


# --------------------------------------------------------------------------
# 9. Search
# --------------------------------------------------------------------------


async def test_search_returns_leads_in_hit_order(session_factory: Factory) -> None:
    ids = [
        await _add_lead(
            session_factory,
            domain=f"hit{i}.example.com",
            status=LeadStatus.INDEXED,
        )
        for i in range(3)
    ]
    store = _FakeVectorStore()
    store.hits = [_Hit(ids[2]), _Hit(ids[0]), _Hit(ids[1])]

    async with _api(_settings(), session_factory, vector_store=store) as client:
        response = await client.get(
            "/v1/leads/search", params={"q": "invoice automation"}
        )

    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body["items"]] == [
        str(ids[2]),
        str(ids[0]),
        str(ids[1]),
    ]
    assert body["next_cursor"] is None


@pytest.mark.parametrize(
    ("retryable", "status_code", "detail"),
    [
        (True, 503, "upstream unavailable"),
        (False, 502, "upstream error"),
    ],
)
async def test_search_upstream_errors_do_not_leak_details(
    session_factory: Factory, retryable: bool, status_code: int, detail: str
) -> None:
    store = _FakeVectorStore()
    store.error = UpstreamError(
        service="qdrant",
        retryable=retryable,
        status_code=503,
        error_type="UnexpectedResponse",
    )

    async with _api(_settings(), session_factory, vector_store=store) as client:
        response = await client.get(
            "/v1/leads/search", params={"q": "invoice automation"}
        )

    assert response.status_code == status_code
    assert response.json() == {"detail": detail}
    assert response.headers.get("retry-after") == ("5" if retryable else None)
    assert "qdrant" not in response.text.lower()
    assert "UnexpectedResponse" not in response.text


# --------------------------------------------------------------------------
# 10. Lead lookup
# --------------------------------------------------------------------------


async def test_lead_lookup_and_detail(session_factory: Factory) -> None:
    error_entry: dict[str, Any] = {
        "at": "2025-01-01T00:00:00+00:00",
        "stage": "discovery",
        "error_type": "TimeoutError",
        "message": "timed out",
        "retryable": True,
        "attempt": 1,
    }
    lead_id = await _add_lead(
        session_factory,
        domain="acme.com",
        status=LeadStatus.QUALIFIED,
        score=7,
        error_logs=[error_entry],
    )

    async with _api(_settings(), session_factory) as client:
        read = await client.get(f"/v1/leads/{lead_id}")
        detail = await client.get(f"/v1/leads/{lead_id}/detail")
        unknown_read = await client.get(f"/v1/leads/{uuid.uuid4()}")
        unknown_detail = await client.get(f"/v1/leads/{uuid.uuid4()}/detail")

    assert read.status_code == 200
    assert read.json()["id"] == str(lead_id)
    assert "error_logs" not in read.json()
    assert detail.status_code == 200
    assert detail.json()["id"] == str(lead_id)
    assert detail.json()["error_logs"][0]["stage"] == "discovery"
    for response in (unknown_read, unknown_detail):
        assert response.status_code == 404
        assert response.json() == {"detail": "not found"}


# --------------------------------------------------------------------------
# 11. Readiness
# --------------------------------------------------------------------------


async def test_readyz_returns_200_when_database_answers(
    session_factory: Factory,
) -> None:
    async with _api(_settings(), session_factory) as client:
        response = await client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


async def test_readyz_returns_503_when_session_scope_raises(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "leadgen.api.health.session_scope", lambda factory: _FailingScope()
    )

    async with _api(_settings(), session_factory) as client:
        response = await client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


async def test_readyz_returns_503_when_session_scope_hangs(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "leadgen.api.health.session_scope", lambda factory: _HangingScope()
    )
    settings = _settings(api={"ready_timeout_s": 0.5})

    async with _api(settings, session_factory) as client:
        response = await client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


# --------------------------------------------------------------------------
# 12. Unhandled exception
# --------------------------------------------------------------------------


async def test_unhandled_exception_returns_generic_500(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(deps: PipelineDeps, lead_id: uuid.UUID) -> None:
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr("leadgen.api.v1.leads.get_lead", boom)

    async with _api(_settings(), session_factory, raise_app_exceptions=False) as client:
        response = await client.get(f"/v1/leads/{uuid.uuid4()}")

    assert response.status_code == 500
    assert response.json() == {"detail": "internal error"}
    assert "secret internal detail" not in response.text


# --------------------------------------------------------------------------
# 13. Production docs
# --------------------------------------------------------------------------


async def test_openapi_is_hidden_in_production_only(session_factory: Factory) -> None:
    async with _api(_production_settings(), session_factory) as client:
        production = await client.get("/openapi.json")
    async with _api(_settings(), session_factory) as client:
        development = await client.get("/openapi.json")

    assert production.status_code == 404
    assert development.status_code == 200


# --------------------------------------------------------------------------
# 14. Real ListRedisScheduleSource retry
# --------------------------------------------------------------------------


class _RecordingScheduleSource(ListRedisScheduleSource):
    def __init__(self, url: str, prefix: str) -> None:
        super().__init__(url, prefix=prefix)
        self.added: list[ScheduledTask] = []

    async def add_schedule(self, schedule: ScheduledTask) -> None:
        self.added.append(schedule)
        await super().add_schedule(schedule)


async def test_real_schedule_source_holds_the_retry_until_post_send(
    worker_settings: Settings, redis_url: str
) -> None:
    queue_name = f"retry-{uuid.uuid4().hex[:8]}"
    prefix = f"retry-{uuid.uuid4().hex[:8]}"
    settings = worker_settings.model_copy(
        update={
            "worker": WorkerConfig(
                queue_name=queue_name, consumer_group="retry-workers"
            )
        }
    )
    broker = build_broker(settings)
    register_tasks(broker, settings)
    source = _RecordingScheduleSource(redis_url, prefix)
    middleware = ClassifiedRetryMiddleware(settings.worker, schedule_source=source)
    middleware.set_broker(broker)
    client = Redis.from_url(redis_url)
    message = TaskiqMessage(
        task_id=uuid.uuid4().hex,
        task_name=TASK_DISCOVER,
        labels={
            "retry_on_error": True,
            "max_retries": 5,
            "timeout": DISCOVER_TIMEOUT_S,
        },
        args=[str(uuid.uuid4())],
        kwargs={},
    )
    result = TaskiqResult[None](is_err=True, return_value=None, execution_time=0.0)

    await source.startup()
    try:
        await middleware.on_error(message, result, TimeoutError("upstream timed out"))

        assert len(source.added) == 1
        scheduled = source.added[0]
        assert scheduled.time is not None
        assert scheduled.time > datetime.now(UTC)
        labels = {key: str(value) for key, value in scheduled.labels.items()}
        assert labels["_retries"] == "1"
        assert labels["timeout"] == str(DISCOVER_TIMEOUT_S)
        assert labels["retry_on_error"].lower() == "true"
        assert labels["max_retries"] == "5"

        assert await client.xlen(queue_name) == 0
        held = [key async for key in client.scan_iter(match=f"{prefix}:*")]
        assert held

        await source.post_send(scheduled)
        left = [key async for key in client.scan_iter(match=f"{prefix}:*")]
        assert left == []
    finally:
        await client.aclose()
        await source.shutdown()
        # shutdown() above does nothing in this library, so close the pool here.
        await source._connection_pool.disconnect()
