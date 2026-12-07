"""
Embedding provenance of Qdrant collections, and moving between collections.

Vectors from different embedding models must never mix, so every collection
records what produced it. A collection holding points with no record is
refused until an operator adopts it.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.clients.embeddings import Embedder
from leadgen.clients.qdrant import LeadPointPayload
from leadgen.config.settings import Settings, embedding_host
from leadgen.db.engine import session_scope
from leadgen.db.models import VectorCollection
from leadgen.db.repositories.collections import VectorCollectionRepository
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.errors import VectorStoreProvenanceError, VectorStoreSchemaError
from leadgen.domain.schemas import NormalizedDomain
from leadgen.services.indexing import build_point

DEFAULT_REINDEX_BATCH_SIZE: Final[int] = 100

type SessionFactory = async_sessionmaker[AsyncSession]


@dataclass(frozen=True, slots=True)
class Provenance:
    embedding_model: str
    dimension: int
    distance: str
    embedding_host: str | None


class CountableStore(Protocol):
    @property
    def collection_name(self) -> str: ...

    async def points_count(self) -> int: ...


class ManagedStore(CountableStore, Protocol):
    async def collection_exists(self) -> bool: ...

    async def ensure_collection(self) -> None: ...

    async def delete_collection(self) -> None: ...

    async def upsert_lead(
        self,
        *,
        domain: NormalizedDomain,
        vector: Sequence[float],
        payload: LeadPointPayload,
    ) -> object: ...


class ReindexDeps(Protocol):
    @property
    def settings(self) -> Settings: ...

    @property
    def session_factory(self) -> SessionFactory: ...

    @property
    def embedder(self) -> Embedder: ...


class ActiveCollectionError(ValueError):
    """Refusal to delete the collection the service is configured to use."""


@dataclass(frozen=True, slots=True)
class CollectionStatus:
    name: str
    active: bool
    exists: bool
    points: int | None
    provenance: Provenance | None


@dataclass(frozen=True, slots=True)
class ReindexOutcome:
    scanned: int
    upserted: int


def expected_provenance(settings: Settings) -> Provenance:
    return Provenance(
        embedding_model=settings.embedding.model,
        dimension=settings.embedding.dimension,
        distance=settings.qdrant.distance,
        embedding_host=embedding_host(settings.embedding),
    )


def _provenance_of(row: VectorCollection) -> Provenance:
    return Provenance(
        embedding_model=row.embedding_model,
        dimension=row.dimension,
        distance=row.distance,
        embedding_host=row.embedding_host,
    )


async def _recorded(session_factory: SessionFactory, name: str) -> Provenance | None:
    async with session_scope(session_factory) as session:
        row = await VectorCollectionRepository(session).get(name)
        return None if row is None else _provenance_of(row)


async def _record(
    session_factory: SessionFactory, name: str, expected: Provenance
) -> None:
    """Insert the record unless one exists, then require that it matches."""
    async with session_scope(session_factory) as session:
        await VectorCollectionRepository(session).insert_if_absent(
            name=name,
            embedding_model=expected.embedding_model,
            dimension=expected.dimension,
            distance=expected.distance,
            embedding_host=expected.embedding_host,
        )
    if await _recorded(session_factory, name) != expected:
        raise VectorStoreProvenanceError(name)


async def check_provenance(
    session_factory: SessionFactory,
    store: CountableStore,
    expected: Provenance,
) -> Literal["recorded", "unrecorded_empty"]:
    """
    Check an existing collection without writing anything.

    Raises:
        VectorStoreProvenanceError: if the record differs, a legacy record has
            no embedding host, or the collection holds points but has no record.
    """
    name = store.collection_name
    recorded = await _recorded(session_factory, name)
    if recorded is not None:
        if recorded.embedding_host is None:
            raise VectorStoreProvenanceError(name, reason="host_unrecorded")
        if recorded != expected:
            raise VectorStoreProvenanceError(name)
        return "recorded"
    if await store.points_count() > 0:
        raise VectorStoreProvenanceError(name, reason="unadopted")
    return "unrecorded_empty"


async def verify_provenance(
    session_factory: SessionFactory,
    store: CountableStore,
    expected: Provenance,
) -> None:
    """Check a collection, recording its provenance if it is new and empty."""
    state = await check_provenance(session_factory, store, expected)
    if state == "unrecorded_empty":
        await _record(session_factory, store.collection_name, expected)


async def adopt(
    session_factory: SessionFactory,
    store: ManagedStore,
    expected: Provenance,
) -> None:
    """
    Declare that an existing collection was built with the current settings.

    The collection's vector size and distance are verified; the embedding model
    and host cannot be, which is why this is an explicit operator action. A
    legacy record without a host is stamped when everything else matches. An
    existing different record, or a recorded host, is never overwritten.
    """
    name = store.collection_name
    if not await store.collection_exists():
        raise VectorStoreSchemaError(f"collection {name} does not exist")
    await store.ensure_collection()
    recorded = await _recorded(session_factory, name)
    if (
        recorded is not None
        and recorded.embedding_host is None
        and expected.embedding_host is not None
        and recorded.embedding_model == expected.embedding_model
        and recorded.dimension == expected.dimension
        and recorded.distance == expected.distance
    ):
        async with session_scope(session_factory) as session:
            await VectorCollectionRepository(session).stamp_host(
                name, expected.embedding_host
            )
    await _record(session_factory, name, expected)


async def reindex_into(
    deps: ReindexDeps,
    target_store: ManagedStore,
    *,
    batch_size: int = DEFAULT_REINDEX_BATCH_SIZE,
) -> ReindexOutcome:
    """
    Embed every INDEXED lead again and store it in ``target_store``.

    Postgres is not modified: a lead's point id depends only on its domain.
    Safe to run again after a failure. Returns how many leads were read and
    how many points were written.
    """
    await target_store.ensure_collection()
    await verify_provenance(
        deps.session_factory, target_store, expected_provenance(deps.settings)
    )

    scanned = 0
    upserted = 0
    after = None
    while True:
        async with session_scope(deps.session_factory) as session:
            leads = await LeadRepository(session).indexed_after(after, limit=batch_size)
        if not leads:
            return ReindexOutcome(scanned=scanned, upserted=upserted)
        scanned += len(leads)
        points = [build_point(lead) for lead in leads]
        vectors = await deps.embedder.embed([point.text for point in points])
        for point, vector in zip(points, vectors, strict=True):
            await target_store.upsert_lead(
                domain=point.domain, vector=vector, payload=point.payload
            )
            upserted += 1
        after = leads[-1].id


async def drop(
    session_factory: SessionFactory,
    store: ManagedStore,
    *,
    active_name: str,
) -> None:
    """Delete a retired collection and its record. Refuses the active one."""
    name = store.collection_name
    if name == active_name:
        raise ActiveCollectionError("refusing to drop the active collection")
    if await store.collection_exists():
        await store.delete_collection()
    async with session_scope(session_factory) as session:
        await VectorCollectionRepository(session).delete(name)


async def recorded_collections(
    session_factory: SessionFactory,
) -> dict[str, Provenance]:
    async with session_scope(session_factory) as session:
        rows = await VectorCollectionRepository(session).list_all()
        return {row.name: _provenance_of(row) for row in rows}


async def collection_status(
    store: ManagedStore,
    *,
    active_name: str,
    provenance: Provenance | None,
) -> CollectionStatus:
    exists = await store.collection_exists()
    return CollectionStatus(
        name=store.collection_name,
        active=store.collection_name == active_name,
        exists=exists,
        points=await store.points_count() if exists else None,
        provenance=provenance,
    )


__all__ = [
    "DEFAULT_REINDEX_BATCH_SIZE",
    "ActiveCollectionError",
    "CollectionStatus",
    "CountableStore",
    "ManagedStore",
    "Provenance",
    "ReindexDeps",
    "ReindexOutcome",
    "adopt",
    "check_provenance",
    "collection_status",
    "drop",
    "expected_provenance",
    "recorded_collections",
    "reindex_into",
    "verify_provenance",
]
