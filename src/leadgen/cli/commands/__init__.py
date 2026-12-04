"""Shared helpers of the command modules."""

import argparse
import asyncio
import re
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Final

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from leadgen.clients.qdrant import LeadVectorStore, build_vector_store
from leadgen.clients.redis import build_redis_client
from leadgen.config.settings import Settings
from leadgen.config.telemetry import instrument_engine
from leadgen.db.engine import build_engine, build_session_factory

EXIT_OK: Final[int] = 0
EXIT_FAILED: Final[int] = 1
EXIT_USAGE: Final[int] = 2

_COLLECTION_NAME: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]{2,62}")

type Subparsers = "argparse._SubParsersAction[argparse.ArgumentParser]"


def out(message: str) -> None:
    sys.stdout.write(f"{message}\n")


def err(message: str) -> None:
    sys.stderr.write(f"{message}\n")


def collection_name(value: str) -> str:
    """argparse type for a Qdrant collection name."""
    if not _COLLECTION_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "use 3-63 lowercase letters, digits or underscores, starting with a letter"
        )
    return value


async def confirm(question: str) -> bool:
    """Ask for a typed "y" or "yes". No input (not a terminal) means no."""
    try:
        answer = await asyncio.to_thread(input, f"{question} [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


def engine_for(settings: Settings) -> AsyncEngine:
    engine = build_engine(
        settings.postgres, application_name=f"{settings.app.service_name}-cli"
    )
    instrument_engine(engine)
    return engine


@asynccontextmanager
async def database(
    settings: Settings,
) -> AsyncGenerator[async_sessionmaker[AsyncSession]]:
    engine = engine_for(settings)
    try:
        yield build_session_factory(engine)
    finally:
        await engine.dispose()


@asynccontextmanager
async def redis_client(settings: Settings) -> AsyncGenerator[Redis]:
    client = build_redis_client(settings.redis)
    try:
        yield client
    finally:
        await client.aclose()


@asynccontextmanager
async def vector_store(
    settings: Settings, name: str | None = None
) -> AsyncGenerator[LeadVectorStore]:
    store = build_vector_store(
        settings.qdrant, settings.embedding.dimension, collection_name=name
    )
    try:
        yield store
    finally:
        await store.aclose()


__all__ = [
    "EXIT_FAILED",
    "EXIT_OK",
    "EXIT_USAGE",
    "Subparsers",
    "collection_name",
    "confirm",
    "database",
    "engine_for",
    "err",
    "out",
    "redis_client",
    "vector_store",
]
