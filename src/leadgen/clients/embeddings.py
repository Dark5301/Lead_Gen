from collections.abc import Sequence
from typing import Final, Protocol

import httpx
import openai
from openai.types import Embedding

from leadgen.config.settings import OPENAI_DEFAULT_BASE_URL, EmbeddingConfig
from leadgen.domain.errors import RETRYABLE_HTTP_STATUS, UpstreamError
from leadgen.utils.text import truncate

MAX_EMBED_INPUT_CHARS: Final[int] = 16000

EMBED_TIMEOUT_S: Final[float] = 30.0


class Embedder(Protocol):
    """Defines the standard interface for an embedding provider."""

    @property
    def dimension(self) -> int: ...

    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def aclose(self) -> None: ...


def _classify(exc: BaseException) -> UpstreamError | None:
    """Classify an exception as an UpstreamError, or return None."""
    if isinstance(
        exc,
        (
            openai.APIConnectionError,
            httpx.TransportError,
            httpx.TimeoutException,
            TimeoutError,
        ),
    ):
        return UpstreamError(
            service="embeddings",
            retryable=True,
            status_code=None,
            error_type=type(exc).__name__,
        )

    if isinstance(exc, openai.APIStatusError):
        status = exc.status_code
        return UpstreamError(
            service="embeddings",
            retryable=status in RETRYABLE_HTTP_STATUS,
            status_code=status,
            error_type=type(exc).__name__,
        )

    return None


def _malformed() -> UpstreamError:
    return UpstreamError(
        service="embeddings",
        retryable=False,
        status_code=None,
        error_type="MalformedResponse",
    )


def _in_input_order(items: Sequence[Embedding], count: int) -> list[Embedding]:
    """
    Put the items in the order of the texts, or refuse the response.

    A wrong guess would store one lead under another lead's vector. Gemini leaves
    ``index`` out of the first item, where it would be 0; the SDK reads that as None.
    """
    if len(items) != count:
        raise _malformed()
    if count == 1:
        return list(items)
    indexes: list[object] = [item.index for item in items]
    missing = indexes.count(None)
    if missing == count:
        return list(items)
    by_index = {
        0 if index is None else index: item
        for index, item in zip(indexes, items, strict=True)
    }
    # Two items with the same index leave one of the positions empty.
    if missing > 1 or by_index.keys() != set(range(count)):
        raise _malformed()
    return [by_index[position] for position in range(count)]


class OpenAIEmbedder:
    """Embedder backed by the OpenAI embeddings API."""

    def __init__(self, sdk: openai.AsyncOpenAI, config: EmbeddingConfig) -> None:
        self._sdk = sdk
        self._config = config

    @property
    def dimension(self) -> int:
        return self._config.dimension

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed texts in batches, returning one vector per input, in order."""
        if not texts:
            raise ValueError("Texts must not be empty.")

        for index, text in enumerate(texts):
            if not text.strip():
                raise ValueError(f"texts[{index}] is blank")

        cfg = self._config
        prepared = [truncate(text, MAX_EMBED_INPUT_CHARS) for text in texts]
        vectors: list[list[float]] = []

        for start in range(0, len(prepared), cfg.batch_size):
            batch = prepared[start : start + cfg.batch_size]

            try:
                response = await self._sdk.embeddings.create(
                    model=cfg.model,
                    input=batch,
                    dimensions=cfg.dimension,
                )
            except Exception as exc:
                classified = _classify(exc)
                if classified is None:
                    raise
                raise classified from exc

            for item in _in_input_order(response.data, len(batch)):
                if len(item.embedding) != cfg.dimension:
                    raise UpstreamError(
                        service="embeddings",
                        retryable=False,
                        status_code=None,
                        error_type="DimensionMismatch",
                    )
                vectors.append(list(item.embedding))

        return vectors

    async def aclose(self) -> None:
        """Close the underlying OpenAI client."""
        await self._sdk.close()


def build_embedder(config: EmbeddingConfig) -> OpenAIEmbedder:
    """Create a real OpenAI embedder. The only place the API key is unwrapped."""
    sdk = openai.AsyncOpenAI(
        api_key=config.api_key.get_secret_value(),
        base_url=str(config.base_url) if config.base_url else OPENAI_DEFAULT_BASE_URL,
        max_retries=0,
        timeout=EMBED_TIMEOUT_S,
    )
    return OpenAIEmbedder(sdk, config)


__all__ = [
    "EMBED_TIMEOUT_S",
    "MAX_EMBED_INPUT_CHARS",
    "Embedder",
    "OpenAIEmbedder",
    "build_embedder",
]
