"""
LG-014 U14-9, U14-10 and U14-12 to U14-15: model profile, qualifier dispatch,
v3 assessment, retrieval templates and the preflight tool-call probe.
"""

import json
from collections.abc import Callable, Sequence
from typing import Any, cast

import httpx2
import pytest
from openai import AsyncOpenAI
from pydantic import HttpUrl, SecretStr
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

import leadgen.services.deps as deps_module
from leadgen.agents import models as agent_models
from leadgen.agents.models import build_chat_model, model_settings
from leadgen.agents.prompts import load_prompt
from leadgen.agents.qualification import build_qualification_agent_v3
from leadgen.cli.commands import preflight
from leadgen.clients.tavily import SearchResult
from leadgen.config.settings import (
    EmbeddingConfig,
    LLMConfig,
    PipelineConfig,
    PostgresConfig,
    QdrantConfig,
    QualificationConfig,
    RedisConfig,
    Settings,
    TavilyConfig,
)
from leadgen.domain.enums import LeadStatus
from leadgen.domain.research import SearchDepth
from leadgen.domain.schemas import (
    CompanyQualificationV2,
    DiscoveryQuery,
    NormalizedDomain,
)
from leadgen.services.assessment import AssessmentDone, assess_domain
from leadgen.services.deps import (
    PipelineDeps,
    QualifierV1,
    QualifierV2,
    QualifierV3,
    build_pipeline_deps,
    close_pipeline_deps,
)
from leadgen.services.enrichment import ENRICHMENT_QUERIES, gather_documents
from tests.support.pipeline import (
    FakeSearch,
    QualifyModel,
    SessionFactory,
    StubSearch,
    document,
    make_deps,
)

_GATEWAY = "https://gateway.example.com/v1"


def _llm(**kwargs: Any) -> LLMConfig:
    return LLMConfig(api_key=SecretStr("sk-test"), **kwargs)


def _settings(
    *,
    llm: LLMConfig | None = None,
    qualification: QualificationConfig | None = None,
) -> Settings:
    return Settings(
        _env_file=None,
        postgres=PostgresConfig(dsn=SecretStr("postgresql+asyncpg://u:p@localhost/db")),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("tvly-test")),
        llm=llm or _llm(),
        embedding=EmbeddingConfig(api_key=SecretStr("sk-embed"), dimension=64),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"), api_key=SecretStr("q-test")
        ),
        qualification=qualification or QualificationConfig(),
    )


# --- U14-9: the profile comes from the family name ------------------------------


def _mismatches(model: OpenAIChatModel, family: str) -> set[str]:
    """
    Keys of the provider's profile for `family` that the built model lost. The
    model class adds defaults and narrows `supported_native_tools` to what Chat
    Completions can carry, so the two mappings are never equal outright.
    """
    expected = OpenAIProvider.model_profile(family)
    assert expected is not None
    resolved = cast("dict[str, Any]", model.profile)
    return {
        key
        for key, value in cast("dict[str, Any]", expected).items()
        if key != "supported_native_tools" and resolved.get(key) != value
    }


def test_a_gateway_id_is_sent_whole_but_profiled_by_family() -> None:
    cfg = _llm(model="openai:openai/gpt-6-luna", base_url=_GATEWAY, temperature=None)

    model = build_chat_model(cfg)

    assert isinstance(model, OpenAIChatModel)
    assert model.model_name == "openai/gpt-6-luna"
    assert _mismatches(model, "gpt-6-luna") == set()
    resolved = cast("dict[str, Any]", model.profile)
    assert resolved["openai_supports_reasoning"] is True
    assert resolved["openai_supports_reasoning_effort_none"] is True
    # Without the override the prefix match would miss the family entirely.
    unprofiled = OpenAIChatModel(
        "openai/gpt-6-luna", provider=OpenAIProvider(api_key="sk-test")
    )
    assert "openai_supports_reasoning" in _mismatches(unprofiled, "gpt-6-luna")


def test_a_bare_id_keeps_its_own_profile() -> None:
    model = build_chat_model(_llm())

    assert isinstance(model, OpenAIChatModel)
    assert model.model_name == "gpt-4o-mini"
    default = OpenAIChatModel("gpt-4o-mini", provider=OpenAIProvider(api_key="sk-test"))
    assert model.profile == default.profile
    assert _mismatches(model, "gpt-4o-mini") == set()


# --- U14-10: effort "none" ------------------------------------------------------


def test_effort_none_is_sent_and_temperature_is_not() -> None:
    cfg = _llm(model="openai:gpt-6-luna", temperature=None, reasoning_effort="none")

    settings: ModelSettings = model_settings(cfg, max_output_tokens=2000)

    assert cast("dict[str, Any]", settings)["openai_reasoning_effort"] == "none"
    assert "temperature" not in settings


# --- U14-12: dispatch -----------------------------------------------------------


class _Closable:
    async def aclose(self) -> None:
        return None

    async def dispose(self) -> None:
        return None

    async def ensure_collection(self) -> None:
        return None


@pytest.fixture
def prompts_loaded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Fake every client; keep the real agent builders and prompt files."""
    loaded: list[tuple[str, str]] = []

    def load(kind: Any, version: str) -> str:
        loaded.append((kind, version))
        return load_prompt(kind, version)

    async def accept(*_a: Any) -> None:
        return None

    fakes: dict[str, Callable[..., Any]] = {
        "load_prompt": load,
        "build_engine": lambda *_a, **_k: _Closable(),
        "build_session_factory": lambda *_a: object(),
        "build_redis_client": lambda *_a: _Closable(),
        "build_tavily_client": lambda *_a: _Closable(),
        "build_embedder": lambda *_a: _Closable(),
        "build_vector_store": lambda *_a: _Closable(),
        "verify_provenance": accept,
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(deps_module, name, fake)
    return loaded


@pytest.mark.parametrize(
    ("version", "qualifier"),
    [
        ("v1", QualifierV1),
        ("v2", QualifierV2),
        ("v3", QualifierV3),
        ("v4", QualifierV3),
    ],
)
async def test_each_prompt_version_gets_its_qualifier(
    prompts_loaded: list[tuple[str, str]], version: str, qualifier: type
) -> None:
    settings = _settings(
        qualification=QualificationConfig.model_validate({"prompt_version": version})
    )

    deps = await build_pipeline_deps(settings)
    try:
        assert type(deps.qualifier) is qualifier
        assert prompts_loaded == [
            ("discovery", "v2"),
            ("qualification", version),
            ("site_people", "v1"),
        ]
        # LG-015 B4: production always wires the website people agent.
        assert deps.site_people_agent is not None
    finally:
        await close_pipeline_deps(deps)


# --- U14-13: assessment with v3 -------------------------------------------------

_FIRST_PARTY = "Fax your purchase order to our order desk."
_THIRD_PARTY = "Example Supply takes orders by phone, says a directory."


def _v3_args(*quotes: tuple[int, str]) -> dict[str, Any]:
    return {
        "company_name": "Example Supply LLC",
        "estimated_tech_maturity": "Legacy",
        "source_quotes": [{"document_index": i, "text": t} for i, t in quotes],
        "pain_points_detected": ["Purchase orders are faxed"],
        "needs_automation": True,
        "ai_readiness_score": 8,
        "personalized_pitch_angle": "Automate order entry.",
        "reasoning": "Fax orders are quoted.",
    }


def _assess_deps(documents: Sequence[Any], args: dict[str, Any]) -> PipelineDeps:
    settings = _settings()
    return make_deps(
        settings,
        cast("SessionFactory", object()),
        search=FakeSearch(list(documents)),
        model=QualifyModel(args).build(),
        qualifier=QualifierV3(build_qualification_agent_v3(settings.llm, "prompt")),
    )


async def test_v3_assessment_resolves_urls_and_first_party_flags() -> None:
    documents = [
        document("https://example.com/order", _FIRST_PARTY),
        document("https://directory.test/example", _THIRD_PARTY),
    ]
    args = _v3_args((0, "Fax your purchase order"), (1, "takes orders by phone"))

    assessment = await assess_domain(_assess_deps(documents, args), "example.com")

    assert isinstance(assessment, AssessmentDone)
    result = assessment.result
    assert result.prompt_version == "v3"
    assert result.outcome is LeadStatus.QUALIFIED
    stored = result.qualification
    assert isinstance(stored, CompanyQualificationV2)
    assert stored.company_name == "Example Supply"
    assert [(str(q.url), q.is_first_party) for q in stored.source_quotes] == [
        ("https://example.com/order", True),
        ("https://directory.test/example", False),
    ]


async def test_a_high_v3_score_without_first_party_quotes_is_disqualified() -> None:
    # Only third-party evidence exists, so the agent has nothing to ask for.
    documents = [document("https://directory.test/example", _THIRD_PARTY)]
    args = _v3_args((0, "takes orders by phone"))

    assessment = await assess_domain(_assess_deps(documents, args), "example.com")

    assert isinstance(assessment, AssessmentDone)
    assert assessment.result.qualification.ai_readiness_score == 8
    assert assessment.result.outcome is LeadStatus.DISQUALIFIED


# --- U14-14: retrieval ----------------------------------------------------------


def test_enrichment_templates() -> None:
    assert ENRICHMENT_QUERIES == (
        ("{domain} company overview services operations", True),
        ("{domain} request a quote order customer service catalog", True),
        ("{domain} careers jobs hiring operations", False),
    )
    assert PipelineConfig().enrichment_queries_per_domain == 2


class _RecordingSearch(StubSearch):
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        assert isinstance(query, str)
        self.calls.append((query, tuple(include_domains)))
        return SearchResult(query=query, documents=[], response_time_s=0.0)

    async def aclose(self) -> None:
        return None


async def test_both_default_searches_are_site_restricted() -> None:
    search = _RecordingSearch()

    await gather_documents(search, "example.com", queries=2, max_chars=8000)

    assert search.calls == [
        ("example.com company overview services operations", ("example.com",)),
        (
            "example.com request a quote order customer service catalog",
            ("example.com",),
        ),
    ]


# --- U14-15: preflight makes a real tool call -----------------------------------


def _completion(message: dict[str, Any] | None) -> dict[str, Any]:
    choices = (
        []
        if message is None
        else [{"index": 0, "finish_reason": "stop", "message": message}]
    )
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "test",
        "choices": choices,
    }


_TOOL_CALL_MESSAGE: dict[str, Any] = {
    "role": "assistant",
    "content": None,
    "tool_calls": [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "submit_probe", "arguments": '{"ok": true}'},
        }
    ],
}


def _serve(
    monkeypatch: pytest.MonkeyPatch, status: int, payload: dict[str, Any]
) -> list[dict[str, Any]]:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(status, json=payload)

    def client_over_mock(**kwargs: Any) -> AsyncOpenAI:
        transport = httpx2.MockTransport(handler)
        return AsyncOpenAI(
            **kwargs, http_client=httpx2.AsyncClient(transport=transport)
        )

    monkeypatch.setattr(agent_models, "AsyncOpenAI", client_over_mock)
    return bodies


async def _check_chat(settings: Settings) -> bool:
    return await preflight._run_check("chat", preflight._chat, settings)


async def test_preflight_passes_on_a_tool_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bodies = _serve(monkeypatch, 200, _completion(_TOOL_CALL_MESSAGE))
    llm = _llm(model="openai:gpt-5.4-mini", temperature=None, reasoning_effort="low")

    assert await _check_chat(_settings(llm=llm))

    assert capsys.readouterr().out == (
        "ok    chat: model=openai:gpt-5.4-mini effort=low tool_call=ok\n"
    )
    body = bodies[0]
    assert body["tool_choice"] == "required"
    assert [t["function"]["name"] for t in body["tools"]] == ["submit_probe"]
    assert body["reasoning_effort"] == "low"
    assert body["max_completion_tokens"] == 6064
    assert "temperature" not in body


async def test_preflight_omits_an_unset_effort(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bodies = _serve(monkeypatch, 200, _completion(_TOOL_CALL_MESSAGE))

    assert await _check_chat(_settings())

    assert "effort=default tool_call=ok" in capsys.readouterr().out
    assert "reasoning_effort" not in bodies[0]
    assert bodies[0]["max_completion_tokens"] == 64
    assert bodies[0]["temperature"] == 0.0


@pytest.mark.parametrize(
    "message", [{"role": "assistant", "content": "ok=true"}, None], ids=["text", "none"]
)
async def test_preflight_fails_without_a_tool_call(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    message: dict[str, Any] | None,
) -> None:
    _serve(monkeypatch, 200, _completion(message))

    assert not await _check_chat(_settings())

    assert capsys.readouterr().out == (
        "FAIL  chat: llm upstream error: NoToolCall (status=None)\n"
    )


async def test_preflight_names_a_rejected_tool_call_without_the_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _serve(monkeypatch, 400, {"error": {"message": "PRIVATE-PROVIDER-DETAIL"}})
    llm = _llm(model="openai:gpt-6-luna", temperature=None, reasoning_effort="low")

    assert not await _check_chat(_settings(llm=llm))

    output = capsys.readouterr().out
    assert output == ("FAIL  chat: llm upstream error: ToolCallRejected (status=400)\n")
