import asyncio
import math
import uuid
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from typing import Annotated, Final, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from qdrant_client.models import (
    CollectionInfo,
    Distance,
    FieldCondition,
    Filter,
    PayloadSchemaType,
    PointIdsList,
    PointStruct,
    Range,
    VectorParams,
)

from leadgen.config.settings import QdrantConfig
from leadgen.domain.errors import (
    RETRYABLE_HTTP_STATUS,
    UpstreamError,
    VectorStoreSchemaError,
)
from leadgen.domain.schemas import (
    MAX_SEARCH_LIMIT,
    SCORE_MAX,
    SCORE_MIN,
    NormalizedDomain,
    PromptVersion,
    ShortText,
)

_DISTANCE: Final[dict[str, Distance]] = {
    "Cosine": Distance.COSINE,
    "Dot": Distance.DOT,
    "Euclid": Distance.EUCLID,
}


def lead_point_id(domain: NormalizedDomain) -> uuid.UUID:
    """Return a stable point id for a domain, so re-saving it overwrites."""
    return uuid.uuid5(uuid.NAMESPACE_URL, domain)


class LeadPointPayload(BaseModel):
    """The data we store next to each lead's vector in Qdrant."""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    lead_id: str
    domain: NormalizedDomain
    company_name: ShortText
    ai_readiness_score: Annotated[int, Field(ge=SCORE_MIN, le=SCORE_MAX)]
    estimated_tech_maturity: Literal["Legacy", "Modern", "AI-Native"]
    needs_automation: bool
    prompt_version: PromptVersion

    @field_validator("lead_id")
    @classmethod
    def lead_id_must_be_canonical_uuid(cls, v: str) -> str:
        try:
            canonical = str(uuid.UUID(v))
        except ValueError:
            raise ValueError("lead_id must be a canonical lowercase UUID") from None
        if canonical != v:
            raise ValueError("lead_id must be a canonical lowercase UUID")
        return v


class LeadHit(BaseModel):
    """One search result: which lead matched, how well, and its payload."""

    model_config = ConfigDict(frozen=True)

    lead_id: uuid.UUID
    point_id: uuid.UUID
    score: float
    payload: LeadPointPayload


def _classify(exc: BaseException) -> UpstreamError | None:
    """Classify Qdrant exceptions into standard UpstreamErrors."""

    if isinstance(exc, UnexpectedResponse):
        status = exc.status_code
        retryable = status in RETRYABLE_HTTP_STATUS
        return UpstreamError(
            service="qdrant",
            retryable=retryable,
            status_code=status,
            error_type=type(exc).__name__,
        )

    elif isinstance(
        exc,
        (
            ResponseHandlingException,
            httpx.TransportError,
            httpx.TimeoutException,
            TimeoutError,
        ),
    ):
        return UpstreamError(
            retryable=True,
            service="qdrant",
            status_code=None,
            error_type=type(exc).__name__,
        )

    return None


# While another worker is still creating the collection, Qdrant can answer
# briefly with 404/500/503. Wait up to ~2s for it to become readable.
_READY_ATTEMPTS: Final[int] = 10
_READY_DELAY_S: Final[float] = 0.2
_NOT_READY_STATUS: Final[frozenset[int]] = frozenset({404, 500, 503})


@contextmanager
def _translate_errors() -> Generator[None]:
    """Turn Qdrant failures into UpstreamError; let our own bugs through."""
    try:
        yield
    except Exception as exc:
        classified = _classify(exc)
        if classified is None:
            raise
        raise classified from exc


class LeadVectorStore:
    """Async wrapper around one Qdrant collection of qualified leads."""

    def __init__(
        self,
        client: AsyncQdrantClient,
        config: QdrantConfig,
        dimension: int,
        *,
        collection_name: str | None = None,
    ) -> None:
        self._client = client
        self._config = config
        self._dimension = dimension
        self._collection_name = collection_name or config.collection_name

    @property
    def collection_name(self) -> str:
        return self._collection_name

    async def collection_exists(self) -> bool:
        with _translate_errors():
            return await self._client.collection_exists(self._collection_name)

    async def points_count(self) -> int:
        """Exact number of points. Fails if the collection does not exist."""
        with _translate_errors():
            result = await self._client.count(
                collection_name=self._collection_name, exact=True
            )
        return result.count

    async def delete_collection(self) -> None:
        with _translate_errors():
            await self._client.delete_collection(self._collection_name)

    async def ensure_collection(self) -> None:
        """Create the collection and indexes if missing; verify them if present."""
        name = self._collection_name
        expected_distance = _DISTANCE[self._config.distance]

        with _translate_errors():
            if not await self._client.collection_exists(name):
                try:
                    await self._client.create_collection(
                        collection_name=name,
                        vectors_config=VectorParams(
                            size=self._dimension, distance=expected_distance
                        ),
                    )
                except UnexpectedResponse as exc:
                    # 409 = another worker created it first. That's fine.
                    if exc.status_code != 409:
                        raise

            info = await self._get_collection_when_ready(name)
            vectors = info.config.params.vectors

            if not isinstance(vectors, VectorParams):
                raise VectorStoreSchemaError(
                    f"collection {name} does not use a single unnamed vector"
                )
            if vectors.size != self._dimension:
                raise VectorStoreSchemaError(
                    f"collection {name} has vector size {vectors.size}, "
                    f"expected {self._dimension}"
                )
            if vectors.distance != expected_distance:
                raise VectorStoreSchemaError(
                    f"collection {name} uses distance {vectors.distance}, "
                    f"expected {expected_distance}"
                )

            indexes = (
                ("domain", PayloadSchemaType.KEYWORD),
                ("estimated_tech_maturity", PayloadSchemaType.KEYWORD),
                ("ai_readiness_score", PayloadSchemaType.INTEGER),
                ("needs_automation", PayloadSchemaType.BOOL),
            )
            for field_name, schema in indexes:
                await self._client.create_payload_index(
                    collection_name=name,
                    field_name=field_name,
                    field_schema=schema,
                    wait=True,
                )

            after = await self._client.get_collection(name)

            for field_name, schema in indexes:
                entry = after.payload_schema.get(field_name)
                if entry is None or entry.data_type != schema:
                    raise VectorStoreSchemaError(
                        f"collection {name} has the wrong index type on {field_name}"
                    )

    async def _get_collection_when_ready(self, name: str) -> CollectionInfo:
        """Fetch the collection, waiting briefly if it is still being created."""
        for attempt in range(_READY_ATTEMPTS):
            try:
                return await self._client.get_collection(name)
            except UnexpectedResponse as exc:
                is_last = attempt == _READY_ATTEMPTS - 1
                if exc.status_code not in _NOT_READY_STATUS or is_last:
                    raise
                await asyncio.sleep(_READY_DELAY_S)
        raise AssertionError("unreachable")

    async def upsert_lead(
        self,
        *,
        domain: NormalizedDomain,
        vector: Sequence[float],
        payload: LeadPointPayload,
    ) -> uuid.UUID:
        """Insert or overwrite the point for this domain."""
        if len(vector) != self._dimension:
            raise ValueError(
                f"vector has {len(vector)} values, expected {self._dimension}"
            )

        point_id = lead_point_id(domain)
        with _translate_errors():
            await self._client.upsert(
                collection_name=self._collection_name,
                points=[
                    PointStruct(
                        id=str(point_id),
                        vector=list(vector),
                        payload=payload.model_dump(),
                    )
                ],
                wait=True,
            )
        return point_id

    async def delete_lead(self, domain: NormalizedDomain) -> None:
        """Remove the point of this domain; fine when there is none."""
        with _translate_errors():
            await self._client.delete(
                collection_name=self._collection_name,
                points_selector=PointIdsList(points=[str(lead_point_id(domain))]),
                wait=True,
            )

    async def search(
        self,
        vector: Sequence[float],
        *,
        limit: int,
        min_score: int | None = None,
    ) -> list[LeadHit]:
        """Find the leads most similar to a vector, optionally by min score."""
        if not 1 <= limit <= MAX_SEARCH_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_SEARCH_LIMIT}")
        if len(vector) != self._dimension:
            raise ValueError(
                f"vector has {len(vector)} values, expected {self._dimension}"
            )

        query_filter: Filter | None = None
        if min_score is not None:
            query_filter = Filter(
                must=[
                    FieldCondition(key="ai_readiness_score", range=Range(gte=min_score))
                ]
            )

        with _translate_errors():
            response = await self._client.query_points(
                collection_name=self._collection_name,
                query=list(vector),
                query_filter=query_filter,
                limit=limit,
                with_payload=True,
            )

        hits: list[LeadHit] = []
        for point in response.points:
            try:
                point_id = uuid.UUID(str(point.id))
                payload = LeadPointPayload.model_validate(point.payload)
                if point_id != lead_point_id(payload.domain):
                    raise ValueError("point id does not match payload domain")
                hits.append(
                    LeadHit(
                        lead_id=uuid.UUID(payload.lead_id),
                        point_id=point_id,
                        score=point.score,
                        payload=payload,
                    )
                )
            except (ValidationError, ValueError) as exc:
                raise UpstreamError(
                    service="qdrant",
                    retryable=False,
                    status_code=None,
                    error_type="MalformedResponse",
                ) from exc
        return hits

    async def aclose(self) -> None:
        """Close the underlying Qdrant client."""
        await self._client.close()


def build_vector_store(
    config: QdrantConfig, dimension: int, *, collection_name: str | None = None
) -> LeadVectorStore:
    """
    Create a real Qdrant store. The only place the API key is unwrapped.

    ``collection_name`` targets a collection other than the configured one.
    """
    client = AsyncQdrantClient(
        url=str(config.url).rstrip("/"),
        api_key=config.api_key.get_secret_value(),
        timeout=math.ceil(config.timeout_s),
        prefer_grpc=False,
    )
    return LeadVectorStore(client, config, dimension, collection_name=collection_name)


__all__ = [
    "LeadHit",
    "LeadPointPayload",
    "LeadVectorStore",
    "build_vector_store",
    "lead_point_id",
]
