import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from qdrant_client.models import Distance, PayloadSchemaType, VectorParams

from leadgen.clients import qdrant as qdrant_module
from leadgen.clients.qdrant import (
    LeadHit,
    LeadPointPayload,
    LeadVectorStore,
    _classify,
    build_vector_store,
    lead_point_id,
)
from leadgen.config.settings import QdrantConfig
from leadgen.domain.errors import UpstreamError, VectorStoreSchemaError

DIM = 8


def _config(**overrides: Any) -> QdrantConfig:
    return QdrantConfig(
        url="http://localhost:6333", api_key=SecretStr("k"), **overrides
    )


def _payload(**overrides: Any) -> LeadPointPayload:
    data: dict[str, Any] = {
        "lead_id": str(uuid.uuid4()),  # <-- THIS IS THE ONLY CHANGED LINE
        "domain": "acme.com",
        "company_name": "Acme",
        "ai_readiness_score": 7,
        "estimated_tech_maturity": "Modern",
        "needs_automation": True,
        "prompt_version": "v1",
    }
    data.update(overrides)
    return LeadPointPayload(**data)


def _unexpected(status: int) -> UnexpectedResponse:
    return UnexpectedResponse(status, "reason", b"", httpx.Headers())


class FakeClient:
    def __init__(
        self,
        *,
        exists: bool = True,
        size: int = DIM,
        distance: Distance = Distance.COSINE,
        create_exc: BaseException | None = None,
        error: BaseException | None = None,
        points: list[Any] | None = None,
        get_errors: list[BaseException] | None = None,
        schema_overrides: dict[str, Any] | None = None,
    ) -> None:
        self.exists = exists
        self.size = size
        self.distance = distance
        self.create_exc = create_exc
        self.error = error
        self.points = points if points is not None else []
        self.created: list[dict[str, Any]] = []
        self.indexes: list[tuple[str, Any]] = []
        self.upserts: list[dict[str, Any]] = []
        self.queries: list[dict[str, Any]] = []
        self.closed = False
        self.get_errors = list(get_errors or [])
        self.schema_overrides = schema_overrides or {}
        self.get_calls = 0
        self.index_waits: list[bool | None] = []

    async def collection_exists(self, name: str) -> bool:
        if self.error is not None:
            raise self.error
        return self.exists

    async def create_collection(self, **kwargs: Any) -> None:
        self.created.append(kwargs)
        if self.create_exc is not None:
            raise self.create_exc

    async def get_collection(self, name: str) -> Any:
        self.get_calls += 1
        if self.get_errors:
            raise self.get_errors.pop(0)
        vectors = VectorParams(size=self.size, distance=self.distance)
        payload_schema = {
            field: SimpleNamespace(data_type=data_type)
            for field, data_type in self.indexes
        }
        for field, data_type in self.schema_overrides.items():
            payload_schema[field] = SimpleNamespace(data_type=data_type)
        return SimpleNamespace(
            config=SimpleNamespace(params=SimpleNamespace(vectors=vectors)),
            payload_schema=payload_schema,
        )

    async def create_payload_index(
        self,
        collection_name: str,
        field_name: str,
        field_schema: Any,
        wait: bool | None = None,
    ) -> None:
        self.indexes.append((field_name, field_schema))
        self.index_waits.append(wait)

    async def upsert(self, **kwargs: Any) -> None:
        if self.error is not None:
            raise self.error
        self.upserts.append(kwargs)

    async def query_points(self, **kwargs: Any) -> Any:
        if self.error is not None:
            raise self.error
        self.queries.append(kwargs)
        return SimpleNamespace(points=self.points)

    async def close(self) -> None:
        self.closed = True


def _store(client: Any, **config_overrides: Any) -> LeadVectorStore:
    return LeadVectorStore(client, _config(**config_overrides), DIM)


def _point(payload: Any, score: float = 0.9, point_id: str | None = None) -> Any:
    return SimpleNamespace(
        id=point_id or str(lead_point_id("acme.com")),
        score=score,
        payload=payload,
    )


# ---- point id -------------------------------------------------------------


def test_lead_point_id_is_stable_and_domain_specific() -> None:
    assert lead_point_id("acme.com") == lead_point_id("acme.com")
    assert lead_point_id("acme.com") != lead_point_id("other.com")
    assert lead_point_id("acme.com") == uuid.UUID(
        "99eed716-23c1-5a5a-b3f4-0466130ed3ae"
    )


# ---- models ---------------------------------------------------------------


def test_payload_is_strict() -> None:
    with pytest.raises(ValidationError):
        _payload(ai_readiness_score="7")
    with pytest.raises(ValidationError):
        _payload(needs_automation=1)


@pytest.mark.parametrize("bad", [0, 11])
def test_payload_score_range(bad: int) -> None:
    with pytest.raises(ValidationError):
        _payload(ai_readiness_score=bad)


def test_payload_rejects_extra_fields_and_bad_values() -> None:
    with pytest.raises(ValidationError):
        _payload(surprise="x")
    with pytest.raises(ValidationError):
        _payload(estimated_tech_maturity="Ancient")
    with pytest.raises(ValidationError):
        _payload(domain="not a domain")
    with pytest.raises(ValidationError):
        _payload(prompt_version="one")


def test_validation_errors_hide_input() -> None:
    with pytest.raises(ValidationError) as info:
        _payload(company_name="", ai_readiness_score=99)
    assert "99" not in str(info.value)


# ---- _classify ------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(429, True), (500, True), (503, True), (400, False), (401, False), (409, False)],
)
def test_classify_unexpected_response(status: int, retryable: bool) -> None:
    result = _classify(_unexpected(status))
    assert result is not None
    assert result.retryable is retryable
    assert result.status_code == status
    assert result.service == "qdrant"


@pytest.mark.parametrize(
    "exc",
    [
        ResponseHandlingException(httpx.ConnectError("down")),
        httpx.ConnectTimeout("slow"),
        httpx.ConnectError("down"),
        TimeoutError(),
    ],
)
def test_classify_network_errors_are_retryable(exc: BaseException) -> None:
    result = _classify(exc)
    assert result is not None
    assert result.retryable is True
    assert result.status_code is None


def test_classify_unknown_returns_none() -> None:
    assert _classify(KeyError("bug")) is None


# ---- ensure_collection ----------------------------------------------------


async def test_ensure_collection_creates_missing_collection() -> None:
    client = FakeClient(exists=False)
    await _store(client).ensure_collection()

    assert len(client.created) == 1
    created = client.created[0]
    assert created["collection_name"] == "qualified_leads"
    assert created["vectors_config"].size == DIM
    assert created["vectors_config"].distance == Distance.COSINE


async def test_ensure_collection_skips_creation_when_present() -> None:
    client = FakeClient(exists=True)
    await _store(client).ensure_collection()
    assert client.created == []


async def test_ensure_collection_creates_the_four_payload_indexes() -> None:
    client = FakeClient()
    await _store(client).ensure_collection()
    assert dict(client.indexes) == {
        "domain": PayloadSchemaType.KEYWORD,
        "estimated_tech_maturity": PayloadSchemaType.KEYWORD,
        "ai_readiness_score": PayloadSchemaType.INTEGER,
        "needs_automation": PayloadSchemaType.BOOL,
    }


async def test_ensure_collection_is_idempotent_and_concurrency_safe() -> None:
    client = FakeClient()
    store = _store(client)
    await asyncio.gather(store.ensure_collection(), store.ensure_collection())
    await store.ensure_collection()


async def test_ensure_collection_tolerates_409_race() -> None:
    client = FakeClient(exists=False, create_exc=_unexpected(409))
    await _store(client).ensure_collection()
    assert len(client.created) == 1


async def test_ensure_collection_wraps_other_create_errors() -> None:
    client = FakeClient(exists=False, create_exc=_unexpected(500))
    with pytest.raises(UpstreamError) as info:
        await _store(client).ensure_collection()
    assert info.value.retryable is True
    assert info.value.status_code == 500


async def test_ensure_collection_rejects_wrong_dimension() -> None:
    with pytest.raises(VectorStoreSchemaError):
        await _store(FakeClient(size=DIM + 1)).ensure_collection()


async def test_ensure_collection_rejects_wrong_distance() -> None:
    with pytest.raises(VectorStoreSchemaError):
        await _store(FakeClient(distance=Distance.DOT)).ensure_collection()


async def test_distance_setting_is_mapped_explicitly() -> None:
    client = FakeClient(exists=False, distance=Distance.DOT)
    await _store(client, distance="Dot").ensure_collection()
    assert client.created[0]["vectors_config"].distance == Distance.DOT


async def test_schema_error_is_never_wrapped_as_upstream_error() -> None:
    with pytest.raises(VectorStoreSchemaError):
        await _store(FakeClient(size=1)).ensure_collection()


# ---- upsert_lead ----------------------------------------------------------


async def test_upsert_uses_stable_id_payload_and_wait() -> None:
    client = FakeClient()
    payload = _payload()

    point_id = await _store(client).upsert_lead(
        domain="acme.com", vector=[0.1] * DIM, payload=payload
    )

    assert point_id == lead_point_id("acme.com")
    call = client.upserts[0]
    assert call["wait"] is True
    assert call["collection_name"] == "qualified_leads"
    point = call["points"][0]
    assert str(point.id) == str(point_id)
    assert point.payload == payload.model_dump()
    assert len(point.vector) == DIM


async def test_upsert_rejects_wrong_vector_length_before_network() -> None:
    client = FakeClient()
    with pytest.raises(ValueError, match="expected"):
        await _store(client).upsert_lead(
            domain="acme.com", vector=[0.1], payload=_payload()
        )
    assert client.upserts == []


async def test_upsert_wraps_upstream_errors_and_hides_details() -> None:
    original = httpx.ConnectTimeout("secret-detail")
    with pytest.raises(UpstreamError) as info:
        await _store(FakeClient(error=original)).upsert_lead(
            domain="acme.com", vector=[0.1] * DIM, payload=_payload()
        )
    assert info.value.__cause__ is original
    assert "secret-detail" not in str(info.value)


async def test_upsert_lets_unknown_errors_through() -> None:
    with pytest.raises(KeyError):
        await _store(FakeClient(error=KeyError("bug"))).upsert_lead(
            domain="acme.com", vector=[0.1] * DIM, payload=_payload()
        )


# ---- search ---------------------------------------------------------------


@pytest.mark.parametrize("limit", [0, -1, 51, 1000])
async def test_search_rejects_bad_limit(limit: int) -> None:
    client = FakeClient()
    with pytest.raises(ValueError, match="limit"):
        await _store(client).search([0.1] * DIM, limit=limit)
    assert client.queries == []


async def test_search_rejects_wrong_vector_length() -> None:
    with pytest.raises(ValueError, match="expected"):
        await _store(FakeClient()).search([0.1], limit=5)


@pytest.mark.parametrize("limit", [1, 50])
async def test_search_accepts_limit_bounds(limit: int) -> None:
    await _store(FakeClient()).search([0.1] * DIM, limit=limit)


async def test_search_without_min_score_has_no_filter() -> None:
    client = FakeClient()
    await _store(client).search([0.1] * DIM, limit=5)
    query = client.queries[0]
    assert query["query_filter"] is None
    assert query["with_payload"] is True
    assert query["limit"] == 5


async def test_search_with_min_score_filters_on_ai_readiness_score() -> None:
    client = FakeClient()
    await _store(client).search([0.1] * DIM, limit=5, min_score=7)
    condition = client.queries[0]["query_filter"].must[0]
    assert condition.key == "ai_readiness_score"
    assert condition.range.gte == 7


async def test_search_returns_validated_hits() -> None:
    payload = _payload()
    client = FakeClient(points=[_point(payload.model_dump(), score=0.75)])

    hits = await _store(client).search([0.1] * DIM, limit=5)

    assert len(hits) == 1
    assert isinstance(hits[0], LeadHit)
    assert hits[0].score == 0.75
    assert hits[0].lead_id == uuid.UUID(payload.lead_id)  # <-- NEW
    assert hits[0].point_id == lead_point_id("acme.com")  # <-- NEW
    assert hits[0].payload == payload


async def test_search_with_no_matches_returns_empty_list() -> None:
    assert await _store(FakeClient()).search([0.1] * DIM, limit=5) == []


@pytest.mark.parametrize(
    "bad_payload",
    [{"nope": 1}, None, {**_payload().model_dump(), "ai_readiness_score": "7"}],
)
async def test_search_malformed_payload_raises_terminal_error(
    bad_payload: Any,
) -> None:
    client = FakeClient(points=[_point(bad_payload)])
    with pytest.raises(UpstreamError) as info:
        await _store(client).search([0.1] * DIM, limit=5)
    assert info.value.error_type == "MalformedResponse"
    assert info.value.retryable is False
    assert info.value.service == "qdrant"


async def test_search_wraps_upstream_errors() -> None:
    with pytest.raises(UpstreamError) as info:
        await _store(FakeClient(error=_unexpected(503))).search([0.1] * DIM, limit=5)
    assert info.value.retryable is True


# ---- factory & lifecycle --------------------------------------------------


async def test_aclose_closes_client() -> None:
    client = FakeClient()
    await _store(client).aclose()
    assert client.closed is True


def test_build_vector_store_passes_locked_client_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class CapturingClient:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(qdrant_module, "AsyncQdrantClient", CapturingClient)

    store = build_vector_store(_config(), DIM)

    assert isinstance(store, LeadVectorStore)
    assert captured == {
        "url": "http://localhost:6333",
        "api_key": "k",
        "timeout": 10,
        "prefer_grpc": False,
    }


def test_build_vector_store_rounds_timeout_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class CapturingClient:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(qdrant_module, "AsyncQdrantClient", CapturingClient)
    build_vector_store(_config(timeout_s=2.2), DIM)
    assert captured["timeout"] == 3


@pytest.fixture
def no_ready_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qdrant_module, "_READY_DELAY_S", 0.0)


@pytest.mark.usefixtures("no_ready_delay")
async def test_ready_wait_survives_two_404s() -> None:
    client = FakeClient(get_errors=[_unexpected(404), _unexpected(404)])
    await _store(client).ensure_collection()
    assert client.get_calls == 4  # 3 readiness attempts + 1 index check


@pytest.mark.usefixtures("no_ready_delay")
async def test_ready_wait_gives_up_after_ten_503s() -> None:
    client = FakeClient(get_errors=[_unexpected(503) for _ in range(10)])
    with pytest.raises(UpstreamError) as info:
        await _store(client).ensure_collection()
    assert info.value.retryable is True
    assert info.value.status_code == 503
    assert client.get_calls == 10


async def test_ready_wait_does_not_retry_a_400() -> None:
    client = FakeClient(get_errors=[_unexpected(400)])
    with pytest.raises(UpstreamError) as info:
        await _store(client).ensure_collection()
    assert info.value.retryable is False
    assert client.get_calls == 1


async def test_ensure_collection_rejects_wrong_payload_index_type() -> None:
    client = FakeClient(
        schema_overrides={"ai_readiness_score": PayloadSchemaType.KEYWORD}
    )
    with pytest.raises(VectorStoreSchemaError):
        await _store(client).ensure_collection()


@pytest.mark.parametrize("bad", ["abc", str(uuid.uuid4()).upper(), uuid.uuid4().hex])
def test_payload_lead_id_must_be_a_canonical_uuid(bad: str) -> None:
    with pytest.raises(ValidationError):
        _payload(lead_id=bad)


async def test_search_rejects_point_id_that_does_not_match_the_domain() -> None:
    payload = _payload()
    client = FakeClient(
        points=[_point(payload.model_dump(), point_id=str(uuid.uuid4()))]
    )
    with pytest.raises(UpstreamError) as info:
        await _store(client).search([0.1] * DIM, limit=5)
    assert info.value.error_type == "MalformedResponse"
    assert info.value.retryable is False


async def test_payload_indexes_are_created_with_wait_true() -> None:
    client = FakeClient()
    await _store(client).ensure_collection()
    assert client.index_waits == [True, True, True, True]


class _AdminClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def collection_exists(self, name: str) -> bool:
        self.calls.append(("exists", name))
        return True

    async def count(self, *, collection_name: str, exact: bool) -> Any:
        self.calls.append(("count", (collection_name, exact)))
        return SimpleNamespace(count=42)

    async def delete_collection(self, name: str) -> bool:
        self.calls.append(("delete", name))
        return True


async def test_collection_administration_targets_the_chosen_collection() -> None:
    client = _AdminClient()
    store = LeadVectorStore(
        client,  # type: ignore[arg-type]
        _config(),
        DIM,
        collection_name="other_one",
    )

    assert store.collection_name == "other_one"
    assert await store.collection_exists() is True
    assert await store.points_count() == 42
    await store.delete_collection()

    assert client.calls == [
        ("exists", "other_one"),
        ("count", ("other_one", True)),
        ("delete", "other_one"),
    ]


def test_the_configured_collection_is_the_default() -> None:
    store = LeadVectorStore(_AdminClient(), _config(), DIM)  # type: ignore[arg-type]

    assert store.collection_name == "qualified_leads"


async def test_administration_errors_are_translated() -> None:
    class _Missing(_AdminClient):
        async def count(self, *, collection_name: str, exact: bool) -> Any:
            raise _unexpected(404)

    store = LeadVectorStore(_Missing(), _config(), DIM)  # type: ignore[arg-type]

    with pytest.raises(UpstreamError) as info:
        await store.points_count()
    assert info.value.service == "qdrant"
    assert info.value.retryable is False
