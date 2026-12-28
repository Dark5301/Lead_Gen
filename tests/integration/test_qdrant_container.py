import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from pydantic import SecretStr
from qdrant_client.models import PayloadSchemaType
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from testcontainers.community.qdrant import QdrantContainer

from leadgen.clients.qdrant import (
    LeadPointPayload,
    LeadVectorStore,
    build_vector_store,
    lead_point_id,
)
from leadgen.config.settings import QdrantConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import UpstreamError, VectorStoreSchemaError
from leadgen.domain.schemas import (
    CompanyQualificationV2,
    LeadSearchParams,
    QualificationResult,
    SourceQuote,
)
from leadgen.services.indexing import index_lead
from leadgen.services.search import search_leads
from leadgen.services.vector_admin import (
    ActiveCollectionError,
    ReindexOutcome,
    adopt,
    drop,
    expected_provenance,
    recorded_collections,
    reindex_into,
)
from tests.integration.contacts_suite.support import seed_lead
from tests.support.pipeline import FakeEmbedder, make_deps

DIM = 8

# Expected with a local, plain-http test container and a deliberately dead server.
pytestmark = pytest.mark.filterwarnings(
    "ignore:Api key is used with an insecure connection:UserWarning",
    "ignore:Failed to obtain server version:UserWarning",
)


@pytest.fixture(scope="module")
def qdrant_url() -> Iterator[str]:
    with QdrantContainer("qdrant/qdrant:v1.20.0") as container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(6333)
        yield f"http://{host}:{port}"


def _config(url: str, name: str, **overrides: Any) -> QdrantConfig:
    return QdrantConfig(
        url=url, api_key=SecretStr("test-key"), collection_name=name, **overrides
    )


def _unique_name() -> str:
    return f"test_{uuid.uuid4().hex[:12]}"


def _vec(i: int) -> list[float]:
    vector = [0.0] * DIM
    vector[i] = 1.0
    return vector


def _payload(domain: str, **overrides: Any) -> LeadPointPayload:
    data: dict[str, Any] = {
        "lead_id": str(uuid.uuid4()),
        "domain": domain,
        "company_name": "Acme",
        "ai_readiness_score": 7,
        "estimated_tech_maturity": "Modern",
        "needs_automation": True,
        "prompt_version": "v1",
    }
    data.update(overrides)
    return LeadPointPayload(**data)


@pytest.fixture
async def store(qdrant_url: str) -> AsyncIterator[LeadVectorStore]:
    built = build_vector_store(_config(qdrant_url, _unique_name()), DIM)
    await built.ensure_collection()
    yield built
    await built.aclose()


# --- LG-011: provenance, reindex and drop against the real server -----------


@pytest.mark.asyncio(loop_scope="session")
async def test_collection_lifecycle_end_to_end(
    qdrant_url: str,
    worker_settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    domains = [f"e{n}.com" for n in range(3)]
    for domain in domains:
        await seed_lead(
            session_factory, run_id, domain=domain, status=LeadStatus.INDEXED
        )
    dimension = worker_settings.embedding.dimension
    source_name, target_name = _unique_name(), _unique_name()
    source = build_vector_store(_config(qdrant_url, source_name), dimension)
    target = build_vector_store(_config(qdrant_url, target_name), dimension)
    deps = make_deps(worker_settings, session_factory, embedder=FakeEmbedder(dimension))
    expected = expected_provenance(worker_settings)
    try:
        await source.ensure_collection()
        for domain in domains:
            await source.upsert_lead(
                domain=domain, vector=[0.1] * dimension, payload=_payload(domain)
            )
        assert await source.points_count() == len(domains)

        await adopt(session_factory, source, expected)
        assert await recorded_collections(session_factory) == {source_name: expected}

        outcome = await reindex_into(deps, target, batch_size=2)
        assert outcome == ReindexOutcome(scanned=3, upserted=3)
        assert await target.points_count() == len(domains)

        with pytest.raises(ActiveCollectionError):
            await drop(session_factory, source, active_name=source_name)
        assert await source.collection_exists() is True

        await drop(session_factory, target, active_name=source_name)
        assert await target.collection_exists() is False
        assert await recorded_collections(session_factory) == {source_name: expected}
    finally:
        await source.aclose()
        await target.aclose()


async def test_ensure_collection_is_idempotent(store: LeadVectorStore) -> None:
    await store.ensure_collection()
    await store.ensure_collection()


async def test_ensure_collection_is_race_safe(qdrant_url: str) -> None:
    fresh = build_vector_store(_config(qdrant_url, _unique_name()), DIM)
    try:
        await asyncio.gather(*(fresh.ensure_collection() for _ in range(5)))
    finally:
        await fresh.aclose()


async def test_dimension_mismatch_raises_schema_error(qdrant_url: str) -> None:
    name = _unique_name()
    first = build_vector_store(_config(qdrant_url, name), DIM)
    other = build_vector_store(_config(qdrant_url, name), DIM * 2)
    try:
        await first.ensure_collection()
        with pytest.raises(VectorStoreSchemaError):
            await other.ensure_collection()
        assert await first._client.collection_exists(name) is True
    finally:
        await first.aclose()
        await other.aclose()


async def test_distance_mismatch_raises_schema_error(qdrant_url: str) -> None:
    name = _unique_name()
    cosine = build_vector_store(_config(qdrant_url, name), DIM)
    dot = build_vector_store(_config(qdrant_url, name, distance="Dot"), DIM)
    try:
        await cosine.ensure_collection()
        with pytest.raises(VectorStoreSchemaError):
            await dot.ensure_collection()
    finally:
        await cosine.aclose()
        await dot.aclose()


async def test_upsert_then_search_round_trip(store: LeadVectorStore) -> None:
    payload = _payload("acme.com")
    point_id = await store.upsert_lead(
        domain="acme.com", vector=_vec(0), payload=payload
    )
    assert point_id == lead_point_id("acme.com")

    hits = await store.search(_vec(0), limit=5)

    assert len(hits) == 1
    assert hits[0].lead_id == uuid.UUID(payload.lead_id)
    assert hits[0].point_id == point_id
    assert hits[0].payload == payload
    assert hits[0].score == pytest.approx(1.0, abs=1e-3)


async def test_a_deleted_lead_is_gone_and_deleting_again_is_fine(
    store: LeadVectorStore,
) -> None:
    await store.upsert_lead(
        domain="gone.com", vector=_vec(0), payload=_payload("gone.com")
    )
    before = await store.points_count()

    await store.delete_lead("gone.com")
    await store.delete_lead("gone.com")

    assert await store.points_count() == before - 1


@pytest.mark.asyncio(loop_scope="session")
async def test_upserting_same_domain_overwrites(store: LeadVectorStore) -> None:
    await store.upsert_lead(
        domain="acme.com", vector=_vec(0), payload=_payload("acme.com")
    )
    await store.upsert_lead(
        domain="acme.com",
        vector=_vec(0),
        payload=_payload("acme.com", company_name="Acme Renamed"),
    )

    hits = await store.search(_vec(0), limit=10)

    assert len(hits) == 1
    assert hits[0].payload.company_name == "Acme Renamed"
    counted = await store._client.count(store._config.collection_name, exact=True)
    assert counted.count == 1


async def test_min_score_filters_results(store: LeadVectorStore) -> None:
    await store.upsert_lead(
        domain="low.com",
        vector=_vec(0),
        payload=_payload("low.com", ai_readiness_score=3),
    )
    await store.upsert_lead(
        domain="high.com",
        vector=_vec(1),
        payload=_payload("high.com", ai_readiness_score=9),
    )

    everything = await store.search(_vec(0), limit=10)
    filtered = await store.search(_vec(0), limit=10, min_score=5)

    assert {hit.payload.domain for hit in everything} == {"low.com", "high.com"}
    assert [hit.payload.domain for hit in filtered] == ["high.com"]


async def test_search_orders_by_similarity(store: LeadVectorStore) -> None:
    await store.upsert_lead(
        domain="near.com", vector=_vec(0), payload=_payload("near.com")
    )
    await store.upsert_lead(
        domain="far.com", vector=_vec(1), payload=_payload("far.com")
    )

    hits = await store.search(_vec(0), limit=2)

    assert [hit.payload.domain for hit in hits] == ["near.com", "far.com"]


async def test_unreachable_server_raises_retryable_upstream_error() -> None:
    dead = build_vector_store(
        _config("http://localhost:1", _unique_name(), timeout_s=1.0), DIM
    )
    try:
        with pytest.raises(UpstreamError) as info:
            await dead.ensure_collection()
        assert info.value.service == "qdrant"
        assert info.value.retryable is True
    finally:
        await dead.aclose()


async def test_payload_indexes_exist_with_declared_types(
    store: LeadVectorStore,
) -> None:
    info = await store._client.get_collection(store._config.collection_name)
    types = {name: entry.data_type for name, entry in info.payload_schema.items()}
    assert types["domain"] == PayloadSchemaType.KEYWORD
    assert types["estimated_tech_maturity"] == PayloadSchemaType.KEYWORD
    assert types["ai_readiness_score"] == PayloadSchemaType.INTEGER
    assert types["needs_automation"] == PayloadSchemaType.BOOL


# --- LG-014 I14-2: a v3 lead through the real index -------------------------


@pytest.mark.asyncio(loop_scope="session")  # shares the integration engine
async def test_a_v3_lead_is_indexed_and_found_with_its_prompt_version(
    qdrant_url: str,
    worker_settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    store = build_vector_store(_config(qdrant_url, _unique_name()), DIM)
    await store.ensure_collection()
    deps = make_deps(
        worker_settings,
        session_factory,
        embedder=FakeEmbedder(DIM),
        store=store,  # type: ignore[arg-type]  # the real store, not the fake
    )
    quote = SourceQuote(
        text="Fax your purchase order",
        url="https://example.com/order",
        is_first_party=True,
    )
    result = QualificationResult(
        qualification=CompanyQualificationV2(
            company_name="Example Supply",
            estimated_tech_maturity="Legacy",
            source_quotes=[quote],
            pain_points_detected=["Faxed orders"],
            needs_automation=True,
            ai_readiness_score=8,
            personalized_pitch_angle="Automate order entry.",
            reasoning="Fax orders are quoted.",
        ),
        outcome=LeadStatus.QUALIFIED,
        prompt_version="v3",
        model_name="openai:gpt-4o-mini",
        context_sha256="c" * 64,
    )
    try:
        async with session_scope(session_factory) as session:
            repo = LeadRepository(session)
            inserted = await repo.insert_discovered(["example.com"], run_id=run_id)
            lead_id = inserted["example.com"]
            await repo.claim_for_enrichment(lead_id)
            await repo.record_qualification(lead_id, result)

        assert (await index_lead(deps, lead_id)).indexed is True
        [vector] = await deps.embedder.embed(["order entry"])
        [hit] = await store.search(vector, limit=5)
        [found] = await search_leads(deps, LeadSearchParams(q="order entry"))
    finally:
        await store.aclose()

    assert hit.payload.prompt_version == "v3"
    assert found.id == lead_id
