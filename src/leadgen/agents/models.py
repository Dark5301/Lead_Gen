from dataclasses import dataclass

from openai import AsyncOpenAI
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits

from leadgen.config.settings import LLMConfig


def build_chat_model(cfg: LLMConfig) -> Model:
    provider, _, name = cfg.model.partition(":")
    if provider != "openai":
        raise ValueError("unsupported LLM provider")
    client = AsyncOpenAI(
        api_key=cfg.api_key.get_secret_value(),
        base_url=str(cfg.base_url) if cfg.base_url else None,
        max_retries=0,
        timeout=cfg.request_timeout_s,
    )
    return OpenAIChatModel(name, provider=OpenAIProvider(openai_client=client))


def model_settings(cfg: LLMConfig, *, max_output_tokens: int) -> ModelSettings:
    return ModelSettings(
        temperature=cfg.temperature,
        timeout=cfg.request_timeout_s,
        max_tokens=max_output_tokens,
    )


def usage_limits(cfg: LLMConfig, *, total_tokens: int) -> UsageLimits:
    return UsageLimits(
        request_limit=1 + cfg.agent_retries,
        total_tokens_limit=total_tokens,
    )


@dataclass(frozen=True, slots=True)
class AgentRun[T]:
    output: T
    model_name: str
    requests: int
    input_tokens: int
    output_tokens: int
