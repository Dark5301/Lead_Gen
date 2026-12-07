from dataclasses import FrozenInstanceError
from typing import Any

import pytest
from openai import AsyncOpenAI
from pydantic import SecretStr
from pydantic_ai.models.openai import OpenAIChatModel

from leadgen.agents import models
from leadgen.agents.models import (
    REASONING_TOKEN_HEADROOM,
    AgentRun,
    build_chat_model,
    model_settings,
    usage_limits,
)
from leadgen.config.settings import LLMConfig, is_reasoning_model


def _cfg(**overrides: Any) -> LLMConfig:
    return LLMConfig(api_key=SecretStr("sk-test"), **overrides)


def _spy_client(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    real = AsyncOpenAI

    def spy(**kwargs: Any) -> AsyncOpenAI:
        captured.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(models, "AsyncOpenAI", spy)
    return captured


def test_build_chat_model_returns_openai_model(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _spy_client(monkeypatch)
    model = build_chat_model(_cfg())
    assert isinstance(model, OpenAIChatModel)
    assert model.model_name == "gpt-4o-mini"
    assert captured["api_key"] == "sk-test"
    assert captured["max_retries"] == 0
    assert captured["timeout"] == 120.0
    assert captured["base_url"] == "https://api.openai.com/v1"


def test_build_chat_model_passes_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _spy_client(monkeypatch)
    build_chat_model(_cfg(base_url="https://example.com/v1"))
    assert captured["base_url"] == "https://example.com/v1"


def test_build_chat_model_rejects_unknown_provider() -> None:
    with pytest.raises(ValueError, match="unsupported LLM provider"):
        build_chat_model(_cfg(model="anthropic:claude-test"))


def test_model_settings_values() -> None:
    settings = model_settings(_cfg(temperature=0.3), max_output_tokens=1500)
    assert settings["temperature"] == 0.3
    assert settings["timeout"] == 120.0
    assert settings["max_tokens"] == 1500


def test_usage_limits_counts_retries() -> None:
    limits = usage_limits(_cfg(agent_retries=2), total_tokens=20_000)
    assert limits.request_limit == 3
    assert limits.total_tokens_limit == 20_000


def test_agent_run_is_frozen() -> None:
    run = AgentRun(
        output="x", model_name="m", requests=1, input_tokens=2, output_tokens=3
    )
    assert run.output == "x"
    with pytest.raises(FrozenInstanceError):
        run.output = "y"  # type: ignore[misc]


def test_chat_model_repr_hides_api_key() -> None:
    from pydantic import SecretStr

    from leadgen.agents.models import build_chat_model
    from leadgen.config.settings import LLMConfig

    model = build_chat_model(LLMConfig(api_key=SecretStr("sk-test")))
    assert "sk-test" not in repr(model)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("openai:gpt-6-sol", True),
        ("openai:gpt-6-luna", True),
        ("openai:gpt-5.4-mini", True),
        ("openai:o4-mini", True),
        ("openai:gpt-6.1-chat-latest", False),
        ("openai:gpt-5-chat-latest", False),
        ("openai:gpt-4.1-mini", False),
        ("openai:gpt-4o-mini", False),
    ],
)
def test_reasoning_model_table(model: str, expected: bool) -> None:
    """LG-013 U14 (R23): gpt-5 through gpt-9 reason; the -chat variants do not."""
    assert is_reasoning_model(model) is expected


def test_a_gpt_6_model_gets_reasoning_settings() -> None:
    cfg = _cfg(model="openai:gpt-6-sol", temperature=None, reasoning_effort="low")

    settings = model_settings(cfg, max_output_tokens=2000)

    assert settings["max_tokens"] == 2000 + REASONING_TOKEN_HEADROOM
    assert settings["openai_reasoning_effort"] == "low"  # type: ignore[typeddict-item]
    assert "temperature" not in settings
    assert usage_limits(cfg, total_tokens=1000).total_tokens_limit == (
        1000 + (1 + cfg.agent_retries) * REASONING_TOKEN_HEADROOM
    )


def test_a_chat_variant_keeps_its_temperature() -> None:
    cfg = _cfg(model="openai:gpt-6.1-chat-latest", temperature=0.2)

    settings = model_settings(cfg, max_output_tokens=2000)

    assert settings["max_tokens"] == 2000
    assert settings["temperature"] == 0.2
