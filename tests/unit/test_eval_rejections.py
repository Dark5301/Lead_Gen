"""LG-014-F1/S3b: tell a rejected answer from other model failures, and dump it."""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryInfo,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel

from leadgen.agents.qualification import (
    QUALIFICATION_OUTPUT_TOOL,
    build_qualification_agent_v3,
)
from leadgen.config.settings import (
    EmbeddingConfig,
    LLMConfig,
    PostgresConfig,
    QdrantConfig,
    QualificationConfig,
    RedisConfig,
    Settings,
    TavilyConfig,
)
from leadgen.services.deps import PipelineDeps, QualifierV3
from leadgen.services.eval_rejections import (
    build_rejection_dump,
    has_output_retry,
    write_rejection_dump,
)
from leadgen.services.evaluation import EvalCase, run_eval, score
from tests.support.pipeline import (
    FakeSearch,
    QualifyModel,
    SessionFactory,
    document,
    make_deps,
)

_FIRST_PARTY = "Fax your purchase order to our order desk."
_PAGE_URL = "https://example.com/order"


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        postgres=PostgresConfig(dsn=SecretStr("postgresql+asyncpg://u:p@localhost/db")),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("tvly-test")),
        llm=LLMConfig(api_key=SecretStr("sk-test")),
        embedding=EmbeddingConfig(api_key=SecretStr("sk-embed"), dimension=64),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"), api_key=SecretStr("q-test")
        ),
        qualification=QualificationConfig(prompt_version="v3"),
    )


def _args(*quotes: tuple[int, str]) -> dict[str, Any]:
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


def _deps(model: Model) -> PipelineDeps:
    settings = _settings()
    return make_deps(
        settings,
        _no_sessions(),
        search=FakeSearch([document(_PAGE_URL, _FIRST_PARTY)]),
        model=model,
        qualifier=QualifierV3(build_qualification_agent_v3(settings.llm, "prompt")),
    )


def _no_sessions() -> SessionFactory:
    # Evaluation never opens a session; any use is a bug.
    return object()  # type: ignore[return-value]


def _files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def _dump(directory: Path, domain: str = "example.com") -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(
        (directory / f"{domain}.json").read_text(encoding="utf-8")
    )
    return loaded


def _case(domain: str = "example.com") -> EvalCase:
    return EvalCase.model_validate(
        {
            "domain": domain,
            "category": "positive_target",
            "expected": "QUALIFIED",
            "reviewed": True,
            "verified_on": "2026-12-13",
            "note": "Operating distributor, used as a rejection test case.",
            "employees": 100,
            "employees_year": 2026,
            "size_source": "own page: number of employees",
        }
    )


def _text_model() -> Model:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("I cannot help with that.")])

    return FunctionModel(respond)


def _failing_model() -> Model:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(status_code=429, model_name="gpt-test")

    return FunctionModel(respond)


# --- has_output_retry ------------------------------------------------------------


def _request(*parts: Any) -> ModelRequest:
    return ModelRequest(parts=list(parts))


def test_the_output_tool_name_is_shared() -> None:
    assert QUALIFICATION_OUTPUT_TOOL == "submit_qualification"


def _retried(tool_name: str) -> ToolReturnPart:
    return ToolReturnPart(
        tool_name=tool_name, content="bad quotes", tool_call_id="c1", outcome="retried"
    )


def test_a_retry_for_the_output_tool_counts() -> None:
    retried = _retried(QUALIFICATION_OUTPUT_TOOL)

    assert has_output_retry([_request(UserPromptPart("hi")), _request(retried)])


def test_a_retry_for_another_tool_does_not_count() -> None:
    assert not has_output_retry([_request(_retried("another_tool"))])


def test_an_answered_output_tool_call_does_not_count() -> None:
    accepted = ToolReturnPart(
        tool_name=QUALIFICATION_OUTPUT_TOOL, content="ok", tool_call_id="c1"
    )

    assert not has_output_retry([_request(accepted)])


def test_feedback_to_a_reply_without_a_tool_call_does_not_count() -> None:
    # What a plain-text reply gets: it answers no tool call.
    feedback = RetryFeedbackPart(
        content="Please use the tool.", retry=RetryInfo(cause="no_output")
    )

    assert not has_output_retry([_request(feedback)])


def test_no_retry_at_all_does_not_count() -> None:
    reply = ModelResponse(parts=[TextPart("hello")])

    assert not has_output_retry([_request(UserPromptPart("hi")), reply])
    assert not has_output_retry([])


# --- run_eval with the real agent ------------------------------------------------


async def test_a_rejected_answer_is_a_grounding_error_and_is_dumped(
    tmp_path: Path,
) -> None:
    model = QualifyModel(_args((0, "this sentence is not on the page")))
    deps = _deps(model.build())

    report = await run_eval(deps, [_case()], dump_dir=tmp_path)

    outcome = report.outcomes[0]
    assert (outcome.status, outcome.grounding_error) == ("ERROR", True)
    assert model.calls == 3
    assert _files(tmp_path) == ["example.com.json"]
    dump = _dump(tmp_path)
    assert dump["domain"] == "example.com"
    assert len(dump["context_sha256"]) == 64
    assert [a["attempt"] for a in dump["attempts"]] == [1, 2, 3]
    first = dump["attempts"][0]
    assert first["quotes"] == [
        {
            "document_index": 0,
            "text": "this sentence is not on the page",
            "in_context": False,
        }
    ]
    assert "not verbatim from the cited document" in first["retry_prompt"]
    assert dump["attempts"][2]["retry_prompt"] is None
    assert [d["index"] for d in dump["documents"]] == [0]
    cited = dump["documents"][0]
    assert cited["url"] == _PAGE_URL
    assert cited["is_first_party"] is True
    assert "fax your purchase order" in cited["normalized_text"].lower()


async def test_the_dump_never_enters_the_report(tmp_path: Path) -> None:
    deps = _deps(QualifyModel(_args((0, "this sentence is not on the page"))).build())

    report = await run_eval(deps, [_case()], dump_dir=tmp_path)

    as_json = report.model_dump_json() + score(report).model_dump_json()
    assert "not on the page" not in as_json
    assert "purchase order" not in as_json.lower()
    assert "fax" not in as_json.lower()


async def test_a_good_answer_writes_nothing(tmp_path: Path) -> None:
    deps = _deps(QualifyModel(_args((0, "Fax your purchase order"))).build())

    report = await run_eval(deps, [_case()], dump_dir=tmp_path)

    assert report.outcomes[0].status == "QUALIFIED"
    assert _files(tmp_path) == []


async def test_a_reply_without_a_tool_call_is_not_a_grounding_error(
    tmp_path: Path,
) -> None:
    report = await run_eval(_deps(_text_model()), [_case()], dump_dir=tmp_path)

    outcome = report.outcomes[0]
    assert outcome.status == "ERROR"
    assert outcome.grounding_error is False
    assert _files(tmp_path) == []
    verdict = score(report)
    assert verdict.verdict == "INCOMPLETE"
    assert "1 cases ended in a provider error" in verdict.reasons


async def test_a_provider_http_error_is_not_a_grounding_error(tmp_path: Path) -> None:
    report = await run_eval(_deps(_failing_model()), [_case()], dump_dir=tmp_path)

    assert report.outcomes[0].status == "ERROR"
    assert report.outcomes[0].grounding_error is False
    assert _files(tmp_path) == []
    assert "429" not in report.model_dump_json()


async def test_a_schema_rejection_of_the_output_tool_counts_too(
    tmp_path: Path,
) -> None:
    # The model keeps calling the output tool with arguments that do not validate.
    deps = _deps(QualifyModel({"company_name": "x"}).build())

    report = await run_eval(deps, [_case()], dump_dir=tmp_path)

    assert report.outcomes[0].grounding_error is True
    dump = _dump(tmp_path)
    assert [a["quotes"] for a in dump["attempts"]] == [[], [], []]
    assert dump["documents"] == []


async def test_a_citation_to_a_missing_document_is_dumped_without_text(
    tmp_path: Path,
) -> None:
    deps = _deps(QualifyModel(_args((7, "Fax your purchase order"))).build())

    report = await run_eval(deps, [_case()], dump_dir=tmp_path)

    assert report.outcomes[0].grounding_error is True
    dump = _dump(tmp_path)
    assert dump["attempts"][0]["quotes"] == [
        {"document_index": 7, "text": "Fax your purchase order", "in_context": None}
    ]
    assert "does not exist" in dump["attempts"][0]["retry_prompt"]
    assert dump["documents"] == []


async def test_a_run_without_a_dump_directory_still_flags_the_error() -> None:
    deps = _deps(QualifyModel(_args((0, "this sentence is not on the page"))).build())

    report = await run_eval(deps, [_case()])

    assert report.outcomes[0].grounding_error is True


async def test_the_next_case_does_not_see_the_previous_messages(
    tmp_path: Path,
) -> None:
    good = _deps(QualifyModel(_args((0, "Fax your purchase order"))).build())
    bad = _deps(_text_model())

    first = await run_eval(bad, [_case("a.com")], dump_dir=tmp_path)
    second = await run_eval(good, [_case()], dump_dir=tmp_path)

    assert first.outcomes[0].grounding_error is False
    assert second.outcomes[0].status == "QUALIFIED"
    assert _files(tmp_path) == []


# --- the dump itself -------------------------------------------------------------


def test_a_domain_that_is_not_file_safe_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="file-safe"):
        write_rejection_dump(tmp_path, "../escape", {})

    assert _files(tmp_path) == []


def test_a_dump_of_an_empty_history_has_no_attempts() -> None:
    from leadgen.agents.deps import QualificationDeps

    evidence = QualificationDeps.from_documents(
        domain="example.com",
        documents=[document(_PAGE_URL, _FIRST_PARTY)],
        min_source_quotes=1,
    )

    dump = build_rejection_dump("example.com", [], evidence)

    assert dump["attempts"] == []
    assert dump["documents"] == []
