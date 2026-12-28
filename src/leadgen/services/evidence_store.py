"""
What one research of a lead remembers between attempts (LG-020).

Two Redis keys per research, for 24 hours: the credits it used and what it found so
far. A retry spends only what is left, and scores finished evidence without looking
anything up again. Page text is kept here and never in Postgres; the company card,
which holds names, is not kept at all.
"""

import base64
import logging
import uuid
import zlib
from typing import Final

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from leadgen.clients.tavily import SourceDocument
from leadgen.domain.research_schemas import ResearchRecord
from leadgen.domain.schemas import InternalContract, NormalizedDomain, SourceUrl

MEMORY_TTL_S: Final[int] = 24 * 3600
# Enough for every check and for the website contacts, which read less.
MAX_STORED_PAGE_CHARS: Final[int] = 30_000

_logger = logging.getLogger(__name__)


class StoredPage(InternalContract):
    url: SourceUrl
    title: str
    text: str
    linked_domains: tuple[NormalizedDomain, ...] = ()

    @classmethod
    def of(cls, document: SourceDocument) -> StoredPage:
        return cls(
            url=str(document.url),
            title=document.title,
            text=document.text[:MAX_STORED_PAGE_CHARS],
            linked_domains=tuple(sorted(document.linked_domains)),
        )

    def document(self) -> SourceDocument:
        return SourceDocument.model_validate(
            {
                "url": self.url,
                "title": self.title,
                "text": self.text,
                "used_raw": True,
                "linked_domains": frozenset(self.linked_domains),
            }
        )


class StoredLink(InternalContract):
    url: str
    label: str


class StoredResearch(InternalContract):
    """``record`` is missing until the first turn of the agent is finished."""

    # The pages of the first pass, or every own page once there is a record.
    pages: tuple[StoredPage, ...]
    # The unread pages of the company's site, for a loop that starts again.
    links: tuple[StoredLink, ...] = ()
    site_listed: bool = False
    # Every site the homepage links to, for the duplicate check.
    linked_domains: tuple[NormalizedDomain, ...] = ()
    excerpts: tuple[StoredPage, ...] = ()
    record: ResearchRecord | None = None


def _pack(stored: StoredResearch) -> str:
    return base64.b85encode(zlib.compress(stored.model_dump_json().encode())).decode()


def _unpack(value: str | bytes) -> StoredResearch | None:
    try:
        return StoredResearch.model_validate_json(
            zlib.decompress(base64.b85decode(value))
        )
    except (ValidationError, ValueError, zlib.error) as exc:
        # Written by another version, or damaged: research again with what is left.
        _logger.warning("stored research unreadable error_type=%s", type(exc).__name__)
        return None


class ResearchMemory:
    """
    ``research_id`` is the id of a "Research again"; None is the first run.

    Reading fails when Redis fails, so the task is retried and nothing is spent
    twice. Writing is best effort, like all bookkeeping of money already spent.
    """

    def __init__(
        self, redis: Redis, lead_id: uuid.UUID, research_id: uuid.UUID | None = None
    ) -> None:
        self._redis = redis
        key = f"leadgen:research:{lead_id}:{research_id or 'run'}"
        self._credits_key = f"{key}:credits"
        self._evidence_key = f"{key}:evidence"
        self.credits_used = 0
        self.stored: StoredResearch | None = None

    async def load(self) -> None:
        used, evidence = await self._redis.mget(self._credits_key, self._evidence_key)
        self.credits_used = int(used or 0)
        self.stored = _unpack(evidence) if evidence else None

    @property
    def finished(self) -> bool:
        """There is evidence to score, so no more credits are needed."""
        return self.stored is not None and self.stored.record is not None

    async def _write(self, key: str, value: str | int) -> None:
        try:
            await self._redis.set(key, value, ex=MEMORY_TTL_S)
        except RedisError as exc:
            _logger.warning("research not remembered error_type=%s", type(exc).__name__)

    async def note_credits(self, used: int) -> None:
        self.credits_used = used
        await self._write(self._credits_key, used)

    async def save(self, stored: StoredResearch) -> None:
        self.stored = stored
        await self._write(self._evidence_key, _pack(stored))

    async def clear(self) -> None:
        """Once the result is stored. What this misses goes away after a day."""
        try:
            await self._redis.delete(self._credits_key, self._evidence_key)
        except RedisError as exc:
            _logger.warning("research not cleared error_type=%s", type(exc).__name__)


__all__ = [
    "MAX_STORED_PAGE_CHARS",
    "MEMORY_TTL_S",
    "ResearchMemory",
    "StoredLink",
    "StoredPage",
    "StoredResearch",
]
