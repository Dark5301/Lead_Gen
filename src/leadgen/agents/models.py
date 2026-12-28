from dataclasses import dataclass
from typing import Final, override

from openai import AsyncOpenAI
from openai.types import CompletionUsage
from openai.types.chat import ChatCompletion
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage, UsageLimits

from leadgen.config.settings import (
    OPENAI_DEFAULT_BASE_URL,
    LLMConfig,
    is_gemini_model,
    is_reasoning_model,
)

# Reasoning models spend output tokens on hidden reasoning before the answer.
REASONING_TOKEN_HEADROOM: Final = 6000
# Gemini thinks for longer. Its output limit is a hard cap on thinking and answer
# together, and one request can produce at most GEMINI_MAX_OUTPUT_TOKENS.
GEMINI_TOKEN_HEADROOM: Final = 50_000
GEMINI_MAX_OUTPUT_TOKENS: Final = 65_536


def reasoning_headroom(model: str) -> int:
    """Output tokens one request may spend on thinking, on top of its answer."""
    if is_gemini_model(model):
        return GEMINI_TOKEN_HEADROOM
    return REASONING_TOKEN_HEADROOM if is_reasoning_model(model) else 0


def _with_thinking(usage: CompletionUsage) -> CompletionUsage:
    """
    The usage with Gemini's thinking counted as output, as it is billed.

    Google leaves thinking out of ``completion_tokens`` and only includes it in
    ``total_tokens``. Nothing is missing when the parts add up to the total, so a
    second pass changes nothing.
    """
    missing = usage.total_tokens - usage.prompt_tokens - usage.completion_tokens
    if missing <= 0:
        return usage
    details = usage.completion_tokens_details
    reported = (details.reasoning_tokens or 0) if details is not None else 0
    known = {} if details is None else details.model_dump(exclude_none=True)
    return CompletionUsage.model_validate(
        usage.model_dump(exclude_none=True)
        | {
            "completion_tokens": usage.completion_tokens + missing,
            # The same thinking seen twice, so never the sum.
            "completion_tokens_details": known
            | {"reasoning_tokens": max(reported, missing)},
        }
    )


class GeminiChatModel(OpenAIChatModel):
    """Chat Completions with Gemini's thinking counted (LG-018).

    ``_map_usage`` is not public, but nothing public still knows the total.
    ``@override`` fails the type check if an upgrade drops it, and
    test_lg018_gemini fails if it is no longer called.
    """

    @override
    def _map_usage(self, response: ChatCompletion) -> RequestUsage:
        usage = response.usage
        if usage is not None:
            response = response.model_copy()
            response.usage = _with_thinking(usage)
        return super()._map_usage(response)


def build_openai_client(cfg: LLMConfig) -> AsyncOpenAI:
    """Create the OpenAI SDK client. The only place the LLM key is unwrapped."""
    return AsyncOpenAI(
        api_key=cfg.api_key.get_secret_value(),
        base_url=str(cfg.base_url) if cfg.base_url else OPENAI_DEFAULT_BASE_URL,
        max_retries=0,
        timeout=cfg.request_timeout_s,
    )


def build_chat_model(cfg: LLMConfig) -> Model:
    provider_name, _, name = cfg.model.partition(":")
    if provider_name != "openai":
        raise ValueError("unsupported LLM provider")
    # A gateway id such as "openai/gpt-6-luna" is sent as is, but PydanticAI
    # chooses reasoning, sampling and tool behaviour by name prefix, so the
    # profile must come from the family name after the vendor segment.
    family = name.rpartition("/")[2]
    provider = OpenAIProvider(openai_client=build_openai_client(cfg))
    model_type = GeminiChatModel if is_gemini_model(cfg.model) else OpenAIChatModel
    return model_type(
        name, provider=provider, profile=OpenAIProvider.model_profile(family)
    )


def model_settings(cfg: LLMConfig, *, max_output_tokens: int) -> ModelSettings:
    settings = OpenAIChatModelSettings(
        timeout=cfg.request_timeout_s,
        max_tokens=max_output_tokens + reasoning_headroom(cfg.model),
    )
    if cfg.temperature is not None:
        settings["temperature"] = cfg.temperature
    if cfg.reasoning_effort is not None:
        settings["openai_reasoning_effort"] = cfg.reasoning_effort
    return settings


def usage_limits(
    cfg: LLMConfig, *, total_tokens: int, retries: int | None = None
) -> UsageLimits:
    """``retries`` is for an agent that is not built with ``cfg.agent_retries``."""
    request_limit = 1 + (cfg.agent_retries if retries is None else retries)
    # Every request may spend the whole headroom on hidden reasoning.
    total_tokens += request_limit * reasoning_headroom(cfg.model)
    return UsageLimits(request_limit=request_limit, total_tokens_limit=total_tokens)


@dataclass(frozen=True, slots=True)
class AgentRun[T]:
    output: T
    model_name: str
    requests: int
    input_tokens: int
    output_tokens: int
