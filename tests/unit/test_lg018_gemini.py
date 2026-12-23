"""LG-018 B1: Gemini through Google's OpenAI-compatible address."""

import importlib
import pkgutil
from collections.abc import Callable
from typing import Any

import pytest
from pydantic import BaseModel, SecretStr, ValidationError
from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput, models
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.usage import RunUsage

from leadgen import agents
from leadgen.agents.models import (
    GEMINI_MAX_OUTPUT_TOKENS,
    REASONING_TOKEN_HEADROOM,
    GeminiChatModel,
    build_chat_model,
    model_settings,
    reasoning_headroom,
    usage_limits,
)
from leadgen.config.settings import (
    LLMConfig,
    Settings,
    is_gemini_model,
    is_reasoning_model,
)
from tests.support.chat import serve_chat, tool_answer, usage

_GATEWAY = "https://gateway.example.com/v1"
_GOOGLE = "https://generativelanguage.googleapis.com/v1beta/openai/"
_OTHER_REQUIRED = {
    "LEADGEN_POSTGRES__DSN": "postgresql+asyncpg://u:p@localhost:5432/leadgen",
    "LEADGEN_REDIS__URL": "redis://localhost:6379/0",
    "LEADGEN_TAVILY__API_KEY": "tvly-test",
    "LEADGEN_EMBEDDING__API_KEY": "sk-test",
    "LEADGEN_QDRANT__URL": "http://localhost:6333",
    "LEADGEN_QDRANT__API_KEY": "qdrant-test",
}


def _llm(**overrides: Any) -> LLMConfig:
    return LLMConfig(api_key=SecretStr("sk-test"), **overrides)


class _Answer(BaseModel):
    ok: bool


async def _run(cfg: LLMConfig, *, reject_first: bool = False) -> RunUsage:
    """One agent run built the way every LeadGen agent is."""
    agent = Agent(
        output_type=ToolOutput(_Answer, name="submit_answer"),
        instructions="Answer.",
        retries=cfg.agent_retries,
    )

    @agent.output_validator
    def _check(ctx: RunContext[object], out: _Answer) -> _Answer:
        if reject_first and ctx.retry == 0:
            raise ModelRetry("Answer again.")
        return out

    with models.override_allow_model_requests(True):
        result = await agent.run(
            "hello",
            model=build_chat_model(cfg),
            model_settings=model_settings(cfg, max_output_tokens=2000),
            usage_limits=usage_limits(cfg, total_tokens=80_000),
        )
    return result.usage


_OK = '{"ok": true}'


async def test_the_gateway_request_is_what_it_was_before_gemini(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole body, as captured before LG-018 changed the model code."""
    bodies = serve_chat(monkeypatch, [tool_answer("submit_answer", _OK)])
    cfg = _llm(
        model="openai:openai/gpt-6-luna",
        base_url=_GATEWAY,
        temperature=None,
        reasoning_effort="none",
    )

    await _run(cfg)

    assert bodies == [
        {
            "model": "openai/gpt-6-luna",
            "stream": False,
            "messages": [
                {"role": "system", "content": "Answer."},
                {"role": "user", "content": "hello"},
            ],
            "max_completion_tokens": 8000,
            "reasoning_effort": "none",
            "tool_choice": "required",
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "submit_answer",
                        "description": "The final response which "
                        "ends this conversation",
                        "parameters": {
                            "additionalProperties": False,
                            "properties": {"ok": {"type": "boolean"}},
                            "required": ["ok"],
                            "type": "object",
                        },
                        "strict": True,
                    },
                }
            ],
        }
    ]


# --- the request ----------------------------------------------------------------


def _gemini(**overrides: Any) -> LLMConfig:
    values: dict[str, Any] = {
        "model": "openai:gemini-helium",
        "base_url": _GOOGLE,
        "temperature": None,
        "reasoning_effort": "high",
        "request_timeout_s": 300,
    }
    return _llm(**(values | overrides))


@pytest.mark.parametrize("effort", ["high", "xhigh"])
async def test_the_gemini_request(monkeypatch: pytest.MonkeyPatch, effort: str) -> None:
    bodies = serve_chat(monkeypatch, [tool_answer("submit_answer", _OK)])

    await _run(_gemini(reasoning_effort=effort))

    body = bodies[0]
    assert body["model"] == "gemini-helium"
    assert body["reasoning_effort"] == effort
    assert body["max_completion_tokens"] == 52_000
    assert body["tool_choice"] == "required"
    assert not {"temperature", "top_p", "max_tokens"} & body.keys()


async def test_a_vendor_id_is_sent_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = serve_chat(monkeypatch, [tool_answer("submit_answer", _OK)])

    await _run(_gemini(model="openai:google/gemini-helium", base_url=_GATEWAY))

    assert bodies[0]["model"] == "google/gemini-helium"
    assert bodies[0]["max_completion_tokens"] == 52_000


async def test_a_retry_sends_the_thought_signature_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies = serve_chat(
        monkeypatch,
        [
            tool_answer("submit_answer", _OK, signature="SIGNATURE-1"),
            tool_answer("submit_answer", _OK, signature="SIGNATURE-2"),
        ],
    )

    await _run(_gemini(), reject_first=True)

    assert len(bodies) == 2
    calls = [c for m in bodies[1]["messages"] for c in m.get("tool_calls") or ()]
    assert [c["extra_content"] for c in calls] == [
        {"google": {"thought_signature": "SIGNATURE-1"}}
    ]


# --- thinking is counted ---------------------------------------------------------


@pytest.mark.parametrize(
    ("tokens", "output", "thinking"),
    [
        (usage(10, 5, 1015), 1005, 1000),
        (usage(10, 5, 15), 5, 0),
        # Already inside completion_tokens, as OpenAI reports it.
        (usage(10, 1005, 1015, reasoning_tokens=1000), 1005, 1000),
        # Reported, but left out of completion_tokens: the same 1,000 tokens.
        (usage(10, 5, 1015, reasoning_tokens=1000), 1005, 1000),
        # The two disagree: the larger one, never the sum.
        (usage(10, 5, 1015, reasoning_tokens=900), 1005, 1000),
        (usage(10, 205, 1015, reasoning_tokens=1000), 1005, 1000),
        # Details without a thinking count.
        (usage(10, 5, 1015, audio_tokens=0), 1005, 1000),
    ],
    ids=["absent", "zero", "included", "left-out", "less", "more", "other-details"],
)
async def test_thinking_counts_once_as_output(
    monkeypatch: pytest.MonkeyPatch,
    tokens: dict[str, Any],
    output: int,
    thinking: int,
) -> None:
    """
    Through a real agent run on purpose: it fails if a PydanticAI upgrade stops
    calling GeminiChatModel._map_usage, and usage would silently lose thinking.
    """
    serve_chat(monkeypatch, [tool_answer("submit_answer", _OK, tokens=tokens)])

    counted = await _run(_gemini())

    assert counted.input_tokens == 10
    assert counted.output_tokens == output
    assert counted.details.get("reasoning_tokens", 0) == thinking


async def test_other_models_keep_the_usage_they_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_chat(
        monkeypatch, [tool_answer("submit_answer", _OK, tokens=usage(10, 5, 1015))]
    )

    counted = await _run(_llm())

    assert counted.output_tokens == 5


def test_only_gemini_gets_the_counting_model() -> None:
    assert type(build_chat_model(_gemini())) is GeminiChatModel
    assert type(build_chat_model(_llm())) is OpenAIChatModel


# --- room to think ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "room"),
    [
        ("openai:gemini-helium", 50_000),
        ("openai:google/gemini-helium", 50_000),
        ("openai:gpt-6-luna", REASONING_TOKEN_HEADROOM),
        ("openai:gpt-4o-mini", 0),
    ],
)
def test_headroom_per_model(model: str, room: int) -> None:
    assert reasoning_headroom(model) == room


def test_every_request_may_think_to_the_limit() -> None:
    limits = usage_limits(_gemini(agent_retries=2), total_tokens=80_000)

    assert limits.total_tokens_limit == 80_000 + 3 * 50_000


def test_the_largest_answer_and_its_thinking_fit_in_one_request() -> None:
    """Every *_MAX_OUTPUT_TOKENS of the agents, also those added later."""
    answers = {
        name: value
        for module in pkgutil.iter_modules(agents.__path__, "leadgen.agents.")
        for name, value in vars(importlib.import_module(module.name)).items()
        if name.endswith("_MAX_OUTPUT_TOKENS") and not name.startswith("GEMINI_")
    }

    assert len(answers) >= 4
    assert max(answers.values()) + 50_000 <= GEMINI_MAX_OUTPUT_TOKENS == 65_536


# --- the rules -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("openai:gemini-helium", True),
        ("openai:google/gemini-helium", True),
        ("openai:gemini-3.1-flash-lite", True),
        ("openai:gemini", False),
        ("openai:a/b/gemini-helium", False),
        ("google:gemini-helium", False),
        ("openai:my-gemini-helium", False),
        ("openai:gpt-6-luna", False),
    ],
)
def test_gemini_ids(model: str, expected: bool) -> None:
    assert is_gemini_model(model) is expected
    if expected:
        assert is_reasoning_model(model)


_GPT = {"model": "openai:gpt-6-luna", "temperature": None}
_ALL_EFFORTS = (None, "none", "minimal", "low", "medium", "high", "xhigh")


@pytest.mark.parametrize("effort", _ALL_EFFORTS)
@pytest.mark.parametrize(
    ("build", "allowed"),
    [
        (_gemini, {None, "minimal", "low", "medium", "high", "xhigh"}),
        (lambda **k: _llm(**_GPT, **k), {None, "none", "low", "medium", "high"}),
        (_llm, {None}),
    ],
    ids=["gemini", "openai-reasoning", "other"],
)
def test_which_efforts_a_model_takes(
    build: Callable[..., LLMConfig], allowed: set[str | None], effort: str | None
) -> None:
    if effort in allowed:
        assert build(reasoning_effort=effort).reasoning_effort == effort
    else:
        with pytest.raises(ValidationError, match=r"llm\.reasoning_effort"):
            build(reasoning_effort=effort)


def test_an_unknown_effort_is_refused() -> None:
    with pytest.raises(ValidationError, match="reasoning_effort"):
        _gemini(reasoning_effort="max")


def test_gemini_needs_a_null_temperature() -> None:
    with pytest.raises(ValidationError, match="temperature must be null"):
        _gemini(temperature=0.0)


def test_gemini_needs_a_base_url() -> None:
    with pytest.raises(ValidationError, match=r"llm\.base_url is required"):
        _gemini(base_url=None)


def test_gemini_needs_a_long_request_timeout() -> None:
    assert _gemini(request_timeout_s=240).request_timeout_s == 240
    with pytest.raises(ValidationError, match=r"llm\.request_timeout_s must be at"):
        _gemini(request_timeout_s=239.9)
    # The default is unchanged, so it is too short on purpose.
    assert _llm().request_timeout_s == 120.0


@pytest.mark.parametrize(
    ("changes", "setting"),
    [
        ({"REASONING_EFFORT": "none"}, "llm.reasoning_effort"),
        ({"BASE_URL": "null"}, "llm.base_url"),
        ({"REQUEST_TIMEOUT_S": "123.25"}, "llm.request_timeout_s"),
    ],
)
def test_a_refusal_names_the_rule_and_no_value(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, str], setting: str
) -> None:
    values = {
        "MODEL": "openai:gemini-helium-secretid",
        "BASE_URL": "https://user:hunter2@google.example.test/v1",
        "TEMPERATURE": "null",
        "REASONING_EFFORT": "high",
        "REQUEST_TIMEOUT_S": "300",
        "API_KEY": "sk-very-secret",
    }
    for name, value in (values | changes).items():
        monkeypatch.setenv(f"LEADGEN_LLM__{name}", value)
    for name, value in _OTHER_REQUIRED.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)

    text = str(caught.value)
    assert setting in text
    for hidden in ("secret", "hunter2", "google.example.test", "123.25"):
        assert hidden not in text
