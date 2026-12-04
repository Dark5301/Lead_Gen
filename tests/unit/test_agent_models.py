from dataclasses import FrozenInstanceError
from typing import Any

import pytest
from openai import AsyncOpenAI
from pydantic import SecretStr
from pydantic_ai.models.openai import OpenAIChatModel

from leadgen.agents import models
from leadgen.agents.models import (
    AgentRun,
    build_chat_model,
    model_settings,
    usage_limits,
)
from leadgen.config.settings import LLMConfig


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
