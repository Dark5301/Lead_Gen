"""LG-018 B3: what the model spent, per case and in total."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    FinishReason,
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from leadgen import cli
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
from leadgen.services.deps import QualifierV3
from leadgen.services.evaluation import (
    EvalCase,
    EvalReport,
    LlmUsage,
    llm_line,
    run_eval,
    score,
)
from tests.support.pipeline import FakeSearch, document, make_deps

_QUOTE = "Fax your purchase order to our order desk."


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


def _case(domain: str) -> EvalCase:
    return EvalCase.model_validate(
        {
            "domain": domain,
            "category": "positive_target",
            "expected": "QUALIFIED",
            "reviewed": True,
            "verified_on": "2026-12-23",
            "note": "Operating distributor, used as a usage test case.",
            "employees": 100,
            "employees_year": 2026,
            "size_source": "own page: number of employees",
        }
    )


def _answer(
    quote: str = _QUOTE, *, args: str | None = None, reason: FinishReason = "tool_call"
) -> ModelResponse:
    arguments: str | dict[str, Any] = args or {
        "company_name": "Example Supply",
        "estimated_tech_maturity": "Legacy",
        "source_quotes": [{"document_index": 0, "text": quote}],
        "pain_points_detected": ["Purchase orders are faxed"],
        "needs_automation": True,
        "ai_readiness_score": 8,
        "personalized_pitch_angle": "Automate order entry.",
        "reasoning": "Fax orders are quoted.",
    }
    return ModelResponse(
        parts=[ToolCallPart(QUALIFICATION_OUTPUT_TOOL, arguments)],
        usage=RequestUsage(
            input_tokens=100, output_tokens=50, details={"reasoning_tokens": 40}
        ),
        finish_reason=reason,
    )


async def _report(
    *steps: ModelResponse | Exception, domains: tuple[str, ...] = ("example.com",)
) -> EvalReport:
    left = list(steps)

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        step = left.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    settings = _settings()
    deps = make_deps(
        settings,
        object(),  # type: ignore[arg-type]  # an evaluation opens no session
        search=FakeSearch([document("https://example.com/order", _QUOTE)]),
        model=FunctionModel(respond),
        qualifier=QualifierV3(build_qualification_agent_v3(settings.llm, "prompt")),
    )
    report = await run_eval(deps, [_case(d) for d in domains])
    assert left == []
    return report


def _counts(usage: LlmUsage | None) -> dict[str, Any]:
    assert usage is not None
    assert usage.seconds >= 0
    return usage.model_dump(exclude={"seconds"})


async def test_a_case_records_what_it_spent() -> None:
    report = await _report(_answer())

    (case,) = report.outcomes
    assert case.status == "QUALIFIED"
    expected = {
        "requests": 1,
        "input_tokens": 100,
        "output_tokens": 50,
        "thinking_tokens": 40,
        "cut_off": 0,
    }
    assert _counts(case.llm) == expected
    assert _counts(report.llm) == expected


async def test_a_rejected_case_counts_every_answer() -> None:
    report = await _report(*[_answer("not on the page")] * 3)

    (case,) = report.outcomes
    assert (case.status, case.grounding_error) == ("ERROR", True)
    assert _counts(case.llm) == {
        "requests": 3,
        "input_tokens": 300,
        "output_tokens": 150,
        "thinking_tokens": 120,
        "cut_off": 0,
    }
    # The old field keeps its meaning: only cases that got a verdict.
    assert report.llm_requests == 0


async def test_answers_cut_off_by_the_limit_are_counted() -> None:
    """PydanticAI asks again when a tool call is cut off, then gives up."""
    cut = _answer(args='{"company_name": "Exa', reason="length")

    report = await _report(*[cut] * 3)

    (case,) = report.outcomes
    assert case.status == "ERROR"
    assert case.llm is not None
    assert (case.llm.requests, case.llm.cut_off) == (3, 3)


async def test_a_cut_off_answer_counts_even_if_the_next_one_is_good() -> None:
    cut = _answer(args='{"company_name": "Exa', reason="length")

    report = await _report(cut, _answer())

    (case,) = report.outcomes
    assert case.status == "QUALIFIED"
    assert case.llm is not None
    assert (case.llm.requests, case.llm.cut_off) == (2, 1)


async def test_an_answer_that_is_all_thinking_is_a_cut_off_answer() -> None:
    empty = ModelResponse(
        parts=[TextPart("")],
        usage=RequestUsage(output_tokens=52_000, details={"reasoning_tokens": 52_000}),
        finish_reason="length",
    )

    report = await _report(empty)

    assert report.llm is not None
    assert (report.llm.cut_off, report.llm.thinking_tokens) == (1, 52_000)
    assert not report.outcomes[0].grounding_error


async def test_a_request_without_an_answer_reports_no_tokens() -> None:
    report = await _report(ModelHTTPError(status_code=503, model_name="m"))

    assert report.outcomes[0].status == "ERROR"
    assert _counts(report.llm) == {
        "requests": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "cut_off": 0,
    }


async def test_totals_and_the_line_on_stderr() -> None:
    cut = _answer(args='{"company_name": "Exa', reason="length")
    report = await _report(
        _answer(), cut, _answer(), domains=("example.com", "example.org")
    )

    line = llm_line(report)

    assert "\n" not in line
    assert line.startswith(
        "llm: requests=3 input_tokens=300 output_tokens=150 "
        "thinking_tokens=120 cut_off=1 seconds="
    )


async def test_the_verdict_does_not_read_the_usage() -> None:
    report = await _report(_answer())
    without = report.model_dump(mode="json")
    without["llm"] = None
    for outcome in without["outcomes"]:
        outcome["llm"] = None

    assert score(EvalReport.model_validate(without)) == score(report)


def test_a_report_from_before_still_loads_and_compares(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = asyncio.run(_report(_answer()))
    new = {
        "verdict": score(report).model_dump(mode="json"),
        "report": report.model_dump(mode="json"),
    }
    old = json.loads(json.dumps(new))
    del old["report"]["llm"]
    for outcome in old["report"]["outcomes"]:
        del outcome["llm"]
    assert EvalReport.model_validate(old["report"]).llm is None
    monkeypatch.chdir(tmp_path)
    Path("old.json").write_text(json.dumps(old), encoding="utf-8")
    Path("new.json").write_text(json.dumps(new), encoding="utf-8")
    monkeypatch.setattr(cli, "configure_telemetry", lambda *_a, **_k: None)
    monkeypatch.setattr(cli, "_load_settings", _settings)

    code = cli.main(["eval", "compare", "old.json", "new.json"])

    assert code == 0
    overall = json.loads(capsys.readouterr().out)["overall"]
    assert overall == {"comparable": 1, "flips": 0, "rate": 0.0}
