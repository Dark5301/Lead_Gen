"""LG-011 I16: which embedding model built which collection."""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.clients.qdrant import lead_point_id
from leadgen.config.settings import EmbeddingConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, VectorCollection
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
from tests.integration.contacts_suite.support import QUALIFICATION, seed_lead
from tests.support.pipeline import FakeEmbedder, MemoryQdrant, MemoryStore, make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
_HOST = "api.openai.com"
_SMALL = Provenance("text-embedding-3-small", 1536, "Cosine", _HOST)
_LARGE = Provenance("text-embedding-3-large", 1536, "Cosine", _HOST)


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
        Provenance("text-embedding-3-small", 512, "Cosine", _HOST),
        Provenance("text-embedding-3-small", 1536, "Dot", _HOST),
        Provenance("text-embedding-3-small", 1536, "Cosine", "embed.example.test"),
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


async def test_reindex_handles_a_mix_of_v1_and_v2_rows(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    """LG-013 I26: each row is read with the contract of the prompt that wrote it."""
    v1_id = await seed_lead(
        session_factory, run_id, domain="old.com", status=LeadStatus.INDEXED
    )
    v2_id = await seed_lead(
        session_factory, run_id, domain="new.com", status=LeadStatus.INDEXED
    )
    v2_qualification = {
        **QUALIFICATION,
        "company_name": "New Co",
        "source_quotes": [
            {
                "text": "process invoices by hand",
                "url": "https://new.com/about",
                "is_first_party": True,
            }
        ],
    }
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, v2_id)
        assert lead is not None
        lead.qualification = v2_qualification
        lead.prompt_version = "v2"
        assert await session.get(Lead, v1_id) is not None
    server = MemoryQdrant()
    embedder = FakeEmbedder()
    deps = make_deps(worker_settings, session_factory, embedder=embedder)
    target = server.store("mixed_one")

    written = await reindex_into(deps, target, batch_size=10)

    assert written == ReindexOutcome(scanned=2, upserted=2)
    payloads = server.collections["mixed_one"]
    assert payloads[lead_point_id("old.com")].prompt_version == "v1"
    assert payloads[lead_point_id("old.com")].company_name == "Example Dental"
    assert payloads[lead_point_id("new.com")].prompt_version == "v2"
    assert payloads[lead_point_id("new.com")].company_name == "New Co"
    assert any(text.startswith("New Co (new.com)") for text in embedder.texts)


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


# --- LG-013 I21: the embedding host is part of the provenance ---


async def _legacy_row(
    factory: Factory, name: str, *, model: str = "text-embedding-3-small"
) -> None:
    """A record written before migration 0005: no embedding host."""
    async with session_scope(factory) as session:
        session.add(
            VectorCollection(
                name=name,
                embedding_model=model,
                dimension=1536,
                distance="Cosine",
                embedding_host=None,
            )
        )


async def _stored_host(factory: Factory, name: str) -> str | None:
    async with session_scope(factory) as session:
        return await session.scalar(
            select(VectorCollection.embedding_host).where(VectorCollection.name == name)
        )


async def test_a_new_collection_records_the_host(
    worker_settings: Settings, session_factory: Factory
) -> None:
    store = MemoryQdrant().store("fresh_one")
    await store.ensure_collection()

    await verify_provenance(
        session_factory, store, expected_provenance(worker_settings)
    )

    assert await _stored_host(session_factory, "fresh_one") == _HOST


async def test_the_expected_host_follows_the_embedding_base_url(
    worker_settings: Settings,
) -> None:
    assert expected_provenance(worker_settings).embedding_host == _HOST
    custom = worker_settings.model_copy(
        update={
            "embedding": EmbeddingConfig.model_validate(
                {"api_key": "sk-test", "base_url": "https://Embed.Example.TEST:8443/v1"}
            )
        }
    )

    assert expected_provenance(custom).embedding_host == "embed.example.test"


async def test_a_different_host_at_the_same_model_is_a_mismatch(
    session_factory: Factory,
) -> None:
    store = MemoryQdrant().store("fresh_one")
    await store.ensure_collection()
    await verify_provenance(session_factory, store, _SMALL)
    elsewhere = Provenance("text-embedding-3-small", 1536, "Cosine", "other.test")

    with pytest.raises(VectorStoreProvenanceError) as info:
        await verify_provenance(session_factory, store, elsewhere)

    assert info.value.reason == "mismatch"
    assert await _stored_host(session_factory, "fresh_one") == _HOST


async def test_a_legacy_record_without_a_host_fails_closed(
    session_factory: Factory,
) -> None:
    store = await _store_with_points(MemoryQdrant(), "legacy_one")
    await _legacy_row(session_factory, "legacy_one")

    with pytest.raises(VectorStoreProvenanceError) as info:
        await check_provenance(session_factory, store, _SMALL)

    assert info.value.reason == "host_unrecorded"
    assert "leadgen index adopt --collection legacy_one" in str(info.value)
    with pytest.raises(VectorStoreProvenanceError) as again:
        await verify_provenance(session_factory, store, _SMALL)
    assert again.value.reason == "host_unrecorded"
    assert await _stored_host(session_factory, "legacy_one") is None


async def test_adopt_stamps_a_legacy_record_and_then_it_passes(
    session_factory: Factory,
) -> None:
    store = await _store_with_points(MemoryQdrant(), "legacy_one")
    await _legacy_row(session_factory, "legacy_one")

    await adopt(session_factory, store, _SMALL)

    assert await _stored_host(session_factory, "legacy_one") == _HOST
    assert await check_provenance(session_factory, store, _SMALL) == "recorded"
    assert await recorded_collections(session_factory) == {"legacy_one": _SMALL}


async def test_adopt_does_not_stamp_a_legacy_record_built_with_another_model(
    session_factory: Factory,
) -> None:
    store = await _store_with_points(MemoryQdrant(), "legacy_one")
    await _legacy_row(session_factory, "legacy_one", model="text-embedding-3-large")

    with pytest.raises(VectorStoreProvenanceError) as info:
        await adopt(session_factory, store, _SMALL)

    assert info.value.reason == "mismatch"
    assert await _stored_host(session_factory, "legacy_one") is None


async def test_adopt_never_overwrites_a_recorded_host(
    session_factory: Factory,
) -> None:
    store = await _store_with_points(MemoryQdrant(), "legacy_one")
    await adopt(session_factory, store, _SMALL)
    elsewhere = Provenance("text-embedding-3-small", 1536, "Cosine", "other.test")

    with pytest.raises(VectorStoreProvenanceError):
        await adopt(session_factory, store, elsewhere)

    assert await _stored_host(session_factory, "legacy_one") == _HOST


async def test_the_service_refuses_to_boot_on_a_legacy_record(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
) -> None:
    store = await _store_with_points(MemoryQdrant(), "qualified_leads")
    await _legacy_row(session_factory, "qualified_leads")
    monkeypatch.setattr(deps_module, "build_vector_store", lambda *_a: store)

    with pytest.raises(VectorStoreProvenanceError) as info:
        await build_pipeline_deps(worker_settings)

    assert info.value.reason == "host_unrecorded"
