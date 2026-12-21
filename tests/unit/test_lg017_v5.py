"""LG-017 S2 B1: prompt v5, its output contract, stated sizes and the decision."""

from typing import Any, cast

import pytest
from pydantic import HttpUrl, SecretStr, ValidationError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from leadgen.agents.qualification import build_qualification_agent_v5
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
from leadgen.domain.company_size import is_too_big, size_label
from leadgen.domain.enums import LeadStatus
from leadgen.domain.policies import decide_outcome, rejection_reasons
from leadgen.domain.schemas import (
    MAX_QUOTE_CHARS,
    CompanyQualificationV2,
    CompanyQualificationV5,
    CompanyQualificationV5Output,
    QualificationView,
    StoredQualification,
    parse_stored_qualification,
)
from leadgen.services.assessment import AssessmentDone, assess_domain
from leadgen.services.deps import PipelineDeps, QualifierV5
from leadgen.services.indexing import build_index_text
from leadgen.utils.size_check import MAX_COUNT, is_stated
from leadgen.utils.text import GAP_MARKER, normalize_for_quote
from tests.support.pipeline import FakeSearch, SessionFactory, document, make_deps

FIELD_ORDER = [
    "company_name",
    "estimated_tech_maturity",
    "source_quotes",
    "business_type",
    "stated_employees",
    "stated_locations",
    "pain_points_detected",
    "needs_automation",
    "ai_readiness_score",
    "personalized_pitch_angle",
    "reasoning",
]
OWN = (
    "Fax your purchase order to our order desk. Our 120 employees work from "
    "17 branches. The group has 1,200 staff. We serve 6,000 stores."
)
OTHER = "Example Supply has 900 employees, says a directory."


def _args(**overrides: Any) -> dict[str, Any]:
    return {
        "company_name": "Example Supply LLC",
        "estimated_tech_maturity": "Legacy",
        "source_quotes": [{"document_index": 0, "text": "Fax your purchase order"}],
        "business_type": "distributor",
        "stated_employees": None,
        "stated_locations": None,
        "pain_points_detected": ["Purchase orders are faxed"],
        "needs_automation": True,
        "ai_readiness_score": 8,
        "personalized_pitch_angle": "Automate order entry.",
        "reasoning": "Fax orders are quoted.",
    } | overrides


def _size(count: Any, text: Any, index: Any = 0) -> dict[str, Any]:
    return {"count": count, "document_index": index, "text": text}


class ScriptedModel:
    def __init__(self, args: dict[str, Any]) -> None:
        self.args = args
        self.requests = 0
        self.fields_seen: list[str] = []

    def build(self) -> FunctionModel:
        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.requests += 1
            tool = info.output_tools[0]
            self.fields_seen = list(tool.parameters_json_schema["properties"])
            return ModelResponse(parts=[ToolCallPart(tool.name, self.args)])

        return FunctionModel(respond)


def _deps(model: ScriptedModel, own: str = OWN) -> PipelineDeps:
    settings = Settings.model_construct(
        postgres=PostgresConfig(dsn=SecretStr("postgresql+asyncpg://u:p@localhost/db")),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("test")),
        llm=LLMConfig(api_key=SecretStr("test")),
        embedding=EmbeddingConfig(api_key=SecretStr("test"), dimension=64),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"), api_key=SecretStr("test")
        ),
        qualification=QualificationConfig(prompt_version="v5"),
    )
    return make_deps(
        settings,
        cast("SessionFactory", object()),
        search=FakeSearch(
            [
                document("https://example.com/about", own),
                document("https://directory.test/example", OTHER),
            ]
        ),
        model=model.build(),
        qualifier=QualifierV5(build_qualification_agent_v5(settings.llm, "prompt")),
    )


async def _assess(
    own: str = OWN, **overrides: Any
) -> tuple[AssessmentDone, CompanyQualificationV5, ScriptedModel]:
    model = ScriptedModel(_args(**overrides))
    done = await assess_domain(_deps(model, own), "example.com")
    assert isinstance(done, AssessmentDone)
    stored = done.result.qualification
    assert isinstance(stored, CompanyQualificationV5)
    return done, stored, model


# --- the output contract --------------------------------------------------------


def test_the_schema_has_the_field_order_of_the_prompt() -> None:
    schema = CompanyQualificationV5Output.model_json_schema()

    assert list(schema["properties"]) == FIELD_ORDER
    # The model is asked for both sizes although a missing one is tolerated.
    assert schema["required"] == FIELD_ORDER


async def test_the_model_receives_the_fields_in_that_order() -> None:
    _, _, model = await _assess()

    assert model.fields_seen == FIELD_ORDER


def test_the_output_keeps_the_checks_of_the_older_versions() -> None:
    quote = {"document_index": 0, "text": "orders by fax"}
    bad_values: list[dict[str, Any]] = [
        {"source_quotes": [quote, dict(quote)]},
        {"pain_points_detected": ["Fax", "fax"]},
        {"pain_points_detected": []},
        {"business_type": "wholesaler"},
        {"surprise": 1},
    ]
    for bad in bad_values:
        with pytest.raises(ValidationError):
            CompanyQualificationV5Output(**_args(**bad))


# --- stated sizes ---------------------------------------------------------------


async def test_a_stated_size_is_kept_with_its_page() -> None:
    done, stored, model = await _assess(
        stated_employees=_size(120, " Our 120 employees "),
        stated_locations=_size("17", "17 branches"),
    )

    assert stored.stated_employees is not None
    assert stored.stated_employees.model_dump() == {
        "count": 120,
        "text": "Our 120 employees",
        "url": "https://example.com/about",
    }
    assert stored.stated_locations is not None
    assert stored.stated_locations.count == 17
    assert stored.rejection_reasons == []
    assert done.result.outcome is LeadStatus.QUALIFIED
    assert stored.company_name == "Example Supply"
    assert (model.requests, done.agent_requests) == (1, 1)


@pytest.mark.parametrize(
    "size",
    [
        _size(120, "120 employees", 7),
        _size(120, "120 employees", -1),
        _size(900, "900 employees", 1),
        _size(120, f"120 {GAP_MARKER} employees"),
        _size(130, "130 employees"),
        _size(121, "120 employees"),
        _size(0, "120 employees"),
        _size(-120, "120 employees"),
        _size(200, "200 staff"),
        _size(200, "1,200 staff"),
        _size(120, ""),
        _size(120, "120 employees " + "x" * MAX_QUOTE_CHARS),
        _size("many", "120 employees"),
        _size(None, "120 employees"),
        _size(True, "120 employees"),
        _size(120.5, "120 employees"),
        _size(10**30, "120 employees"),
        _size("9" * 5000, "120 employees"),
        _size(120, 7),
        {"count": 120},
        {},
        "120 employees",
        [120],
        120,
    ],
    ids=lambda value: repr(value)[:40],
)
async def test_a_bad_size_is_not_stated_and_costs_nothing(size: Any) -> None:
    done, stored, model = await _assess(stated_employees=size, stated_locations=size)

    assert stored.stated_employees is None
    assert stored.stated_locations is None
    assert done.result.outcome is LeadStatus.QUALIFIED
    assert model.requests == 1


async def test_a_left_out_size_is_not_stated_and_costs_nothing() -> None:
    args = _args()
    del args["stated_employees"], args["stated_locations"]
    model = ScriptedModel(args)

    done = await assess_domain(_deps(model), "example.com")

    assert isinstance(done, AssessmentDone)
    assert done.result.outcome is LeadStatus.QUALIFIED
    assert model.requests == 1


@pytest.mark.parametrize(
    ("page", "quote", "count", "stated"),
    [
        ("We have 1,200+ employees.", "1,200+ employees", 1200, True),
        ("We have 1200 employees.", "1200 employees", 1200, True),
        ("A team of 200.", "team of 200.", 200, True),
        ("20-200 employees", "20-200 employees", 200, True),
        ("**1,200** employees", "1,200 employees", 1200, True),
        ("over 200 staff", "over 200 staff", 200, True),
        ("1,200 staff", "1,200 staff", 200, False),
        ("1200 staff", "1200 staff", 200, False),
        ("2.200 staff", "2.200 staff", 200, False),
        ("200.5 staff", "200.5 staff", 200, False),
        ("100% employee owned", "100% employee owned", 100, False),
        ("B200 staff", "B200 staff", 200, False),
        ("two hundred staff", "two hundred staff", 200, False),
        (f"{MAX_COUNT + 1} staff", f"{MAX_COUNT + 1} staff", MAX_COUNT + 1, False),
        # Every place the quote appears is inside a longer number.
        ("We have 1,200 employees.", "200 employees", 200, False),
        ("We have 1200 employees.", "200 employees", 200, False),
        ("We have 1,200 employees.", ",200 employees", 200, False),
        ("A team of 1,200 people.", "team of 1", 1, False),
        ("A team of 12 people.", "team of 1", 1, False),
        ("1,200 employees, or 3,200 employees", "200 employees", 200, False),
        # One place is enough.
        ("1,200 employees in all, 200 employees here", "200 employees", 200, True),
        ("200 employees here, 1,200 employees in all", "200 employees", 200, True),
    ],
)
def test_is_stated(page: str, quote: str, count: int, stated: bool) -> None:
    assert is_stated(count, quote, normalize_for_quote(page)) is stated


async def test_part_of_a_longer_number_never_makes_a_giant_small() -> None:
    own = "Fax your purchase order to one of our 1,200 employees."

    _, stored, _ = await _assess(own, stated_employees=_size(200, "200 employees"))
    assert stored.stated_employees is None

    _, stored, _ = await _assess(
        own + " The head office has 200 employees.",
        stated_employees=_size(200, "200 employees"),
    )
    assert stored.stated_employees is not None


# --- the decision ---------------------------------------------------------------


def _stored(
    employees: int | None = None, locations: int | None = None, **overrides: Any
) -> CompanyQualificationV5:
    def size(count: int | None) -> dict[str, Any] | None:
        if count is None:
            return None
        return {"count": count, "text": f"{count} x", "url": "https://example.com/"}

    return CompanyQualificationV5.model_validate(
        _args()
        | {
            "source_quotes": [
                {"text": "quote", "url": "https://example.com/", "is_first_party": True}
            ],
            "stated_employees": size(employees),
            "stated_locations": size(locations),
            "rejection_reasons": [],
        }
        | overrides
    )


def _reasons(q: StoredQualification, **overrides: Any) -> tuple[str, ...]:
    rules: dict[str, Any] = {
        "min_score": 7,
        "require_needs_automation": True,
        "min_source_quotes": 1,
    } | overrides
    reasons = rejection_reasons(q, **rules)
    outcome = decide_outcome(q, **rules)
    assert (outcome is LeadStatus.QUALIFIED) is (not reasons)
    return reasons


@pytest.mark.parametrize(
    ("employees", "locations", "too_big", "label"),
    [
        (1, None, False, "in_range"),
        (250, None, False, "in_range"),
        (251, None, False, "larger_than_ideal"),
        (500, None, False, "larger_than_ideal"),
        (501, None, True, "too_big"),
        (None, 49, False, "unknown"),
        (None, 50, True, "too_big"),
        (None, None, False, "unknown"),
        (300, 60, False, "larger_than_ideal"),
        (100, 60, False, "in_range"),
        (501, 1, True, "too_big"),
    ],
)
def test_size_limits(
    employees: int | None, locations: int | None, too_big: bool, label: str
) -> None:
    assert is_too_big(employees, locations) is too_big
    assert size_label(employees, locations) == label
    want = ("too_big",) if too_big else ()
    assert _reasons(_stored(employees, locations)) == want


@pytest.mark.parametrize("kind", ["manufacturer", "automation_vendor"])
def test_the_wrong_kind_is_rejected_whatever_its_score(kind: str) -> None:
    assert _reasons(_stored(business_type=kind)) == (kind,)
    assert _reasons(_stored(business_type=kind, ai_readiness_score=10)) == (kind,)


@pytest.mark.parametrize("kind", ["distributor", "other", "unclear"])
def test_other_and_unclear_are_not_reasons(kind: str) -> None:
    assert _reasons(_stored(business_type=kind)) == ()


def test_score_automation_and_quotes_at_their_limits() -> None:
    assert _reasons(_stored(ai_readiness_score=7)) == ()
    assert _reasons(_stored(ai_readiness_score=6)) == ("low_score",)
    no_work = _stored(needs_automation=False, pain_points_detected=[])
    assert _reasons(no_work) == ("no_manual_work",)
    assert _reasons(no_work, require_needs_automation=False) == ()
    assert _reasons(_stored(), min_source_quotes=2) == ("few_own_quotes",)


def test_every_reason_is_given_in_the_fixed_order() -> None:
    q = _stored(
        501,
        business_type="manufacturer",
        needs_automation=False,
        pain_points_detected=[],
        ai_readiness_score=3,
    )

    assert _reasons(q, min_source_quotes=2) == (
        "manufacturer",
        "too_big",
        "no_manual_work",
        "low_score",
        "few_own_quotes",
    )


async def test_a_manufacturer_scoring_8_is_rejected_and_remembers_why() -> None:
    done, stored, _ = await _assess(
        business_type="manufacturer", stated_employees=_size(1200, "1,200 staff")
    )

    assert stored.ai_readiness_score == 8
    assert done.result.outcome is LeadStatus.DISQUALIFIED
    assert stored.rejection_reasons == ["manufacturer", "too_big"]


# --- stored rows ----------------------------------------------------------------


def test_a_stored_v5_row_reads_back_as_v5_only() -> None:
    raw = _stored(300, 60, rejection_reasons=["low_score"]).model_dump(mode="json")

    parsed = parse_stored_qualification(raw, "v5")

    assert isinstance(parsed, CompanyQualificationV5)
    assert parsed.model_dump(mode="json") == raw
    assert build_index_text("example.com", parsed)
    with pytest.raises(ValidationError):
        parse_stored_qualification(raw, "v4")


@pytest.mark.parametrize("version", ["v2", "v3", "v4"])
def test_older_rows_read_and_decide_as_before(version: str) -> None:
    v5 = _stored(9999, business_type="manufacturer").model_dump(mode="json")
    raw = {k: v for k, v in v5.items() if k in CompanyQualificationV2.model_fields}

    parsed = parse_stored_qualification(raw, version)

    assert type(parsed) is CompanyQualificationV2
    assert _reasons(parsed) == ()
    with pytest.raises(ValidationError):
        parse_stored_qualification(raw, "v5")


def test_the_view_of_a_v5_row_has_the_fields_of_every_other_row() -> None:
    stored = _stored(300)

    from_row = QualificationView.model_validate(stored.model_dump(mode="json"))

    assert from_row == QualificationView.model_validate(stored)
    assert not {"business_type", "stated_employees"} & set(from_row.model_dump())
