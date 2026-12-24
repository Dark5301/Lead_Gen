import asyncio
import base64
import struct
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import openai
import pytest
from pydantic import SecretStr

from leadgen.clients.embeddings import (
    EMBED_TIMEOUT_S,
    MAX_EMBED_INPUT_CHARS,
    OpenAIEmbedder,
    _classify,
    build_embedder,
)
from leadgen.config.settings import EmbeddingConfig
from leadgen.domain.errors import UpstreamError

DIM = 64
REQUEST: Any = httpx.Request("POST", "https://api.openai.com/v1/embeddings")


def _make(sdk: Any, **overrides: Any) -> OpenAIEmbedder:
    config = EmbeddingConfig(
        api_key=SecretStr("sk-test"), dimension=DIM, batch_size=2, **overrides
    )
    return OpenAIEmbedder(sdk, config)


class FakeEmbeddingsAPI:
    def __init__(
        self,
        dim: int = DIM,
        exc: BaseException | None = None,
        reverse: bool = False,
        drop_last: bool = False,
    ) -> None:
        self.dim = dim
        self.exc = exc
        self.reverse = reverse
        self.drop_last = drop_last
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.exc is not None:
            raise self.exc
        inputs: list[str] = kwargs["input"]
        items = [
            SimpleNamespace(index=i, embedding=[float(i)] * self.dim)
            for i in range(len(inputs))
        ]
        if self.drop_last:
            items = items[:-1]
        if self.reverse:
            items.reverse()
        return SimpleNamespace(data=items)


class FakeSDK:
    def __init__(self, **kwargs: Any) -> None:
        self.embeddings = FakeEmbeddingsAPI(**kwargs)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def test_dimension_comes_from_config() -> None:
    assert _make(FakeSDK()).dimension == DIM


async def test_empty_texts_rejected_without_network_call() -> None:
    sdk = FakeSDK()
    with pytest.raises(ValueError, match="must not be empty"):
        await _make(sdk).embed([])
    assert sdk.embeddings.calls == []


async def test_blank_text_rejected_without_network_call() -> None:
    sdk = FakeSDK()
    with pytest.raises(ValueError, match="is blank"):
        await _make(sdk).embed(["ok", "   "])
    assert sdk.embeddings.calls == []


async def test_uses_configured_model_and_dimensions() -> None:
    sdk = FakeSDK()
    await _make(sdk).embed(["hello"])
    call = sdk.embeddings.calls[0]
    assert call["model"] == "text-embedding-3-small"
    assert call["dimensions"] == DIM
    assert call["input"] == ["hello"]


async def test_long_text_is_truncated() -> None:
    sdk = FakeSDK()
    await _make(sdk).embed(["a" * (MAX_EMBED_INPUT_CHARS + 5000)])
    assert len(sdk.embeddings.calls[0]["input"][0]) == MAX_EMBED_INPUT_CHARS


async def test_texts_are_batched() -> None:
    sdk = FakeSDK()
    vectors = await _make(sdk).embed(["a", "b", "c", "d", "e"])
    assert [len(c["input"]) for c in sdk.embeddings.calls] == [2, 2, 1]
    assert len(vectors) == 5
    assert all(len(v) == DIM for v in vectors)


async def test_results_sorted_by_index() -> None:
    sdk = FakeSDK(reverse=True)
    vectors = await _make(sdk).embed(["a", "b"])
    assert vectors[0][0] == 0.0
    assert vectors[1][0] == 1.0


MISSING = "missing"


def _reply(indexes: list[Any]) -> Any:
    """The real SDK on a reply whose n-th item holds the value n, encoded as asked."""

    def item(position: int, index: Any) -> dict[str, Any]:
        packed = struct.pack(f"<{DIM}f", *[float(position)] * DIM)
        fields = {"object": "embedding", "embedding": base64.b64encode(packed).decode()}
        return fields if index == MISSING else {**fields, "index": index}

    data = [item(position, index) for position, index in enumerate(indexes)]
    body = {"object": "list", "model": "m", "data": data}
    transport = httpx2.MockTransport(lambda _request: httpx2.Response(200, json=body))
    return openai.AsyncOpenAI(
        api_key="sk-test",
        base_url="https://embeddings.test/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=transport),
    )


async def _positions(indexes: list[Any], texts: int) -> list[float]:
    """Which item of the reply each text got."""
    config = EmbeddingConfig(
        api_key=SecretStr("sk-test"), dimension=DIM, batch_size=max(texts, 1)
    )
    embedder = OpenAIEmbedder(_reply(indexes), config)
    try:
        vectors = await embedder.embed([f"text {n}" for n in range(texts)])
    finally:
        await embedder.aclose()
    assert all(vector == [vector[0]] * DIM for vector in vectors)
    return [vector[0] for vector in vectors]


@pytest.mark.parametrize(
    ("indexes", "expected"),
    [
        pytest.param([0, 1, 2], [0, 1, 2], id="openai"),
        pytest.param([2, 0, 1], [1, 2, 0], id="openai-shuffled"),
        pytest.param([MISSING, 1, 2], [0, 1, 2], id="gemini"),
        pytest.param([None, 1, 2], [0, 1, 2], id="null-is-missing"),
        pytest.param([2, MISSING, 1], [1, 2, 0], id="one-missing-shuffled"),
        pytest.param([MISSING] * 3, [0, 1, 2], id="all-missing"),
        pytest.param([0], [0], id="one-text"),
        pytest.param([MISSING], [0], id="one-text-missing"),
        pytest.param([7], [0], id="one-text-any-index"),
    ],
)
async def test_vectors_follow_the_order_of_the_texts(
    indexes: list[Any], expected: list[float]
) -> None:
    assert await _positions(indexes, len(indexes)) == expected


@pytest.mark.parametrize(
    ("indexes", "texts"),
    [
        pytest.param([0, 0, 1], 3, id="repeated"),
        pytest.param([1, 2, 3], 3, id="from-one"),
        pytest.param([0, 1, 3], 3, id="gap"),
        pytest.param([-1, 0, 1], 3, id="negative"),
        pytest.param([MISSING, 0, 1], 3, id="one-missing-but-zero-given"),
        pytest.param([MISSING, 1, 3], 3, id="one-missing-and-a-gap"),
        pytest.param([MISSING, MISSING, 2], 3, id="two-missing"),
        pytest.param(["0", "1", "2"], 3, id="text-index"),
        pytest.param([MISSING], 2, id="too-few"),
        pytest.param([MISSING, 1, 2], 2, id="too-many"),
        pytest.param([0, 1], 1, id="two-for-one-text"),
    ],
)
async def test_an_unclear_order_is_refused(indexes: list[Any], texts: int) -> None:
    with pytest.raises(UpstreamError) as info:
        await _positions(indexes, texts)
    assert info.value.error_type == "MalformedResponse"
    assert info.value.retryable is False


async def test_wrong_dimension_raises_terminal_error() -> None:
    with pytest.raises(UpstreamError) as info:
        await _make(FakeSDK(dim=DIM + 1)).embed(["a"])
    assert info.value.error_type == "DimensionMismatch"
    assert info.value.retryable is False
    assert info.value.service == "embeddings"


async def test_missing_vectors_raise_terminal_error() -> None:
    with pytest.raises(UpstreamError) as info:
        await _make(FakeSDK(drop_last=True)).embed(["a", "b"])
    assert info.value.error_type == "MalformedResponse"
    assert info.value.retryable is False


async def test_sdk_error_is_wrapped_and_chained() -> None:
    original = httpx.ConnectTimeout("secret-detail")
    with pytest.raises(UpstreamError) as info:
        await _make(FakeSDK(exc=original)).embed(["a"])
    assert info.value.retryable is True
    assert info.value.__cause__ is original
    assert "secret-detail" not in str(info.value)


async def test_unknown_error_propagates_unwrapped() -> None:
    with pytest.raises(KeyError):
        await _make(FakeSDK(exc=KeyError("bug"))).embed(["a"])


async def test_aclose_closes_sdk() -> None:
    sdk = FakeSDK()
    await _make(sdk).aclose()
    assert sdk.closed is True


async def test_build_embedder_disables_sdk_retries() -> None:
    embedder = build_embedder(EmbeddingConfig(api_key=SecretStr("sk-test")))
    assert isinstance(embedder, OpenAIEmbedder)
    assert embedder._sdk.max_retries == 0
    assert embedder._sdk.timeout == EMBED_TIMEOUT_S
    await embedder.aclose()


def _status_error(cls: type[openai.APIStatusError], status: int) -> Exception:
    response: Any = httpx.Response(status, request=REQUEST)
    return cls("x", response=response, body=None)


@pytest.mark.parametrize(
    ("cls", "status", "retryable"),
    [
        (openai.RateLimitError, 429, True),
        (openai.InternalServerError, 500, True),
        (openai.InternalServerError, 501, False),
        (openai.InternalServerError, 503, True),
        (openai.InternalServerError, 505, False),
        (openai.AuthenticationError, 401, False),
        (openai.PermissionDeniedError, 403, False),
        (openai.BadRequestError, 400, False),
        (openai.NotFoundError, 404, False),
        (openai.UnprocessableEntityError, 422, False),
        (openai.ConflictError, 409, False),
        (openai.APIStatusError, 418, False),
        (openai.APIStatusError, 501, False),
        (openai.APIStatusError, 502, True),
    ],
)
def test_classify_status_errors(
    cls: type[openai.APIStatusError], status: int, retryable: bool
) -> None:
    result = _classify(_status_error(cls, status))
    assert result is not None
    assert result.retryable is retryable
    assert result.status_code == status
    assert result.service == "embeddings"


@pytest.mark.parametrize(
    "exc",
    [
        openai.APIConnectionError(request=REQUEST),
        openai.APITimeoutError(request=REQUEST),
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


async def test_concurrent_calls_are_independent() -> None:
    embedder = _make(FakeSDK())
    results = await asyncio.gather(embedder.embed(["a"]), embedder.embed(["b"]))
    assert len(results) == 2


async def test_dead_port_raises_retryable_upstream_error() -> None:
    embedder = build_embedder(
        EmbeddingConfig(api_key=SecretStr("sk-test"), base_url="http://127.0.0.1:1")
    )
    try:
        with pytest.raises(UpstreamError) as info:
            await embedder.embed(["hello"])
    finally:
        await embedder.aclose()

    assert info.value.service == "embeddings"
    assert info.value.retryable is True
