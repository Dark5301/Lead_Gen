"""LG-013 I25: prompt v2 end to end against Postgres, with a scripted model."""

import uuid
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.agents.qualification import build_qualification_agent_v2
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import QualificationConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import (
    CompanyQualification,
    CompanyQualificationV2,
    LeadDetail,
    LeadRead,
    QualificationResult,
)
from leadgen.services.deps import QualifierV2
from leadgen.services.indexing import build_point
from leadgen.services.qualification import enrich_and_qualify
from tests.support.pipeline import FakeSearch, document, make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]

_FIRST = "We still process invoices by hand in spreadsheets every week."
_THIRD = "Example Dental is listed here as a regional clinic chain."


def _v2_settings(base: Settings, **qualification: Any) -> Settings:
    return base.model_copy(
        update={
            "qualification": QualificationConfig(prompt_version="v2", **qualification)
        }
    )


def _args(quotes: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "company_name": "Example Dental, Inc.",
        "estimated_tech_maturity": "Legacy",
        "source_quotes": quotes,
        "pain_points_detected": ["Invoices are processed by hand"],
        "needs_automation": True,
        "ai_readiness_score": 8,
        "personalized_pitch_angle": "Automate invoice handling.",
        "reasoning": "The company's own page describes manual invoicing.",
    }
    return base | overrides


def _deps(settings: Settings, factory: Factory, search: FakeSearch, args: Any) -> Any:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_qualification", args)])

    return make_deps(
        settings,
        factory,
        search=search,
        model=FunctionModel(respond),
        qualifier=QualifierV2(build_qualification_agent_v2(settings.llm, "prompt")),
    )


async def _seed(factory: Factory, run_id: uuid.UUID) -> uuid.UUID:
    async with session_scope(factory) as s:
        inserted = await LeadRepository(s).insert_discovered(
            ["example.com"], run_id=run_id
        )
    return inserted["example.com"]


async def _row(factory: Factory, lead_id: uuid.UUID) -> Lead:
    async with session_scope(factory) as s:
        lead = await s.get(Lead, lead_id)
        assert lead is not None
        return lead


def _docs() -> list[SourceDocument]:
    return [
        document("https://example.com/about", _FIRST),
        document("https://directory.test/example-dental", _THIRD),
    ]


async def test_v2_stores_resolved_citations_and_a_cleaned_name(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    args = _args(
        [
            {"document_index": 0, "text": "process invoices by hand"},
            {"document_index": 1, "text": "regional clinic chain"},
        ]
    )
    deps = _deps(
        _v2_settings(worker_settings), session_factory, FakeSearch(_docs()), args
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    assert outcome.index_required is True
    lead = await _row(session_factory, lead_id)
    assert lead.prompt_version == "v2"
    assert lead.ai_readiness_score == 8
    assert lead.qualification is not None
    assert lead.qualification["company_name"] == "Example Dental"
    assert lead.qualification["source_quotes"] == [
        {
            "text": "process invoices by hand",
            "url": "https://example.com/about",
            "is_first_party": True,
        },
        {
            "text": "regional clinic chain",
            "url": "https://directory.test/example-dental",
            "is_first_party": False,
        },
    ]
    assert "document_index" not in str(lead.qualification)
    stored = CompanyQualificationV2.model_validate(lead.qualification)
    assert stored.company_name == "Example Dental"


async def test_only_third_party_quotes_disqualify_when_the_model_could_not_do_better(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    """No first-party document exists, so the agent cannot retry; the policy decides."""
    lead_id = await _seed(session_factory, run_id)
    third_only = [document("https://directory.test/example-dental", _THIRD)]
    args = _args([{"document_index": 0, "text": "regional clinic chain"}])
    deps = _deps(
        _v2_settings(worker_settings), session_factory, FakeSearch(third_only), args
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.DISQUALIFIED
    assert outcome.index_required is False
    lead = await _row(session_factory, lead_id)
    assert lead.status is LeadStatus.DISQUALIFIED
    assert lead.qualification is not None
    assert lead.qualification["source_quotes"][0]["is_first_party"] is False


async def test_the_first_party_minimum_is_a_setting(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    one_first_party = _args(
        [
            {"document_index": 0, "text": "process invoices by hand"},
            {"document_index": 0, "text": "spreadsheets every week"},
        ]
    )
    deps = _deps(
        _v2_settings(worker_settings, min_source_quotes=2),
        session_factory,
        FakeSearch(_docs()),
        one_first_party,
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED


async def test_a_source_url_too_long_to_store_is_dropped_before_qualification(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    long_url = "https://example.com/" + "a" * 2040
    assert len(long_url) == 2060
    docs = [
        document(long_url, "We also keep every invoice in a binder on a shelf."),
        document("https://example.com/about", _FIRST),
    ]
    # Index 0 is the normal document: the long one was removed before the
    # model saw the list, so no quote can cite it.
    args = _args([{"document_index": 0, "text": "process invoices by hand"}])
    deps = _deps(_v2_settings(worker_settings), session_factory, FakeSearch(docs), args)

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    lead = await _row(session_factory, lead_id)
    assert lead.qualification is not None
    urls = [q["url"] for q in lead.qualification["source_quotes"]]
    assert urls == ["https://example.com/about"]
    assert all(len(u) <= 2048 for u in urls)


async def test_the_api_detail_returns_quote_objects_for_v2_and_v1(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    v2_id = await _seed(session_factory, run_id)
    args = _args([{"document_index": 0, "text": "process invoices by hand"}])
    deps = _deps(
        _v2_settings(worker_settings), session_factory, FakeSearch(_docs()), args
    )
    await enrich_and_qualify(deps, v2_id)

    async with session_scope(session_factory) as s:
        inserted = await LeadRepository(s).insert_discovered(
            ["legacy-example.com"], run_id=run_id
        )
        v1_id = inserted["legacy-example.com"]
    legacy = CompanyQualification(
        company_name="Legacy Co",
        estimated_tech_maturity="Legacy",
        source_quotes=["an old verbatim quote"],
        pain_points_detected=["Manual work"],
        needs_automation=True,
        ai_readiness_score=8,
        personalized_pitch_angle="Pitch",
        reasoning="Reason",
    )
    async with session_scope(session_factory) as s:
        repo = LeadRepository(s)
        await repo.claim_for_enrichment(v1_id)
        await repo.record_qualification(
            v1_id,
            QualificationResult(
                qualification=legacy,
                outcome=LeadStatus.QUALIFIED,
                prompt_version="v1",
                model_name="openai:gpt-4o-mini",
                context_sha256="0" * 64,
            ),
        )

    v2_row = await _row(session_factory, v2_id)
    v1_row = await _row(session_factory, v1_id)

    v2_view = LeadDetail.model_validate(v2_row).qualification
    v1_view = LeadRead.model_validate(v1_row).qualification
    assert v2_view is not None
    assert v1_view is not None
    assert v2_view.source_quotes[0].url == "https://example.com/about"
    assert v2_view.source_quotes[0].is_first_party is True
    assert v1_view.source_quotes[0].text == "an old verbatim quote"
    assert v1_view.source_quotes[0].url is None
    assert v1_view.source_quotes[0].is_first_party is None


async def test_a_v2_lead_builds_an_index_point(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    args = _args([{"document_index": 0, "text": "process invoices by hand"}])
    deps = _deps(
        _v2_settings(worker_settings), session_factory, FakeSearch(_docs()), args
    )
    await enrich_and_qualify(deps, lead_id)

    point = build_point(await _row(session_factory, lead_id))

    assert point.payload.company_name == "Example Dental"
    assert point.payload.prompt_version == "v2"
    assert point.text.startswith("Example Dental (example.com)")
