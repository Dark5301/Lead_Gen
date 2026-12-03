import logging
import uuid
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
import pytest_asyncio
from opentelemetry import trace
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq import InMemoryBroker
from taskiq_redis import RedisAsyncResultBackend

from leadgen.clients.contacts.hunter import HunterContactClient
from leadgen.config.settings import Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.workers import names
from leadgen.workers.broker import register_tasks
from leadgen.workers.middleware import (
    ClassifiedRetryMiddleware,
    TaskLabelsMiddleware,
    TraceContextMiddleware,
)

from .support import build_deps, contacts_settings, seed_lead

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]

_NAME = "Quentin Zebediah"
_FIRST, _LAST = "Quentin", "Zebediah"
_EMAIL = "quentin.zebediah@example.com"
_PHONE = "+14155550177"
_LINKEDIN_SLUG = "quentinzebediah"
_SECRETS = (
    _NAME,
    _FIRST,
    _LAST,
    _EMAIL,
    _EMAIL.replace("@", "%40"),
    _PHONE,
    "4155550177",
    _LINKEDIN_SLUG,
    "Founder and CEO",
)


def _search_payload() -> dict[str, object]:
    return {
        "data": {
            "emails": [
                {
                    "value": _EMAIL,
                    "type": "personal",
                    "confidence": 95,
                    "first_name": _FIRST,
                    "last_name": _LAST,
                    "position": "Founder and CEO",
                    "linkedin": f"https://www.linkedin.com/in/{_LINKEDIN_SLUG}",
                    "phone_number": "+1 415 555 0177",
                }
            ]
        }
    }


def _handler(*, fail: bool) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if fail:
            return httpx.Response(400, json={"errors": [{"details": _NAME + _EMAIL}]})
        if request.url.path.endswith("email-verifier"):
            return httpx.Response(200, json={"data": {"status": "valid"}})
        return httpx.Response(200, json=_search_payload())

    return httpx.MockTransport(handler)


def _dump(spans: tuple[ReadableSpan, ...]) -> str:
    parts: list[str] = []
    for span in spans:
        parts.append(span.name)
        parts.extend(f"{k}={v!r}" for k, v in (span.attributes or {}).items())
        for event in span.events:
            parts.append(event.name)
            parts.extend(f"{k}={v!r}" for k, v in (event.attributes or {}).items())
        if span.status.description:
            parts.append(span.status.description)
    return "\n".join(parts)


@pytest.fixture
def exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_k: provider.get_tracer("t"))
    yield memory
    provider.shutdown()


@pytest_asyncio.fixture(loop_scope="session")
async def redis_client(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(redis_url)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


async def _redis_dump(client: Redis) -> str:
    parts: list[str] = []
    async for key in client.scan_iter("*"):
        value = await client.get(key)
        parts.append(key.decode() if isinstance(key, bytes) else str(key))
        parts.append(value.decode(errors="replace") if isinstance(value, bytes) else "")
    return "\n".join(parts)


def _hunter(exporter: InMemorySpanExporter, *, fail: bool) -> HunterContactClient:
    client = HunterContactClient(
        api_key="k" * 24,
        base_url="https://api.hunter.io/v2",
        timeout_s=5.0,
        max_concurrency=2,
        candidate_limit=10,
        transport=_handler(fail=fail),
    )
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    HTTPXClientInstrumentor().instrument_client(
        client._client, tracer_provider=provider
    )
    return client


async def _run_task(
    settings: Settings,
    factory: Factory,
    redis_url: str,
    client: HunterContactClient,
    lead_id: uuid.UUID,
) -> bool:
    deps = build_deps(settings, factory, enricher=client, verifier=client)
    broker = InMemoryBroker(await_inplace=True, propagate_exceptions=False)
    broker.with_middlewares(
        TaskLabelsMiddleware(),
        TraceContextMiddleware(),
        ClassifiedRetryMiddleware(settings.worker),
    )
    broker.with_result_backend(
        RedisAsyncResultBackend(redis_url=redis_url, result_ex_time=120)
    )
    register_tasks(broker, settings)
    broker.state.pipeline = deps
    # Not broker.startup(): that would run the worker lifecycle and build
    # real pipeline deps from the environment.
    await broker.result_backend.startup()
    try:
        task = broker.find_task(names.TASK_CONTACTS)
        assert task is not None
        sent = await task.kiq(str(lead_id))
        result = await sent.wait_result(timeout=10)
        return bool(result.is_err)
    finally:
        await broker.result_backend.shutdown()
        broker.executor.shutdown()
        await client.aclose()


async def _pending(factory: Factory, run_id: uuid.UUID) -> uuid.UUID:
    lead_id = await seed_lead(factory, run_id)
    async with session_scope(factory) as session:
        assert await ContactRepository(session).request(lead_id)
    return lead_id


def _assert_clean(text: str, where: str) -> None:
    for secret in _SECRETS:
        assert secret not in text, f"{secret!r} leaked into {where}"


async def test_successful_pipeline_leaks_no_pii(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_url: str,
    redis_client: Redis,
    exporter: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    lead_id = await _pending(session_factory, run_id)
    settings = contacts_settings(worker_settings)

    failed = await _run_task(
        settings, session_factory, redis_url, _hunter(exporter, fail=False), lead_id
    )

    assert failed is False
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
        saved = await ContactRepository(session).list_for_lead(lead_id)
    assert lead is not None
    assert lead.contacts_status == ContactSearchStatus.FOUND
    assert [c.email for c in saved] == [_EMAIL]
    assert saved[0].full_name == _NAME

    spans = exporter.get_finished_spans()
    assert {"contacts.find", "contacts.verify"} <= {s.name for s in spans}
    _assert_clean(caplog.text, "logs")
    _assert_clean(_dump(spans), "spans")
    _assert_clean(await _redis_dump(redis_client), "the redis result backend")
    _assert_clean(str(lead.error_logs), "error_logs")


async def test_failed_pipeline_leaks_no_pii(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    redis_url: str,
    redis_client: Redis,
    exporter: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    lead_id = await _pending(session_factory, run_id)
    settings = contacts_settings(worker_settings)

    failed = await _run_task(
        settings, session_factory, redis_url, _hunter(exporter, fail=True), lead_id
    )

    assert failed is True
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
    assert lead is not None
    assert lead.contacts_status == ContactSearchStatus.FAILED
    _assert_clean(caplog.text, "logs")
    _assert_clean(_dump(exporter.get_finished_spans()), "spans")
    _assert_clean(await _redis_dump(redis_client), "the redis result backend")
    _assert_clean(str(lead.error_logs), "error_logs")
