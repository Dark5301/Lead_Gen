"""``leadgen index``: manage Qdrant collections and their provenance."""

import argparse
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.cli.commands import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_USAGE,
    Subparsers,
    collection_name,
    database,
    err,
    out,
    vector_store,
)
from leadgen.clients.embeddings import Embedder, build_embedder
from leadgen.config.settings import Settings
from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.services.vector_admin import (
    ActiveCollectionError,
    adopt,
    collection_status,
    drop,
    expected_provenance,
    recorded_collections,
    reindex_into,
)
from leadgen.utils.domains import warm_psl


@dataclass(frozen=True, slots=True)
class _ReindexDeps:
    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    embedder: Embedder


async def status(args: argparse.Namespace, settings: Settings) -> int:
    active = settings.qdrant.collection_name
    expected = expected_provenance(settings)
    async with database(settings) as session_factory:
        recorded = await recorded_collections(session_factory)
    for name in sorted({*recorded, active}):
        async with vector_store(settings, name) as store:
            info = await collection_status(
                store, active_name=active, provenance=recorded.get(name)
            )
        line = (
            f"{info.name} active={'yes' if info.active else 'no'} "
            f"exists={'yes' if info.exists else 'no'} "
            f"points={'-' if info.points is None else info.points}"
        )
        record = info.provenance
        if record is None:
            out(f"{line} provenance=none")
            continue
        out(
            f"{line} model={record.embedding_model} dimension={record.dimension} "
            f"distance={record.distance} "
            f"host={record.embedding_host or 'unrecorded'} "
            f"matches_settings={'yes' if record == expected else 'no'}"
        )
    return EXIT_OK


async def adopt_collection(args: argparse.Namespace, settings: Settings) -> int:
    expected = expected_provenance(settings)
    async with (
        database(settings) as session_factory,
        vector_store(settings, args.collection) as store,
    ):
        await adopt(session_factory, store, expected)
    out(
        f"adopted {args.collection} model={expected.embedding_model} "
        f"dimension={expected.dimension} distance={expected.distance} "
        f"host={expected.embedding_host}"
    )
    return EXIT_OK


async def reindex(args: argparse.Namespace, settings: Settings) -> int:
    warm_psl()
    async with database(settings) as session_factory:
        async with session_scope(session_factory) as session:
            total = await LeadRepository(session).count_in_status(LeadStatus.INDEXED)
        out(f"indexed leads: {total}")
        if not args.yes:
            err(
                f"pass --yes to embed them into {args.target} "
                f"with {settings.embedding.model}"
            )
            return EXIT_USAGE
        embedder = build_embedder(settings.embedding)
        try:
            async with vector_store(settings, args.target) as store:
                outcome = await reindex_into(
                    _ReindexDeps(settings, session_factory, embedder), store
                )
                actual = await store.points_count()
        finally:
            await embedder.aclose()
        # Counted again: leads may have been indexed while this ran.
        async with session_scope(session_factory) as session:
            expected = await LeadRepository(session).count_in_status(LeadStatus.INDEXED)
    out(f"reindexed {outcome.upserted} leads into {args.target}")
    if actual != expected:
        err(f"count mismatch: points={actual} indexed leads={expected}")
        return EXIT_FAILED
    return EXIT_OK


async def drop_collection(args: argparse.Namespace, settings: Settings) -> int:
    if args.confirm != args.collection:
        err("--confirm must repeat the collection name")
        return EXIT_USAGE
    try:
        async with (
            database(settings) as session_factory,
            vector_store(settings, args.collection) as store,
        ):
            await drop(
                session_factory, store, active_name=settings.qdrant.collection_name
            )
    except ActiveCollectionError as exc:
        err(str(exc))
        return EXIT_USAGE
    out(f"dropped {args.collection}")
    return EXIT_OK


def register(commands: Subparsers) -> None:
    parser = commands.add_parser("index", help="manage vector collections")
    actions = parser.add_subparsers(dest="action", required=True)

    show = actions.add_parser("status", help="list collections and provenance")
    show.set_defaults(handler=status)

    take = actions.add_parser(
        "adopt", help="record that a collection was built with the current settings"
    )
    take.add_argument("--collection", type=collection_name, required=True)
    take.add_argument("--yes", action="store_true", required=True)
    take.set_defaults(handler=adopt_collection)

    rebuild = actions.add_parser(
        "reindex", help="embed all indexed leads into another collection"
    )
    rebuild.add_argument("--target", type=collection_name, required=True)
    rebuild.add_argument("--yes", action="store_true", help="required to start")
    rebuild.set_defaults(handler=reindex)

    remove = actions.add_parser("drop", help="delete a retired collection")
    remove.add_argument("--collection", type=collection_name, required=True)
    remove.add_argument("--confirm", required=True, help="repeat the collection name")
    remove.set_defaults(handler=drop_collection)
