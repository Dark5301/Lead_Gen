"""LG-011 I16: which embedding model built which collection."""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.clients.qdrant import lead_point_id
from leadgen.config.settings import EmbeddingConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import VectorStoreProvenanceError, VectorStoreSchemaError
from leadgen.services import deps as deps_module
from leadgen.services.deps import build_pipeline_deps, close_pipeline_deps
from leadgen.services.vector_admin import (
    ActiveCollectionError,
    Provenance,
    ReindexOutcome,
    adopt,
    check_provenance,
    drop,
    expected_provenance,
    recorded_collections,
    reindex_into,
    verify_provenance,
)
from tests.integration.contacts_suite.support import seed_lead
from tests.support.pipeline import FakeEmbedder, MemoryQdrant, MemoryStore, make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
_SMALL = Provenance("text-embedding-3-small", 1536, "Cosine")
_LARGE = Provenance("text-embedding-3-large", 1536, "Cosine")


async def _store_with_points(server: MemoryQdrant, name: str) -> MemoryStore:
    store = server.store(name)
    await store.ensure_collection()
    server.collections[name][uuid.uuid4()] = None  # type: ignore[assignment]
    return store


async def test_a_new_empty_collection_is_recorded(session_factory: Factory) -> None:
    store = MemoryQdrant().store("fresh_one")
    await store.ensure_collection()

    assert await check_provenance(session_factory, store, _SMALL) == (
        "unrecorded_empty"
    )
    assert await recorded_collections(session_factory) == {}

    await verify_provenance(session_factory, store, _SMALL)
    await verify_provenance(session_factory, store, _SMALL)

    assert await recorded_collections(session_factory) == {"fresh_one": _SMALL}
    assert await check_provenance(session_factory, store, _SMALL) == "recorded"


@pytest.mark.parametrize(
    "other",
    [
        _LARGE,
        Provenance("text-embedding-3-small", 512, "Cosine"),
        Provenance("text-embedding-3-small", 1536, "Dot"),
    ],
)
async def test_any_difference_is_a_mismatch(
    session_factory: Factory, other: Provenance
) -> None:
    store = MemoryQdrant().store("fresh_one")
    await store.ensure_collection()
    await verify_provenance(session_factory, store, _SMALL)

    with pytest.raises(VectorStoreProvenanceError) as info:
        await verify_provenance(session_factory, store, other)

    assert info.value.reason == "mismatch"
    assert await recorded_collections(session_factory) == {"fresh_one": _SMALL}


async def test_points_without_a_record_fail_closed(session_factory: Factory) -> None:
    store = await _store_with_points(MemoryQdrant(), "legacy_one")

    with pytest.raises(VectorStoreProvenanceError) as info:
        await verify_provenance(session_factory, store, _SMALL)

    assert info.value.reason == "unadopted"
    assert await recorded_collections(session_factory) == {}


async def test_adopt_records_once_and_never_overwrites(
    session_factory: Factory,
) -> None:
    server = MemoryQdrant()
    with pytest.raises(VectorStoreSchemaError, match="does not exist"):
        await adopt(session_factory, server.store("legacy_one"), _SMALL)
    assert server.collections == {}

    store = await _store_with_points(server, "legacy_one")
    await adopt(session_factory, store, _SMALL)
    await adopt(session_factory, store, _SMALL)
    with pytest.raises(VectorStoreProvenanceError):
        await adopt(session_factory, store, _LARGE)

    assert await recorded_collections(session_factory) == {"legacy_one": _SMALL}
    await verify_provenance(session_factory, store, _SMALL)


async def test_reindex_copies_indexed_leads_and_leaves_postgres_alone(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    for n in range(5):
        await seed_lead(
            session_factory, run_id, domain=f"i{n}.com", status=LeadStatus.INDEXED
        )
    await seed_lead(session_factory, run_id, domain="q.com")
    async with session_scope(session_factory) as session:
        before = (await session.execute(select(Lead.domain, Lead.updated_at))).all()
    server = MemoryQdrant()
    embedder = FakeEmbedder()
    deps = make_deps(worker_settings, session_factory, embedder=embedder)
    target = server.store("next_one")

    written = await reindex_into(deps, target, batch_size=2)
    again = await reindex_into(deps, target, batch_size=2)

    assert written == again == ReindexOutcome(scanned=5, upserted=5)
    assert set(server.collections["next_one"]) == {
        lead_point_id(f"i{n}.com") for n in range(5)
    }
    assert len(embedder.texts) == 10
    assert await recorded_collections(session_factory) == {
        "next_one": expected_provenance(worker_settings)
    }
    async with session_scope(session_factory) as session:
        after = (await session.execute(select(Lead.domain, Lead.updated_at))).all()
    assert sorted(after) == sorted(before)


async def test_reindex_refuses_a_collection_built_differently(
    worker_settings: Settings, session_factory: Factory
) -> None:
    store = await _store_with_points(MemoryQdrant(), "other_one")
    await adopt(session_factory, store, _LARGE)
    embedder = FakeEmbedder()
    deps = make_deps(worker_settings, session_factory, embedder=embedder)

    with pytest.raises(VectorStoreProvenanceError):
        await reindex_into(deps, store)

    assert embedder.texts == []


async def test_drop_refuses_the_active_collection(session_factory: Factory) -> None:
    server = MemoryQdrant()
    old = await _store_with_points(server, "old_one")
    await adopt(session_factory, old, _SMALL)

    with pytest.raises(ActiveCollectionError):
        await drop(session_factory, old, active_name="old_one")
    assert "old_one" in server.collections

    await drop(session_factory, old, active_name="new_one")
    # Running it again is harmless.
    await drop(session_factory, old, active_name="new_one")

    assert server.collections == {}
    assert await recorded_collections(session_factory) == {}


async def test_the_service_refuses_to_boot_on_an_unadopted_collection(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
) -> None:
    server = MemoryQdrant()
    store = await _store_with_points(server, "qualified_leads")
    monkeypatch.setattr(deps_module, "build_vector_store", lambda *_a: store)

    with pytest.raises(VectorStoreProvenanceError) as info:
        await build_pipeline_deps(worker_settings)
    assert info.value.reason == "unadopted"

    await adopt(session_factory, store, expected_provenance(worker_settings))
    deps = await build_pipeline_deps(worker_settings)
    await close_pipeline_deps(deps)

    changed = worker_settings.model_copy(
        update={
            "embedding": EmbeddingConfig.model_validate(
                {"api_key": "sk-test", "model": "text-embedding-3-large"}
            )
        }
    )
    with pytest.raises(VectorStoreProvenanceError) as info:
        await build_pipeline_deps(changed)
    assert info.value.reason == "mismatch"
