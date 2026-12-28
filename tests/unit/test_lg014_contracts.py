"""LG-014 U14-4 to U14-8: v3 schema, stored dispatch and model-id settings."""

from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from leadgen.config.settings import LLMConfig, is_reasoning_model
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import DomainError, SnapshotMissError
from leadgen.domain.schemas import (
    CITED_PROMPT_VERSIONS,
    MODEL_NAME_MAX,
    CompanyQualification,
    CompanyQualificationV2,
    CompanyQualificationV2Output,
    CompanyQualificationV3Output,
    QualificationResult,
    SystemMeta,
    parse_stored_qualification,
)

_GATEWAY = "https://gateway.example.com/v1"


def _llm(**kwargs: Any) -> LLMConfig:
    return LLMConfig(api_key=SecretStr("sk-test"), **kwargs)


def _output_args() -> dict[str, Any]:
    return {
        "company_name": "Example Supply",
        "estimated_tech_maturity": "Legacy",
        "source_quotes": [{"document_index": 0, "text": "orders by fax"}],
        "pain_points_detected": ["Orders arrive by fax"],
        "needs_automation": True,
        "ai_readiness_score": 8,
        "personalized_pitch_angle": "Automate order entry.",
        "reasoning": "Fax orders are quoted.",
    }


def _stored_args() -> dict[str, Any]:
    return _output_args() | {
        "source_quotes": [
            {
                "text": "orders by fax",
                "url": "https://example.com/order",
                "is_first_party": True,
            }
        ]
    }


# --- U14-4: the v3 tool schema -------------------------------------------------


def test_v3_keeps_the_field_order_of_v2() -> None:
    assert list(CompanyQualificationV3Output.model_fields) == list(
        CompanyQualificationV2Output.model_fields
    )
    v2 = CompanyQualificationV2Output.model_json_schema()
    v3 = CompanyQualificationV3Output.model_json_schema()
    assert list(v3["properties"]) == list(v2["properties"])
    assert v3["required"] == v2["required"]
    assert v3["$defs"] == v2["$defs"]


def test_v3_changes_only_the_score_description() -> None:
    v2 = CompanyQualificationV2Output.model_json_schema()["properties"]
    v3 = CompanyQualificationV3Output.model_json_schema()["properties"]

    for name in v2:
        if name != "ai_readiness_score":
            assert v3[name] == v2[name], name

    old, new = v2["ai_readiness_score"], v3["ai_readiness_score"]
    assert new["description"] != old["description"]
    assert "Buyer fit" in new["description"]
    assert {k: v for k, v in new.items() if k != "description"} == {
        k: v for k, v in old.items() if k != "description"
    }


def test_nothing_in_the_v3_schema_repeats_the_old_rubric() -> None:
    """The class docstring is part of what the model reads."""
    text = str(CompanyQualificationV3Output.model_json_schema()).casefold()

    assert "data-ready" not in text
    assert "manual/analog" not in text


@pytest.mark.parametrize("score", [0, 11])
def test_v3_keeps_the_score_bounds(score: int) -> None:
    with pytest.raises(ValidationError):
        CompanyQualificationV3Output(**_output_args() | {"ai_readiness_score": score})


def test_v3_inherits_the_duplicate_and_pain_point_validators() -> None:
    quote = {"document_index": 0, "text": "orders by fax"}
    with pytest.raises(ValidationError, match="Duplicate item"):
        CompanyQualificationV3Output(
            **_output_args() | {"source_quotes": [quote, dict(quote)]}
        )
    with pytest.raises(ValidationError, match="must not contain duplicates"):
        CompanyQualificationV3Output(
            **_output_args() | {"pain_points_detected": ["Fax", "fax"]}
        )
    with pytest.raises(ValidationError, match="at least"):
        CompanyQualificationV3Output(**_output_args() | {"pain_points_detected": []})


# --- U14-5: stored dispatch ----------------------------------------------------


def test_cited_prompt_versions() -> None:
    assert frozenset({"v2", "v3", "v4", "v5"}) == CITED_PROMPT_VERSIONS


def test_stored_v1_reads_as_the_v1_contract() -> None:
    raw = _output_args() | {"source_quotes": ["orders by fax"]}

    assert isinstance(parse_stored_qualification(raw, "v1"), CompanyQualification)


@pytest.mark.parametrize("version", ["v2", "v3", "v4"])
def test_stored_cited_versions_read_as_the_v2_contract(version: str) -> None:
    parsed = parse_stored_qualification(_stored_args(), version)

    assert isinstance(parsed, CompanyQualificationV2)


@pytest.mark.parametrize("version", ["v6", "v0", "", "V3"])
def test_an_unknown_stored_version_is_refused(version: str) -> None:
    with pytest.raises(ValueError, match="unknown prompt_version"):
        parse_stored_qualification(_stored_args(), version)


# --- U14-6: gateway ids and reasoning effort -----------------------------------


def test_a_vendor_prefixed_id_needs_a_gateway() -> None:
    cfg = _llm(model="openai:openai/gpt-6-luna", base_url=_GATEWAY, temperature=None)
    assert cfg.model == "openai:openai/gpt-6-luna"

    with pytest.raises(ValidationError, match=r"needs llm\.base_url"):
        _llm(model="openai:openai/gpt-6-luna", temperature=None)


@pytest.mark.parametrize(
    "model",
    [
        "openai:a/b/gpt-5",
        "openai:/gpt-5",
        "openai:openai/",
        "openai:OpenAI/gpt-5",
        "openai:" + "g" * (MODEL_NAME_MAX - len("openai:") + 1),
    ],
)
def test_other_slash_shapes_and_long_ids_are_rejected(model: str) -> None:
    with pytest.raises(ValidationError):
        _llm(model=model, base_url=_GATEWAY, temperature=None)


def test_reasoning_effort_none_is_accepted_for_a_reasoning_model() -> None:
    cfg = _llm(model="openai:gpt-6-luna", temperature=None, reasoning_effort="none")

    assert cfg.reasoning_effort == "none"


def test_reasoning_effort_none_still_needs_a_null_temperature() -> None:
    with pytest.raises(ValidationError, match="temperature must be null"):
        _llm(model="openai:gpt-6-luna", reasoning_effort="none")


def test_reasoning_effort_none_is_rejected_for_other_models() -> None:
    with pytest.raises(ValidationError, match="reasoning_effort"):
        _llm(model="openai:gpt-4o-mini", reasoning_effort="none")


def test_code_defaults_do_not_change() -> None:
    cfg = _llm()

    assert cfg.model == "openai:gpt-4o-mini"
    assert cfg.temperature == 0.0
    assert cfg.reasoning_effort is None


# --- U14-7: which models reason ------------------------------------------------

_REASONING = [
    "openai:gpt-5.4-mini",
    "openai:openai/gpt-5.4-mini",
    "openai:openai/gpt-6-luna",
    "openai:o4-mini",
]
_NOT_REASONING = [
    "openai:gpt-4o-mini",
    "openai:openai/gpt-4o-mini",
    "openai:gpt-5-chat-latest",
    "openai:openai/gpt-5.2-chat-latest",
]


@pytest.mark.parametrize("model", _REASONING)
def test_reasoning_ids(model: str) -> None:
    assert is_reasoning_model(model)


@pytest.mark.parametrize("model", _NOT_REASONING)
def test_non_reasoning_ids(model: str) -> None:
    assert not is_reasoning_model(model)


# --- U14-8: whatever settings accept, the stored and API forms accept ----------

_LONGEST = "openai:" + "g" * (MODEL_NAME_MAX - len("openai:"))


@pytest.mark.parametrize("model", [*_REASONING, *_NOT_REASONING, _LONGEST])
def test_every_accepted_model_can_be_stored_and_shown(model: str) -> None:
    temperature = None if is_reasoning_model(model) else 0.0
    cfg = _llm(model=model, base_url=_GATEWAY, temperature=temperature)

    result = QualificationResult(
        qualification=CompanyQualificationV2(**_stored_args()),
        outcome=LeadStatus.QUALIFIED,
        prompt_version="v3",
        model_name=cfg.model,
        context_sha256="a" * 64,
    )
    meta = SystemMeta(
        environment="local",
        version="0.1.0",
        llm_model=cfg.model,
        embedding_model="text-embedding-3-small",
        collection_name="qualified_leads",
        contacts_enabled=False,
        contacts_verifier="hunter",
        contacts_retention_days=365,
        budgets=[],
        llm_spend=[],
        balances=[],
    )

    assert result.model_name == meta.llm_model == model


# --- the replay miss error ------------------------------------------------------


def test_a_snapshot_miss_names_what_is_missing() -> None:
    error = SnapshotMissError("search", "example.com careers")

    assert isinstance(error, DomainError)
    assert (error.kind, error.key) == ("search", "example.com careers")
    assert str(error) == "eval snapshot has no search for example.com careers"
