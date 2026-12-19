"""
LG-013 U24 and LG-014 U14-11: a cited agent (v2 or v3) grounds each quote
against the document it cites.
"""

from collections.abc import Callable
from typing import Any

import pytest
from pydantic import HttpUrl
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from leadgen.agents.deps import QualificationDeps
from leadgen.agents.qualification import (
    build_qualification_agent_v2,
    build_qualification_agent_v3,
    run_cited_qualification,
    run_qualification_v2,
)
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import LLMConfig
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import (
    CompanyQualificationV2Output,
    CompanyQualificationV3Output,
)

_FIRST_PARTY_TEXT = "We still process invoices by hand in spreadsheets every week."
_THIRD_PARTY_TEXT = "Acme Dental is a regional clinic chain with manual scheduling."
_SECRET_QUOTE = "PRIVATE-QUOTE-TEXT-NOT-IN-ANY-DOCUMENT"


def _doc(url: str, text: str) -> SourceDocument:
    return SourceDocument(url=HttpUrl(url), title="T", text=text, used_raw=False)


def _mixed_docs() -> list[SourceDocument]:
    return [
        _doc("https://example.com/about", _FIRST_PARTY_TEXT),
        _doc("https://directory.test/example", _THIRD_PARTY_TEXT),
    ]


def _deps(docs: list[SourceDocument], min_quotes: int = 1) -> QualificationDeps:
    return QualificationDeps.from_documents(
        domain="example.com", documents=docs, min_source_quotes=min_quotes
    )


def _args(quotes: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "company_name": "Example Dental",
        "estimated_tech_maturity": "Legacy",
        "source_quotes": quotes,
        "pain_points_detected": ["Invoices are processed by hand"],
        "needs_automation": True,
        "ai_readiness_score": 3,
        "personalized_pitch_angle": "Automate invoice handling.",
        "reasoning": "Manual spreadsheets.",
    }


def _retry_text(part: object) -> str | None:
    if isinstance(part, RetryPromptPart):
        return str(part.content)
    # pydantic-ai 2.x reports an output-validator retry as a ToolReturnPart
    # whose outcome is "retried".
    if isinstance(part, ToolReturnPart) and part.outcome == "retried":
        return str(part.content)
    return None


class _Script:
    """A FunctionModel that replies with fixed arguments and keeps the retry texts."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        self._replies = list(replies)
        self.calls = 0
        self.retry_texts: list[str] = []

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        for message in messages:
            if isinstance(message, ModelRequest):
                for part in message.parts:
                    text = _retry_text(part)
                    if text is not None:
                        self.retry_texts.append(text)
        reply = self._replies[min(self.calls, len(self._replies) - 1)]
        self.calls += 1
        return ModelResponse(parts=[ToolCallPart("submit_qualification", reply)])


type _Builder = Callable[[LLMConfig, str], Agent[QualificationDeps, Any]]


@pytest.fixture(
    params=[build_qualification_agent_v2, build_qualification_agent_v3],
    ids=["v2", "v3"],
)
def build(request: pytest.FixtureRequest) -> _Builder:
    builder: _Builder = request.param
    return builder


async def _run(
    build: _Builder, cfg: LLMConfig, script: _Script, deps: QualificationDeps
) -> Any:
    return await run_cited_qualification(
        build(cfg, "prompt"), model=FunctionModel(script), cfg=cfg, deps=deps
    )


async def test_success_returns_the_output(
    build: _Builder,
    cfg: LLMConfig,
) -> None:
    script = _Script(_args([{"document_index": 0, "text": "process invoices by hand"}]))

    run = await _run(build, cfg, script, _deps(_mixed_docs()))

    assert run.output.source_quotes[0].document_index == 0
    assert run.requests == 1
    assert run.model_name == cfg.model
    assert script.calls == 1


async def test_a_nonexistent_document_index_is_retried_with_indices_only(
    build: _Builder,
    cfg: LLMConfig,
) -> None:
    script = _Script(
        _args(
            [
                {"document_index": 7, "text": _SECRET_QUOTE},
                {"document_index": 0, "text": "process invoices by hand"},
            ]
        ),
        _args([{"document_index": 0, "text": "process invoices by hand"}]),
    )

    run = await _run(build, cfg, script, _deps(_mixed_docs()))

    assert run.requests == 2
    retry = " ".join(script.retry_texts)
    assert "indices [0]" in retry
    assert "document_index that does not exist" in retry
    assert _SECRET_QUOTE not in retry


async def test_a_quote_present_only_in_another_document_is_retried(
    build: _Builder,
    cfg: LLMConfig,
) -> None:
    # The text exists, but in document 1, not in the cited document 0.
    wrong = {"document_index": 0, "text": "regional clinic chain with manual"}
    script = _Script(
        _args([wrong]),
        _args([{"document_index": 0, "text": "process invoices by hand"}]),
    )

    run = await _run(build, cfg, script, _deps(_mixed_docs()))

    assert run.requests == 2
    retry = " ".join(script.retry_texts)
    assert "not verbatim from the cited document" in retry
    assert "regional clinic" not in retry


async def test_a_quote_cited_to_its_real_document_passes(
    build: _Builder,
    cfg: LLMConfig,
) -> None:
    script = _Script(
        _args(
            [
                {"document_index": 0, "text": "process invoices by hand"},
                {"document_index": 1, "text": "regional clinic chain with manual"},
            ]
        )
    )

    run = await _run(build, cfg, script, _deps(_mixed_docs()))

    assert run.requests == 1


async def test_a_quote_written_without_emphasis_markers_passes_without_a_retry(
    build: _Builder,
    cfg: LLMConfig,
) -> None:
    docs = [
        _doc(
            "https://example.com/about",
            "We still process **invoices** by hand in **spreadsheets** every week.",
        )
    ]
    script = _Script(
        _args(
            [
                {
                    "document_index": 0,
                    "text": "process invoices by hand in spreadsheets",
                }
            ]
        )
    )

    run = await _run(build, cfg, script, _deps(docs))

    assert run.requests == 1
    assert script.retry_texts == []


async def test_third_party_only_quotes_are_retried_when_a_first_party_document_exists(
    build: _Builder,
    cfg: LLMConfig,
) -> None:
    third_only = _args(
        [{"document_index": 1, "text": "regional clinic chain with manual"}]
    )
    script = _Script(
        third_only,
        _args([{"document_index": 0, "text": "process invoices by hand"}]),
    )

    run = await _run(build, cfg, script, _deps(_mixed_docs()))

    assert run.requests == 2
    retry = " ".join(script.retry_texts)
    assert "first-party documents" in retry
    assert "document_index in [0]" in retry


async def test_no_first_party_retry_when_no_first_party_document_exists(
    build: _Builder,
    cfg: LLMConfig,
) -> None:
    docs = [
        _doc("https://directory.test/example", _THIRD_PARTY_TEXT),
        _doc("https://news.test/example", "A newspaper wrote about Example."),
    ]
    script = _Script(
        _args([{"document_index": 0, "text": "regional clinic chain with manual"}])
    )

    run = await _run(build, cfg, script, _deps(docs))

    # The agent accepts it; the policy later disqualifies on the missing evidence.
    assert run.requests == 1
    assert script.retry_texts == []


async def test_min_source_quotes_counts_first_party_quotes(
    build: _Builder,
    cfg: LLMConfig,
) -> None:
    one_first_party = _args(
        [
            {"document_index": 0, "text": "process invoices by hand"},
            {"document_index": 1, "text": "regional clinic chain with manual"},
        ]
    )
    two_first_party = _args(
        [
            {"document_index": 0, "text": "process invoices by hand"},
            {"document_index": 0, "text": "spreadsheets every week"},
        ]
    )
    script = _Script(one_first_party, two_first_party)

    run = await _run(build, cfg, script, _deps(_mixed_docs(), min_quotes=2))

    assert run.requests == 2


@pytest.mark.parametrize("marker", ["[…]", "[...]"])
async def test_a_quote_across_a_gap_is_retried_with_its_own_message(
    build: _Builder, cfg: LLMConfig, marker: str
) -> None:
    """LG-016: the marker is in the document, yet a quote must not contain it."""
    page = "Fax your order to us.\n[…]\nWe are hiring clerks."
    script = _Script(
        _args([{"document_index": 0, "text": f"order to us. {marker} We are hiring"}]),
        _args([{"document_index": 0, "text": "We are hiring clerks."}]),
    )

    run = await _run(
        build, cfg, script, _deps([_doc("https://example.com/about", page)])
    )

    assert run.output.source_quotes[0].text == "We are hiring clerks."
    assert script.calls == 2
    assert "quote one unbroken span" in script.retry_texts[0]
    assert "indices [0]" in script.retry_texts[0]


async def test_persistent_ungrounded_quotes_fail_after_the_retry_budget(
    build: _Builder,
    cfg: LLMConfig,
) -> None:
    script = _Script(_args([{"document_index": 0, "text": _SECRET_QUOTE}]))

    with pytest.raises(UpstreamError) as info:
        await _run(build, cfg, script, _deps(_mixed_docs()))

    assert script.calls <= 1 + cfg.agent_retries
    assert info.value.service == "llm"
    assert info.value.retryable is False
    assert _SECRET_QUOTE not in str(info.value)
    assert all(_SECRET_QUOTE not in text for text in script.retry_texts)


@pytest.mark.parametrize(
    ("builder", "output_type"),
    [
        (build_qualification_agent_v2, CompanyQualificationV2Output),
        (build_qualification_agent_v3, CompanyQualificationV3Output),
    ],
    ids=["v2", "v3"],
)
async def test_the_model_receives_its_versions_tool_schema(
    cfg: LLMConfig,
    builder: _Builder,
    output_type: type[CompanyQualificationV2Output],
) -> None:
    seen: list[dict[str, Any]] = []
    descriptions: list[str] = []
    script = _Script(_args([{"document_index": 0, "text": "process invoices by hand"}]))

    def capture(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tool = info.output_tools[0]
        assert tool.name == "submit_qualification"
        seen.append(tool.parameters_json_schema)
        descriptions.append(tool.description or "")
        return script(messages, info)

    run = await run_cited_qualification(
        builder(cfg, "prompt"),
        model=FunctionModel(capture),
        cfg=cfg,
        deps=_deps(_mixed_docs()),
    )

    assert type(run.output) is output_type
    expected = output_type.model_json_schema()["properties"]["ai_readiness_score"]
    sent = seen[0]["properties"]["ai_readiness_score"]
    assert sent["description"] == expected["description"]
    is_v3 = output_type is CompanyQualificationV3Output
    assert ("Buyer fit" in sent["description"]) is is_v3
    if is_v3:
        everything = (descriptions[0] + str(seen[0])).casefold()
        assert "data-ready" not in everything
        assert "manual/analog" not in everything


async def test_the_v2_runner_still_wraps_the_cited_runner(cfg: LLMConfig) -> None:
    script = _Script(_args([{"document_index": 0, "text": "process invoices by hand"}]))

    run = await run_qualification_v2(
        build_qualification_agent_v2(cfg, "prompt"),
        model=FunctionModel(script),
        cfg=cfg,
        deps=_deps(_mixed_docs()),
    )

    assert run.requests == 1
    assert type(run.output) is CompanyQualificationV2Output
