"""LG-011 U2 and U3: official endpoint by default, reasoning request bodies."""

import json
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from pydantic import SecretStr
from pydantic_ai import Agent, models

from leadgen.agents import models as agent_models
from leadgen.agents.deps import DISCOVERY_TOTAL_TOKENS, QUALIFICATION_TOTAL_TOKENS
from leadgen.agents.models import (
    REASONING_TOKEN_HEADROOM,
    build_chat_model,
    build_openai_client,
    model_settings,
    usage_limits,
)
from leadgen.clients import embeddings
from leadgen.config.settings import (
    OPENAI_DEFAULT_BASE_URL,
    EmbeddingConfig,
    LLMConfig,
)

_OFFICIAL = "https://api.openai.com/v1/"
_HIJACK = "https://hijack.invalid/v1"


def _llm(**overrides: Any) -> LLMConfig:
    return LLMConfig(api_key=SecretStr("sk-test"), **overrides)


@pytest.fixture(autouse=True)
def _hostile_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", _HIJACK)


def test_default_endpoint_is_official() -> None:
    assert OPENAI_DEFAULT_BASE_URL == "https://api.openai.com/v1"


async def test_chat_client_ignores_openai_base_url() -> None:
    client = build_openai_client(_llm())
    try:
        assert str(client.base_url) == _OFFICIAL
        assert client.max_retries == 0
    finally:
        await client.close()


async def test_chat_client_honours_an_explicit_base_url() -> None:
    client = build_openai_client(_llm(base_url="https://proxy.example.com/v1"))
    try:
        assert str(client.base_url) == "https://proxy.example.com/v1/"
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        (None, "https://api.openai.com/v1"),
        ("https://proxy.example.com/v1", "https://proxy.example.com/v1"),
    ],
)
async def test_embedder_ignores_openai_base_url(
    monkeypatch: pytest.MonkeyPatch, base_url: str | None, expected: str
) -> None:
    built: list[AsyncOpenAI] = []
    real = AsyncOpenAI

    def spy(**kwargs: Any) -> AsyncOpenAI:
        built.append(real(**kwargs))
        return built[-1]

    monkeypatch.setattr("openai.AsyncOpenAI", spy)
    cfg = EmbeddingConfig.model_validate({"api_key": "sk-test", "base_url": base_url})

    embedder = embeddings.build_embedder(cfg)
    try:
        assert str(built[0].base_url).rstrip("/") == expected
    finally:
        await embedder.aclose()


def _completion() -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "test",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "OK"},
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


async def _request_body(
    monkeypatch: pytest.MonkeyPatch, cfg: LLMConfig
) -> tuple[str, dict[str, Any]]:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=_completion())

    def client_over_mock(**kwargs: Any) -> AsyncOpenAI:
        transport = httpx2.MockTransport(handler)
        return AsyncOpenAI(
            **kwargs, http_client=httpx2.AsyncClient(transport=transport)
        )

    monkeypatch.setattr(agent_models, "AsyncOpenAI", client_over_mock)
    agent = Agent(build_chat_model(cfg), output_type=str)
    with models.override_allow_model_requests(True):
        await agent.run(
            "hello", model_settings=model_settings(cfg, max_output_tokens=1500)
        )

    assert len(seen) == 1
    return str(seen[0].url), json.loads(seen[0].content)


async def test_reasoning_request_body(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _llm(model="openai:o3-mini", temperature=None, reasoning_effort="low")

    url, body = await _request_body(monkeypatch, cfg)

    assert url == "https://api.openai.com/v1/chat/completions"
    assert body["model"] == "o3-mini"
    assert body["max_completion_tokens"] == 1500 + REASONING_TOKEN_HEADROOM
    assert body["reasoning_effort"] == "low"
    assert "max_tokens" not in body
    assert "temperature" not in body


async def test_reasoning_request_without_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _llm(model="openai:gpt-5-mini", temperature=None)

    _, body = await _request_body(monkeypatch, cfg)

    assert "reasoning_effort" not in body
    assert body["max_completion_tokens"] == 1500 + REASONING_TOKEN_HEADROOM


async def test_non_reasoning_request_body(monkeypatch: pytest.MonkeyPatch) -> None:
    _, body = await _request_body(monkeypatch, _llm())

    assert body["temperature"] == 0.0
    assert body["max_completion_tokens"] == 1500
    assert "max_tokens" not in body
    assert "reasoning_effort" not in body


async def test_null_temperature_is_omitted(monkeypatch: pytest.MonkeyPatch) -> None:
    _, body = await _request_body(monkeypatch, _llm(temperature=None))

    assert "temperature" not in body


@pytest.mark.parametrize("total", [QUALIFICATION_TOTAL_TOKENS, DISCOVERY_TOTAL_TOKENS])
@pytest.mark.parametrize(
    ("model", "temperature", "extra"),
    [
        ("openai:o3-mini", None, 3 * REASONING_TOKEN_HEADROOM),
        ("openai:gpt-4o-mini", 0.0, 0),
    ],
)
def test_only_reasoning_models_get_a_larger_token_budget(
    model: str, temperature: float | None, extra: int, total: int
) -> None:
    cfg = LLMConfig(
        api_key=SecretStr("sk-test"),
        model=model,
        temperature=temperature,
        agent_retries=2,
    )

    limits = usage_limits(cfg, total_tokens=total)

    assert limits.request_limit == 3
    assert limits.total_tokens_limit == total + extra
