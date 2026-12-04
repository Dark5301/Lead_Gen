from dataclasses import dataclass
from typing import Final

from openai import AsyncOpenAI
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits

from leadgen.config.settings import (
    OPENAI_DEFAULT_BASE_URL,
    LLMConfig,
    is_reasoning_model,
)

# Reasoning models spend output tokens on hidden reasoning before the answer.
REASONING_TOKEN_HEADROOM: Final = 6000


def build_openai_client(cfg: LLMConfig) -> AsyncOpenAI:
    """Create the OpenAI SDK client. The only place the LLM key is unwrapped."""
    return AsyncOpenAI(
        api_key=cfg.api_key.get_secret_value(),
        base_url=str(cfg.base_url) if cfg.base_url else OPENAI_DEFAULT_BASE_URL,
        max_retries=0,
        timeout=cfg.request_timeout_s,
    )


def build_chat_model(cfg: LLMConfig) -> Model:
    provider, _, name = cfg.model.partition(":")
    if provider != "openai":
        raise ValueError("unsupported LLM provider")
    client = build_openai_client(cfg)
    return OpenAIChatModel(name, provider=OpenAIProvider(openai_client=client))


def model_settings(cfg: LLMConfig, *, max_output_tokens: int) -> ModelSettings:
    if is_reasoning_model(cfg.model):
        max_output_tokens += REASONING_TOKEN_HEADROOM
    settings = OpenAIChatModelSettings(
        timeout=cfg.request_timeout_s,
        max_tokens=max_output_tokens,
    )
    if cfg.temperature is not None:
        settings["temperature"] = cfg.temperature
    if cfg.reasoning_effort is not None:
        settings["openai_reasoning_effort"] = cfg.reasoning_effort
    return settings


def usage_limits(cfg: LLMConfig, *, total_tokens: int) -> UsageLimits:
    request_limit = 1 + cfg.agent_retries
    if is_reasoning_model(cfg.model):
        # Every request may spend the whole headroom on hidden reasoning.
        total_tokens += request_limit * REASONING_TOKEN_HEADROOM
    return UsageLimits(request_limit=request_limit, total_tokens_limit=total_tokens)


@dataclass(frozen=True, slots=True)
class AgentRun[T]:
    output: T
    model_name: str
    requests: int
    input_tokens: int
    output_tokens: int
