"""
LG-014 I14-1, I14-3 and I14-4: prompt v3 end to end against Postgres, with a
scripted model, beside rows written by v1 and v2.
"""

import csv
import io
import uuid
from typing import Any

import pytest
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.agents.qualification import (
    build_qualification_agent_v2,
    build_qualification_agent_v3,
)
from leadgen.config.settings import (
    ApiConfig,
    LLMConfig,
    QualificationConfig,
    Settings,
)
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import (
    CompanyQualification,
    CompanyQualificationV2,
    QualificationResult,
    parse_stored_qualification,
)
from leadgen.services.deps import PipelineDeps, QualifierV2, QualifierV3
from leadgen.services.qualification import enrich_and_qualify
from tests.support.pipeline import FakeSearch, api_client, document, make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]

_KEY = "k" * 32
_GATEWAY_MODEL = "openai:openai/gpt-6-luna"
_FIRST = "Fax your purchase order to our order desk."


def _settings(
    base: Settings, version: str = "v3", llm: LLMConfig | None = None
) -> Settings:
    update: dict[str, Any] = {
        "qualification": QualificationConfig.model_validate(
            {"prompt_version": version}
        ),
        "api": ApiConfig(api_key=SecretStr(_KEY)),
    }
    if llm is not None:
        update["llm"] = llm
    return base.model_copy(update=update)


def _args(name: str) -> dict[str, Any]:
    return {
        "company_name": name,
        "estimated_tech_maturity": "Legacy",
        "source_quotes": [{"document_index": 0, "text": "Fax your purchase order"}],
        "pain_points_detected": ["Purchase orders are faxed"],
        "needs_automation": True,
        "ai_readiness_score": 8,
        "personalized_pitch_angle": "Automate order entry.",
        "reasoning": "The company's own page asks for faxed orders.",
    }


def _deps(settings: Settings, factory: Factory, domain: str, name: str) -> PipelineDeps:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("submit_qualification", _args(name))])

    qualifier = (
        QualifierV3(build_qualification_agent_v3(settings.llm, "prompt"))
        if settings.qualification.prompt_version == "v3"
        else QualifierV2(build_qualification_agent_v2(settings.llm, "prompt"))
    )
    return make_deps(
        settings,
        factory,
        search=FakeSearch([document(f"https://{domain}/order", _FIRST)]),
        model=FunctionModel(respond),
        qualifier=qualifier,
    )


async def _discover(factory: Factory, run_id: uuid.UUID, domain: str) -> uuid.UUID:
    async with session_scope(factory) as session:
        inserted = await LeadRepository(session).insert_discovered(
            [domain], run_id=run_id
        )
    return inserted[domain]


async def _row(factory: Factory, lead_id: uuid.UUID) -> Lead:
    async with session_scope(factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        return lead


@pytest.mark.parametrize(
    "llm",
    [
        None,
        LLMConfig(
            api_key=SecretStr("sk-test"),
            model=_GATEWAY_MODEL,
            base_url="https://gateway.example.com/v1",
            temperature=None,
            reasoning_effort="none",
        ),
    ],
    ids=["default-model", "gateway-model"],
)
async def test_v3_qualifies_and_records_the_configured_model(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    llm: LLMConfig | None,
) -> None:
    settings = _settings(worker_settings, llm=llm)
    lead_id = await _discover(session_factory, run_id, "example.com")
    deps = _deps(settings, session_factory, "example.com", "Example Supply")

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    lead = await _row(session_factory, lead_id)
    assert lead.prompt_version == "v3"
    assert lead.model_name == settings.llm.model
    assert lead.qualification is not None
    stored = parse_stored_qualification(lead.qualification, "v3")
    assert isinstance(stored, CompanyQualificationV2)
    assert stored.source_quotes[0].is_first_party is True


async def _seed_v1(factory: Factory, run_id: uuid.UUID, domain: str) -> uuid.UUID:
    lead_id = await _discover(factory, run_id, domain)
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
    async with session_scope(factory) as session:
        repo = LeadRepository(session)
        await repo.claim_for_enrichment(lead_id)
        await repo.record_qualification(
            lead_id,
            QualificationResult(
                qualification=legacy,
                outcome=LeadStatus.QUALIFIED,
                prompt_version="v1",
                model_name="openai:gpt-4o-mini",
                context_sha256="0" * 64,
            ),
        )
    return lead_id


async def test_v1_v2_and_v3_rows_list_export_and_detail_together(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    ids = {"v1": await _seed_v1(session_factory, run_id, "one.com")}
    names = {"v2": ("two.com", "Two Supply"), "v3": ("three.com", "Three Supply")}
    for version, (domain, name) in names.items():
        ids[version] = await _discover(session_factory, run_id, domain)
        deps = _deps(_settings(worker_settings, version), session_factory, domain, name)
        await enrich_and_qualify(deps, ids[version])

    api_deps = make_deps(_settings(worker_settings), session_factory)
    async with api_client(monkeypatch, api_deps, api_key=_KEY) as client:
        listed = await client.get("/v1/leads")
        exported = await client.get("/v1/leads/export")
        details = {
            version: await client.get(f"/v1/leads/{lead_id}/detail")
            for version, lead_id in ids.items()
        }

    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()["items"]} == {
        str(lead_id) for lead_id in ids.values()
    }

    assert exported.status_code == 200
    rows = csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig")))
    assert {row["company_name"] for row in rows} == {
        "Legacy Co",
        "Two Supply",
        "Three Supply",
    }

    for version, response in details.items():
        assert response.status_code == 200
        assert response.json()["prompt_version"] == version
    for version, domain in (("v2", "two.com"), ("v3", "three.com")):
        [quote] = details[version].json()["qualification"]["source_quotes"]
        assert quote["url"] == f"https://{domain}/order"
        assert quote["is_first_party"] is True
    [old] = details["v1"].json()["qualification"]["source_quotes"]
    assert old["url"] is None
    assert old["is_first_party"] is None
